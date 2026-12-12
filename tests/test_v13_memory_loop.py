import asyncio
import base64
import json
import os
from contextlib import closing, contextmanager
from pathlib import Path
from shutil import copytree
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from tests.review_fixtures import passing_checks
from core.api import create_app
from core.csv_coding import CsvCandidate
from core.git_candidate import build_candidate
from core.git_delivery import delivery_paths, read_delivery_ref
from core.git_snapshot import SourceFile
from core.memory_extractor import extract_memory_drafts
from core.memory_gateway import MemoryGateway
from core.memory_guard import evaluate_plan_guards
from core.orchestrator import RepoChangeParameters, build_plan
from core.task_manager import TaskManager
from core.worker_protocol import simulate_role
from core.worker_runtime import finish_repo_coding, review_git_candidate


@contextmanager
def temporary_environment(values):
    previous = {key: os.environ.get(key) for key in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for key, old in previous.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old


def _init_sample_repo(repo: Path) -> str:
    (repo / "core").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "core/task_manager.py").write_bytes(b'SCHEMA_SQL = "PRAGMA user_version = 10"\n')
    (repo / "tests/test_migration.py").write_bytes(
        b"import unittest\n"
        b"class T(unittest.TestCase):\n"
        b"    def test_v1_migration(self): self.assertTrue(True)\n"
    )
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@invalid",
         "-c", "commit.gpgsign=false", "commit", "-m", "init"],
        check=True, capture_output=True,
    )
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True,
    ).stdout.strip()


