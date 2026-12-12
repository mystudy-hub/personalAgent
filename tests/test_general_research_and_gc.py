import asyncio
import json
import os
from pathlib import Path
from shutil import copytree
import subprocess
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from tests.review_fixtures import passing_checks
from core.agent_router import AgentRouter
from core.api import create_app
from core.csv_coding import CsvCandidate
from core.git_candidate import build_candidate, prune_candidate_stores
from core.git_delivery import read_delivery_ref
from core.git_snapshot import SourceFile
from core.orchestrator import RepoChangeParameters, build_plan, generate_editable_plan
from core.task_manager import TaskManager
from core.worker_runtime import finish_repo_coding, research_repo_project, review_git_candidate, run_worker
from core import wsl_repo_worker


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@invalid",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def _init_math_repo(repo: Path) -> str:
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src/math_ops.py").write_bytes(b"def mul(a, b):\n    return a + b  # bug\n")
    (repo / "tests/test_math_ops.py").write_bytes(
        b"import unittest\nfrom src.math_ops import mul\n"
        b"class T(unittest.TestCase):\n    def test_mul(self): self.assertEqual(mul(3, 4), 12)\n"
    )
    _git(repo, "init", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return _git(repo, "rev-parse", "HEAD")


class GeneralResearchAndPlanBoundaryTests(unittest.TestCase):
    def test_research_repo_project_blocks_without_grant_and_never_injects_csv_simulation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "math-repo"
            _init_math_repo(repo)
            tm = TaskManager(root / "pa.sqlite3")
            tm.migrate()
            proj = tm.register_project("MathOps", repo)
            cfg = tm.set_project_config(
                proj["id"], base_ref="refs/heads/main",
                test_command=["python3", "-B", "-m", "unittest"],
                allowed_paths=["src/math_ops.py", "tests/test_math_ops.py"],
            )
            plan = build_plan(
                proj["id"],
                RepoChangeParameters(
                    project_id=proj["id"], template="repo_change",
                    target_files=["src/math_ops.py"], require_failing_baseline=True,
                ),
                allowed_paths=cfg["allowed_paths"],
            )
            task, _ = tm.submit(proj["id"], "no-grant", "Fix mul", "Fix multiplication bug", plan=plan)

            async def run_until_blocked():
                stop = asyncio.Event()
                worker = asyncio.create_task(run_worker(tm, stop, step_seconds=0.05, lease_seconds=10))
                try:
                    async with asyncio.timeout(5):
                        while tm.get_task(task["id"])["status"] != "BLOCKED":
                            await asyncio.sleep(0.02)
                finally:
                    stop.set()
                    await worker

            asyncio.run(run_until_blocked())
            updated = tm.get_task(task["id"])
            self.assertEqual(updated["status"], "BLOCKED")
            self.assertIn("no model grant", updated["blocked_reason"])
            self.assertEqual(tm.summary(task["id"])["artifacts"], [])

    def test_research_repo_project_reads_pinned_base_ref_and_rejects_unauthorized_source_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "math-repo"
            _init_math_repo(repo)
            # Mutate working tree after commit to verify Research never reads dirty checkout.
            (repo / "src/math_ops.py").write_bytes(b"DIRTY_SECRET_SHOULD_NOT_BE_READ\n")
            tm = TaskManager(root / "pa.sqlite3")
            tm.migrate()
            proj = tm.register_project("MathOps", repo)
            cfg = tm.set_project_config(
                proj["id"], base_ref="refs/heads/main",
                test_command=["python3", "-B", "-m", "unittest"],
                allowed_paths=["src/math_ops.py", "tests/test_math_ops.py"],
            )
            plan = build_plan(
                proj["id"],
                RepoChangeParameters(
                    project_id=proj["id"], template="repo_change",
                    target_files=["src/math_ops.py"], require_failing_baseline=True,
                ),
                allowed_paths=cfg["allowed_paths"],
            )

            seen_payloads: list[dict] = []

            class BadPathModel:
                endpoint = "http://127.0.0.1/research/responses"

                async def ask(self, instructions, message):
                    seen_payloads.append(json.loads(message))
                    return json.dumps({
                        "kind": "findings",
                        "source_file": "csv_import.py",
                        "finding": "Hallucinated unauthorized file",
                    })

            t_bad, _ = tm.submit(proj["id"], "bad-path", "Fix mul", "Fix mul", plan=plan)
            a_bad = tm.claim("worker", 10)
            asyncio.run(research_repo_project(
                tm, a_bad, asyncio.Event(), 10, BadPathModel(),
                {proj["id"]: BadPathModel.endpoint}, 6,
            ))
            self.assertEqual(tm.get_task(t_bad["id"])["status"], "BLOCKED")
            self.assertEqual(len(seen_payloads), 1)
            self.assertEqual(seen_payloads[0]["allowed_paths"], ["src/math_ops.py"])
            self.assertNotIn("DIRTY_SECRET_SHOULD_NOT_BE_READ", seen_payloads[0]["files"][0]["content"])
            self.assertIn("return a + b", seen_payloads[0]["files"][0]["content"])

            class GoodModel:
                endpoint = "http://127.0.0.1/research/responses"

                async def ask(self, instructions, message):
                    return json.dumps({
                        "kind": "findings",
                        "source_file": "src/math_ops.py",
                        "finding": "mul uses addition instead of multiplication",
                    })

            t_ok, _ = tm.submit(proj["id"], "ok-path", "Fix mul", "Fix mul", plan=plan)
            a_ok = tm.claim("worker", 10)
            asyncio.run(research_repo_project(
                tm, a_ok, asyncio.Event(), 10, GoodModel(),
                {proj["id"]: GoodModel.endpoint}, 6,
            ))
            summary = tm.summary(t_ok["id"])
            self.assertEqual((summary["status"], summary["checkpoint"]), ("READY", 1))
            self.assertEqual(summary["artifacts"][0]["payload"]["source_file"], "src/math_ops.py")
            self.assertIn("addition instead of multiplication", summary["artifacts"][0]["payload"]["finding"])

    def test_plans_generate_model_mode_uses_base_ref_and_filters_allowed_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "scoped-repo"
            repo.mkdir()
            (repo / "allowed.py").write_bytes(b"x = 1\n")
            (repo / "secret_outside.py").write_bytes(b"SECRET = 1\n")
            _git(repo, "init", "-b", "main")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "main commit")
            # Switch HEAD to a different branch with another file not on base_ref.
            _git(repo, "checkout", "-b", "feature-wip")
            (repo / "head_only_secret.py").write_bytes(b"WIP = 1\n")
            _git(repo, "add", "head_only_secret.py")
            _git(repo, "commit", "-m", "feature commit")

            seen_prompt: list[dict] = []

            class SpyModel:
                endpoint = "http://127.0.0.1/plan/responses"

                async def ask(self, instructions, message):
                    seen_prompt.append(json.loads(message))
                    # Return invalid JSON to trigger safe local fallback after recording prompt.
                    return "{}"

                async def close(self):
                    return None

            env = {
                "PA_SESSION_TOKEN": "test-token",
                "PA_DB_PATH": str(root / "pa.sqlite3"),
                "PA_PORT": "8000",
                "PA_MODEL_BASE_URL": "http://127.0.0.1:9999/v1",
                "PA_MODEL_NAME": "spy-model",
                "PA_MODEL_API_KEY": "test-key",
                "PA_WIN_TRUSTED_DIRECT": "0",
            }
            hdr = {"Authorization": "Bearer test-token", "Host": "127.0.0.1:8000"}
            with patch.dict(os.environ, env, clear=False), \
                 patch("core.api.ResponsesModel.from_environment", return_value=SpyModel()):
                app = create_app()
                with TestClient(app, base_url="http://127.0.0.1:8000") as client:
                    proj = client.post("/projects", headers=hdr, json={"name": "Scoped", "path": str(repo)}).json()
                    res = client.put(f"/projects/{proj['id']}/config", headers=hdr, json={
                        "base_ref": "refs/heads/main",
                        "test_command": ["python3", "-B", "-m", "unittest"],
                        "allowed_paths": ["allowed.py"],
                    })
                    self.assertEqual(res.status_code, 200)
                    gen = client.post("/plans/generate", headers=hdr, json={
                        "project_id": proj["id"],
                        "title": "Update allowed",
                        "goal": "Update x in allowed.py",
                        "use_model": True,
                    })
                    self.assertEqual(gen.status_code, 200)
            self.assertEqual(len(seen_prompt), 1)
            self.assertEqual(seen_prompt[0]["project_files"], ["allowed.py"])
            self.assertNotIn("secret_outside.py", json.dumps(seen_prompt[0]))
            self.assertNotIn("head_only_secret.py", json.dumps(seen_prompt[0]))

    def test_non_csv_repo_end_to_end_from_chat_draft_to_delivery(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "math-repo"
            base = _init_math_repo(repo)
            store = root / "cand.git"
            candidate = build_candidate(
                repo, store, base, {"src/math_ops.py"},
                [SourceFile("src/math_ops.py", "100644", b"def mul(a, b):\n    return a * b\n")],
            )

            class CombinedModel:
                endpoint = "http://127.0.0.1/combined/responses"

                async def ask(self, instructions, message, **_kwargs):
                    if "editable draft" in instructions:
                        return json.dumps({"title": "Fix mul", "goal": "Fix mul(a, b) to multiply instead of add"})
                    return json.dumps({
                        "kind": "findings",
                        "source_file": "src/math_ops.py",
                        "finding": "mul returns a + b instead of a * b",
                    })

                async def close(self):
                    return None

            model = CombinedModel()
            bootstrap = TaskManager(root / "pa.sqlite3")
            bootstrap.migrate()
            registered = bootstrap.register_project("MathOps", repo)
            env = {
                "PA_REVIEW_DIFF_ENDPOINTS": json.dumps({registered["id"]: model.endpoint}),
                "PA_WSL_WORKER_DISTRO": "fixture", "PA_WSL_WORKER_USER": "worker", "PA_WSL_CLAUDE_ENABLED": "1",
                "PA_SESSION_TOKEN": "test-token",
                "PA_DB_PATH": str(root / "pa.sqlite3"),
                "PA_PORT": "8000",
                "PA_MODEL_BASE_URL": "http://127.0.0.1:9999/v1",
                "PA_MODEL_NAME": "combined-model",
                "PA_MODEL_API_KEY": "test-key",
                "PA_WIN_TRUSTED_DIRECT": "0",
            }
            hdr = {"Authorization": "Bearer test-token", "Host": "127.0.0.1:8000"}
            async def idle_worker(_manager, stop, **_kwargs):
                await stop.wait()

            with patch.dict(os.environ, env, clear=False), \
                 patch("core.api.ResponsesModel.from_environment", return_value=model), \
                 patch("core.worker_pool.run_worker", side_effect=idle_worker):
                app = create_app()
                with TestClient(app, base_url="http://127.0.0.1:8000") as client:
                    proj = client.post("/projects", headers=hdr, json={"name": "MathOps", "path": str(repo)}).json()
                    client.put(f"/projects/{proj['id']}/config", headers=hdr, json={
                        "base_ref": "refs/heads/main",
                        "test_command": ["python3", "-B", "-m", "unittest"],
                        "allowed_paths": ["src/math_ops.py", "tests/test_math_ops.py"],
                    })
                    # 1. Chat task mode returns draft + plan_mode="editable_dag"
                    chat_res = client.post("/chat", headers=hdr, json={
                        "mode": "task", "project_id": proj["id"], "message": "Fix mul bug",
                    })
                    self.assertEqual(chat_res.status_code, 200)
                    chat_body = chat_res.json()
                    self.assertEqual(chat_body["kind"], "draft")
                    self.assertEqual(chat_body["plan_mode"], "editable_dag")

                    # 2. Generate local editable DAG plan (use_model=False) + preflight
                    gen_res = client.post("/plans/generate", headers=hdr, json={
                        "project_id": proj["id"],
                        "title": chat_body["draft"]["title"],
                        "goal": chat_body["draft"]["goal"],
                        "use_model": False,
                        "preset": "standard",
                    })
                    self.assertEqual(gen_res.status_code, 200)
                    gen_body = gen_res.json()
                    custom_plan = {
                        "project_id": proj["id"],
                        "template": "multi_step",
                        "target_files": gen_body["plan"]["target_files"],
                        "require_failing_baseline": True,
                        "nodes": [
                            {
                                "id": "research_scope",
                                "role": "Research",
                                "depends_on": [],
                                "input": chat_body["draft"]["goal"],
                                "artifact": "research_findings",
                                "acceptance": "Identify root cause in src/math_ops.py",
                                "target_files": ["src/math_ops.py"],
                            },
                            {
                                "id": "coding_fix",
                                "role": "Coding",
                                "depends_on": ["research_scope"],
                                "input": chat_body["draft"]["goal"],
                                "artifact": "tested_git_candidate",
                                "acceptance": "Fix src/math_ops.py and pass tests",
                                "target_files": ["src/math_ops.py"],
                            },
                            {
                                "id": "review_fix",
                                "role": "Review",
                                "depends_on": ["coding_fix"],
                                "input": "coding_fix",
                                "artifact": "review_decision",
                                "acceptance": "Verify diff and test evidence",
                                "target_files": [],
                            },
                        ],
                    }
                    submit_res = client.post("/tasks", headers=hdr, json={
                        "project_id": proj["id"],
                        "submission_key": "chat-to-dag-1",
                        "title": chat_body["draft"]["title"],
                        "goal": chat_body["draft"]["goal"],
                        "custom_plan": custom_plan,
                    })
                    self.assertEqual(submit_res.status_code, 201, submit_res.text)
                    task_id = submit_res.json()["id"]

            # 3. Execute Research -> Coding -> Review -> Approve -> Deliver via TaskManager
            tm = TaskManager(root / "pa.sqlite3")
            r_attempt = tm.claim("worker", 30)
            self.assertEqual(r_attempt.role, "research")
            asyncio.run(research_repo_project(
                tm, r_attempt, asyncio.Event(), 30, model, {proj["id"]: model.endpoint}, 6,
            ))

            c_attempt = tm.claim("worker", 30)
            self.assertEqual(c_attempt.role, "coding")
            seen_coding_goals: list[str] = []

            async def fake_generate(**kwargs):
                seen_coding_goals.append(kwargs["goal"])
                copytree(store, kwargs["store"])
                return CsvCandidate(candidate, {"input_tokens": 10}, b"", b"")

            evidence = dict(
                command="python3 -B -m unittest",
                baseline_log={"encoding": "base64", "data": ""},
                candidate_log={"encoding": "base64", "data": ""},
                baseline_exit=1, candidate_exit=0,
                baseline_status="exited", candidate_status="exited",
                require_failing_baseline=True,
            )
            adapter = AsyncMock()
            adapter.engine_id = "codex"
            with patch("core.worker_runtime.generate_repo_candidate", side_effect=fake_generate), \
                 patch("core.worker_runtime.collect_repo_evidence", return_value=evidence):
                asyncio.run(finish_repo_coding(
                    tm, c_attempt, asyncio.Event(), 30, (adapter, "pa-worker", "paworker", {}),
                ))

            # Coding received the REAL grounded Research finding and zero CSV simulation text!
            self.assertEqual(len(seen_coding_goals), 1)
            self.assertIn("mul returns a + b instead of a * b", seen_coding_goals[0])
            self.assertNotIn("csv_import.py", seen_coding_goals[0])
            self.assertNotIn("Empty record from CSV reader", seen_coding_goals[0])

            rev_attempt = tm.claim("worker", 30)
            aid = tm.finish_git_review(
                rev_attempt,
                {"candidate_id": c_attempt.id, "verdict": "pass", "checks": passing_checks(tm.get_task(task_id)), "reason": "Verified math fix"},
                ttl=3600, review_executor="claude_code",
            )
            tm.decide_approval(task_id, aid, "approve", "Approved")
            self.assertTrue(tm.deliver_next())
            self.assertTrue(tm.deliver_next())
            self.assertEqual(tm.get_task(task_id)["status"], "SUCCEEDED")
            self.assertEqual(read_delivery_ref(repo, f"refs/heads/pa/{task_id}"), candidate)


class CacheIsolationAndCandidateGCTests(unittest.TestCase):
    def test_collect_repo_outputs_ignores_tool_caches_and_rejects_unauthorized_or_symlink(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            baseline = {
                "src/app.py": ("100644", b"x = 1\n"),
                "tests/test_app.py": ("100644", b"assert True\n"),
            }
            for rel, (_mode, data) in baseline.items():
                dest = work / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
            # Modify authorized target file
            (work / "src/app.py").write_bytes(b"x = 2\n")
            # Simulate tool caches left by Coding CLI self-testing
            for cache_file in (
                ".pytest_cache/README.md",
                ".ruff_cache/CACHEDIR.TAG",
                ".mypy_cache/3.14/app.data.json",
                "src/__pycache__/app.cpython-314.pyc",
                ".hypothesis/examples/abc",
            ):
                p = work / cache_file
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"cache")

            # Patch permission check for Windows (POSIX mode bits differ on NTFS)
            real_stat = os.fstat

            def posix_mode_fstat(fd):
                info = real_stat(fd)
                return os.stat_result((
                    (info.st_mode & ~0o777) | 0o644,
                    info.st_ino, info.st_dev, 1, info.st_uid, info.st_gid,
                    info.st_size, info.st_atime, info.st_mtime, info.st_ctime,
                ))

            with patch.object(wsl_repo_worker.os, "fstat", side_effect=posix_mode_fstat), \
                 patch.object(wsl_repo_worker.os, "O_NOFOLLOW", 0, create=True), \
                 patch.object(wsl_repo_worker.os, "O_NONBLOCK", 0, create=True):
                outputs = wsl_repo_worker._collect_repo_outputs(work, baseline, {"src/app.py"})
            self.assertEqual(outputs, {"src/app.py": b"x = 2\n"})

            # Symlink check must still run BEFORE cache-dir skip
            with patch.object(Path, "is_symlink", autospec=True,
                              side_effect=lambda self: self.name == ".pytest_cache"):
                with self.assertRaisesRegex(ValueError, "symlink directory created: .pytest_cache"):
                    wsl_repo_worker._collect_repo_outputs(work, baseline, {"src/app.py"})

            # Unauthorized newly created source file must still be rejected
            (work / "src/sneaky.py").write_bytes(b"nope")
            with self.assertRaisesRegex(ValueError, "file inventory changed"):
                wsl_repo_worker._collect_repo_outputs(work, baseline, {"src/app.py"})

    def test_prune_candidate_stores_reclaims_terminal_and_protects_live_and_recent(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            base = _init_math_repo(repo)
            tm = TaskManager(root / "pa.sqlite3")
            tm.migrate()
            proj = tm.register_project("MathOps", repo)
            cfg = tm.set_project_config(
                proj["id"], base_ref="refs/heads/main",
                test_command=["python3", "-B", "-m", "unittest"],
                allowed_paths=["src/math_ops.py", "tests/test_math_ops.py"],
            )
            candidates_dir = root / "candidates"
            candidates_dir.mkdir()

            def make_store(name: str, age_seconds: float) -> tuple[Path, str]:
                store = candidates_dir / f"{name}.git"
                commit = build_candidate(
                    repo, store, base, {"src/math_ops.py"},
                    [SourceFile("src/math_ops.py", "100644", b"def mul(a, b):\n    return a * b\n")],
                )
                ts = time.time() - age_seconds
                os.utime(store, (ts, ts))
                return store, commit

            def make_plan(key: str):
                return build_plan(
                    proj["id"],
                    RepoChangeParameters(
                        project_id=proj["id"], template="repo_change",
                        target_files=["src/math_ops.py"], require_failing_baseline=True,
                    ),
                    allowed_paths=cfg["allowed_paths"],
                )

            # 1. Terminal SUCCEEDED task (old store) -> reclaimable
            t_done, _ = tm.submit(proj["id"], "done", "Done", "Done", plan=make_plan("done"))
            r = tm.claim("w", 30)
            tm.advance(r, 30, finished=True, result={"kind": "findings", "source_file": "src/math_ops.py", "finding": "ok"})
            c = tm.claim("w", 30)
            s_done, cand_done = make_store(c.id, age_seconds=7200)
            tm.record_tested_candidate(
                c, store=s_done, base_ref="refs/heads/main", base=base, candidate=cand_done,
                target=f"refs/heads/pa/{t_done['id']}", executor="codex",
                baseline_log="", candidate_log="", baseline_exit=1, candidate_exit=0,
            )
            rev = tm.claim("w", 30)
            aid = tm.finish_git_review(rev, {"candidate_id": c.id, "verdict": "pass", "checks": passing_checks(t_done), "reason": "ok"}, ttl=3600)
            tm.decide_approval(t_done["id"], aid, "approve", "")
            self.assertTrue(tm.deliver_next())
            self.assertTrue(tm.deliver_next())

            # 2. Terminal CANCELLED task (old store) -> reclaimable
            t_cancel, _ = tm.submit(proj["id"], "cancel", "Cancel", "Cancel", plan=make_plan("cancel"))
            s_cancel, _ = make_store("orphaned-cancelled", age_seconds=7200)
            tm.control(t_cancel["id"], "cancel")

            # 3. WAITING_APPROVAL task (old store) -> MUST KEEP
            t_wait, _ = tm.submit(proj["id"], "wait", "Wait", "Wait", plan=make_plan("wait"))
            r = tm.claim("w", 30)
            tm.advance(r, 30, finished=True, result={"kind": "findings", "source_file": "src/math_ops.py", "finding": "ok"})
            c = tm.claim("w", 30)
            s_wait, cand_wait = make_store(c.id, age_seconds=7200)
            tm.record_tested_candidate(
                c, store=s_wait, base_ref="refs/heads/main", base=base, candidate=cand_wait,
                target=f"refs/heads/pa/{t_wait['id']}", executor="codex",
                baseline_log="", candidate_log="", baseline_exit=1, candidate_exit=0,
            )
            rev = tm.claim("w", 30)
            tm.finish_git_review(rev, {"candidate_id": c.id, "verdict": "pass", "checks": passing_checks(t_wait), "reason": "ok"}, ttl=3600)

            # 4. Approved but not yet delivered (receipt IS NULL, old store) -> MUST KEEP
            t_appr, _ = tm.submit(proj["id"], "appr", "Appr", "Appr", plan=make_plan("appr"))
            r = tm.claim("w", 30)
            tm.advance(r, 30, finished=True, result={"kind": "findings", "source_file": "src/math_ops.py", "finding": "ok"})
            c = tm.claim("w", 30)
            s_appr, cand_appr = make_store(c.id, age_seconds=7200)
            tm.record_tested_candidate(
                c, store=s_appr, base_ref="refs/heads/main", base=base, candidate=cand_appr,
                target=f"refs/heads/pa/{t_appr['id']}", executor="codex",
                baseline_log="", candidate_log="", baseline_exit=1, candidate_exit=0,
            )
            rev = tm.claim("w", 30)
            aid2 = tm.finish_git_review(rev, {"candidate_id": c.id, "verdict": "pass", "checks": passing_checks(t_appr), "reason": "ok"}, ttl=3600)
            tm.decide_approval(t_appr["id"], aid2, "approve", "")

            # 5. Open in-flight attempt (old store matching attempt id) -> MUST KEEP
            t_live, _ = tm.submit(proj["id"], "live", "Live", "Live", plan=make_plan("live"))
            r_live = tm.claim("w", 30)
            s_live, _ = make_store(r_live.id, age_seconds=7200)

            # 6. Recent unreferenced store (younger than min_age_seconds) -> MUST KEEP
            s_recent, _ = make_store("recent-orphan", age_seconds=5)

            removed = prune_candidate_stores(tm, min_age_seconds=3600.0)
            self.assertEqual({p.name for p in removed}, {s_done.name, s_cancel.name})
            self.assertFalse(s_done.exists())
            self.assertFalse(s_cancel.exists())
            for kept in (s_wait, s_appr, s_live, s_recent):
                self.assertTrue(kept.exists(), f"Protected candidate store was deleted: {kept}")

    def test_parallel_coding_concurrent_fallback_exhausts_reviewers_and_blocks_safely(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "parallel-repo"
            (repo / "src").mkdir(parents=True)
            (repo / "tests").mkdir(parents=True)
            (repo / "src/a.py").write_bytes(b"A = 1\n")
            (repo / "src/b.py").write_bytes(b"B = 1\n")
            (repo / "tests/test_ab.py").write_bytes(b"import unittest\n")
            _git(repo, "init", "-b", "main")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            base = _git(repo, "rev-parse", "HEAD")

            tm = TaskManager(root / "pa.sqlite3")
            tm.migrate()
            proj = tm.register_project("Parallel", repo)
            cfg = tm.set_project_config(
                proj["id"], base_ref="refs/heads/main",
                test_command=["python3", "-B", "-m", "unittest"],
                allowed_paths=["src/a.py", "src/b.py", "tests/test_ab.py"],
            )
            plan = generate_editable_plan(
                proj["id"], "Update both modules",
                allowed_paths=cfg["allowed_paths"],
                preset="parallel",
                parallel_groups=[["src/a.py"], ["src/b.py"]],
                require_failing_baseline=False,
            )
            task, _ = tm.submit(proj["id"], "par-fallback", "Parallel fallback", "Update A and B", plan=plan)

            a1 = tm.claim("w1", 30)
            a2 = tm.claim("w2", 30)
            self.assertEqual({a1.node_id, a2.node_id}, {"coding_part_1", "coding_part_2"})

            codex = AsyncMock()
            codex.engine_id = "codex"
            claude = AsyncMock()
            claude.engine_id = "claude_code"
            router = AgentRouter([codex, claude])

            store_a = root / "store-a.git"
            cand_a = build_candidate(repo, store_a, base, {"src/a.py"}, [SourceFile("src/a.py", "100644", b"A = 2\n")])
            store_b = root / "store-b.git"
            cand_b = build_candidate(repo, store_b, base, {"src/b.py"}, [SourceFile("src/b.py", "100644", b"B = 2\n")])

            both_entered = asyncio.Event()
            entered_count = 0

            async def concurrent_generate(**kwargs):
                nonlocal entered_count
                entered_count += 1
                if entered_count >= 2:
                    both_entered.set()
                await asyncio.wait_for(both_entered.wait(), timeout=5)
                targets = set(kwargs["target_files"])
                if targets == {"src/b.py"} and kwargs["engine"] == "codex":
                    # Simulate branch B failing on codex and falling back to claude_code while branch A uses codex.
                    raise RuntimeError("transient codex failure on branch B")
                if targets == {"src/a.py"}:
                    copytree(store_a, kwargs["store"])
                    return CsvCandidate(cand_a, {"input_tokens": 5}, b"", b"")
                copytree(store_b, kwargs["store"])
                return CsvCandidate(cand_b, {"input_tokens": 6}, b"", b"")

            evidence = dict(
                command="python3 -B -m unittest",
                baseline_log={"encoding": "base64", "data": ""},
                candidate_log={"encoding": "base64", "data": ""},
                baseline_exit=0, candidate_exit=0,
                baseline_status="exited", candidate_status="exited",
                require_failing_baseline=False,
            )

            async def run_parallel_and_review():
                with patch("core.worker_runtime.generate_repo_candidate", side_effect=concurrent_generate), \
                     patch("core.worker_runtime.collect_repo_evidence", return_value=evidence):
                    await asyncio.gather(
                        finish_repo_coding(tm, a1, asyncio.Event(), 30, (router, "pa-worker", "paworker", {}),
                                           host_review_available=False),
                        finish_repo_coding(tm, a2, asyncio.Event(), 30, (router, "pa-worker", "paworker", {}),
                                           host_review_available=False),
                    )
                    merge = tm.claim("w3", 30)
                    self.assertEqual(merge.node_id, "coding_merge")
                    await finish_repo_coding(tm, merge, asyncio.Event(), 30, (router, "pa-worker", "paworker", {}),
                                             host_review_available=False)
                review = tm.claim("w4", 30)
                self.assertEqual(review.node_id, "review_verify")
                artifact = tm.role_input(review)
                authors = {src["executor"] for src in artifact["payload"]["sources"]}
                self.assertEqual(authors, {"codex", "claude_code"})
                await review_git_candidate(
                    tm, review, artifact, asyncio.Event(), 30,
                    model=None, grants={}, limit=6, router=router,
                )

            asyncio.run(run_parallel_and_review())
            # Cross-engine review boundary holds fail-closed: no self-review and no approval created.
            updated = tm.get_task(task["id"])
            self.assertEqual(updated["status"], "BLOCKED")
            self.assertEqual(tm.summary(task["id"])["deliveries"], [])

    def test_repo_task_without_worker_blocks_coding_instead_of_simulating_dead_end(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "math-repo"
            _init_math_repo(repo)
            tm = TaskManager(root / "pa.sqlite3")
            tm.migrate()
            proj = tm.register_project("MathOps", repo)
            cfg = tm.set_project_config(
                proj["id"], base_ref="refs/heads/main",
                test_command=["python3", "-B", "-m", "unittest"],
                allowed_paths=["src/math_ops.py", "tests/test_math_ops.py"],
            )
            plan = build_plan(
                proj["id"],
                RepoChangeParameters(
                    project_id=proj["id"], template="repo_change",
                    target_files=["src/math_ops.py"], require_failing_baseline=True,
                ),
                allowed_paths=cfg["allowed_paths"],
            )
            task, _ = tm.submit(proj["id"], "no-worker-repo", "Fix mul", "Fix mul", plan=plan)

            class ResearchModel:
                endpoint = "http://127.0.0.1/research/responses"

                async def ask(self, instructions, message):
                    return json.dumps({
                        "kind": "findings",
                        "source_file": "src/math_ops.py",
                        "finding": "mul returns a + b",
                    })

            model = ResearchModel()

            async def run_until_blocked():
                stop = asyncio.Event()
                worker = asyncio.create_task(run_worker(
                    tm, stop, step_seconds=0.05, lease_seconds=10,
                    model=model, review_grants={proj["id"]: model.endpoint}, csv_worker=None,
                ))
                try:
                    async with asyncio.timeout(5):
                        while tm.get_task(task["id"])["status"] not in ("BLOCKED", "WAITING_APPROVAL", "SUCCEEDED"):
                            await asyncio.sleep(0.02)
                finally:
                    stop.set()
                    await worker

            asyncio.run(run_until_blocked())
            updated = tm.get_task(task["id"])
            self.assertEqual(updated["status"], "BLOCKED")
            self.assertIn("CLI Worker", updated["blocked_reason"])
            self.assertEqual(tm.summary(task["id"])["deliveries"], [])
            # Research artifact exists, but NO simulated coding or review artifacts were fabricated.
            artifact_nodes = [a["node_id"] for a in tm.summary(task["id"])["artifacts"]]
            self.assertEqual(artifact_nodes, ["research"])

            # Preflight also reports no simulation route for repository Coding nodes.
            from core.orchestrator import CustomPlanInput, PlanNodeInput
            from core.plan_preflight import preflight_plan
            report = preflight_plan(
                proj["id"],
                CustomPlanInput(
                    project_id=proj["id"],
                    nodes=[
                        PlanNodeInput(id="c1", role="Coding", depends_on=[], input="fix", artifact="cand",
                                      acceptance="pass", target_files=["src/math_ops.py"]),
                        PlanNodeInput(id="r1", role="Review", depends_on=["c1"], input="cand", artifact="rev",
                                      acceptance="ok"),
                    ],
                ),
                project_path=repo,
                project_config=cfg,
                worker_configured=False,
                host_review_available=False,
            )
            self.assertEqual(report["node_routes"][0]["planned_engine"], None)
            self.assertEqual(report["node_routes"][1]["planned_engine"], None)
            self.assertTrue(report["blocking"])
            self.assertIn("worker_unconfigured", {w["code"] for w in report["issues"]})

    def test_prune_candidate_stores_reclaims_rejected_revoked_and_returned_approvals(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            base = _init_math_repo(repo)
            tm = TaskManager(root / "pa.sqlite3")
            tm.migrate()
            proj = tm.register_project("MathOps", repo)
            cfg = tm.set_project_config(
                proj["id"], base_ref="refs/heads/main",
                test_command=["python3", "-B", "-m", "unittest"],
                allowed_paths=["src/math_ops.py", "tests/test_math_ops.py"],
            )
            candidates_dir = root / "candidates"
            candidates_dir.mkdir()

            def make_store(name: str) -> tuple[Path, str]:
                store = candidates_dir / f"{name}.git"
                commit = build_candidate(
                    repo, store, base, {"src/math_ops.py"},
                    [SourceFile("src/math_ops.py", "100644", b"def mul(a, b):\n    return a * b\n")],
                )
                return store, commit

            def make_plan():
                return build_plan(
                    proj["id"],
                    RepoChangeParameters(
                        project_id=proj["id"], template="repo_change",
                        target_files=["src/math_ops.py"], require_failing_baseline=True,
                    ),
                    allowed_paths=cfg["allowed_paths"],
                )

            def advance_to_approval(key: str, store_name: str):
                t, _ = tm.submit(proj["id"], key, key, key, plan=make_plan())
                r = tm.claim("w", 30)
                tm.advance(r, 30, finished=True, result={"kind": "findings", "source_file": "src/math_ops.py", "finding": "ok"})
                c = tm.claim("w", 30)
                s, cand = make_store(store_name)
                tm.record_tested_candidate(
                    c, store=s, base_ref="refs/heads/main", base=base, candidate=cand,
                    target=f"refs/heads/pa/{t['id']}", executor="codex",
                    baseline_log="", candidate_log="", baseline_exit=1, candidate_exit=0,
                )
                rev = tm.claim("w", 30)
                aid = tm.finish_git_review(rev, {"candidate_id": c.id, "verdict": "pass", "checks": passing_checks(t), "reason": "ok"}, ttl=3600)
                return t, s, aid

            # 1. Rejected task (decision='reject', receipt=NULL, status='CANCELLED') -> MUST RECLAIM
            t_rej, s_rej, aid_rej = advance_to_approval("rej", "store-rejected")
            tm.decide_approval(t_rej["id"], aid_rej, "reject", "Not needed")

            # 2. Cancelled while WAITING_APPROVAL (decision='revoked', receipt=NULL, status='CANCELLED') -> MUST RECLAIM
            t_rev, s_rev, _ = advance_to_approval("revoked", "store-revoked")
            tm.control(t_rev["id"], "cancel")

            # 3. Returned round 1, then approved & delivered round 2 -> BOTH round 1 & round 2 MUST RECLAIM
            t_ret, s_ret1, aid_ret1 = advance_to_approval("returned", "store-returned-r1")
            tm.decide_approval(t_ret["id"], aid_ret1, "return", "Please refine")
            c2 = tm.claim("w", 30)
            s_ret2, cand2 = make_store("store-returned-r2")
            tm.record_tested_candidate(
                c2, store=s_ret2, base_ref="refs/heads/main", base=base, candidate=cand2,
                target=f"refs/heads/pa/{t_ret['id']}", executor="codex",
                baseline_log="", candidate_log="", baseline_exit=1, candidate_exit=0,
            )
            rev2 = tm.claim("w", 30)
            aid_ret2 = tm.finish_git_review(rev2, {"candidate_id": c2.id, "verdict": "pass", "checks": passing_checks(t_ret), "reason": "ok"}, ttl=3600)
            tm.decide_approval(t_ret["id"], aid_ret2, "approve", "Ship")
            self.assertTrue(tm.deliver_next())
            self.assertTrue(tm.deliver_next())

            # 4. Active WAITING_APPROVAL -> MUST PROTECT
            _t_live, s_live, _ = advance_to_approval("live", "store-live")

            removed = prune_candidate_stores(tm, min_age_seconds=0.0)
            removed_names = {p.name for p in removed}
            self.assertEqual(
                removed_names,
                {"store-rejected.git", "store-revoked.git", "store-returned-r1.git", "store-returned-r2.git"},
            )
            self.assertFalse(s_rej.exists())
            self.assertFalse(s_rev.exists())
            self.assertFalse(s_ret1.exists())
            self.assertFalse(s_ret2.exists())
            self.assertTrue(s_live.exists())


if __name__ == "__main__":
    unittest.main()
