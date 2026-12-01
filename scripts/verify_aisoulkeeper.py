"""Verify explicit synthetic memory exchange with the configured AISoulKeeper account."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.aisoulkeeper import AISoulKeeper
from core.memory_gateway import MemoryGateway
from core.task_manager import TaskManager


def main():
    cloud = AISoulKeeper.from_environment()
    if cloud is None:
        raise SystemExit("Set PA_AISOULKEEPER_API_KEY before running this check")
    cloud.login()
    marker = uuid4().hex
    name = f"PersonalAgent synthetic round trip {marker}"
    original = f"local-{marker}"
    revised = f"cloud-{marker}"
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
            reply = cloud.command("read_concept", name)
            if revised not in reply or original in reply:
                raise RuntimeError("Cloud did not return the revised fixture")
            imported = local.update(saved["id"], content=revised)
            if local.get(imported["id"])["content"] != revised:
                raise RuntimeError("Local gateway did not retain the cloud revision")
        finally:
            cloud.command("delete", name)
            if name in cloud.command("list_concepts"):
                raise RuntimeError("Synthetic cloud fixture was not removed")
    print("AISoulKeeper login, synthetic local-to-cloud and cloud-to-local exchange verified")


if __name__ == "__main__":
    main()
