"""End-to-end checks for workflow options, approval boundaries and selective retry."""
import asyncio
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from core.api import create_app
from core.orchestrator import generate_editable_plan
from core.repo_execution import collect_repo_evidence
from core.task_analyzer import analyze_task_request
from scripts.run_history_eval import compare
from core.task_manager import TaskManager, Conflict
from core.worker_runtime import research_repo_project
from core.workflow_options import WorkflowOptions
from scripts.run_agent_eval import (
    AgentRouter, RoutePolicy, _drive, _EvalCodingAdapter, _EvalReviewAdapter, _init_repo, fixture_runner,
)
from tests.test_general_research_and_gc import _git
from tests.test_workbench_constraints import ResearchSpy

FILES = {"calc.py": b"def add(a,b): return a-b\n", "doc.txt": b"guide\n", "stale.txt": b"old\n",
         "test_calc.py": b"import unittest\nfrom calc import add\nclass T(unittest.TestCase):\n"
                         b"    def test_add(self): self.assertEqual(add(2,1),3)\n"}
COMMAND = [sys.executable, "-B", "-m", "unittest", "-v"]
OPS = [{"kind": "create", "path": "more.py"}, {"kind": "delete", "path": "stale.txt"},
       {"kind": "rename", "path": "doc.txt", "destination": "guide.txt"}]


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / "repo"
        self.base = _init_repo(self.repo, FILES)
        self.tm = TaskManager(root / "pa.db")
        self.tm.migrate()
        self.pid = self.tm.register_project("test", self.repo)["id"]
        self.tm.set_project_config(self.pid, base_ref="refs/heads/main", test_command=COMMAND,
                                   allowed_paths=["./"], regression_runtime="windows")

    def coding_plan(self, options):
        plan = generate_editable_plan(self.pid, "Fix addition", allowed_paths=list(FILES) + options.additions,
                                      target_files=["calc.py", *options.additions, *options.removals],
                                      preset="standard", require_failing_baseline=True)
        plan["workflow"] = options.model_dump()
        return plan

    def test_add_delete_rename_are_delivered_together_only_after_approval(self):
        plan = self.coding_plan(WorkflowOptions(operations=OPS, retest_before_delivery=True))
        task, _ = self.tm.submit(self.pid, "key", "Fix", "Fix addition", plan=plan, trusted_direct=True)
        code = _EvalCodingAdapter("win-codex", "codex", lambda *_: {
            "calc.py": b"def add(a,b): return a+b\n", "more.py": b"from calc import add\n"})
        review = _EvalReviewAdapter("win-claude-code", "claude_code", [{"verdict": "pass", "reason": "verified"}])
        router = AgentRouter([code], review_adapters={"win-claude-code": review},
                             policy=RoutePolicy(coding_order=("win-codex",), review_order=("win-claude-code",)))
        with fixture_runner():
            final = asyncio.run(_drive(self.tm, task["id"], router))
        self.assertEqual(final["status"], "WAITING_APPROVAL", final.get("blocked_reason"))
        self.assertEqual(_git(self.repo, "branch", "--list").strip(), "* main")
        aid = self.tm.summary(task["id"])["final_approval_id"]
        self.tm.decide_approval(task["id"], aid, "approve", "fixture")
        with fixture_runner():
            while self.tm.deliver_next(regression_env={"windows_trusted_direct": True}):
                pass
        completed, = [e["payload"] for e in self.tm.events(task["id"], 0, 100) if e["kind"] == "delivery.completed"]
        self.assertEqual(completed["verified_runs"][0]["executed"], 1)
        target = self.tm.summary(task["id"])["deliveries"][-1]["target"]
        self.assertEqual(_git(self.repo, "rev-parse", target + "^").strip(), self.base)
        self.assertEqual(set(_git(self.repo, "ls-tree", "-r", "--name-only", target).splitlines()),
                         {"calc.py", "test_calc.py", "guide.txt", "more.py"})
        self.assertEqual(_git(self.repo, "show", target + ":guide.txt").strip(), "guide")
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD").strip(), self.base)
        self.assertFalse(_git(self.repo, "status", "--porcelain").strip())

    def test_forbidden_and_colliding_paths(self):
        for path in ("../oops", ".git/config", "CALC.py", "doc.txt/x", "stale.txt"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                options = WorkflowOptions(operations=[{"kind": "create", "path": path}])
                options.validate_plan(self.repo, self.base, list(FILES), self.coding_plan(options))
        options = WorkflowOptions(operations=OPS)
        with self.assertRaisesRegex(ValueError, "已授权"):
            options.validate_plan(self.repo, self.base, ["doc.txt"], self.coding_plan(options))

    def test_extra_command_failure_is_not_hidden_by_passing_primary(self):
        failed = (1, b"FAIL: test_add\nRan 1 test\n")
        passed = (0, b"Ran 1 test\nOK\n")
        with patch("core.windows_regression.run_windows_trusted_test_revision",
                   side_effect=[failed, passed, passed, failed]) as runner:
            result = collect_repo_evidence(repo=self.repo, store=self.repo, base="before", candidate="after",
                                           allowed_paths=["a"], candidate_paths=["b"], test_command=COMMAND,
                                           additional_tests=[COMMAND + ["test_calc"]], windows_trusted_direct=True,
                                           require_failing_baseline=True)
        self.assertEqual(result["candidate_exit"], 1)
        self.assertEqual(result["test_summary"]["runs"][1]["candidate"]["failed_cases"], ["test_add"])
        self.assertEqual([c.args[2] for c in runner.call_args_list], [["a"], ["b"], ["a"], ["b"]])

    def research_plan(self):
        return generate_editable_plan(self.pid, "只读调研", allowed_paths=list(FILES), target_files=["./"])

    def test_three_rounds_are_scoped_and_cumulative(self):
        plan = self.research_plan()
        plan["workflow"] = {"research_rounds": 3}
        task, _ = self.tm.submit(self.pid, "research", "调研", "只读调研", plan=plan)
        spy = ResearchSpy()
        attempt = self.tm.claim("worker", 30)
        asyncio.run(research_repo_project(self.tm, attempt, asyncio.Event(), 30, spy, {self.pid: spy.endpoint}, 3))
        summary = self.tm.summary(task["id"])
        self.assertEqual(summary["status"], "SUCCEEDED", self.tm.get_task(task["id"]).get("blocked_reason"))
        self.assertEqual([len(request["previous_findings"]) for request in spy.sent], [0, 1, 2])
        self.assertCountEqual([p for r in spy.sent for p in r["allowed_paths"]], FILES.keys())
        coverage = summary["artifacts"][0]["payload"]["coverage"]
        self.assertIn(["test_calc.py", "calc.py"], coverage["dependencies"])
        self.assertEqual(coverage["rounds"], 3)

    def test_retry_only_failed_research(self):
        plan = self.research_plan()
        plan["nodes"].append({**plan["nodes"][0], "id": "other"})
        plan["execution_order"].append("other")
        task, _ = self.tm.submit(self.pid, "retry", "调研", "只读调研", plan=plan)
        first = self.tm.claim("worker", 30)
        self.assertTrue(self.tm.reserve_research_call(first, 3))
        result = {"source_file": "calc.py", "finding": "ok", "kind": "findings"}
        self.tm.advance(first, 30, finished=True, result=result)
        second = self.tm.claim("worker", 30)
        self.tm.block_attempt(second, "endpoint unavailable")
        self.assertEqual(self.tm.summary(task["id"])["retry_nodes"], ["other"])
        self.tm.control(task["id"], "retry")
        retry = self.tm.claim("worker", 30)
        self.assertEqual(retry.node_id, "other")
        self.assertEqual(self.tm.get_task(task["id"])["model_calls"], 1)
        self.tm.advance(retry, 30, finished=True, result=result)
        self.assertEqual(self.tm.summary(task["id"])["status"], "SUCCEEDED")
        with self.assertRaises(Conflict):
            self.tm.control(task["id"], "retry")

    def test_cleanup_pending_cannot_retry_even_when_another_node_fails_later(self):
        plan = self.research_plan()
        plan["nodes"].append({**plan["nodes"][0], "id": "other"})
        plan["execution_order"].append("other")
        task, _ = self.tm.submit(self.pid, "cleanup", "调研", "只读调研", plan=plan)
        first = self.tm.claim("worker1", 30)
        second = self.tm.claim("worker2", 30)
        self.tm.block_attempt(first, "pending", cleanup_unconfirmed=True)
        self.tm.block_attempt(second, "model offline")
        self.assertEqual(self.tm.summary(task["id"])["retry_nodes"], [])
        with self.assertRaises(Conflict):
            self.tm.control(task["id"], "retry")

    def test_retry_limit_survives_restart_and_preserves_invocation_count(self):
        task, _ = self.tm.submit(self.pid, "retry-cap", "调研", "只读调研", plan=self.research_plan())
        attempt = self.tm.claim("worker", 30)
        self.assertTrue(self.tm.reserve_research_call(attempt, 3))
        self.tm.block_attempt(attempt, "model unavailable")
        manager = TaskManager(self.tm.database, retry_limit=1)
        manager.control(task["id"], "retry")
        retry = manager.claim("worker", 30)
        manager.block_attempt(retry, "still offline")
        restarted = TaskManager(self.tm.database, retry_limit=1)
        summary = restarted.summary(task["id"])
        self.assertEqual(summary["model_calls"], 1)
        self.assertEqual(summary["retry_remaining"], 0)
        self.assertFalse(summary["retry_nodes"])
        with self.assertRaisesRegex(Conflict, "重试次数"):
            restarted.control(task["id"], "retry")
        self.assertIsNone(restarted.claim("worker", 30))

    def test_reference_scan_excludes_unread_files(self):
        options = WorkflowOptions(operations=[{"kind": "delete", "path": "calc.py"}])
        self.assertEqual(options.impact(self.repo, self.base, list(FILES))["references"], ["test_calc.py"])
        self.assertFalse(options.impact(self.repo, self.base, ["calc.py"])["references"])

    def test_host_rename_avoids_cli_and_can_be_rejected(self):
        options = WorkflowOptions(operations=[OPS[-1]])
        plan = generate_editable_plan(self.pid, "Rename guide", allowed_paths=list(FILES) + options.additions,
                                      target_files=["doc.txt", "guide.txt"], preset="standard")
        plan["workflow"] = options.model_dump()
        task, _ = self.tm.submit(self.pid, "rename", "Rename", "Rename guide", plan=plan)
        code = _EvalCodingAdapter("win-codex", "codex", lambda *_: self.fail("unexpected coding call"))
        review = _EvalReviewAdapter("win-claude-code", "claude_code", [{"verdict": "pass", "reason": "verified"}])
        router = AgentRouter([code], review_adapters={"win-claude-code": review},
                             policy=RoutePolicy(coding_order=("win-codex",), review_order=("win-claude-code",)))
        with patch("core.windows_regression.run_windows_trusted_test_revision", return_value=(0, b"Ran 1 test\\nOK\\n")):
            final = asyncio.run(_drive(self.tm, task["id"], router))
        self.assertEqual(final["status"], "WAITING_APPROVAL", final.get("blocked_reason"))
        self.assertEqual(code.calls, 0)
        aid = self.tm.summary(task["id"])["final_approval_id"]
        self.tm.decide_approval(task["id"], aid, "reject", "fixture")
        self.assertFalse(self.tm.deliver_next())
        self.assertEqual(_git(self.repo, "branch", "--list").strip(), "* main")
        self.assertTrue((self.repo / "doc.txt").exists())

    def test_destructive_operation_needs_confirmation_on_submission(self):
        env = {"PA_WSL_WORKER_DISTRO": "fixture", "PA_WSL_WORKER_USER": "worker",
               "PA_WSL_CLAUDE_ENABLED": "1", "PA_WIN_TRUSTED_DIRECT": "0",
               "PA_SESSION_TOKEN": "test-token", "PA_DB_PATH": str(self.tm.database), "PA_PORT": "8000"}
        self.tm.set_project_config(self.pid, base_ref="refs/heads/main", allowed_paths=["./"],
                                   test_command=["python3", "-B", "-m", "unittest", "-v"])

        async def idle_worker(_manager, stop, **kwargs):
            await stop.wait()

        with patch.dict(os.environ, env), patch("core.worker_pool.run_worker", side_effect=idle_worker), \
                TestClient(create_app(), base_url="http://127.0.0.1:8000",
                           headers={"Authorization": "Bearer test-token"}) as client:
            res = client.post("/plans/generate", json={"project_id": self.pid, "goal": "Fix addition",
                              "title": "Fix", "target_files": ["calc.py"], "preset": "standard",
                              "workflow": {"operations": OPS}})
            self.assertEqual(res.status_code, 200, res.text)
            self.assertFalse(res.json()["preflight"]["blocking"], res.json()["preflight"]["issues"])
            draft = res.json()["draft"]
            self.assertEqual(client.post("/tasks", json=draft).status_code, 422)
            accepted = client.post("/tasks", json={**draft, "confirm_removals": True})
            self.assertEqual(accepted.status_code, 201, accepted.text)
            self.assertEqual(accepted.json()["plan"]["workflow"]["operations"][2]["destination"], "guide.txt")



class EvaluationTests(unittest.TestCase):
    def test_mixed_test_detection_and_explicit_research(self):
        result = analyze_task_request(project_id="p", project_name="test", goal="先分析再修复项目",
                                      structure={"files": ["pytest.ini", "frontend/package.json", "a.py"],
                                                 "directories": ["frontend/"]})
        self.assertEqual(result["preset"], "research_standard")
        cfg = result["config_suggestions"]
        self.assertIn("pytest", cfg["test_command"])
        self.assertIn("pytest.ini", cfg["test_inputs"])
        self.assertIn(["npm", "--prefix", "frontend", "run", "build"], cfg["additional_tests"])

    def test_only_paired_costs_and_same_revisions_count(self):
        tasks = [{"id": "B1", "base": "a"}]
        cli = {**tasks[0], "mode": "single_cli", "cost_usd": 0.1, "first_pass": False}
        bench = {**tasks[0], "mode": "workbench", "first_pass": True}
        metrics = compare(tasks, [cli, bench])
        self.assertEqual(metrics["cost_usd"]["pairs"], 0)
        self.assertIsNone(metrics["cost_usd"]["single_cli"])
        self.assertEqual(metrics["first_pass"]["workbench"], 1)
        for invalid in (cli, {**bench, "base": "b"}, {**bench, "cost_usd": -1}):
            with self.assertRaises(ValueError):
                compare(tasks, [cli, invalid])
