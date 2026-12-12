"""Opt-in live check using a temporary project, the production sync engine, and one synthetic node."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.aisoulkeeper import AISoulKeeper
from core.cloud_memory import CloudSync, Scope, _wire
from core.memory_gateway import MemoryGateway
from core.task_manager import TaskManager


def verify(cloud: AISoulKeeper):
    cloud.login()
    with TemporaryDirectory() as directory:
        db = Path(directory) / "fixture.sqlite3"
        manager = TaskManager(db)
        manager.migrate()
        pid = manager.register_project("synthetic", Path(directory))["id"]
        local = MemoryGateway(db)
        scope = Scope("project", pid)
        sync = CloudSync(local, cloud)
        sync.configure(scope, "manual", None)
        key = "synthetic-" + uuid4().hex
        saved = local.write(category="project", project_id=pid, memory_key=key, title="PersonalAgent 合成验收",
                            content="本地版本 1\n第二行...", source="synthetic")
        initial = sync.preview(scope, memory_id=saved["id"])
        if initial["state"] != "local_only":
            raise RuntimeError("Synthetic node name already in use")
        ref = initial["remote_ref"]
        name = scope.prefix + ref

        def expect_state(memory_id, state):
            view = sync.preview(scope, memory_id=memory_id)
            if view["state"] != state:
                raise RuntimeError(f"Expected {state}, received {view['state']}")
            return view

        def simulate_remote_edit(doc, content):
            cloud.command("update", name, "content", "--old", _wire(doc),
                          "--new", _wire({**doc, "content": content}))

        try:
            sync.apply(scope, initial["snapshot"], "push", memory_id=saved["id"])
            simulate_remote_edit(initial["local"], "云端版本 2")
            # Re-open from the same database, with no in-process baseline.
            sync = CloudSync(MemoryGateway(db), cloud)
            pull = expect_state(saved["id"], "cloud_changed")
            imported = sync.apply(scope, pull["snapshot"], "pull", memory_id=saved["id"])
            if imported["version"] != 2 or local.get(imported["memory_id"])["content"] != "云端版本 2":
                raise RuntimeError("Local import did not retain the cloud revision")
            same = expect_state(imported["memory_id"], "equal")
            linked = sync.apply(scope, same["snapshot"], "link", memory_id=imported["memory_id"])
            if linked["memory_id"] != imported["memory_id"]:
                raise RuntimeError("Repeat sync created a duplicate version")
            edited = local.update(linked["memory_id"], content="本地版本 3")
            push = expect_state(edited["id"], "local_changed")
            sync.apply(scope, push["snapshot"], "push", memory_id=edited["id"])
            simulate_remote_edit(push["local"], "云端版本 4")
            latest = local.update(edited["id"], content="本地版本 4")
            conflict = expect_state(latest["id"], "conflict")
            if (conflict["local"]["content"], conflict["remote"]["content"]) != ("本地版本 4", "云端版本 4"):
                raise RuntimeError("Competing revisions were not retained")
        finally:
            try:
                if ref in sync.catalog(scope):
                    cloud.command("delete", name)
                if ref in sync.catalog(scope):
                    raise RuntimeError("Synthetic cloud node still present")
            except Exception as exc:
                raise RuntimeError(f"Check cleanup for synthetic node {name}") from exc


def main():
    cloud = AISoulKeeper.from_environment()
    if cloud is None:
        raise SystemExit("Set PA_AISOULKEEPER_API_KEY before running this live check")
    verify(cloud)
    print("AISoulKeeper synthetic push, restart, pull, repeat, conflict preservation and cleanup verified")


if __name__ == "__main__":
    main()
