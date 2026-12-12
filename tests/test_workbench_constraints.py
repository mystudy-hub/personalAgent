"""Regression cases for operator intent, authorization, research coverage and sign-off."""

import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from core.api import create_app
from core.git_candidate import build_candidate
from core.git_snapshot import SourceFile
from core.orchestrator import generate_editable_plan
from core.repo_execution import RepoTestResult, _validate_discovery
from core.research_scope import build_entries, MAX_BYTES, MAX_FILES
from core.task_analyzer import analyze_task_request
from core.task_constraints import check_task_constraints, write_scopes
from core.task_manager import TaskManager
from core.worker_runtime import research_repo_project, review_git_candidate
from tests.review_fixtures import passing_checks
from tests.test_delivery_concurrency import _init_repo, _prepare_approved_task
from tests.test_general_research_and_gc import _git


FILES = ["core/api.py", "core/worker_runtime.py", "frontend/package.json", "frontend/src/App.tsx", "tests/test_api.py"]
STRUCTURE = {"files": FILES, "directories": ["core/", "tests/", "frontend/", "frontend/src/"]}
CONFIG = {"base_ref": "refs/heads/main", "test_command": ["python3", "-B", "-m", "unittest", "discover", "-s", "tests", "-v"]}


def analyze(goal, **kwargs):
    return analyze_task_request(project_id="p", project_name="personalAgent", structure=STRUCTURE, goal=goal, **kwargs)


def generate(goal, **kwargs):
    return generate_editable_plan("p", goal, allowed_paths=FILES, preset="standard", **kwargs)


def proposal():
    plan = generate("修改后端", target_files=["core/"])
    plan.pop("execution_order")
    return json.dumps(plan)


class IntentTests(unittest.TestCase):
    def test_readonly_and_explicit_implementation(self):
        for goal in ("请只分析 core/api.py，不要修改代码", "分析 core/api.py 的优化空间，不要修改代码"):
            for model in (False, True):
                with self.subTest(goal=goal, model=model):
                    report = analyze(goal, model_answer='{"preset":"standard"}' if model else None)
                    self.assertEqual(report["target_files"], ["core/api.py"])
                    self.assertEqual(report["preset"], "research_only")
                    plan = generate(goal, model_answer=proposal() if model else None)
                    self.assertEqual([n["role"] for n in plan["nodes"]], ["Research"])
                    self.assertEqual(write_scopes(plan), [])
                    with self.assertRaisesRegex(ValueError, "只读"):
                        check_task_constraints(goal, json.loads(proposal()), FILES)
        self.assertEqual(write_scopes(generate("先分析再修复 core/api.py")), ["core/api.py"])
        result = analyze("修复后端", readonly=True, model_answer='{"preset":"standard"}')
        self.assertEqual(result["preset"], "research_only")
        self.assertTrue(result["conflicts"])

    def test_single_file_cannot_become_directory(self):
        goal = "修复 core/api.py 中的错误，只允许改这个文件"
        self.assertEqual(analyze(goal)["target_files"], ["core/api.py"])
        self.assertEqual(write_scopes(generate(goal)), ["core/api.py"])
        self.assertEqual(write_scopes(generate(goal, target_files=["./"])), ["core/api.py"])
        self.assertTrue(generate(goal, model_answer=proposal())["conflicts"])
        result = analyze(goal, model_answer='{"target_files":["core/"]}')
        self.assertEqual(result["preset"], "research_only")
        self.assertEqual(result["target_files"], ["core/api.py"])
        for restricted in (goal, "只允许修改 core/missing.py"):
            with self.assertRaisesRegex(ValueError, "超出"):
                check_task_constraints(restricted, json.loads(proposal()), FILES)
        with self.assertRaisesRegex(ValueError, "超出"):
            check_task_constraints("调整后端", json.loads(proposal()), FILES, write_limit=["core/api.py"])

    def test_explicit_negative_path_is_never_writable(self):
        goal = "修复 core/api.py，不要修改 core/worker_runtime.py"
        self.assertEqual(analyze(goal)["target_files"], ["core/api.py"])
        self.assertEqual(write_scopes(generate(goal)), ["core/api.py"])
        with self.assertRaisesRegex(ValueError, "禁止修改"):
            check_task_constraints(goal, json.loads(proposal()), FILES)

    def test_mandatory_baseline_cannot_be_dropped(self):
        goal = "修复 core/api.py，要求基线测试先失败"
        result = analyze(goal, model_answer='{"require_failing_baseline":false}')
        self.assertTrue(result["contract"]["require_failing_baseline"])
        self.assertTrue(result["conflicts"])
        self.assertEqual(result["preset"], "research_only")
        self.assertTrue(generate(goal)["require_failing_baseline"])
        self.assertEqual(write_scopes(generate(goal, model_answer=proposal())), [])
        with self.assertRaisesRegex(ValueError, "基线"):
            check_task_constraints(goal, json.loads(proposal()), FILES)
        self.assertIn("discover", result["config_suggestions"]["test_command"])
        self.assertEqual(analyze("更新 frontend/src/App.tsx")["config_suggestions"]["test_command"],
                         ["npm", "--prefix", "frontend", "run", "build"])

    def test_require_a_concrete_failure_and_reject_empty_or_broken_discovery(self):
        for output, code in [(b"Ran 0 tests in 0.0s\nOK", 0), (b"no tests ran", 5),
                             (b"ERROR: test_math\nModuleNotFoundError: dep", 1), (b"bad arguments", 1)]:
            with self.assertRaises(ValueError):
                _validate_discovery(RepoTestResult(code, output), CONFIG["test_command"], baseline=True, required=True)
        summary = _validate_discovery(RepoTestResult(1, b"FAIL: test_add (test_calc.T)\nRan 3 tests in 0.01s"),
                                      CONFIG["test_command"], baseline=True, required=True)
        self.assertEqual(summary["tests"], 3)
        self.assertEqual(summary["failed_cases"], ["test_add (test_calc.T)"])

    def test_large_files_include_relevant_function(self):
        data = b"# heading\n" * 5000 + b"def dispatch_review():\n    return 42\n" + b"# footer\n" * 3000
        entry = build_entries([SourceFile("x.py", "100644", data)], ["x.py"], "dispatch_review", total=512)[0]
        self.assertTrue(entry["truncated"])
        self.assertIn("dispatch_review", entry["content"])
        self.assertLessEqual(len(entry["content"].encode()), 512)


