"""Tests for Harness/Loop/Graph upgrades: structured defects, previous-diff handoff, convergence guard, selective parallel invalidation, layered diagnostics, and explicit task contracts."""

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from scripts.run_agent_eval import fixture_runner
from core.agent_router import AgentRouter, RoutePolicy
from core.api import create_app
from core.claude_adapter import ReviewOutput
from core.cli_adapter import AdapterCapabilities
from core.csv_coding import CsvCandidate
from core.execution_diagnostics import classify_failure_layer
from core.git_candidate import build_candidate
from core.git_snapshot import SourceFile
from core.orchestrator import CustomPlanInput, validate_and_order_plan
from core.task_manager import TaskManager
from core.worker_protocol import ReviewDefect, ReviewResult
from core.worker_runtime import _format_handoff_context, finish_repo_coding, review_git_candidate


def _init_repo(path: Path, files: dict[str, bytes]) -> str:
    path.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        full = path / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(content)
    subprocess.run(["git", "-C", str(path), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "init"], check=True, capture_output=True)
    return subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()


class _ScriptedCodingAdapter:
    runtime = "windows"
    cli_family = "codex"
    execution_mode = "trusted_direct_coding"

    def __init__(self, engine_id: str, handler):
        self.engine_id = engine_id
        self.handler = handler
        self.calls: list[dict] = []

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            engine_id=self.engine_id,
            protocol="json_stream",
            readonly_supported=False,
            usage_reporting=True,
            runtime="windows",
            cli_family=self.cli_family,
            execution_mode=self.execution_mode,
        )

    async def probe(self) -> dict:
        return {"runtime": "windows", "cli_family": self.cli_family, "version": "1.0.0", "protocol": "test"}

    async def execute_repo_coding(self, *, repo, store, base, allowed_paths, target_files, goal, test_command):
        self.calls.append({"target_files": list(target_files), "goal": goal})
        replacements = self.handler(target_files, goal, len(self.calls))
        returned = [SourceFile(p, "100644", data) for p, data in replacements.items()]
        commit = build_candidate(repo, store, base, set(target_files), returned)
        return CsvCandidate(commit, {"input_tokens": 10, "output_tokens": 5}, b"{}", b"")


class _ScriptedReviewAdapter:
    runtime = "windows"
    cli_family = "claude_code"
    execution_mode = "trusted_direct_review"
    readonly_tools = False

    def __init__(self, engine_id: str, verdicts: list[dict]):
        self.engine_id = engine_id
        self.verdicts = list(verdicts)
        self.calls = 0

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            engine_id=self.engine_id,
            protocol="stream_json",
            readonly_supported=False,
            usage_reporting=True,
            runtime="windows",
            cli_family=self.cli_family,
            execution_mode=self.execution_mode,
        )

    async def probe(self) -> dict:
        return {"runtime": "windows", "cli_family": self.cli_family, "version": "1.0.0", "protocol": "test"}

    async def review_candidate(self, evidence: dict, *, readonly_files=None) -> ReviewOutput:
        idx = min(self.calls, len(self.verdicts) - 1)
        self.calls += 1
        payload = {"candidate_id": evidence["candidate_id"], **self.verdicts[idx]}
        if payload["verdict"] == "pass":
            payload["checks"] = [{"id": req["id"], "status": "pass", "evidence": "Fixture regression verified"}
                                 for req in evidence["requirements"]]
        return ReviewOutput(text=json.dumps(payload, ensure_ascii=False), events=b"{}", usage={"input_tokens": 8, "output_tokens": 4})


