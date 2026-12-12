"""No successful sign-off with an empty, skipped or misconfigured test suite."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from core.plan_preflight import _npm_problem
from core.regression_evidence import regression_problem
from scripts.run_agent_eval import _init_repo
from core.repo_execution import RepoTestResult, _validate_discovery, collect_repo_evidence

PYTHON = ["python", "-B", "-m", "unittest", "-v"]
PYTEST = ["python", "-m", "pytest", "-q"]
NODE = ["node", "--test"]


def validate(command, output, code=0, *, require=False):
    return _validate_discovery(RepoTestResult(code, output.encode()), command, baseline=require, required=require)


class RegressionEvidenceTests(unittest.TestCase):
    def test_setup_failures_are_not_baseline_reproductions(self):
        for command, output, code in [
            (["npm", "test"], 'npm error Missing script: "test"', 1),
            (["npm.cmd", "run", "build"], 'npm ERR! Missing script: "build"', 1),
            (["npm", "test"], "npm error code ENOENT\nnpm error Could not read package.json", 254),
            (["npm", "test"], "sh: 1: vitest: not found", 1),
            (["npm", "test"], "'jest' is not recognized as an internal or external command", 1),
            (PYTEST, "ERROR collecting tests/test_calc.py\n1 error in 0.02s", 2),
            (PYTHON, "ERROR: setUpClass (test_calc.T)\nRan 0 tests in 0.002s", 1),
        ]:
            with self.subTest(output=output), self.assertRaises(ValueError):
                validate(command, output, code, require=True)

    def test_all_skipped_and_missing_summaries_do_not_pass(self):
        for command, output in [
            (PYTHON, "Ran 1 test in 0.01s\r\n\r\nOK (skipped=1)\r\n"),
            (PYTEST, "\x1b[33m2 skipped, 1 deselected in 0.05s\x1b[0m"),
            (NODE, "ℹ tests 3\nℹ skipped 2\nℹ todo 1\nℹ duration_ms 1"),
            (NODE, "# tests 1\n# pass 0\n# skipped 1\n# todo 0"),
            (["npm", "test"], "Tests:       3 skipped, 3 total"),
            (["npm", "test"], "      Tests  2 skipped (2)"),
            (PYTHON, "OK"),
            (PYTEST, ""),
            (NODE, "TAP version 13\n"),
        ]:
            with self.subTest(output=output), self.assertRaises(ValueError):
                validate(command, output)

    def test_mixed_suites_report_executed_counts_and_case_failures(self):
        for command, output in [
            (PYTHON, "Ran 3 tests in 0.01s\nOK (skipped=1)"),
            (PYTEST, "===== 2 passed, 1 skipped, 2 deselected in 1.02s ====="),
            (NODE, "# tests 3\n# pass 2\n# skipped 1\n# todo 0"),
            (["npm", "test"], "Tests:       1 skipped, 2 passed, 3 total"),
            (["npm", "test"], "      Tests  2 passed | 1 skipped (3)"),
        ]:
            with self.subTest(output=output):
                report = validate(command, output)
                self.assertEqual((report["tests"], report["skipped"], report["executed"]), (3, 1, 2))
        for command, output in [
            (PYTEST, "FAILED tests/test_a.py::test_sum - AssertionError\n1 failed in 0.1s"),
            (NODE, "not ok 1 - test_sum\n# tests 1\n# fail 1\n# skipped 0"),
        ]:
            report = validate(command, output, 1, require=True)
            self.assertIn("test_sum", report["failed_cases"][0])

    def test_build_and_custom_checks_do_not_require_test_counts(self):
        self.assertIsNone(validate(["npm", "run", "build"], "built in 1s")["tests"])
        self.assertIsNone(validate(["verify.cmd"], "bad result", 1, require=True)["executed"])

    def test_contradictory_success_exit_is_blocked(self):
        for command, output in [(PYTHON, "Ran 1 test\nFAILED (failures=1)"),
                                (PYTEST, "1 failed in 0.1s"), (NODE, "# tests 2\n# fail 1")]:
            with self.assertRaises(ValueError):
                validate(command, output)

    def test_a_different_pass_does_not_cover_skipped_failure(self):
        failed = (1, b"FAIL: test_add (suite.Test.test_add)\nRan 2 tests\nFAILED (failures=1)")
        bypass = (0, b"test_add (suite.Test.test_add) ... skipped 'offline'\nRan 2 tests\nOK (skipped=1)")
        with patch("core.windows_regression.run_windows_trusted_test_revision", side_effect=[failed, bypass]):
            with self.assertRaisesRegex(ValueError, "跳过了基线失败用例"):
                collect_repo_evidence(repo=None, store=None, base="base", candidate="new", allowed_paths=[],
                                      test_command=PYTHON, require_failing_baseline=True, windows_trusted_direct=True)

    def test_invalid_primary_aborts_before_running_candidate(self):
        with patch("core.windows_regression.run_windows_trusted_test_revision",
                   return_value=(1, b'npm error Missing script: "test"')) as runner:
            with self.assertRaisesRegex(ValueError, "npm test"):
                collect_repo_evidence(repo=None, store=None, base="base", candidate="new", allowed_paths=[],
                                      test_command=["npm", "test"], require_failing_baseline=True,
                                      windows_trusted_direct=True)
            self.assertEqual(runner.call_count, 1)

    def test_successful_primary_cannot_mask_skipped_additional_test(self):
        with patch("core.windows_regression.run_windows_trusted_test_revision",
                   side_effect=[(0, b"build ok"), (0, b"build ok"), (0, b"Ran 1 test\nOK"),
                                (0, b"Ran 1 test\nOK (skipped=1)")]):
            with self.assertRaisesRegex(ValueError, "全部跳过"):
                collect_repo_evidence(repo=None, store=None, base="base", candidate="new", allowed_paths=[],
                                      test_command=["npm", "run", "build"], additional_tests=[PYTHON],
                                      windows_trusted_direct=True)


    def test_npm_preflight_checks_pinned_manifest_and_read_grant(self):
        with TemporaryDirectory() as temp:
            repo = Path(temp) / "repo"
            path = "frontend/package.json"
            base = _init_repo(repo, {path: b'{"scripts":{"build":"vite build"}}'})
            (repo / path).write_text('{"scripts":{"test":"jest"}}')
            command = ["npm", "--prefix", "frontend", "run", "build"]
            self.assertIsNone(_npm_problem(repo, base, [path], command))
            self.assertIn("未定义", _npm_problem(repo, base, [path], ["npm", "--prefix=frontend", "test"]))
            with patch("core.plan_preflight.read_source_files") as read:
                self.assertIn("授权", _npm_problem(repo, base, [], command))
                read.assert_not_called()

    def test_review_cannot_accept_discrepant_or_skipped_evidence(self):
        passed = {"exit": 0, "status": "exited", "tests": 1, "executed": 1}
        run = {"baseline": passed, "candidate": passed}
        evidence = {"command": "build", "baseline_exit": 0, "candidate_exit": 0, "test_summary": run}
        self.assertIsNone(regression_problem(evidence, False, []))
        for invalid in ({"tests": 0}, {"executed": 0}, {"reported_failure": True}, {"status": "timeout"}):
            changed = {**run, "candidate": {**passed, **invalid}}
            self.assertTrue(regression_problem({**evidence, "test_summary": changed}, False, []))
        evidence["test_summary"] = {"runs": [dict(run, command="build"), dict(run, command="test")]}
        self.assertIsNone(regression_problem(evidence, False, [["test"]], ["build"]))
        self.assertTrue(regression_problem(evidence, False, [["test"]], ["other"]))