class V13MemoryLoopTests(unittest.TestCase):
    def test_git_path_collection_preserves_mixed_unicode_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            original = _init_sample_repo(repo)
            chinese = "迁移说明.txt"
            (repo / chinese).write_bytes(b"original\n")
            subprocess.run(["git", "-C", str(repo), "add", "--", chinese], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@invalid",
                 "commit", "--no-gpg-sign", "-m", "Add Unicode path"], check=True, capture_output=True,
            )
            base = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"]).decode().strip()
            self.assertNotEqual(base, original)
            store = root / "candidate.git"
            changed = {"core/task_manager.py", chinese}
            candidate = build_candidate(repo, store, base, changed, [
                SourceFile(path, "100644", b"changed\n") for path in sorted(changed)
            ])
            self.assertEqual(set(delivery_paths(store, base, candidate)), changed)

    def test_v13_extract_confirm_recall_guard_and_archive_loop(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "pa-repo"
            base = _init_sample_repo(repo)
            db = root / "v13.sqlite3"
            tm = TaskManager(db)
            tm.migrate()
            mem = MemoryGateway(db)
            proj = tm.register_project("PA", repo)
            cfg = tm.set_project_config(
                proj["id"],
                base_ref="refs/heads/main",
                test_command=["python3", "-B", "-m", "unittest", "-v"],
                allowed_paths=["core/task_manager.py", "tests/test_migration.py"],
            )

            # 1. Deliver an initial task
            plan1 = build_plan(
                proj["id"],
                RepoChangeParameters(project_id=proj["id"], template="repo_change", target_files=["core/task_manager.py"]),
                allowed_paths=cfg["allowed_paths"],
            )
            t1, _ = tm.submit(proj["id"], "t1-key", "Upgrade schema comment", "Annotate migration", plan=plan1)
            r1 = tm.claim("w", 5)
            tm.advance(r1, 5, finished=True, result=simulate_role("research", None).model_dump())
            c1 = tm.claim("w", 5)
            store1 = root / "store1.git"
            cand1 = build_candidate(
                repo, store1, base, {"core/task_manager.py"},
                [SourceFile("core/task_manager.py", "100644", b'SCHEMA_SQL = "PRAGMA user_version = 10"  # annotated\n')],
            )
            tm.record_tested_candidate(
                c1, store=store1, base_ref="refs/heads/main", base=base, candidate=cand1,
                target=f"refs/heads/pa/{t1['id']}", executor="codex",
                baseline_log={"encoding": "base64", "data": ""},
                candidate_log={"encoding": "base64", "data": base64.b64encode(b"test_v1_migration ... ok\nRan 1 test\n\nOK\n").decode()},
                baseline_exit=0, candidate_exit=0, require_failing_baseline=False,
            )
            rev1 = tm.claim("w", 5)
            aid1 = tm.finish_git_review(
                rev1, {"candidate_id": c1.id, "verdict": "pass", "checks": passing_checks(t1), "reason": "Verified OK"},
                ttl=3600, review_executor="claude_code",
            )
            tm.decide_approval(t1["id"], aid1, "approve", "Ship")
            self.assertTrue(tm.deliver_next())
            self.assertTrue(tm.deliver_next())
            t1_done = tm.get_task(t1["id"])
            self.assertEqual(t1_done["status"], "SUCCEEDED")

            # 2. Extract memory drafts from delivered report, then confirm a host-enforced guard rule
            drafts = extract_memory_drafts(t1_done, tm.summary(t1["id"]))
            self.assertEqual(len(drafts), 2)
            self.assertEqual(drafts[0]["task_id"], t1["id"])
            self.assertEqual(drafts[0]["evidence_ref"], cand1)

            guard_draft = drafts[1]
            self.assertEqual(guard_draft["guard_spec"]["require_test_log_contains"], [])
            guard_draft["title"] = "Schema 升级兼容性守卫"
            guard_draft["content"] = "修改 core/task_manager.py 涉及 PRAGMA user_version 时必须运行 test_v1_migration 并通过。"
            guard_draft["guard_spec"] = {
                "kind": "require_evidence",
                "when_path_matches": ["core/task_manager.py"],
                "when_diff_contains": ["PRAGMA user_version"],
                "require_test_log_contains": ["test_v1_migration"],
                "require_diff_path_matches": [],
                "require_failing_baseline": False,
                "message": "迁移改动缺少从上一版升级（test_v1_migration）的测试通过证据，请补齐回归验证。",
            }
            confirmed_guard = mem.write(**guard_draft)
            self.assertEqual(confirmed_guard["status"], "active")

            # 3. Next task in the same project recalls the experience and sees plan guard hints
            recalled_plan = mem.recall_for_event(
                proj["id"], event="plan", paths=["core/task_manager.py"], keywords=["PRAGMA", "schema"],
            )
            self.assertEqual([m["id"] for m in recalled_plan], [confirmed_guard["id"]])
            plan_hints = evaluate_plan_guards(mem.active_guards(proj["id"]), ["core/task_manager.py"])
            self.assertEqual(len(plan_hints), 1)
            self.assertEqual(plan_hints[0]["memory_id"], confirmed_guard["id"])

            plan2 = build_plan(
                proj["id"],
                RepoChangeParameters(project_id=proj["id"], template="repo_change", target_files=["core/task_manager.py"]),
                allowed_paths=cfg["allowed_paths"],
            )
            t2, _ = tm.submit(proj["id"], "t2-key", "Bump user_version to 11", "Upgrade schema to PRAGMA user_version = 11", plan=plan2)
            r2 = tm.claim("w", 5)
            tm.advance(r2, 5, finished=True, result=simulate_role("research", None).model_dump())

            c2 = tm.claim("w", 5)
            store2 = root / "store2.git"
            cand2 = build_candidate(
                repo, store2, base, {"core/task_manager.py"},
                [SourceFile("core/task_manager.py", "100644", b'SCHEMA_SQL = "PRAGMA user_version = 11"\n')],
            )
            adapter = AsyncMock()
            adapter.engine_id = "codex"
            captured_goals: list[str] = []

            async def fake_generate(**kwargs):
                captured_goals.append(kwargs["goal"])
                copytree(store2, kwargs["store"])
                return CsvCandidate(cand2, {"input_tokens": 10}, b"", b"")

            missing_log = {
                "command": "python3 -B -m unittest -v",
                "baseline_log": {"encoding": "base64", "data": ""},
                "candidate_log": {"encoding": "base64", "data": base64.b64encode(b"test_other ... ok\nOK\n").decode()},
                "baseline_exit": 0,
                "candidate_exit": 0,
                "require_failing_baseline": False,
            }
            with patch("core.worker_runtime.generate_repo_candidate", side_effect=fake_generate), \
                 patch("core.worker_runtime.collect_repo_evidence", return_value=missing_log):
                asyncio.run(finish_repo_coding(tm, c2, asyncio.Event(), 5, (adapter, "fixture", "fixture", {})))

            # The memory remains locally recalled without a CLI export grant.
            self.assertNotIn("Schema 升级兼容性守卫", captured_goals[0])

            # 4. Even if review verdict == "pass", host guard blocks approval because test_v1_migration is missing
            rev2 = tm.claim("w", 5)
            blocked_aid = tm.finish_git_review(
                rev2, {"candidate_id": c2.id, "verdict": "pass", "checks": passing_checks(t2), "reason": "Looks fine"},
                ttl=3600, review_executor="claude_code",
            )
            self.assertIsNone(blocked_aid)
            t2_after_guard = tm.get_task(t2["id"])
            self.assertEqual((t2_after_guard["status"], t2_after_guard["checkpoint"]), ("READY", 1))
            events = tm.events(t2["id"], 0, 100)
            guard_events = [e for e in events if e["kind"] == "memory.guard_blocked"]
            self.assertEqual(len(guard_events), 1)
            self.assertEqual(guard_events[0]["payload"]["violations"][0]["memory_id"], confirmed_guard["id"])
            with self.assertRaises(KeyError):
                tm.approval(t2["id"])

            # 5. Re-run coding with complete migration test evidence -> guard allows approval & delivery
            c2_retry = tm.claim("w", 5)
            complete_log = {
                "command": "python3 -B -m unittest -v",
                "baseline_log": {"encoding": "base64", "data": ""},
                "candidate_log": {"encoding": "base64", "data": base64.b64encode(b"test_v1_migration ... ok\nOK\n").decode()},
                "baseline_exit": 0,
                "candidate_exit": 0,
                "require_failing_baseline": False,
            }
            with patch("core.worker_runtime.generate_repo_candidate", side_effect=fake_generate), \
                 patch("core.worker_runtime.collect_repo_evidence", return_value=complete_log):
                asyncio.run(finish_repo_coding(
                    tm, c2_retry, asyncio.Event(), 5, (adapter, "fixture", "fixture", {}),
                    memory_grants={proj["id"]: ["cli:codex"]},
                ))
            self.assertIn("Schema 升级兼容性守卫", captured_goals[-1])

            rev2_retry = tm.claim("w", 5)
            # Also exercise review_git_candidate memory recall via mocked host model
            model_mock = AsyncMock()
            model_mock.endpoint = "http://mock.invalid"
            model_mock.ask = AsyncMock(return_value=json.dumps({
                "kind": "review",
                "candidate_id": c2_retry.id,
                "verdict": "pass", "checks": passing_checks(t2),
                "reason": "Migration test present",
            }))
            cand_art = tm.role_input(rev2_retry)
            asyncio.run(review_git_candidate(
                tm, rev2_retry, cand_art, asyncio.Event(), 5, model_mock, {proj["id"]: "http://mock.invalid"}, 6,
            ))
            self.assertNotIn("project_memories", json.loads(model_mock.ask.call_args.args[1]))
            aid2 = tm.approval(t2["id"])["id"]
            tm.decide_approval(t2["id"], aid2, "approve", "Verified with migration evidence")
            self.assertTrue(tm.deliver_next())
            self.assertTrue(tm.deliver_next())
            self.assertEqual(tm.get_task(t2["id"])["status"], "SUCCEEDED")
            self.assertEqual(read_delivery_ref(repo, f"refs/heads/pa/{t2['id']}"), cand2)

            summary2 = tm.summary(t2["id"])
            stages = [item["stage"] for item in summary2["recalled_memories"]]
            self.assertIn("coding", stages)
            self.assertIn("review", stages)

            # 6. Archive memory -> subsequent tasks stop recalling it and guard no longer blocks
            mem.archive(confirmed_guard["id"])
            self.assertEqual(mem.recall_for_event(proj["id"], event="plan", paths=["core/task_manager.py"]), [])
            self.assertEqual(mem.active_guards(proj["id"]), [])

            t3, _ = tm.submit(proj["id"], "t3-key", "Bump user_version again", "Update PRAGMA user_version = 12", plan=plan2)
            r3 = tm.claim("w", 5)
            tm.advance(r3, 5, finished=True, result=simulate_role("research", None).model_dump())
            c3 = tm.claim("w", 5)
            store3 = root / "store3.git"
            cand3 = build_candidate(
                repo, store3, base, {"core/task_manager.py"},
                [SourceFile("core/task_manager.py", "100644", b'SCHEMA_SQL = "PRAGMA user_version = 12"\n')],
            )
            tm.record_tested_candidate(
                c3, store=store3, base_ref="refs/heads/main", base=base, candidate=cand3,
                target=f"refs/heads/pa/{t3['id']}", executor="codex",
                baseline_log={"encoding": "base64", "data": ""},
                candidate_log={"encoding": "base64", "data": base64.b64encode(b"OK\n").decode()},
                baseline_exit=0, candidate_exit=0, require_failing_baseline=False,
            )
            rev3 = tm.claim("w", 5)
            aid3 = tm.finish_git_review(
                rev3, {"candidate_id": c3.id, "verdict": "pass", "checks": passing_checks(t3), "reason": "Archived rule inactive"},
                ttl=3600, review_executor="claude_code",
            )
            self.assertIsNotNone(aid3)

    def test_v13_http_api_generate_plan_recall_and_extract_drafts(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "api-repo"
            base = _init_sample_repo(repo)
            db = root / "api-v13.sqlite3"

            env_patch = {
                "PA_SESSION_TOKEN": "test-v13-token",
                "PA_PORT": "18099",
                "PA_DB_PATH": str(db),
                "PA_WIN_TRUSTED_DIRECT": "0",
            }
            with temporary_environment(env_patch):
                app = create_app()
                with TestClient(app, base_url="http://127.0.0.1:18099") as client:
                    hdr = {"Authorization": "Bearer test-v13-token", "Origin": "http://127.0.0.1:18099"}
                    proj = client.post("/projects", headers=hdr, json={"name": "ApiProj", "path": str(repo)}).json()
                    client.put(f"/projects/{proj['id']}/config", headers=hdr, json={
                        "base_ref": "refs/heads/main",
                        "test_command": ["python3", "-B", "-m", "unittest", "-v"],
                        "allowed_paths": ["core/task_manager.py", "tests/test_migration.py"],
                    })

                    # Prepare a delivered task via TaskManager on the same DB
                    tm = TaskManager(db)
                    plan1 = build_plan(
                        proj["id"],
                        RepoChangeParameters(project_id=proj["id"], template="repo_change", target_files=["core/task_manager.py"]),
                    )
                    t1, _ = tm.submit(proj["id"], "http-k1", "Initial migration", "Init v10", plan=plan1)
                    r1 = tm.claim("w", 5)
                    tm.advance(r1, 5, finished=True, result=simulate_role("research", None).model_dump())
                    c1 = tm.claim("w", 5)
                    store1 = root / "api-store1.git"
                    cand1 = build_candidate(
                        repo, store1, base, {"core/task_manager.py"},
                        [SourceFile("core/task_manager.py", "100644", b'SCHEMA_SQL = "PRAGMA user_version = 10"  # updated\n')],
                    )
                    tm.record_tested_candidate(
                        c1, store=store1, base_ref="refs/heads/main", base=base, candidate=cand1,
                        target=f"refs/heads/pa/{t1['id']}", executor="codex",
                        baseline_log={"encoding": "base64", "data": ""},
                        candidate_log={"encoding": "base64", "data": base64.b64encode(b"OK\n").decode()},
                        baseline_exit=0, candidate_exit=0, require_failing_baseline=False,
                    )
                    rev1 = tm.claim("w", 5)
                    aid1 = tm.finish_git_review(rev1, {"candidate_id": c1.id, "verdict": "pass", "checks": passing_checks(t1), "reason": "ok"}, ttl=3600)
                    tm.decide_approval(t1["id"], aid1, "approve", "ok")
                    tm.deliver_next()
                    tm.deliver_next()

                    # Extract drafts over HTTP
                    resp_drafts = client.post(f"/tasks/{t1['id']}/memory-drafts", headers=hdr)
                    self.assertEqual(resp_drafts.status_code, 200)
                    drafts = resp_drafts.json()["drafts"]
                    self.assertEqual(len(drafts), 2)

                    # Confirm guard draft into Memory Gateway
                    confirmed = client.post("/api/memory/write", headers=hdr, json=drafts[1])
                    self.assertEqual(confirmed.status_code, 201)
                    mem_id = confirmed.json()["id"]

                    # Plan generation recalls active memories & guard hints
                    gen = client.post("/plans/generate", headers=hdr, json={
                        "project_id": proj["id"],
                        "title": "Next task",
                        "goal": "Update core/task_manager.py",
                        "target_files": ["core/task_manager.py"],
                    })
                    self.assertEqual(gen.status_code, 200)
                    body = gen.json()
                    self.assertEqual([m["id"] for m in body["recalled_memories"]], [mem_id])
                    self.assertEqual(len(body["guard_hints"]), 1)

                    # Explicit recall endpoint
                    rec = client.post("/api/memory/recall", headers=hdr, json={
                        "project_id": proj["id"],
                        "event": "coding",
                        "paths": ["core/task_manager.py"],
                    })
                    self.assertEqual(rec.status_code, 200)
                    self.assertEqual(len(rec.json()["memories"]), 1)

                    # Archive -> subsequent plan generation stops recalling it
                    arch = client.post("/api/memory/archive", headers=hdr, json={"id": mem_id})
                    self.assertEqual(arch.status_code, 200)
                    gen2 = client.post("/plans/generate", headers=hdr, json={
                        "project_id": proj["id"],
                        "title": "After archive",
                        "goal": "Update core/task_manager.py",
                        "target_files": ["core/task_manager.py"],
                    })
                    self.assertEqual(gen2.status_code, 200)
                    self.assertEqual(gen2.json()["recalled_memories"], [])
                    self.assertEqual(gen2.json()["guard_hints"], [])

    def test_v13_v9_to_v10_migration_and_project_isolation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo_a = root / "repo-a"
            repo_b = root / "repo-b"
            _init_sample_repo(repo_a)
            _init_sample_repo(repo_b)
            db = root / "legacy-v9.sqlite3"

            # Build a realistic v9 database before running v10 migration
            tm = TaskManager(db)
            tm.migrate()
            proj_a = tm.register_project("A", repo_a)
            proj_b = tm.register_project("B", repo_b)
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute(
                    """INSERT INTO memories (id, memory_key, category, project_id, title, content, tags, source, credibility, version, status)
                       VALUES ('legacy1', 'k-old', 'project', ?, 'Legacy Fact', 'Keep backward compatibility', '["legacy"]', 'review', 'confirmed_fact', 1, 'active')""",
                    (proj_a["id"],),
                )
                conn.execute("ALTER TABLE memories RENAME TO memories_v10")
                conn.execute("""CREATE TABLE memories (
                    id TEXT PRIMARY KEY, memory_key TEXT NOT NULL, category TEXT NOT NULL,
                    project_id TEXT REFERENCES projects(id), title TEXT NOT NULL,
                    content TEXT NOT NULL, tags TEXT NOT NULL, source TEXT NOT NULL,
                    credibility TEXT NOT NULL, version INTEGER NOT NULL, status TEXT NOT NULL,
                    task_id TEXT REFERENCES tasks(id), evidence_ref TEXT,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                )""")
                conn.execute("""INSERT INTO memories
                    (id, memory_key, category, project_id, title, content, tags, source, credibility, version, status, task_id, evidence_ref, created_at, updated_at)
                    SELECT id, memory_key, category, project_id, title, content, tags, source, credibility, version, status, task_id, evidence_ref, created_at, updated_at
                    FROM memories_v10""")
                conn.execute("DROP TABLE memories_v10")
                conn.execute("DROP TABLE project_dispatch")
                conn.execute("DROP TABLE task_nodes")
                conn.execute("DROP INDEX current_node_attempt")
                conn.execute("DROP INDEX current_attempt")
                conn.execute("ALTER TABLE attempts DROP COLUMN parallel_nodes")
                conn.execute("ALTER TABLE attempts DROP COLUMN node_id")
                conn.execute("ALTER TABLE tasks DROP COLUMN parallel_nodes")
                conn.execute("CREATE UNIQUE INDEX current_attempt ON attempts(task_id) WHERE outcome IS NULL")
                conn.execute("PRAGMA user_version = 9")

            # Migrate v9 through the current schema.
            tm.migrate()
            with closing(sqlite3.connect(db)) as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 18)

            mem = MemoryGateway(db)
            legacy = mem.get("legacy1")
            self.assertEqual((legacy["trigger_events"], legacy["path_patterns"], legacy["guard_spec"]), ([], [], None))

            # Add guard on Project A and verify Project B never recalls or triggers it
            mem.write(
                category="project",
                project_id=proj_a["id"],
                title="Project A Only Guard",
                content="Only applies to A",
                source="review",
                guard_spec={
                    "kind": "require_evidence",
                    "when_path_matches": ["core/task_manager.py"],
                    "require_test_log_contains": ["only_in_a"],
                    "message": "A only",
                },
            )
            self.assertEqual(mem.recall_for_event(proj_b["id"], event="plan", paths=["core/task_manager.py"]), [])
            self.assertEqual(mem.active_guards(proj_b["id"]), [])


if __name__ == "__main__":
    unittest.main()
