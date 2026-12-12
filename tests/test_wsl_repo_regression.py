import asyncio
import base64
import io
import json
from pathlib import Path
from shutil import copytree
import subprocess
import sys
import tempfile
from threading import Event, Thread
import time
import unittest
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile

from tests.review_fixtures import passing_checks
from core.codex_adapter import CleanupUnconfirmed
from core.csv_coding import CsvCandidate
from core.git_candidate import build_candidate
from core.git_snapshot import SourceFile
from core.orchestrator import RepoChangeParameters, build_plan
from core.repo_execution import (
    RepoTestResult,
    WslRepoAdapter,
    collect_repo_evidence,
)
from core.task_manager import TaskManager
from core.worker_protocol import simulate_role
from core.worker_runtime import finish_repo_coding
from core import wsl_repo_worker


def _init_calc_repo(repo: Path) -> str:
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src/calc.py").write_bytes(b"def add(a, b):\n    return a - b\n")
    (repo / "tests/test_calc.py").write_bytes(
        b"import unittest\nfrom src.calc import add\n"
        b"class T(unittest.TestCase):\n    def test_add(self): self.assertEqual(add(1, 2), 3)\n"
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


class WslRepoWorkerUnitTests(unittest.TestCase):
    def test_run_test_and_probe_enforce_wsl_isolation(self):
        payload = {
            "files": {"a.py": {"mode": "100644", "data": base64.b64encode(b"x = 1\n").decode("ascii")}},
            "test_command": ["python3", "-B", "-m", "unittest"],
        }
        with patch.object(
            wsl_repo_worker, "require_wsl_isolation",
            side_effect=ValueError("dedicated WSL worker cannot run with host drives mounted"),
        ), patch.object(wsl_repo_worker, "supervise_status") as sup:
            with self.assertRaisesRegex(ValueError, "host drives mounted"):
                wsl_repo_worker._run_test(payload)
            with self.assertRaisesRegex(ValueError, "host drives mounted"):
                wsl_repo_worker.main(["--probe"])
            sup.assert_not_called()

    def test_run_test_distinguishes_cancelled_timeout_and_normal_exit(self):
        payload = {
            "files": {"a.py": {"mode": "100644", "data": base64.b64encode(b"x = 1\n").decode("ascii")}},
            "test_command": ["python3", "-B", "-m", "unittest"],
        }
        real_tempdir = tempfile.TemporaryDirectory

        def local_tempdir(*args, **kwargs):
            kwargs.pop("dir", None)
            return real_tempdir(*args, **kwargs)

        with patch.object(wsl_repo_worker, "require_wsl_isolation"), \
             patch.object(wsl_repo_worker, "_limit_fsize"), \
             patch.object(wsl_repo_worker.tempfile, "TemporaryDirectory", side_effect=local_tempdir):
            # 1. Cancelled -> exit 125, empty stdout
            buf = io.StringIO()
            with patch.object(wsl_repo_worker, "supervise_status", return_value=("cancelled", 125)), \
                 patch.object(wsl_repo_worker.sys, "stdout", buf):
                code = wsl_repo_worker._run_test(payload)
            self.assertEqual(code, 125)
            self.assertEqual(buf.getvalue(), "")

            # 2. Timeout -> exit 0, explicit status="timeout", timed_out=True
            def fake_timeout(cmd, timeout, *, stdout, stderr, env):
                stdout.write(b"hanging test")
                return "timeout", 124

            buf = io.StringIO()
            with patch.object(wsl_repo_worker, "supervise_status", side_effect=fake_timeout), \
                 patch.object(wsl_repo_worker.sys, "stdout", buf):
                code = wsl_repo_worker._run_test(payload)
            self.assertEqual(code, 0)
            report = json.loads(buf.getvalue())
            self.assertEqual(report["status"], "timeout")
            self.assertTrue(report["timed_out"])
            self.assertEqual(report["exit"], 124)
            self.assertEqual(base64.b64decode(report["output"]), b"hanging test")

            # 3. Normal assertion failure -> exit 0, status="exited", timed_out=False
            def fake_fail(cmd, timeout, *, stdout, stderr, env):
                stdout.write(b"AssertionError")
                return "exited", 1

            buf = io.StringIO()
            with patch.object(wsl_repo_worker, "supervise_status", side_effect=fake_fail), \
                 patch.object(wsl_repo_worker.sys, "stdout", buf):
                code = wsl_repo_worker._run_test(payload)
            self.assertEqual(code, 0)
            report = json.loads(buf.getvalue())
            self.assertEqual(report["status"], "exited")
            self.assertFalse(report["timed_out"])
            self.assertEqual(report["exit"], 1)
            self.assertEqual(base64.b64decode(report["output"]), b"AssertionError")

    def test_probe_reports_repo_protocol(self):
        buf = io.StringIO()
        fake_uid = getattr(wsl_repo_worker.os, "getuid", None)
        with patch.object(wsl_repo_worker, "require_wsl_isolation"), \
             patch.object(wsl_repo_worker.Path, "is_file", return_value=True), \
             patch.object(wsl_repo_worker.shutil, "which", return_value="/usr/bin/unshare"), \
             patch.object(wsl_repo_worker.sys, "stdout", buf):
            if fake_uid is None:
                with patch.object(wsl_repo_worker.os, "getuid", return_value=1000, create=True):
                    code = wsl_repo_worker.main(["--probe"])
            else:
                with patch.object(wsl_repo_worker.os, "getuid", return_value=1000):
                    code = wsl_repo_worker.main(["--probe"])
        self.assertEqual(code, 0)
        report = json.loads(buf.getvalue())
        self.assertEqual(report, {"uid": 1000, "version": "repo-v1", "protocol": "pa-repo-v1"})


class WslRepoRegressionTransportTests(unittest.TestCase):
    def test_adapter_preserves_8mib_limit_and_reports_early_isolation_exit(self):
        adapter = WslRepoAdapter("fake-distro", "fake-user")
        self.assertEqual(adapter.max_frame_bytes, 8 << 20)
        with self.assertRaisesRegex(ValueError, "exceeds worker frame size"):
            asyncio.run(adapter.run_test(b"x" * ((8 << 20) + 1)))

        # Early exit 1 before reading stdin (simulating require_wsl_isolation failure)
        # must raise RuntimeError, NOT CleanupUnconfirmed.
        adapter.command = (sys.executable, "-I", "-c", "import sys; sys.stderr.write('drvfs'); sys.exit(1)")
        with self.assertRaisesRegex(RuntimeError, "repo worker exited with status 1"):
            asyncio.run(adapter.run_test(b"{}" * 4096, timeout=10.0))

    def test_cancel_during_baseline_terminates_worker_and_skips_candidate(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            base = _init_calc_repo(repo)
            store = root / "cand.git"
            candidate = build_candidate(
                repo, store, base, {"src/calc.py"},
                [SourceFile("src/calc.py", "100644", b"def add(a, b):\n    return a + b\n")],
            )
            calls_log = root / "calls.log"
            started_marker = root / "started"
            worker_script = root / "fake_worker.py"
            worker_script.write_text(
                "import os, pathlib, sys\n"
                f"calls = pathlib.Path({str(calls_log)!r})\n"
                "with calls.open('a', encoding='utf-8') as f:\n"
                "    f.write('call\\n')\n"
                "header = sys.stdin.buffer.read(8)\n"
                "size = int.from_bytes(header, 'big')\n"
                "remaining = size\n"
                "while remaining > 0:\n"
                "    chunk = sys.stdin.buffer.read(remaining)\n"
                "    if not chunk:\n"
                "        sys.exit(125)\n"
                "    remaining -= len(chunk)\n"
                f"pathlib.Path({str(started_marker)!r}).write_text('ready', encoding='utf-8')\n"
                "# Block on control pipe until host closes stdin.\n"
                "sys.stdin.buffer.read(1)\n"
                "sys.exit(125)\n",
                encoding="utf-8",
            )

            class LocalScriptRepoAdapter(WslRepoAdapter):
                def __init__(self, distro: str, user: str, *, expected_version=None):
                    super().__init__(distro, user, expected_version=expected_version)
                    self.command = (sys.executable, "-I", str(worker_script))

            cancel = Event()
            errors: list[BaseException] = []

            def run():
                try:
                    with patch("core.repo_execution.WslRepoAdapter", LocalScriptRepoAdapter):
                        collect_repo_evidence(
                            repo=repo, store=store, base=base, candidate=candidate,
                            allowed_paths=["src/calc.py", "tests/test_calc.py"],
                            test_command=["python3", "-B", "-m", "unittest"],
                            distro="pa-worker", user="paworker", cancel=cancel,
                            require_failing_baseline=True,
                        )
                except BaseException as exc:
                    errors.append(exc)

            t0 = time.monotonic()
            thread = Thread(target=run)
            thread.start()
            deadline = time.monotonic() + 5
            while not started_marker.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(started_marker.exists(), "synthetic baseline worker did not start")
            cancel.set()
            thread.join(timeout=8)
            elapsed = time.monotonic() - t0
            self.assertFalse(thread.is_alive(), "collect_repo_evidence did not stop after cancel")
            self.assertLess(elapsed, 5.0)
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], InterruptedError)
            # Only baseline was ever invoked; candidate was never launched.
            self.assertEqual(calls_log.read_text(encoding="utf-8").splitlines(), ["call"])

    def test_unconfirmed_regression_cleanup_blocks_attempt_instead_of_releasing(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            base = _init_calc_repo(repo)
            store = root / "cand.git"
            candidate = build_candidate(
                repo, store, base, {"src/calc.py"},
                [SourceFile("src/calc.py", "100644", b"def add(a, b):\n    return a + b\n")],
            )
            tm = TaskManager(root / "pa.sqlite3")
            tm.migrate()
            proj = tm.register_project("Calc", repo)
            cfg = tm.set_project_config(
                proj["id"], base_ref="refs/heads/main",
                test_command=["python3", "-B", "-m", "unittest"],
                allowed_paths=["src/calc.py", "tests/test_calc.py"],
            )
            plan = build_plan(
                proj["id"],
                RepoChangeParameters(
                    project_id=proj["id"], template="repo_change",
                    target_files=["src/calc.py"], require_failing_baseline=True,
                ),
                allowed_paths=cfg["allowed_paths"],
            )
            task, _ = tm.submit(proj["id"], "sub-unconfirmed", "Fix add", "Fix add", plan=plan)
            r = tm.claim("worker", 10)
            tm.advance(r, 10, finished=True, result=simulate_role("research", None))
            coding = tm.claim("worker", 10)

            started_marker = root / "started"
            worker_script = root / "bad_cleanup_worker.py"
            worker_script.write_text(
                "import pathlib, sys\n"
                "size = int.from_bytes(sys.stdin.buffer.read(8), 'big')\n"
                "sys.stdin.buffer.read(size)\n"
                f"pathlib.Path({str(started_marker)!r}).write_text('ready', encoding='utf-8')\n"
                "sys.stdin.buffer.read(1)\n"
                "# Exit with unexpected non-0/non-125 status on control pipe closure.\n"
                "sys.exit(2)\n",
                encoding="utf-8",
            )

            class BadCleanupRepoAdapter(WslRepoAdapter):
                def __init__(self, distro: str, user: str, *, expected_version=None):
                    super().__init__(distro, user, expected_version=expected_version)
                    self.command = (sys.executable, "-I", str(worker_script))

            adapter = AsyncMock()
            adapter.engine_id = "codex"

            async def fake_generate(**kwargs):
                copytree(store, kwargs["store"])
                return CsvCandidate(candidate, {"input_tokens": 5}, b"", b"")

            async def drive():
                stop = asyncio.Event()

                async def trigger_cancel():
                    deadline = time.monotonic() + 5
                    while not started_marker.exists() and time.monotonic() < deadline:
                        await asyncio.sleep(0.02)
                    self.assertTrue(started_marker.exists())
                    stop.set()

                canceller = asyncio.create_task(trigger_cancel())
                try:
                    with patch("core.worker_runtime.generate_repo_candidate", side_effect=fake_generate), \
                         patch("core.repo_execution.WslRepoAdapter", BadCleanupRepoAdapter):
                        await finish_repo_coding(
                            tm, coding, stop, 5, (adapter, "pa-worker", "paworker", {}),
                        )
                finally:
                    await canceller

            asyncio.run(drive())
            updated = tm.get_task(task["id"])
            self.assertEqual(updated["status"], "BLOCKED")
            self.assertEqual(updated["blocked_reason"], "WSL process cleanup unconfirmed")


class BaselineTimeoutEvidenceTests(unittest.TestCase):
    def test_collect_repo_evidence_rejects_baseline_timeout_and_reserved_exit_without_running_candidate(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            base = _init_calc_repo(repo)
            store = root / "cand.git"
            candidate = build_candidate(
                repo, store, base, {"src/calc.py"},
                [SourceFile("src/calc.py", "100644", b"def add(a, b):\n    return a + b\n")],
            )
            cases = [
                (RepoTestResult(124, b"timed out", "timeout"), True, "did not complete normally"),
                (RepoTestResult(124, b"timed out", "timeout"), False, "did not complete normally"),
                (RepoTestResult(124, b"legacy timeout", "exited"), True, "reserved supervision status 124"),
                (RepoTestResult(125, b"legacy cancel", "exited"), True, "reserved supervision status 125"),
            ]
            for baseline_res, require_fail, expected_msg in cases:
                with self.subTest(baseline_res=baseline_res, require_fail=require_fail):
                    with patch("core.repo_execution.run_repo_test_revision", return_value=baseline_res) as runner:
                        with self.assertRaisesRegex(ValueError, expected_msg):
                            collect_repo_evidence(
                                repo=repo, store=store, base=base, candidate=candidate,
                                allowed_paths=["src/calc.py", "tests/test_calc.py"],
                                test_command=["python3", "-B", "-m", "unittest"],
                                distro="pa-worker", user="paworker",
                                require_failing_baseline=require_fail,
                            )
                        runner.assert_called_once()

    def test_finish_git_review_downgrades_timeout_and_reserved_baseline_exits(self):
        scenarios = [
            ("explicit_baseline_timeout", dict(baseline_exit=124, candidate_exit=0,
                                               baseline_status="timeout", candidate_status="exited",
                                               require_failing_baseline=True)),
            ("explicit_baseline_timeout_no_req", dict(baseline_exit=124, candidate_exit=0,
                                                      baseline_status="timeout", candidate_status="exited",
                                                      require_failing_baseline=False)),
            ("legacy_baseline_124", dict(baseline_exit=124, candidate_exit=0,
                                         baseline_status="exited", candidate_status="exited",
                                         require_failing_baseline=True)),
            ("candidate_timeout", dict(baseline_exit=1, candidate_exit=0,
                                       baseline_status="exited", candidate_status="timeout",
                                       require_failing_baseline=True)),
        ]
        for name, kwargs in scenarios:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                repo = root / "repo"
                base = _init_calc_repo(repo)
                store = root / "cand.git"
                candidate = build_candidate(
                    repo, store, base, {"src/calc.py"},
                    [SourceFile("src/calc.py", "100644", b"def add(a, b):\n    return a + b\n")],
                )
                tm = TaskManager(root / "pa.sqlite3")
                tm.migrate()
                proj = tm.register_project("Calc", repo)
                cfg = tm.set_project_config(
                    proj["id"], base_ref="refs/heads/main",
                    test_command=["python3", "-B", "-m", "unittest"],
                    allowed_paths=["src/calc.py", "tests/test_calc.py"],
                )
                plan = build_plan(
                    proj["id"],
                    RepoChangeParameters(
                        project_id=proj["id"], template="repo_change",
                        target_files=["src/calc.py"],
                        require_failing_baseline=kwargs["require_failing_baseline"],
                    ),
                    allowed_paths=cfg["allowed_paths"],
                )
                task, _ = tm.submit(proj["id"], f"sub-{name}", "Fix add", "Fix add", plan=plan)
                r = tm.claim("worker", 10)
                tm.advance(r, 10, finished=True, result=simulate_role("research", None))
                coding = tm.claim("worker", 10)
                tm.record_tested_candidate(
                    coding, store=store, base_ref="refs/heads/main", base=base,
                    candidate=candidate, target=f"refs/heads/pa/{task['id']}",
                    executor="codex",
                    baseline_log={"encoding": "base64", "data": ""},
                    candidate_log={"encoding": "base64", "data": ""},
                    **kwargs,
                )
                review = tm.claim("worker", 10)
                approval_id = tm.finish_git_review(
                    review,
                    {"candidate_id": coding.id, "verdict": "pass", "checks": passing_checks(task), "reason": "Looks good"},
                    ttl=3600,
                    review_executor="claude_code",
                )
                self.assertIsNone(approval_id)
                updated = tm.get_task(task["id"])
                self.assertEqual(updated["status"], "READY")
                self.assertEqual(updated["review_round"], 1)
                self.assertEqual(tm.summary(task["id"])["deliveries"], [])

    def test_worker_zipapp_build_includes_hardened_repo_worker(self):
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp) / "worker.pyz"
            subprocess.run(
                [sys.executable, "-B", "scripts/build_m3_worker.py", str(archive)],
                check=True, capture_output=True,
            )
            with ZipFile(archive) as zf:
                names = set(zf.namelist())
                self.assertIn("core/wsl_repo_worker.py", names)
                self.assertIn("core/wsl_supervisor.py", names)
                self.assertIn("core/wsl_claude_worker.py", names)
                self.assertIn("__main__.py", names)
                repo_src = zf.read("core/wsl_repo_worker.py").decode("utf-8").replace("\r\n", "\n")
                self.assertIn("require_wsl_isolation()", repo_src)
                self.assertIn("supervise_status(", repo_src)
                self.assertIn('"--",\n            *test_command', repo_src)

    def test_run_test_separates_bwrap_options_and_rejects_flag_executable(self):
        captured_cmd: list[list[str]] = []
        real_tempdir = tempfile.TemporaryDirectory

        def local_tempdir(*args, **kwargs):
            kwargs.pop("dir", None)
            return real_tempdir(*args, **kwargs)

        def capture_sup(cmd, timeout, *, stdout, stderr, env):
            captured_cmd.append(list(cmd))
            return "exited", 0

        good_payload = {
            "files": {"a.py": {"mode": "100644", "data": base64.b64encode(b"x = 1\n").decode("ascii")}},
            "test_command": ["python3", "-B", "-m", "unittest"],
        }
        buf = io.StringIO()
        with patch.object(wsl_repo_worker, "require_wsl_isolation"), \
             patch.object(wsl_repo_worker, "_limit_fsize"), \
             patch.object(wsl_repo_worker.tempfile, "TemporaryDirectory", side_effect=local_tempdir), \
             patch.object(wsl_repo_worker, "supervise_status", side_effect=capture_sup), \
             patch.object(wsl_repo_worker.sys, "stdout", buf):
            self.assertEqual(wsl_repo_worker._run_test(good_payload), 0)
        self.assertEqual(len(captured_cmd), 1)
        cmd = captured_cmd[0]
        sep_idx = cmd.index("--")
        self.assertEqual(cmd[sep_idx + 1:], ["python3", "-B", "-m", "unittest"])

        bad_payload = {
            "files": {"a.py": {"mode": "100644", "data": base64.b64encode(b"x = 1\n").decode("ascii")}},
            "test_command": ["--ro-bind", "/etc", "/mnt", "/usr/bin/cat", "/mnt/hostname"],
        }
        with patch.object(wsl_repo_worker, "require_wsl_isolation"), \
             patch.object(wsl_repo_worker, "supervise_status") as sup:
            with self.assertRaisesRegex(ValueError, "invalid test_command"):
                wsl_repo_worker._run_test(bad_payload)
            sup.assert_not_called()

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            _init_calc_repo(repo)
            tm = TaskManager(root / "pa.sqlite3")
            tm.migrate()
            proj = tm.register_project("Calc", repo)
            with self.assertRaisesRegex(ValueError, "must not start with '-'"):
                tm.set_project_config(
                    proj["id"], base_ref="refs/heads/main",
                    test_command=["--ro-bind", "/etc", "/mnt", "cat"],
                    allowed_paths=["src/calc.py"],
                )


if __name__ == "__main__":
    unittest.main()
