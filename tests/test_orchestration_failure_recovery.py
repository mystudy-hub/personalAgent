"""Regression coverage for the analysis task blocked on 2026-12-09."""

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from core.agent_router import AgentRouter, RoutePolicy
from core.api import create_app
from core.execution_diagnostics import redact_diagnostic
from core.orchestrator import generate_editable_plan
from core.task_manager import TaskManager
from core.windows_cli_discovery import host_trusted_env
from core.worker_runtime import finish_repo_coding, research_repo_project
from tests.test_general_research_and_gc import _git, _init_math_repo


class OrchestrationFailureRecoveryTests(unittest.TestCase):
    def test_plan_api_uses_research_without_requesting_a_model_plan(self):
        class Model:
            endpoint = "https://example.invalid/responses"

            async def ask(self, *args):
                raise AssertionError("Read-only routing must not call the Coding planner")

            async def close(self):
                pass

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            _init_math_repo(repo)
            tm = TaskManager(root / "pa.sqlite3")
            tm.migrate()
            pid = tm.register_project("analysis", repo)["id"]
            tm.set_project_config(pid, base_ref="refs/heads/main", test_command=["python", "-m", "unittest"],
                                  allowed_paths=["./"])
            with patch.dict(os.environ, {"PA_DB_PATH": str(tm.database), "PA_WIN_TRUSTED_DIRECT": "0",
                                         "PA_SESSION_TOKEN": "test-token", "PA_PORT": "8000"}), \
                 patch("core.api.ResponsesModel.from_environment", return_value=Model()):
                with TestClient(create_app(), base_url="http://127.0.0.1:8000") as client:
                    response = client.post("/plans/generate", headers={"Authorization": "Bearer test-token"},
                                           json={"project_id": pid, "title": "分析当前项目",
                                                 "goal": "分析当前项目", "use_model": True, "target_files": ["./"]})
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual([n["role"] for n in response.json()["plan"]["nodes"]], ["Research"])

    def test_analysis_finishes_without_candidate_or_worktree_changes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            _init_math_repo(repo)
            tm = TaskManager(root / "pa.sqlite3")
            tm.migrate()
            project = tm.register_project("analysis", repo)
            pid = project["id"]
            tm.set_project_config(pid, base_ref="refs/heads/main",
                                  test_command=["python", "-m", "unittest"], allowed_paths=["./"])
            plan = generate_editable_plan(pid, "分析当前项目", allowed_paths=["src/math_ops.py"],
                                          target_files=["./"], preset="standard", model_answer="invalid JSON")
            self.assertEqual([n["role"] for n in plan["nodes"]], ["Research"])
            task, _ = tm.submit(pid, "analysis", "分析当前项目", "分析当前项目", plan=plan)
            attempt = tm.claim("worker", 30)

            class Model:
                endpoint = "https://example.invalid/responses"

                async def ask(self, instructions, message):
                    payload = json.loads(message)
                    assert payload["task_goal"] == "分析当前项目"
                    return json.dumps({"kind": "findings", "source_file": "src/math_ops.py",
                                       "finding": "The implementation uses addition instead of multiplication."})

            asyncio.run(research_repo_project(tm, attempt, asyncio.Event(), 30, Model(),
                                              {pid: Model.endpoint}, 6))
            self.assertEqual(tm.get_task(task["id"])["status"], "SUCCEEDED")
            self.assertEqual(tm.summary(task["id"])["artifacts"][0]["payload"]["kind"], "findings")
            self.assertEqual(_git(repo, "status", "--porcelain"), "")
            self.assertFalse((root / "candidates").exists())

    def test_analysis_does_not_swallow_implementation_requests(self):
        for goal in ["分析并修复当前项目", "分析当前项目并实现建议", "分析并修改方案", "分析后更新文档", "Review and fix the bug"]:
            with self.subTest(goal=goal):
                plan = generate_editable_plan("p", goal, allowed_paths=["a.py"], preset="standard")
                self.assertEqual([n["role"] for n in plan["nodes"]], ["Coding", "Review"])
        plan = generate_editable_plan("p", "分析失败原因并给出修复方案", allowed_paths=["a.py"])
        self.assertEqual([n["role"] for n in plan["nodes"]], ["Research"])

    def test_all_engine_failures_are_durable_and_redacted(self):
        class Adapter:
            coding_enabled = True
            runtime = "windows"

            def __init__(self, engine_id):
                self.engine_id = engine_id

            async def probe(self):
                if self.engine_id == "win-codex":
                    raise TimeoutError("probe timed out api_key=sk-private")

            async def execute_repo_coding(self, **kwargs):
                error = ValueError("File inventory changed: added=['.trellis/.runtime/hooks/antigravity.json']")
                error.diagnostics = "Authorization: Bearer super-private-token"
                raise error

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            _init_math_repo(repo)
            tm = TaskManager(root / "pa.sqlite3")
            tm.migrate()
            pid = tm.register_project("failures", repo)["id"]
            tm.set_project_config(pid, base_ref="refs/heads/main", test_command=["python", "-m", "unittest"],
                                  allowed_paths=["./"], regression_runtime="windows")
            plan = generate_editable_plan(pid, "修复乘法", allowed_paths=["src/math_ops.py"], preset="standard")
            task, _ = tm.submit(pid, "failures", "repair", "repair", plan=plan)
            attempt = tm.claim("worker", 30)
            router = AgentRouter([Adapter("win-codex"), Adapter("win-agy")],
                                 policy=RoutePolicy(coding_order=("win-codex", "win-agy")))
            asyncio.run(finish_repo_coding(tm, attempt, asyncio.Event(), 30, (router, None, None, set()),
                                          host_review_available=True, windows_trusted_direct=True))
            failures = [e["payload"] for e in tm.events(task["id"], 0, 100) if e["kind"] == "engine.failed"]
            self.assertEqual([e["engine"] for e in failures], ["win-codex", "win-agy"])
            self.assertEqual([e["phase"] for e in failures], ["probe", "coding"])
            self.assertEqual([e["error_type"] for e in failures], ["TimeoutError", "ValueError"])
            self.assertTrue(all(e["elapsed_seconds"] >= 0 for e in failures))
            blocked = tm.get_task(task["id"])
            self.assertEqual(blocked["status"], "BLOCKED")
            for engine in ["win-codex", "win-agy"]:
                self.assertIn(engine, blocked["blocked_reason"])
            serialized = json.dumps([failures, blocked])
            self.assertNotIn("sk-private", serialized)
            self.assertNotIn("super-private-token", serialized)
            summary = tm.summary(task["id"])
            self.assertEqual(summary["retry_nodes"], [attempt.node_id])
            self.assertNotIn("额度已用完", summary["failure_diagnosis"]["hint"])
            tm.control(task["id"], "retry")
            new_attempt = tm.claim("worker", 30)
            self.assertEqual(new_attempt.node_id, attempt.node_id)
            tm.block_attempt(new_attempt, "Research model request budget unavailable")
            self.assertEqual(tm.summary(task["id"])["retry_nodes"], [])
            # A stale attempt must not append events after blocking.
            self.assertFalse(tm.record_engine_failure(attempt, engine="win-agy", phase="coding",
                                                     error=ValueError("late"), elapsed_seconds=1))

    def test_trusted_subprocess_disables_hooks_even_with_override(self):
        with patch.dict(os.environ, {"TRELLIS_HOOKS": "1", "PA_SESSION_TOKEN": "secret-session"}):
            env = host_trusted_env({"TRELLIS_HOOKS": "1", "TRELLIS_DISABLE_HOOKS": "0"})
        self.assertEqual(env["TRELLIS_HOOKS"], "0")
        self.assertEqual(env["TRELLIS_DISABLE_HOOKS"], "1")
        self.assertNotIn("PA_SESSION_TOKEN", env)

    def test_redaction_precedes_truncation(self):
        with patch.dict(os.environ, {"PA_MODEL_API_KEY": "private-value"}):
            value = redact_diagnostic('private-value api_key="another-secret" https://user:pass@example.com', 200)
        for secret in ["private-value", "another-secret", "user:pass"]:
            self.assertNotIn(secret, value)

    def test_session_hook_creates_no_runtime_files_in_worker_environment(self):
        hook = Path(__file__).resolve().parents[1] / ".agents/hooks/mini-trellis/session-start.py"
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp)
            (workspace / ".trellis").mkdir()
            completed = subprocess.run([sys.executable, str(hook)], cwd=workspace,
                                       env=host_trusted_env(), input="{}", capture_output=True,
                                       text=True, timeout=15)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertFalse((workspace / ".trellis/.runtime").exists())
