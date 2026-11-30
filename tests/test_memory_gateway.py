from pathlib import Path
import tempfile
import unittest

from core.memory_gateway import MemoryGateway
from core.task_manager import TaskManager


class MemoryGatewayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "pa.sqlite3"
        self.manager = TaskManager(self.db)
        self.manager.migrate()
        self.memory = MemoryGateway(self.db)

    def test_user_preference_versioning_correction_and_archive(self):
        v1 = self.memory.write(
            category="user", memory_key="reply_language", title="回复语言偏好",
            content="以后用中文回复", source="chat", tags=["偏好", "语言"],
        )
        self.assertEqual((v1["version"], v1["status"]), (1, "active"))

        # Correct preference via update -> version 2 active, v1 superseded
        v2 = self.memory.update(v1["id"], content="以后用英文回复", source="chat")
        self.assertEqual((v2["version"], v2["status"]), (2, "active"))
        self.assertEqual(self.memory.get(v1["id"])["status"], "superseded")

        active = self.memory.search(category="user")
        self.assertEqual([item["id"] for item in active], [v2["id"]])
        self.assertEqual(active[0]["content"], "以后用英文回复")

        # Archive preference -> excluded from default search
        archived = self.memory.archive(v2["id"])
        self.assertEqual(archived["status"], "archived")
        self.assertEqual(self.memory.search(category="user"), [])
        self.assertEqual(len(self.memory.search(category="user", include_archived=True)), 2)

    def test_project_scope_isolation_chinese_keyword_and_like_escaping(self):
        dir_a = self.root / "proj_a"
        dir_b = self.root / "proj_b"
        dir_a.mkdir()
        dir_b.mkdir()
        proj_a = self.manager.register_project("ProjectA", dir_a)
        proj_b = self.manager.register_project("ProjectB", dir_b)
        task_a, _ = self.manager.submit(proj_a["id"], "k1", "CSV", "Fix blank line")

        rec_a = self.memory.write(
            category="project", project_id=proj_a["id"], title="CSV 导入空行结论",
            content="csv_import.py 已修复空行导致多余空记录的问题，100% 回归通过。",
            source="review", credibility="confirmed_fact", tags=["csv", "回归"],
            task_id=task_a["id"], evidence_ref="refs/heads/pa/k1",
        )
        self.memory.write(
            category="project", project_id=proj_b["id"], title="另一个项目的空行记录",
            content="ProjectB 的空行处理规则不同。",
            source="review", credibility="confirmed_fact", tags=["csv"],
        )

        # Two-character Chinese keyword recalls within authorized project only
        hits = self.memory.search(query="空行", authorized_project_id=proj_a["id"], tags=["csv"])
        self.assertEqual([h["id"] for h in hits], [rec_a["id"]])

        # Cross-project query is strictly blocked by authorized_project_id
        self.assertEqual(
            self.memory.search(query="空行", project_id=proj_b["id"], authorized_project_id=proj_a["id"]),
            [],
        )

        # LIKE wildcards '%' and '_' must be escaped literally
        self.assertEqual(len(self.memory.search(query="100%", authorized_project_id=proj_a["id"])), 1)
        self.assertEqual(self.memory.search(query="%%%%", authorized_project_id=proj_a["id"]), [])
        self.assertEqual(self.memory.search(query="____", authorized_project_id=proj_a["id"]), [])

        # Project list endpoint helper
        self.assertEqual([m["id"] for m in self.memory.list_by_project(proj_a["id"])], [rec_a["id"]])

        # Validation: user memory cannot bind project_id; project memory requires project_id
        with self.assertRaises(ValueError):
            self.memory.write(category="user", project_id=proj_a["id"], title="bad", content="x", source="chat")
        with self.assertRaises(ValueError):
            self.memory.write(category="project", title="bad", content="x", source="chat")
