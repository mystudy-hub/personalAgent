from pathlib import Path
import tempfile
import unittest

from core.memory_gateway import MemoryGateway
from core.task_manager import TaskManager
from scripts.backup_restore import backup_database, restore_database, verify_sqlite


class BackupRestoreTests(unittest.TestCase):
    def test_online_backup_and_verified_restore_preserve_tasks_and_memories(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            repo.mkdir()
            db = root / "pa.sqlite3"
            bak = root / "backups" / "pa-backup.sqlite3"

            tm = TaskManager(db)
            tm.migrate()
            proj = tm.register_project("Demo", repo)
            task, _ = tm.submit(proj["id"], "bak-1", "Backup Task", "Verify persistence")
            mem = MemoryGateway(db)
            pref = mem.write(category="user", memory_key="lang", title="语言", content="中文", source="chat")

            info = backup_database(db, bak)
            self.assertEqual(info["schema_version"], 10)
            self.assertEqual(verify_sqlite(bak), 10)

            # Mutate/corrupt original DB after backup
            tm.submit(proj["id"], "post-backup", "Lost Task", "After backup")
            db.write_bytes(b"corrupted-database-bytes")
            with self.assertRaises(Exception):
                verify_sqlite(db)

            # Refuse overwrite without --force; succeed with --force
            with self.assertRaises(FileExistsError):
                restore_database(bak, db, force=False)
            res = restore_database(bak, db, force=True)
            self.assertEqual(res["schema_version"], 10)

            restored_tm = TaskManager(db)
            self.assertEqual(restored_tm.get_task(task["id"])["title"], "Backup Task")
            self.assertEqual(len(restored_tm.list_tasks(10)), 1)
            restored_mem = MemoryGateway(db)
            self.assertEqual(restored_mem.get(pref["id"])["content"], "中文")
