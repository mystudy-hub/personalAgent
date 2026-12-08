"""Live WSL2 verification for hardened repo regression worker (isolation, cancel, process tree, timeout)."""

import argparse
import asyncio
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event, Thread
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.git_candidate import build_candidate
from core.git_snapshot import SourceFile
from core.repo_execution import WslRepoAdapter, collect_repo_evidence


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k.upper() != "WSLENV"}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@invalid",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def _wsl_exec(distro: str, user: str, *args: str, input_bytes: bytes | None = None,
              timeout: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["wsl.exe", "-d", distro, "-u", user, "--cd", "/tmp", "--exec", *args],
        input=input_bytes, capture_output=True, timeout=timeout, env=_clean_env(),
    )


def _stage_zipapp(distro: str, user: str, local_zipapp: Path, remote_path: str) -> None:
    data = local_zipapp.read_bytes()
    code = (
        "import os, pathlib, sys\n"
        f"p = pathlib.Path({remote_path!r})\n"
        "p.write_bytes(sys.stdin.buffer.read())\n"
        "os.chmod(p, 0o644)\n"
    )
    res = _wsl_exec(distro, user, "/usr/bin/python3.11", "-I", "-c", code, input_bytes=data)
    if res.returncode != 0:
        raise RuntimeError(f"Failed staging zipapp to {distro}:{remote_path}: {res.stderr.decode(errors='replace')}")


def _remove_remote(distro: str, user: str, remote_path: str) -> None:
    _wsl_exec(distro, user, "/usr/bin/python3.11", "-I", "-c",
              f"import pathlib; pathlib.Path({remote_path!r}).unlink(missing_ok=True)")


