from pathlib import Path
import tempfile
import unittest

from core.memory_gateway import MemoryConflict, MemoryGateway
from core.worker_runtime import memory_excerpt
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

    def test_repeated_writes_conflicts_and_archive_recreation(self):
        data = dict(category="user", memory_key="lang", title=" 语言 ", content="中文", source="user")
        original = self.memory.write(**data, tags=["b", "a"], expected_version=0)
        self.assertEqual(self.memory.write(**data, tags=["a", "b", "b"], expected_version=0), original)
        self.assertEqual(self.memory.update(original["id"], content=" 中文 "), original)
        self.assertEqual(len(self.memory.search(include_archived=True)), 1)
        edited = self.memory.write(**data, expected_version=1, evidence_ref="v2")
        self.assertEqual(edited["version"], 2)
        with self.assertRaises(MemoryConflict):
            self.memory.write(**data, expected_version=1)
        with self.assertRaises(MemoryConflict):
            self.memory.archive(original["id"])
        self.memory.archive(edited["id"])
        recreated = self.memory.write(**data, expected_version=0)
        self.assertEqual(recreated["version"], 3)
        self.assertEqual(len(self.memory.search(include_archived=True)), 3)

    def test_duplicate_guard_is_stable_and_cannot_be_lost_on_key_collision(self):
        pid = self.manager.register_project("repo", self.root)["id"]
        data = dict(category="project", memory_key="check", project_id=pid, title="Tests", content="run", source="user")
        rule = {"when_path_matches": ["*.py"], "message": "Run tests", "require_failing_baseline": True}
        guard = self.memory.write(**data, guard_spec=rule)
        self.assertEqual(self.memory.write(**data, guard_spec=rule), guard)
        with self.assertRaises(MemoryConflict):
            self.memory.write(**data)
        revised = self.memory.update(guard["id"], title="New tests")
        self.assertEqual(self.memory.active_guards(pid), [revised])
        self.assertEqual(revised["guard_spec"], guard["guard_spec"])

    def test_duplicate_excerpts_do_not_crowd_out_other_authorized_memories(self):
        memories = [dict(title=title, content="same", version=i) for i, title in enumerate(["a", "a", "b", "c"])]
        self.assertEqual(memory_excerpt(memories, {}, "p", "cli:fixture"), [])
        sent = memory_excerpt(memories, {"p": ["cli:fixture"]}, "p", "cli:fixture")
        self.assertEqual([(m["title"], m["version"]) for m in sent], [("a", 0), ("b", 2), ("c", 3)])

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