class ResearchSpy:
    endpoint = "http://127.0.0.1/fixture/responses"

    def __init__(self, invalid=False):
        self.sent = []
        self.invalid = invalid

    async def ask(self, instructions, message, **kwargs):
        sent = json.loads(message)
        self.sent.append(sent)
        paths = sent["allowed_paths"]
        return json.dumps({"source_file": paths[0], "finding": "Summary",
                           "findings": [{"finding": "Evidence", "sources": ["not-sent.py"] if self.invalid else paths[:2]}]})

    async def close(self):
        pass


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.base = _init_repo(self.repo)
        self.tm = TaskManager(self.root / "db.sqlite")
        self.tm.migrate()
        self.project = self.tm.register_project("fixture", self.repo)
        self.pid = self.project["id"]
        self.original = self.configure(["src/calc.py"])

    def configure(self, paths):
        return self.tm.set_project_config(self.pid, **CONFIG, allowed_paths=paths)

    def queue(self):
        plan = generate_editable_plan(self.pid, "只读调研", allowed_paths=["src/calc.py"], target_files=["./"])
        return self.tm.submit(self.pid, "key", "调研", "只读调研", plan=plan)[0]

    def research(self, pid, task, spy):
        attempt = self.tm.claim("worker", 30)
        asyncio.run(research_repo_project(self.tm, attempt, asyncio.Event(), 30, spy, {pid: spy.endpoint}, 3))
        return self.tm.summary(task["id"])

    def test_expansion_cannot_change_queued_research(self):
        task = self.queue()
        self.configure(["./"])
        spy = ResearchSpy()
        summary = self.research(self.pid, task, spy)
        self.assertEqual(summary["status"], "SUCCEEDED")
        self.assertEqual(spy.sent[0]["allowed_paths"], ["src/calc.py"])
        self.assertEqual(summary["execution_snapshot"]["write_files"], [])
        self.assertEqual(summary["deliveries"], [])
        self.assertEqual(_git(self.repo, "branch", "--list").strip(), "* main")

    def test_revocation_blocks_before_model_access(self):
        task = self.queue()
        self.configure(["tests/"])
        spy = ResearchSpy()
        result = self.research(self.pid, task, spy)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertIn("src/calc.py", self.tm.get_task(task["id"])["blocked_reason"])
        self.assertFalse(spy.sent)

    def test_branch_movement_blocks_before_model_access(self):
        task = self.queue()
        _git(self.repo, "commit", "--allow-empty", "-m", "moving baseline")
        spy = ResearchSpy()
        self.assertEqual(self.research(self.pid, task, spy)["status"], "BLOCKED")
        self.assertIn("基线", self.tm.get_task(task["id"])["blocked_reason"])
        self.assertFalse(spy.sent)

    def test_unseen_secondary_citation_blocks_findings(self):
        result = self.research(self.pid, self.queue(), ResearchSpy(invalid=True))
        self.assertEqual(result["status"], "BLOCKED")

    def test_architecture_research_covers_product_code_within_budget(self):
        root = Path(__file__).resolve().parents[1]
        # Use a private fixture ref even on detached CI checkouts.
        fixture = self.root / "architecture"
        paths = [p.relative_to(root) for folder in ("core", "frontend/src", "tests", ".agents", ".claude", ".codex")
                 for p in (root / folder).rglob("*") if p.is_file() and "__pycache__" not in p.parts]
        for path in paths:
            (fixture / path).parent.mkdir(parents=True, exist_ok=True)
            (fixture / path).write_bytes((root / path).read_bytes())
        _git(fixture, "init", "-b", "main")
        _git(fixture, "add", ".")
        _git(fixture, "commit", "-m", "fixture")
        pid = self.tm.register_project("architecture", fixture)["id"]
        self.tm.set_project_config(pid, **CONFIG, allowed_paths=["./"])
        goal = "分析personal agent这个项目，从逻辑合理和实用角度，给出意见"
        plan = generate_editable_plan(pid, goal, allowed_paths=["core/api.py"], target_files=["./"])
        task = self.tm.submit(pid, "architecture", "调研", goal, plan=plan)[0]
        spy = ResearchSpy()
        result = self.research(pid, task, spy)
        self.assertEqual(result["status"], "SUCCEEDED")
        files = spy.sent[0]["files"]
        sent = {entry["path"] for entry in files}
        self.assertTrue({"core/api.py", "core/orchestrator.py", "core/worker_runtime.py", "core/git_delivery.py"} <= sent)
        for directory in ("frontend/src/", "tests/"):
            self.assertTrue(any(path.startswith(directory) for path in sent))
        self.assertFalse(any(path.startswith((".agents/", ".claude/", ".codex/")) for path in sent))
        self.assertLessEqual(len(sent), MAX_FILES)
        self.assertLessEqual(sum(len(entry["content"].encode()) for entry in files), MAX_BYTES)
        payload = result["artifacts"][0]["payload"]
        self.assertTrue(payload["coverage"]["partial"])
        self.assertTrue(payload["coverage"]["unread_modules"])
        self.assertTrue(set(payload["findings"][0]["sources"]) <= sent)

    def test_revocation_after_approval_blocks_delivery(self):
        self.configure(["src/calc.py", "tests/test_calc.py"])
        task, _, _ = _prepare_approved_task(self.tm, self.project, self.repo, self.base, "approved")
        self.configure(["src/calc.py"])
        self.assertTrue(self.tm.deliver_next())
        self.assertEqual(self.tm.get_task(task["id"])["status"], "BLOCKED")
        self.assertEqual(_git(self.repo, "branch", "--list").strip(), "* main")

    def test_overreach_rejected_even_for_host_candidate(self):
        self.configure(["./"])
        plan = generate_editable_plan(self.pid, "修复 src/calc.py，只允许改这个文件", preset="standard",
                                      allowed_paths=["src/calc.py", "tests/test_calc.py"])
        self.tm.submit(self.pid, "candidate", "Fix", "修复 src/calc.py，只允许改这个文件", plan=plan)
        attempt = self.tm.claim("worker", 30)
        store = self.root / "store"
        bad = build_candidate(self.repo, store, self.base, {"tests/test_calc.py"},
                              [SourceFile("tests/test_calc.py", "100644", b"# changed test\n")])
        with self.assertRaisesRegex(ValueError, "可写范围"):
            self.tm.record_partial_candidate(attempt, store=store, base_ref="refs/heads/main",
                                             base=self.base, candidate=bad, executor="test", usage={})

    def test_conflicting_goals_reach_review_and_bad_passes_never_reach_approval(self):
        requests = []
        for case, goal in enumerate(("改成加法；保留函数名", "保持减法；保留函数名", "保持减法；重命名函数")):
            with self.subTest(case=case):
                tm = TaskManager(self.root / f"case{case}.db")
                tm.migrate()
                project = tm.register_project("calc", self.repo)
                tm.set_project_config(project["id"], **CONFIG, allowed_paths=["src/calc.py", "tests/test_calc.py"])
                task, _, _, review = _prepare_approved_task(tm, project, self.repo, self.base, "task", approve=False,
                                                           store_name=f"store{case}", goal=goal)

                class Reviewer:
                    endpoint = "http://127.0.0.1/review"

                    async def ask(self, instructions, message):
                        req = json.loads(message)
                        requests.append(req)
                        verdict = dict(candidate_id=req["candidate_id"], verdict="pass", reason="Tested", checks=passing_checks(req))
                        if case == 0:
                            verdict["checks"] = verdict["checks"][:1]
                        elif case == 1:
                            verdict["defects"] = [{"id": "bad", "severity": "blocker", "summary": "Wrong operation"}]
                        else:
                            verdict["checks"][0]["evidence"] = "  "
                        return json.dumps(verdict)

                asyncio.run(review_git_candidate(tm, review, tm.role_input(review), asyncio.Event(), 30,
                                                 Reviewer(), {project["id"]: Reviewer.endpoint}, 6))
                self.assertEqual(requests[-1]["goal"], goal)
                self.assertTrue(requests[-1]["forbidden"])
                self.assertIn("test_summary", requests[-1])
                self.assertEqual(tm.get_task(task["id"])["status"], "READY")
                with self.assertRaises(KeyError):
                    tm.approval(task["id"])
        self.assertEqual(requests[0]["diff"], requests[1]["diff"])
        self.assertNotEqual(requests[0]["requirements"], requests[1]["requirements"])

    def client(self, grant):
        spy = ResearchSpy()
        env = {"PA_SESSION_TOKEN": "test-token", "PA_DB_PATH": str(self.tm.database), "PA_PORT": "8000",
               "PA_WIN_TRUSTED_DIRECT": "0", "PA_REVIEW_DIFF_ENDPOINTS": json.dumps({self.pid: spy.endpoint} if grant else {})}

        async def idle_worker(_manager, stop, **kwargs):
            await stop.wait()

        for ctx in (patch.dict(os.environ, env), patch("core.api.ResponsesModel.from_environment", return_value=spy),
                    patch("core.worker_pool.run_worker", side_effect=idle_worker)):
            self.enterContext(ctx)
        return self.enterContext(TestClient(create_app(), base_url="http://127.0.0.1:8000",
                                           headers={"Authorization": "Bearer test-token"}))

    def preview(self, client):
        res = client.post("/plans/generate", json={"project_id": self.pid, "title": "只读", "goal": "请只分析，不要修改代码",
                                                  "execution_config": {**CONFIG, "allowed_paths": ["./"]}})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(self.tm.get_project_config(self.pid), self.original)
        self.assertEqual(res.json()["preflight"]["additional_read_files"], ["tests/test_calc.py"])
        return res.json()

    def test_preflight_blocks_missing_research_grant_without_mutating_defaults(self):
        client = self.client(False)
        result = self.preview(client)
        self.assertTrue(result["preflight"]["blocking"])
        self.assertIn("research_model_grant_missing", {i["code"] for i in result["preflight"]["issues"]})
        response = client.post("/tasks", json={**result["draft"], "save_as_default": True})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.tm.get_project_config(self.pid), self.original)

    def test_one_off_settings_are_pinned_and_only_explicit_save_persists(self):
        client = self.client(True)
        result = self.preview(client)
        self.assertFalse(result["preflight"]["blocking"], result["preflight"])
        draft = result["draft"]
        res = client.post("/tasks", json=draft)
        self.assertEqual(res.status_code, 201, res.text)
        snapshot = res.json()["plan"]["execution_snapshot"]
        self.assertEqual(snapshot["base_commit"], self.base)
        self.assertEqual(snapshot["read_files"], ["src/calc.py", "tests/test_calc.py"])
        self.assertEqual(snapshot["config"]["test_command"], CONFIG["test_command"])
        self.assertEqual(snapshot["write_files"], [])
        self.assertEqual(self.tm.get_project_config(self.pid), self.original)
        save = {**draft, "submission_key": "save", "save_as_default": True}
        self.assertEqual(client.post("/tasks", json=save).status_code, 201)
        self.assertEqual(client.post("/tasks", json=save).status_code, 200)
        self.assertEqual(self.tm.get_project_config(self.pid)["allowed_paths"], ["./"])

    def test_edited_plan_rechecked_against_goal_at_preflight_and_submission(self):
        client = self.client(True)
        draft = self.preview(client)["draft"]
        edited = generate_editable_plan(self.pid, "modify code", allowed_paths=["src/calc.py", "tests/test_calc.py"],
                                        target_files=["./"], preset="standard")
        edited.pop("execution_order")
        for goal in ("分析 src/calc.py 的优化空间，不要修改代码", "修复 src/calc.py，只允许改这个文件",
                     "修复 src/calc.py，要求基线测试先失败"):
            with self.subTest(goal=goal):
                request = {**edited, "goal": goal, "execution_config": draft["execution_config"]}
                report = client.post("/plans/preflight", json=request).json()
                self.assertIn("task_constraint_conflict", {issue["code"] for issue in report["issues"]})
                response = client.post("/tasks", json={**draft, "constraints": {}, "goal": goal,
                                                       "custom_plan": edited, "save_as_default": True})
                self.assertEqual(response.status_code, 422)
                self.assertEqual(self.tm.get_project_config(self.pid), self.original)
                self.assertEqual(self.tm.list_tasks(5), [])

    def test_stale_preview_cannot_restore_old_grants(self):
        client = self.client(True)
        draft = self.preview(client)["draft"]
        changed = self.configure(["tests/"])
        response = client.post("/tasks", json={**draft, "save_as_default": True})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.tm.get_project_config(self.pid), changed)