def _find_marker_pids(distro: str, user: str, marker: str) -> list[str]:
    res = _wsl_exec(distro, user, "/bin/ps", "-eo", "pid=,args=")
    if res.returncode != 0:
        raise RuntimeError(f"ps failed on {distro}: {res.stderr.decode(errors='replace')}")
    return [line.strip() for line in res.stdout.decode(errors="replace").splitlines()
            if marker in line]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--distro", default="pa-worker")
    parser.add_argument("--user", default="paworker")
    parser.add_argument("--misconfigured-distro", default="Ubuntu-22.04")
    parser.add_argument("--use-installed", action="store_true",
                        help="Verify /opt/personal-agent/worker.pyz directly instead of staging a fresh build in /tmp")
    args = parser.parse_args(argv)

    results: dict[str, object] = {}

    with tempfile.TemporaryDirectory(prefix="pa-wsl-verify-") as temp:
        root = Path(temp)
        local_zipapp = root / "worker.pyz"
        subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts" / "build_m3_worker.py"), str(local_zipapp)],
            check=True, capture_output=True,
        )

        # 1. Verify misconfigured distro (automount/interop/drvfs enabled) rejects execution.
        if args.misconfigured_distro:
            remote_bad = f"/tmp/pa-verify-bad-{uuid4().hex[:8]}.pyz"
            probe_py = _wsl_exec(args.misconfigured_distro, "root", "/bin/sh", "-c",
                                 "command -v python3.11 || command -v python3")
            py_bin = probe_py.stdout.decode().strip().splitlines()[0] if probe_py.returncode == 0 and probe_py.stdout.strip() else "/usr/bin/python3"
            # Stage as nobody-readable file and invoke as non-root user (nobody) so isolation check triggers on wsl.conf/drvfs!
            _wsl_exec(args.misconfigured_distro, "root", py_bin, "-I", "-c",
                      f"import os, pathlib, sys; p=pathlib.Path({remote_bad!r}); p.write_bytes(sys.stdin.buffer.read()); os.chmod(p, 0o644)",
                      input_bytes=local_zipapp.read_bytes())
            try:
                frame = json.dumps({
                    "files": {"a.py": {"mode": "100644", "data": base64.b64encode(b"x=1\n").decode("ascii")}},
                    "test_command": [py_bin, "-c", "print('should-not-run')"],
                }).encode("utf-8")
                bad_res = _wsl_exec(
                    args.misconfigured_distro, "nobody", py_bin, "-I", remote_bad,
                    "--engine", "repo", "--mode", "test",
                    input_bytes=len(frame).to_bytes(8, "big") + frame,
                )
                stderr_text = bad_res.stderr.decode(errors="replace")
                if bad_res.returncode == 0 or (
                    "automount and interop disabled" not in stderr_text
                    and "host drives mounted" not in stderr_text
                ):
                    raise AssertionError(
                        f"Misconfigured distro did not fail-closed on isolation: rc={bad_res.returncode}, stderr={stderr_text!r}"
                    )
                results["misconfigured_distro_rejected"] = {
                    "distro": args.misconfigured_distro,
                    "exit_code": bad_res.returncode,
                    "reason": stderr_text.strip().splitlines()[-1],
                }
            finally:
                _wsl_exec(args.misconfigured_distro, "root", "/bin/rm", "-f", remote_bad)

        remote_zipapp = "/opt/personal-agent/worker.pyz" if args.use_installed else f"/tmp/pa-verify-{uuid4().hex[:8]}.pyz"
        if not args.use_installed:
            _stage_zipapp(args.distro, args.user, local_zipapp, remote_zipapp)

        try:
            class StagedRepoAdapter(WslRepoAdapter):
                def __init__(self, distro: str, user: str, *, expected_version=None):
                    super().__init__(distro, user, expected_version=expected_version)
                    self.command = (
                        "wsl.exe", "-d", distro, "-u", user, "--cd", "/tmp", "--exec",
                        "/usr/bin/python3.11", "-I", remote_zipapp, "--engine", "repo",
                    )

            # 2. Probe on dedicated pa-worker
            probe_report = asyncio.run(StagedRepoAdapter(args.distro, args.user).probe())
            results["probe"] = probe_report

            # Prepare synthetic arithmetic Git repo (baseline fails with exit 1, candidate passes with exit 0)
            repo = root / "calc-repo"
            (repo / "src").mkdir(parents=True)
            (repo / "tests").mkdir(parents=True)
            (repo / "src/calc.py").write_bytes(b"def add(a, b):\n    return a - b\n")
            (repo / "tests/test_calc.py").write_bytes(
                b"import unittest\nfrom src.calc import add\n"
                b"class T(unittest.TestCase):\n    def test_add(self): self.assertEqual(add(2, 3), 5)\n"
            )
            _git(repo, "init", "-b", "main")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "baseline")
            base = _git(repo, "rev-parse", "HEAD")

            store = root / "cand.git"
            candidate = build_candidate(
                repo, store, base, {"src/calc.py"},
                [SourceFile("src/calc.py", "100644", b"def add(a, b):\n    return a + b\n")],
            )

            import core.repo_execution as re_mod
            orig_adapter = re_mod.WslRepoAdapter
            re_mod.WslRepoAdapter = StagedRepoAdapter
            try:
                # 3. Normal baseline fail -> candidate pass
                ev = collect_repo_evidence(
                    repo=repo, store=store, base=base, candidate=candidate,
                    allowed_paths=["src/calc.py", "tests/test_calc.py"],
                    test_command=["/usr/bin/python3", "-B", "-m", "unittest", "discover", "-s", "tests", "-v"],
                    distro=args.distro, user=args.user, require_failing_baseline=True,
                )
                assert ev["baseline_exit"] == 1 and ev["baseline_status"] == "exited", ev
                assert ev["candidate_exit"] == 0 and ev["candidate_status"] == "exited", ev
                results["normal_regression"] = {
                    "baseline_exit": ev["baseline_exit"],
                    "baseline_status": ev["baseline_status"],
                    "candidate_exit": ev["candidate_exit"],
                    "candidate_status": ev["candidate_status"],
                }

                # 4. Cancel during baseline: must stop quickly, NOT launch candidate, and reap detached-session descendants!
                marker = f"PA_CANCEL_MARKER_{uuid4().hex[:10]}"
                call_count = 0
                orig_run_test = StagedRepoAdapter.run_test

                async def counting_run_test(self, frame: bytes, *, timeout: float = 75.0):
                    nonlocal call_count
                    call_count += 1
                    return await orig_run_test(self, frame, timeout=timeout)

                StagedRepoAdapter.run_test = counting_run_test
                try:
                    cancel = Event()
                    cancel_errors: list[BaseException] = []
                    # Spawn a detached-session child carrying the marker, then sleep.
                    spawn_cmd = [
                        "/usr/bin/python3", "-c",
                        "import subprocess, sys, time; "
                        f"subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)', {marker!r}], start_new_session=True); "
                        "time.sleep(30)",
                    ]

                    def run_cancel_case():
                        try:
                            collect_repo_evidence(
                                repo=repo, store=store, base=base, candidate=candidate,
                                allowed_paths=["src/calc.py", "tests/test_calc.py"],
                                test_command=spawn_cmd,
                                distro=args.distro, user=args.user,
                                cancel=cancel, require_failing_baseline=True,
                            )
                        except BaseException as exc:
                            cancel_errors.append(exc)

                    t0 = time.monotonic()
                    worker_t = Thread(target=run_cancel_case)
                    worker_t.start()
                    # Wait until detached descendant appears in pa-worker ps output
                    seen_descendant = False
                    deadline = time.monotonic() + 10.0
                    while time.monotonic() < deadline:
                        if _find_marker_pids(args.distro, args.user, marker):
                            seen_descendant = True
                            break
                        time.sleep(0.1)
                    assert seen_descendant, "Detached descendant did not appear in pa-worker"
                    cancel_t0 = time.monotonic()
                    cancel.set()
                    worker_t.join(timeout=15.0)
                    cancel_latency = round(time.monotonic() - cancel_t0, 3)
                    assert not worker_t.is_alive(), "Cancellation did not terminate collect_repo_evidence"
                    assert len(cancel_errors) == 1 and isinstance(cancel_errors[0], InterruptedError), cancel_errors
                    assert call_count == 1, f"Expected candidate never launched, got {call_count} test calls"
                    # Confirm process tree (including detached-session descendant) is completely gone!
                    time.sleep(0.2)
                    survivors = _find_marker_pids(args.distro, args.user, marker)
                    assert not survivors, f"Detached descendants survived cancellation: {survivors}"
                    results["baseline_cancel"] = {
                        "cancel_latency_sec": cancel_latency,
                        "test_invocations": call_count,
                        "surviving_descendants": len(survivors),
                        "error_type": type(cancel_errors[0]).__name__,
                    }
                finally:
                    StagedRepoAdapter.run_test = orig_run_test

                # 5. Baseline timeout must be reported as status="timeout" and REJECTED by collect_repo_evidence!
                timeout_marker = f"PA_TIMEOUT_MARKER_{uuid4().hex[:10]}"
                timeout_cmd = [
                    "/usr/bin/python3", "-c",
                    "import subprocess, sys, time; "
                    f"subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(90)', {timeout_marker!r}], start_new_session=True); "
                    "time.sleep(90)",
                ]
                # Use the real 60s worker supervisor timeout? Wait: pass --check-timeout to run full 60s real timeout,
                # or run it directly (takes ~60.5s)!
                t_to = time.monotonic()
                timeout_calls = 0

                async def counting_timeout_test(self, frame: bytes, *, timeout: float = 75.0):
                    nonlocal timeout_calls
                    timeout_calls += 1
                    return await orig_run_test(self, frame, timeout=timeout)

                StagedRepoAdapter.run_test = counting_timeout_test
                try:
                    try:
                        collect_repo_evidence(
                            repo=repo, store=store, base=base, candidate=candidate,
                            allowed_paths=["src/calc.py", "tests/test_calc.py"],
                            test_command=timeout_cmd,
                            distro=args.distro, user=args.user,
                            require_failing_baseline=True,
                        )
                        raise AssertionError("Baseline timeout was unexpectedly accepted!")
                    except ValueError as err:
                        assert "did not complete normally (timeout, exit 124)" in str(err), str(err)
                        assert timeout_calls == 1, f"Candidate ran after baseline timeout: {timeout_calls}"
                        time.sleep(0.2)
                        survivors = _find_marker_pids(args.distro, args.user, timeout_marker)
                        assert not survivors, f"Detached descendants survived timeout: {survivors}"
                        results["baseline_timeout_rejected"] = {
                            "elapsed_sec": round(time.monotonic() - t_to, 2),
                            "test_invocations": timeout_calls,
                            "surviving_descendants": len(survivors),
                            "error": str(err),
                        }
                finally:
                    StagedRepoAdapter.run_test = orig_run_test

                # 6. bwrap option injection via test_command must be rejected fail-closed.
                inject_frame = json.dumps({
                    "files": {"a.py": {"mode": "100644", "data": base64.b64encode(b"x=1\n").decode("ascii")}},
                    "test_command": ["--ro-bind", "/etc/hostname", "/work/leaked", "/usr/bin/cat", "/work/leaked"],
                }).encode("utf-8")
                inject_res = _wsl_exec(
                    args.distro, args.user, "/usr/bin/python3.11", "-I", remote_zipapp,
                    "--engine", "repo", "--mode", "test",
                    input_bytes=len(inject_frame).to_bytes(8, "big") + inject_frame,
                )
                assert inject_res.returncode != 0, (
                    f"bwrap option injection unexpectedly succeeded: stdout={inject_res.stdout!r}"
                )
                results["bwrap_option_injection_blocked"] = {
                    "exit_code": inject_res.returncode,
                    "stderr_tail": inject_res.stderr.decode(errors="replace").strip().splitlines()[-1:],
                }
            finally:
                re_mod.WslRepoAdapter = orig_adapter
        finally:
            if not args.use_installed:
                _remove_remote(args.distro, args.user, remote_zipapp)

    print(json.dumps({"ok": True, "results": results}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
