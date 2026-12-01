"""Verify explicit synthetic memory exchange with the configured AISoulKeeper account."""

from pathlib import Path
import sys
import re
from tempfile import TemporaryDirectory
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.aisoulkeeper import AISoulKeeper
from core.memory_gateway import MemoryGateway
from core.task_manager import TaskManager


def reconcile_fixture(cloud, local, saved, name, marker, baseline):
    reply = cloud.command("read_concept", name)
    values = re.findall(rf"(?:local|cloud)-{marker}-[0-9]+", reply)
    if len(values) != 1:
        raise RuntimeError("Cannot identify the synthetic cloud revision")
    remote = values[0]
    current = saved["content"]
    if current == remote:
        return saved, remote, "unchanged"
    if current == baseline:
        return local.update(saved["id"], content=remote), remote, "pulled"
    if remote != baseline:
        return saved, baseline, "conflict"
    cloud.command("update", name, "content", "--old", baseline, "--new", current)
    if current not in cloud.command("read_concept", name):
        raise RuntimeError("Cloud did not retain the pushed revision")
    return saved, current, "pushed"


def main():
    cloud = AISoulKeeper.from_environment()
    if cloud is None:
        raise SystemExit("Set PA_AISOULKEEPER_API_KEY before running this check")
    cloud.login()
    marker = uuid4().hex
    name = f"PersonalAgent synthetic round trip {marker}"
    original = f"local-{marker}-0"
    revised = f"cloud-{marker}-1"
    with TemporaryDirectory() as directory:
        db = Path(directory) / "fixture.sqlite3"
        TaskManager(db).migrate()
        local = MemoryGateway(db)
        saved = local.write(category="technical", title=name, content=original, source="synthetic fixture")
        cloud.command("create_concept", name, "--content", saved["content"])
        try:
            if original not in cloud.command("read_concept", name):
                raise RuntimeError("Cloud did not return the local fixture")
            cloud.command("update", name, "content", "--old", original, "--new", revised)
            imported, baseline, outcome = reconcile_fixture(cloud, local, saved, name, marker, original)
            assert outcome == "pulled" and local.get(imported["id"])["content"] == revised
            same, _, outcome = reconcile_fixture(cloud, local, imported, name, marker, baseline)
            assert outcome == "unchanged" and same["id"] == imported["id"]
            edited = local.update(imported["id"], content=f"local-{marker}-2")
            edited, baseline, outcome = reconcile_fixture(cloud, local, edited, name, marker, baseline)
            assert outcome == "pushed"
            competing = f"cloud-{marker}-3"
            cloud.command("update", name, "content", "--old", baseline, "--new", competing)
            edited = local.update(edited["id"], content=f"local-{marker}-3")
            retained, _, outcome = reconcile_fixture(cloud, local, edited, name, marker, baseline)
            assert outcome == "conflict" and retained["id"] == edited["id"]
            assert local.get(retained["id"])["content"] == f"local-{marker}-3"
            assert competing in cloud.command("read_concept", name)
        finally:
            cloud.command("delete", name)
            if name in cloud.command("list_concepts"):
                raise RuntimeError("Synthetic cloud fixture was not removed")
    print("AISoulKeeper synthetic push, pull, repeat, conflict preservation and cleanup verified")


if __name__ == "__main__":
    main()