class HarnessLoopGraphUnitTests(unittest.TestCase):
    def test_layered_failure_classification(self):
        self.assertEqual(classify_failure_layer(phase="probe", error_type="TimeoutError", message="probe timed out")["layer"], "harness")
        self.assertEqual(classify_failure_layer(phase="coding", error_type="ValueError", message="Read-only file modified: 'tests/t.py'")["layer"], "harness")
        self.assertEqual(classify_failure_layer(phase="coding", error_type="ValueError", message="candidate contains no changes")["layer"], "model")
        self.assertEqual(classify_failure_layer(phase="review", error_type="ValidationError", message="Invalid JSON")["layer"], "model")
        self.assertEqual(classify_failure_layer(message="Review defects did not converge (round 2)")["layer"], "loop")
        self.assertEqual(classify_failure_layer(message="Review limit reached")["layer"], "loop")
        self.assertEqual(classify_failure_layer(message="Parallel branches share overlapping target file")["layer"], "graph")

    def test_non_convergence_blocks_early_and_progressing_defects_continue(self):
        with TemporaryDirectory(prefix="pa-converge-") as temp:
            root = Path(temp)
            repo = root / "repo"
            _init_repo(repo, {
                "app.py": b"def val():\n    return 1\n",
                "test_app.py": b"import unittest\nfrom app import val\nclass T(unittest.TestCase):\n    def test_v(self): self.assertEqual(val(), 2)\n",
            })
            manager = TaskManager(root / "pa.sqlite3", review_limit=4)
            manager.migrate()
            proj = manager.register_project("demo", repo)
            manager.set_project_config(
                proj["id"], base_ref="refs/heads/main",
                test_command=[sys.executable, "-B", "-m", "unittest", "-v"],
                allowed_paths=["./"], regression_runtime="windows",
            )
            plan = validate_and_order_plan(
                proj["id"],
                CustomPlanInput.model_validate({
                    "project_id": proj["id"],
                    "template": "multi_step",
                    "target_files": ["app.py"],
                    "nodes": [
                        {"id": "coding_1", "role": "Coding", "depends_on": [], "input": "app.py", "artifact": "cand", "acceptance": "return 2", "target_files": ["app.py"]},
                        {"id": "review_1", "role": "Review", "depends_on": ["coding_1"], "input": "cand", "artifact": "rev", "acceptance": "verify"},
                    ],
                }),
                allowed_paths=["app.py", "test_app.py"],
            )
            task, _ = manager.submit(proj["id"], "k-stall", "Stall check", "Fix app.py", plan=plan)

            coding_adp = _ScriptedCodingAdapter("win-codex", lambda tf, g, n: {"app.py": f"def val():\n    return 2  # try {n}\n".encode()})
            review_adp = _ScriptedReviewAdapter("win-claude-code", [
                # Round 1: 2 defects
                {
                    "verdict": "revise",
                    "reason": "Two issues found",
                    "defects": [
                        {"id": "d1", "severity": "blocker", "file": "app.py", "summary": "Missing docstring", "fix_hint": "Add docstring"},
                        {"id": "d2", "severity": "minor", "file": "app.py", "summary": "Trailing comment", "fix_hint": "Remove comment"},
                    ],
                },
                # Round 2: decreased to 1 defect -> making progress, should NOT stall!
                {
                    "verdict": "revise",
                    "reason": "Still missing docstring",
                    "defects": [
                        {"id": "d1", "severity": "blocker", "file": "app.py", "summary": "Missing docstring", "fix_hint": "Add docstring"},
                    ],
                },
                # Round 3: SAME 1 defect repeats (1 -> 1) -> non-converging, MUST block early before review_limit=4!
                {
                    "verdict": "revise",
                    "reason": "Still missing docstring",
                    "defects": [
                        {"id": "d1", "severity": "blocker", "file": "app.py", "summary": "Missing docstring", "fix_hint": "Add docstring"},
                    ],
                },
            ])
            router = AgentRouter(
                [coding_adp],
                review_adapters={"win-claude-code": review_adp},
                policy=RoutePolicy(coding_order=("win-codex",), review_order=("win-claude-code",)),
            )

            async def run_steps():
                stop = asyncio.Event()
                for round_idx in range(3):
                    att_c = manager.claim("w1", 30.0, roles={"coding"})
                    self.assertIsNotNone(att_c)
                    await finish_repo_coding(
                        manager, att_c, stop, 30.0, (router, None, None, None),
                        windows_trusted_direct=True,
                    )
                    # Check handoff injected structured defects + previous diff on round >= 2
                    if round_idx >= 1:
                        last_goal = coding_adp.calls[-1]["goal"]
                        self.assertIn("Structured defects to resolve", last_goal)
                        self.assertIn("Missing docstring", last_goal)
                        self.assertIn("Previous failed attempt diff excerpt", last_goal)

                    att_r = manager.claim("w2", 30.0, roles={"review"})
                    self.assertIsNotNone(att_r)
                    cand = manager.role_input(att_r)
                    await review_git_candidate(manager, att_r, cand, stop, 30.0, None, {}, 2, router=router)

            with fixture_runner():
                asyncio.run(run_steps())
            summary = manager.summary(task["id"])
            self.assertEqual(summary["status"], "BLOCKED")
            self.assertEqual(summary["review_round"], 3)  # Blocked early before review_limit=4!
            self.assertIn("did not converge", summary["blocked_reason"])
            self.assertEqual(summary["failure_diagnosis"]["layer"], "loop")

    def test_parallel_selective_branch_invalidation_preserves_intact_branch(self):
        with TemporaryDirectory(prefix="pa-selective-") as temp:
            root = Path(temp)
            repo = root / "repo"
            _init_repo(repo, {
                "src/mod_a.py": b"def a():\n    return 0\n",
                "src/mod_b.py": b"def b():\n    return 0\n",
                "test_mods.py": (
                    b"import unittest\nfrom src.mod_a import a\nfrom src.mod_b import b\n"
                    b"class T(unittest.TestCase):\n"
                    b"    def test_ab(self):\n"
                    b"        self.assertEqual(a(), 10)\n"
                    b"        self.assertEqual(b(), 20)\n"
                ),
            })
            manager = TaskManager(root / "pa.sqlite3", review_limit=3)
            manager.migrate()
            proj = manager.register_project("parallel-demo", repo)
            manager.set_project_config(
                proj["id"], base_ref="refs/heads/main",
                test_command=[sys.executable, "-B", "-m", "unittest", "-v"],
                allowed_paths=["./"], regression_runtime="windows",
            )
            plan = validate_and_order_plan(
                proj["id"],
                CustomPlanInput.model_validate({
                    "project_id": proj["id"],
                    "template": "multi_step",
                    "target_files": ["src/mod_a.py", "src/mod_b.py"],
                    "nodes": [
                        {"id": "coding_part_1", "role": "Coding", "depends_on": [], "input": "src/mod_a.py", "artifact": "cand_a", "acceptance": "a() -> 10", "target_files": ["src/mod_a.py"]},
                        {"id": "coding_part_2", "role": "Coding", "depends_on": [], "input": "src/mod_b.py", "artifact": "cand_b", "acceptance": "b() -> 20", "target_files": ["src/mod_b.py"]},
                        {"id": "coding_merge", "role": "Coding", "merge_candidates": True, "depends_on": ["coding_part_1", "coding_part_2"], "input": "merge", "artifact": "merged", "acceptance": "merge & test"},
                        {"id": "review_final", "role": "Review", "depends_on": ["coding_merge"], "input": "merged", "artifact": "rev", "acceptance": "review"},
                    ],
                }),
                allowed_paths=["src/mod_a.py", "src/mod_b.py", "test_mods.py"],
            )
            task, _ = manager.submit(proj["id"], "k-par-sel", "Parallel selective retry", "Update mod_a and mod_b", plan=plan)

            def coding_handler(target_files, goal, call_num):
                if target_files == ["src/mod_a.py"]:
                    if "Add docstring to a()" in goal:
                        return {"src/mod_a.py": b'"""Fixed a."""\ndef a():\n    return 10\n'}
                    return {"src/mod_a.py": b"def a():\n    return 10\n"}
                return {"src/mod_b.py": b'"""Clean b."""\ndef b():\n    return 20\n'}

            coding_adp = _ScriptedCodingAdapter("win-codex", coding_handler)
            review_adp = _ScriptedReviewAdapter("win-claude-code", [
                # Round 1: Defect ONLY in src/mod_a.py -> should preserve coding_part_2!
                {
                    "verdict": "revise",
                    "reason": "mod_a needs a docstring",
                    "defects": [
                        {"id": "doc-a", "severity": "major", "file": "src/mod_a.py", "summary": "Missing module docstring", "fix_hint": "Add docstring to a()"},
                    ],
                },
                # Round 2: Pass!
                {"verdict": "pass", "reason": "Both mod_a and mod_b look clean", "defects": []},
            ])
            router = AgentRouter(
                [coding_adp],
                review_adapters={"win-claude-code": review_adp},
                policy=RoutePolicy(coding_order=("win-codex",), review_order=("win-claude-code",)),
            )

            async def drive_to_approval():
                stop = asyncio.Event()
                for _ in range(15):
                    cur = manager.get_task(task["id"])
                    if cur["status"] in ("WAITING_APPROVAL", "BLOCKED", "FAILED", "SUCCEEDED"):
                        return cur
                    att = manager.claim("w1", 30.0)
                    self.assertIsNotNone(att)
                    if att.role == "coding":
                        await finish_repo_coding(
                            manager, att, stop, 30.0, (router, None, None, None),
                            windows_trusted_direct=True,
                        )
                    elif att.role == "review":
                        cand = manager.role_input(att)
                        await review_git_candidate(manager, att, cand, stop, 30.0, None, {}, 2, router=router)
                raise AssertionError("Task did not settle")

            with fixture_runner():
                final_task = asyncio.run(drive_to_approval())
            self.assertEqual(final_task["status"], "WAITING_APPROVAL")
            summary = manager.summary(task["id"])
            nodes_by_id = {n["node_id"]: n for n in summary["nodes"]}

            # Selective invalidation verified: coding_part_1 ran TWICE, coding_part_2 ran ONCE (preserved)!
            self.assertEqual(len(nodes_by_id["coding_part_1"]["attempts"]), 2)
            self.assertEqual(len(nodes_by_id["coding_part_2"]["attempts"]), 1)
            self.assertEqual(len(nodes_by_id["coding_merge"]["attempts"]), 2)
            self.assertEqual(summary["latest_revision"]["preserved_nodes"], ["coding_part_2"])
            self.assertEqual(summary["latest_revision"]["rerun_nodes"], ["coding_part_1", "coding_merge", "review_final"])

            # Verify human return with explicit rerun_nodes also preserves intact branch!
            appr_id = summary["final_approval_id"]
            manager.decide_approval(
                task["id"], appr_id, "return", "Please tweak mod_b only",
                rerun_nodes=["coding_part_2"],
            )
            after_ret = manager.summary(task["id"])
            ret_nodes = {n["node_id"]: n for n in after_ret["nodes"]}
            self.assertEqual(ret_nodes["coding_part_1"]["status"], "SUCCEEDED")
            self.assertEqual(ret_nodes["coding_part_2"]["status"], "PENDING")
            self.assertEqual(after_ret["latest_revision"]["preserved_nodes"], ["coding_part_1"])

    def test_analyze_endpoint_includes_explicit_task_contract(self):
        with TemporaryDirectory(prefix="pa-contract-") as temp:
            root = Path(temp)
            repo = root / "repo"
            _init_repo(repo, {
                "csv_import.py": b"def import_csv():\n    return []\n",
                "test_csv_import.py": b"import unittest\n",
            })
            env = {
                "PA_DB_PATH": str(root / "pa.sqlite3"),
                "PA_SESSION_TOKEN": "",
                "PA_WIN_TRUSTED_DIRECT": "0",
                "PA_REVIEW_LIMIT": "3",
            }
            with patch.dict(os.environ, env, clear=False):
                app = create_app()
                with TestClient(app, base_url="http://127.0.0.1:8000") as client:
                    pid = client.post("/projects", json={"name": "demo", "path": str(repo)}).json()["id"]
                    res = client.post("/plans/analyze", json={
                        "project_id": pid,
                        "goal": "修复 csv_import.py 空行 bug",
                        "use_model": False,
                    })
                    self.assertEqual(res.status_code, 200, res.text)
                    data = res.json()
                    contract = data["contract"]
                    self.assertEqual(contract["allowed_scope"], ["csv_import.py"])
                    self.assertEqual(contract["max_review_rounds"], 3)
                    self.assertTrue(len(contract["forbidden"]) >= 2)
                    self.assertTrue(contract["verification_command"])

                    ro = client.post("/plans/analyze", json={
                        "project_id": pid,
                        "goal": "分析 csv_import.py 的实现逻辑，不要修改代码",
                        "use_model": False,
                    }).json()
                    self.assertEqual(ro["preset"], "research_only")
                    self.assertEqual(ro["contract"]["max_review_rounds"], 0)

    def test_format_handoff_context_includes_contract_defects_and_prev_diff(self):
        text = _format_handoff_context(
            {
                "authorized_write_scope": ["csv_import.py"],
                "acceptance": "Skip blank lines",
                "upstream_artifacts": [],
                "prior_revision": {
                    "source": "review_revise",
                    "reason": "Fix empty row handling",
                    "defects": [
                        {"id": "d1", "severity": "blocker", "file": "csv_import.py", "summary": "Empty row kept", "fix_hint": "Filter if row"},
                    ],
                    "missing_evidence": [],
                    "rerun_nodes": ["coding_part_1"],
                    "preserved_nodes": ["coding_part_2"],
                    "previous_diff_excerpt": "--- a/csv_import.py\n+++ b/csv_import.py\n-return list(reader)\n+return list(reader)\n",
                    "previous_test_excerpt": "baseline_exit=1, candidate_exit=1\nFAIL: test_skips_empty_line",
                },
            },
            memory_allowed=True,
        )
        self.assertIn("Task contract (host-enforced):", text)
        self.assertIn("Structured defects to resolve", text)
        self.assertIn("Filter if row", text)
        self.assertIn("Preserved intact branches", text)
        self.assertIn("Previous failing test excerpt", text)
        self.assertIn("Previous failed attempt diff excerpt", text)


if __name__ == "__main__":
    unittest.main()
