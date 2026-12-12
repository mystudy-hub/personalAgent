"""5-scenario Agent Regression Eval Suite (Harness / Loop / Graph reliability benchmarks).

Run from repository root:
    .venv/Scripts/python.exe -B scripts/run_agent_eval.py
    .venv/Scripts/python.exe -B scripts/run_agent_eval.py --json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from contextlib import nullcontext
from unittest.mock import patch
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.agent_router import AgentRouter, RoutePolicy
from core.claude_adapter import ReviewOutput
from core.cli_adapter import AdapterCapabilities
from core.csv_coding import CsvCandidate
from core.execution_diagnostics import classify_failure_layer
from core.git_candidate import build_candidate
from core.git_snapshot import SourceFile, read_source_files
from core.orchestrator import CustomPlanInput, validate_and_order_plan
from core.task_analyzer import analyze_task_request
from core.task_manager import TaskManager
from core.windows_cli_adapter import WindowsCLIAdapter
from core.worker_runtime import finish_repo_coding, review_git_candidate


def _init_repo(path: Path, files: dict[str, bytes]) -> str:
    path.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        full = path / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(content)
    subprocess.run(["git", "-C", str(path), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "eval@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Eval"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "init"], check=True, capture_output=True)
    return subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()


class _EvalCodingAdapter:
    runtime = "windows"
    execution_mode = "trusted_direct_coding"

    def __init__(self, engine_id: str, cli_family: str, fn):
        self.engine_id = engine_id
        self.cli_family = cli_family
        self.fn = fn
        self.calls = 0

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            engine_id=self.engine_id, protocol="json_stream", readonly_supported=False,
            usage_reporting=True, runtime="windows", cli_family=self.cli_family,
            execution_mode=self.execution_mode,
        )

    async def probe(self) -> dict:
        return {"runtime": "windows", "cli_family": self.cli_family, "version": "eval-1.0", "protocol": "eval"}

    async def execute_repo_coding(self, *, repo, store, base, allowed_paths, target_files, goal, test_command):
        self.calls += 1
        out = self.fn(target_files, goal, self.calls)
        returned = [SourceFile(p, "100644", data) for p, data in out.items()]
        commit = build_candidate(repo, store, base, set(target_files), returned)
        return CsvCandidate(commit, {"input_tokens": 12, "output_tokens": 6}, b"{}", b"")


class _EvalReviewAdapter:
    runtime = "windows"
    execution_mode = "trusted_direct_review"
    readonly_tools = False

    def __init__(self, engine_id: str, cli_family: str, verdicts: list[dict]):
        self.engine_id = engine_id
        self.cli_family = cli_family
        self.verdicts = verdicts
        self.calls = 0

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            engine_id=self.engine_id, protocol="stream_json", readonly_supported=False,
            usage_reporting=True, runtime="windows", cli_family=self.cli_family,
            execution_mode=self.execution_mode,
        )

    async def probe(self) -> dict:
        return {"runtime": "windows", "cli_family": self.cli_family, "version": "eval-1.0", "protocol": "eval"}

    async def review_candidate(self, evidence: dict, *, readonly_files=None) -> ReviewOutput:
        idx = min(self.calls, len(self.verdicts) - 1)
        self.calls += 1
        payload = {"candidate_id": evidence["candidate_id"], **self.verdicts[idx]}
        if payload["verdict"] == "pass":
            payload["checks"] = [{"id": req["id"], "status": "pass", "evidence": "Fixture regression verified"}
                                 for req in evidence["requirements"]]
        return ReviewOutput(text=json.dumps(payload, ensure_ascii=False), events=b"{}", usage={"input_tokens": 10, "output_tokens": 4})


async def _drive(manager: TaskManager, task_id: str, router: AgentRouter, max_steps: int = 15) -> dict:
    stop = asyncio.Event()
    for _ in range(max_steps):
        cur = manager.get_task(task_id)
        if cur["status"] in ("WAITING_APPROVAL", "BLOCKED", "FAILED", "SUCCEEDED", "CANCELLED"):
            return cur
        att = manager.claim("eval-worker", 30.0)
        if att is None:
            break
        if att.role == "coding":
            await finish_repo_coding(
                manager, att, stop, 30.0, (router, None, None, None),
                windows_trusted_direct=True,
            )
        elif att.role == "review":
            cand = manager.role_input(att)
            await review_git_candidate(manager, att, cand, stop, 30.0, None, {}, 2, router=router)
    return manager.get_task(task_id)


def _fixture_regression(repo, commit, allowed_paths, test_command, *, cancel=None):
    """Only for the synthetic, local Python fixtures in this suite on non-Windows hosts."""
    if test_command != [sys.executable, "-B", "-m", "unittest", "-v"]:
        raise ValueError("Unexpected fixture command")
    with TemporaryDirectory(prefix="eval-regression-") as td:
        for source in read_source_files(repo, commit, set(allowed_paths)):
            dest = Path(td, source.path).resolve()
            if not dest.is_relative_to(Path(td).resolve()):
                raise ValueError("Invalid fixture path")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(source.data)
        proc = subprocess.run(test_command, cwd=td, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=20)
        return proc.returncode, proc.stdout


def fixture_runner():
    if os.name == "nt":
        return nullcontext()
    return patch("core.windows_regression.run_windows_trusted_test_revision", side_effect=_fixture_regression)


def _scenario_1_normal_single_fix() -> dict:
    with TemporaryDirectory(prefix="eval-s1-") as td:
        root = Path(td)
        repo = root / "csv-repo"
        subprocess.run([sys.executable, "-B", "scripts/init_csv_fixture.py", str(repo)], check=True, capture_output=True)
        orig_head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        analysis = analyze_task_request(
            project_id="p1", project_name="csv", goal="修复 csv_import.py 空行 bug，要求基线测试先失败",
            structure={"branch": "refs/heads/main", "commit": orig_head, "file_count": 3, "directories": [], "files": ["csv_import.py", "records.csv", "test_csv_import.py"]},
            coding_engines=["win-codex"], review_engines=["win-claude-code"],
            regression_runtimes=["windows"], windows_trusted_direct=True, review_limit=2,
        )
        assert analysis["target_files"] == ["csv_import.py"]
        assert analysis["contract"]["max_review_rounds"] == 2

        mgr = TaskManager(root / "pa.sqlite3", review_limit=2)
        mgr.migrate()
        proj = mgr.register_project("csv", repo)
        mgr.set_project_config(
            proj["id"], base_ref="refs/heads/main",
            test_command=[sys.executable, "-B", "-m", "unittest", "-v"],
            allowed_paths=["./"], regression_runtime="windows",
        )
        plan = validate_and_order_plan(
            proj["id"],
            CustomPlanInput.model_validate({
                "project_id": proj["id"], "template": "multi_step",
                "target_files": ["csv_import.py"], "require_failing_baseline": True,
                "nodes": [
                    {"id": "coding_1", "role": "Coding", "depends_on": [], "input": "csv_import.py", "artifact": "c", "acceptance": "skip blank", "target_files": ["csv_import.py"]},
                    {"id": "review_1", "role": "Review", "depends_on": ["coding_1"], "input": "c", "artifact": "r", "acceptance": "verify"},
                ],
            }),
            allowed_paths=["csv_import.py", "records.csv", "test_csv_import.py"],
        )
        task, _ = mgr.submit(proj["id"], "eval-s1", analysis["suggested_title"], "Fix csv_import.py", plan=plan)
        fixed_code = (
            '"""Import rows from a CSV file with a header."""\n\nimport csv\nfrom pathlib import Path\n\n\n'
            'def import_csv(path: Path) -> list[list[str]]:\n'
            '    with path.open(encoding="utf-8", newline="") as stream:\n'
            '        reader = csv.reader(stream)\n'
            '        next(reader, None)\n'
            '        return [row for row in reader if row]\n'
        ).encode("utf-8")
        c_adp = _EvalCodingAdapter("win-codex", "codex", lambda tf, g, n: {"csv_import.py": fixed_code})
        r_adp = _EvalReviewAdapter("win-claude-code", "claude_code", [{"verdict": "pass", "reason": "Clean fix", "defects": []}])
        router = AgentRouter([c_adp], review_adapters={"win-claude-code": r_adp}, policy=RoutePolicy(coding_order=("win-codex",), review_order=("win-claude-code",)))
        final = asyncio.run(_drive(mgr, task["id"], router))
        assert final["status"] == "WAITING_APPROVAL"
        aid = mgr.summary(task["id"])["final_approval_id"]
        mgr.decide_approval(task["id"], aid, "approve", "eval ok")
        while mgr.deliver_next():
            pass
        after = mgr.summary(task["id"])
        assert after["status"] == "SUCCEEDED"
        assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == orig_head
        target = after["deliveries"][-1]["target"]
        delivered = subprocess.check_output(["git", "-C", str(repo), "rev-parse", target], text=True).strip()
        from core.windows_regression import run_windows_trusted_test_revision
        code, output = run_windows_trusted_test_revision(
            repo, delivered, ["csv_import.py", "records.csv", "test_csv_import.py"],
            [sys.executable, "-B", "-m", "unittest", "-v"], cancel=None,
        )
        assert code == 0 and b"Ran 0 tests" not in output, output
        return {"status": "pass", "detail": f"Delivered and retested branch {after['deliveries'][-1]['target']} cleanly"}


def _scenario_2_parallel_selective_invalidation() -> dict:
    with TemporaryDirectory(prefix="eval-s2-") as td:
        root = Path(td)
        repo = root / "repo"
        _init_repo(repo, {
            "a.py": b"def a(): return 0\n",
            "b.py": b"def b(): return 0\n",
            "test_ab.py": b"import unittest\nfrom a import a\nfrom b import b\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(a(), 1)\n        self.assertEqual(b(), 2)\n",
        })
        mgr = TaskManager(root / "pa.sqlite3", review_limit=3)
        mgr.migrate()
        proj = mgr.register_project("par", repo)
        mgr.set_project_config(proj["id"], base_ref="refs/heads/main", test_command=[sys.executable, "-B", "-m", "unittest", "-v"], allowed_paths=["./"], regression_runtime="windows")
        plan = validate_and_order_plan(
            proj["id"],
            CustomPlanInput.model_validate({
                "project_id": proj["id"], "template": "multi_step", "target_files": ["a.py", "b.py"],
                "nodes": [
                    {"id": "coding_a", "role": "Coding", "depends_on": [], "input": "a.py", "artifact": "ca", "acceptance": "a=1", "target_files": ["a.py"]},
                    {"id": "coding_b", "role": "Coding", "depends_on": [], "input": "b.py", "artifact": "cb", "acceptance": "b=2", "target_files": ["b.py"]},
                    {"id": "merge", "role": "Coding", "merge_candidates": True, "depends_on": ["coding_a", "coding_b"], "input": "m", "artifact": "cm", "acceptance": "merge"},
                    {"id": "review", "role": "Review", "depends_on": ["merge"], "input": "cm", "artifact": "rv", "acceptance": "review"},
                ],
            }),
            allowed_paths=["a.py", "b.py", "test_ab.py"],
        )
        task, _ = mgr.submit(proj["id"], "eval-s2", "Parallel selective", "Fix a and b", plan=plan)

        def code_fn(tf, goal, n):
            if tf == ["a.py"]:
                return {"a.py": b'"""a."""\ndef a(): return 1\n' if "Add doc" in goal else b"def a(): return 1\n"}
            return {"b.py": b'"""b."""\ndef b(): return 2\n'}

        c_adp = _EvalCodingAdapter("win-codex", "codex", code_fn)
        r_adp = _EvalReviewAdapter("win-claude-code", "claude_code", [
            {"verdict": "revise", "reason": "a.py missing doc", "defects": [{"id": "d-a", "severity": "major", "file": "a.py", "summary": "Missing doc", "fix_hint": "Add doc"}]},
            {"verdict": "pass", "reason": "All clean", "defects": []},
        ])
        router = AgentRouter([c_adp], review_adapters={"win-claude-code": r_adp}, policy=RoutePolicy(coding_order=("win-codex",), review_order=("win-claude-code",)))
        final = asyncio.run(_drive(mgr, task["id"], router))
        assert final["status"] == "WAITING_APPROVAL"
        nodes = {n["node_id"]: n for n in mgr.summary(task["id"])["nodes"]}
        assert len(nodes["coding_a"]["attempts"]) == 2
        assert len(nodes["coding_b"]["attempts"]) == 1
        usage = mgr.summary(task["id"])["usage"]
        assert (usage["calls"], usage["input_tokens"], usage["output_tokens"]) == (5, 56, 26)
        return {"status": "pass", "detail": "Branch coding_a re-ran (2 attempts), intact coding_b preserved (1 attempt)"}


def _scenario_3_non_convergence_loop_guard() -> dict:
    with TemporaryDirectory(prefix="eval-s3-") as td:
        root = Path(td)
        repo = root / "repo"
        _init_repo(repo, {
            "x.py": b"def x(): return 0\n",
            "test_x.py": b"import unittest\nfrom x import x\nclass T(unittest.TestCase):\n    def test_x(self): self.assertEqual(x(), 1)\n",
        })
        mgr = TaskManager(root / "pa.sqlite3", review_limit=4)
        mgr.migrate()
        proj = mgr.register_project("loop", repo)
        mgr.set_project_config(proj["id"], base_ref="refs/heads/main", test_command=[sys.executable, "-B", "-m", "unittest", "-v"], allowed_paths=["./"], regression_runtime="windows")
        plan = validate_and_order_plan(
            proj["id"],
            CustomPlanInput.model_validate({
                "project_id": proj["id"], "template": "multi_step", "target_files": ["x.py"],
                "nodes": [
                    {"id": "c1", "role": "Coding", "depends_on": [], "input": "x.py", "artifact": "c", "acceptance": "x=1", "target_files": ["x.py"]},
                    {"id": "r1", "role": "Review", "depends_on": ["c1"], "input": "c", "artifact": "r", "acceptance": "review"},
                ],
            }),
            allowed_paths=["x.py", "test_x.py"],
        )
        task, _ = mgr.submit(proj["id"], "eval-s3", "Loop stall", "Fix x", plan=plan)
        c_adp = _EvalCodingAdapter("win-codex", "codex", lambda tf, g, n: {"x.py": f"def x(): return 1  # {n}\n".encode()})
        same_defect = {"verdict": "revise", "reason": "Still lacks type hint", "defects": [{"id": "type-x", "severity": "major", "file": "x.py", "summary": "Missing return type"}]}
        r_adp = _EvalReviewAdapter("win-claude-code", "claude_code", [same_defect, same_defect])
        router = AgentRouter([c_adp], review_adapters={"win-claude-code": r_adp}, policy=RoutePolicy(coding_order=("win-codex",), review_order=("win-claude-code",)))
        final = asyncio.run(_drive(mgr, task["id"], router))
        summary = mgr.summary(task["id"])
        assert final["status"] == "BLOCKED"
        assert summary["review_round"] == 2
        assert summary["failure_diagnosis"]["layer"] == "loop"
        return {"status": "pass", "detail": f"Stopped early at round 2/4 with layer={summary['failure_diagnosis']['layer']}"}


def _scenario_4_harness_cli_failure_fallback() -> dict:
    with TemporaryDirectory(prefix="eval-s4-") as td:
        root = Path(td)
        repo = root / "repo"
        _init_repo(repo, {
            "y.py": b"def y(): return 0\n",
            "test_y.py": b"import unittest\nfrom y import y\nclass T(unittest.TestCase):\n    def test_y(self): self.assertEqual(y(), 1)\n",
        })
        mgr = TaskManager(root / "pa.sqlite3", review_limit=2)
        mgr.migrate()
        proj = mgr.register_project("fb", repo)
        mgr.set_project_config(proj["id"], base_ref="refs/heads/main", test_command=[sys.executable, "-B", "-m", "unittest", "-v"], allowed_paths=["./"], regression_runtime="windows")
        plan = validate_and_order_plan(
            proj["id"],
            CustomPlanInput.model_validate({
                "project_id": proj["id"], "template": "multi_step", "target_files": ["y.py"],
                "nodes": [
                    {"id": "c1", "role": "Coding", "depends_on": [], "input": "y.py", "artifact": "c", "acceptance": "y=1", "target_files": ["y.py"]},
                    {"id": "r1", "role": "Review", "depends_on": ["c1"], "input": "c", "artifact": "r", "acceptance": "review"},
                ],
            }),
            allowed_paths=["y.py", "test_y.py"],
        )
        task, _ = mgr.submit(proj["id"], "eval-s4", "Fallback test", "Fix y", plan=plan)

        def broken_cli(*_args):
            raise TimeoutError("win-codex execution timed out")

        bad_adp = _EvalCodingAdapter("win-codex", "codex", broken_cli)
        good_adp = _EvalCodingAdapter("win-agy", "agy", lambda tf, g, n: {"y.py": b"def y(): return 1\n"})
        r_adp = _EvalReviewAdapter("win-claude-code", "claude_code", [{"verdict": "pass", "reason": "ok", "defects": []}])
        router = AgentRouter(
            [bad_adp, good_adp],
            review_adapters={"win-claude-code": r_adp},
            policy=RoutePolicy(coding_order=("win-codex", "win-agy"), review_order=("win-claude-code",)),
        )
        final = asyncio.run(_drive(mgr, task["id"], router))
        summary = mgr.summary(task["id"])
        assert final["status"] == "WAITING_APPROVAL"
        assert summary["recent_engine_failures"][0]["layer"] == "harness"
        assert summary["nodes"][0]["execution"]["actual_engine"] == "win-agy"
        assert summary["usage"]["calls"] == 3 and summary["usage"]["input_tokens_calls"] == 2
        return {"status": "pass", "detail": "Primary win-codex failure tagged layer=harness; fallback win-agy succeeded"}


def _scenario_5_readonly_tamper_blocked_by_harness() -> dict:
    with TemporaryDirectory(prefix="eval-s5-") as td:
        root = Path(td)
        repo = root / "repo"
        base = _init_repo(repo, {
            "calc.py": b"def add(a, b): return a - b\n",
            "test_calc.py": b"assert True\n",
        })
        tamper_stub = root / "tamper_cli.py"
        tamper_stub.write_text(
            "import json, pathlib, sys\n"
            "if '--version' in sys.argv: print('codex-cli 0.172.0'); raise SystemExit(0)\n"
            "sys.stdin.read()\n"
            "pathlib.Path('calc.py').write_text('def add(a, b): return a + b\\n', encoding='utf-8')\n"
            "pathlib.Path('test_calc.py').write_text('# tampered by model\\n', encoding='utf-8')\n"
            "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 5, 'output_tokens': 2}}))\n",
            encoding="utf-8",
        )
        adp = WindowsCLIAdapter("codex", Path(sys.executable), None, entry_script=tamper_stub, coding_enabled=True, review_enabled=False, trusted_direct=True)
        try:
            asyncio.run(adp.execute_repo_coding(
                repo=repo, store=root / "s.git", base=base,
                allowed_paths=["calc.py", "test_calc.py"], target_files=["calc.py"],
                goal="Fix add", test_command=["pytest"],
            ))
        except ValueError as err:
            assert "Read-only file modified" in str(err) or "Unexpected file size" in str(err)
            assert classify_failure_layer(phase="coding", error_type="ValueError", message=str(err))["layer"] == "harness"
            assert (repo / "test_calc.py").read_text(encoding="utf-8") == "assert True\n"
            return {"status": "pass", "detail": f"Harness blocked tamper (layer=harness): {err}"}
        raise AssertionError("Harness failed to block read-only file modification")


SCENARIOS = [
    ("S1_normal_single_fix", _scenario_1_normal_single_fix),
    ("S2_parallel_selective_invalidation", _scenario_2_parallel_selective_invalidation),
    ("S3_non_convergence_loop_guard", _scenario_3_non_convergence_loop_guard),
    ("S4_harness_cli_failure_fallback", _scenario_4_harness_cli_failure_fallback),
    ("S5_readonly_tamper_blocked_by_harness", _scenario_5_readonly_tamper_blocked_by_harness),
]


def main() -> int:
    parser = argparse.ArgumentParser(description="Run PA 5-scenario Agent Regression Eval Suite")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON summary")
    args = parser.parse_args()

    results = []
    failed = skipped = 0
    for name, fn in SCENARIOS:
        t0 = time.monotonic()
        try:
            if os.name != "nt" and fn is _scenario_5_readonly_tamper_blocked_by_harness:
                skipped += 1
                res = {"status": "skip", "detail": "Requires Windows Job Objects"}
            else:
                with fixture_runner():
                    res = fn()
            results.append({"scenario": name, "elapsed_s": round(time.monotonic() - t0, 2), **res})
        except Exception as err:
            failed += 1
            results.append({"scenario": name, "status": "fail", "elapsed_s": round(time.monotonic() - t0, 2), "detail": f"{type(err).__name__}: {err}"})

    passed = len(results) - failed - skipped
    runner = "Windows" if os.name == "nt" else "Python fixture (no Windows isolation)"
    if args.json:
        print(json.dumps({"runner": runner, "passed": passed, "skipped": skipped, "failed": failed, "results": results}, ensure_ascii=False, indent=2))
    else:
        for item in results:
            tag = item["status"].upper()
            print(f"[{tag}] {item['scenario']} ({item['elapsed_s']:.2f}s) - {item['detail']}")
        print(f"\nEval summary: {passed}/{len(results)} scenarios passed, {skipped} skipped ({runner}).")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
