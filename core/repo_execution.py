"""Host-side orchestration for general repository coding and isolated custom test commands (V1.1)."""

import asyncio
import base64
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryFile
from threading import Event

from core.claude_adapter import ClaudeCodeAdapter
from core.codex_adapter import CleanupUnconfirmed, CodexAdapter
from core.csv_coding import CsvCandidate
from core.git_candidate import build_candidate
from core.git_snapshot import SourceFile, read_source_files


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k.upper() != "WSLENV"}


async def generate_repo_candidate(
    *,
    distro: str,
    user: str,
    engine: str,
    repo: Path,
    store: Path,
    base: str,
    allowed_paths: list[str],
    target_files: list[str],
    goal: str,
    test_command: list[str],
) -> CsvCandidate:
    """Export pinned allowed_paths to pa-worker, run isolated CLI coding, and build host bare candidate."""
    inputs = await asyncio.to_thread(read_source_files, repo, base, set(allowed_paths))
    modes = {item.path: item.mode for item in inputs}
    frame = json.dumps({
        "files": {item.path: {"mode": item.mode, "data": base64.b64encode(item.data).decode("ascii")}
                  for item in inputs},
        "target_files": target_files,
        "goal": goal,
        "test_command": test_command,
    }).encode("utf-8")
    if len(frame) > 8 << 20:
        raise ValueError("Repository input exceeds worker frame size")
    command = (
        "wsl.exe", "-d", distro, "-u", user, "--cd", "/tmp", "--exec",
        "/usr/bin/python3.11", "-I", "/opt/personal-agent/worker.pyz",
        "--engine", "repo", "--mode", "coding", "--cli", engine,
    )
    with TemporaryFile() as stdout, TemporaryFile() as stderr:
        starting = asyncio.create_task(asyncio.create_subprocess_exec(
            *command, stdin=asyncio.subprocess.PIPE, stdout=stdout, stderr=stderr, env=_clean_env(),
        ))
        try:
            process = await asyncio.shield(starting)
        except asyncio.CancelledError:
            process = await starting
            await CodexAdapter.terminate_attempt(process)
            raise
        try:
            async with asyncio.timeout(140):
                process.stdin.write(len(frame).to_bytes(8, "big") + frame)
                await process.stdin.drain()
                code = await process.wait()
        finally:
            await CodexAdapter.terminate_attempt(process)
        if code:
            raise RuntimeError(f"Repo worker ({engine}) exited with status {code}")
        stdout.seek(0)
        stderr.seek(0)
        raw = stdout.read((13 << 20) + 1)
        diagnostics = stderr.read((4 << 20) + 1)
        if len(raw) > 13 << 20 or len(diagnostics) > 4 << 20:
            raise ValueError("Repo worker response too large")
        report = json.loads(raw)
        events = base64.b64decode(report["events"], validate=True)
        returned = [
            SourceFile(path, modes[path], base64.b64decode(b64, validate=True))
            for path, b64 in report["files"].items()
        ]
    usage = (ClaudeCodeAdapter.extract_usage(events) if engine == "claude_code"
             else CodexAdapter.extract_usage(events))
    commit = await asyncio.to_thread(build_candidate, repo, store, base, set(target_files), returned)
    return CsvCandidate(commit, usage, events, diagnostics)


def run_repo_test_revision(repo: Path, commit: str, allowed_paths: list[str],
                           test_command: list[str], distro: str, user: str) -> tuple[int, bytes]:
    files = read_source_files(repo, commit, set(allowed_paths))
    frame = json.dumps({
        "files": {item.path: {"mode": item.mode, "data": base64.b64encode(item.data).decode("ascii")}
                  for item in files},
        "test_command": test_command,
    }).encode("utf-8")
    result = subprocess.run(
        ["wsl.exe", "-d", distro, "-u", user, "--cd", "/tmp", "--exec",
         "/usr/bin/python3.11", "-I", "/opt/personal-agent/worker.pyz",
         "--engine", "repo", "--mode", "test"],
        input=len(frame).to_bytes(8, "big") + frame,
        capture_output=True, timeout=75, check=True, env=_clean_env(),
    )
    report = json.loads(result.stdout)
    return int(report["exit"]), base64.b64decode(report["output"], validate=True)


def collect_repo_evidence(*, repo: Path, store: Path, base: str, candidate: str,
                          allowed_paths: list[str], test_command: list[str],
                          distro: str | None = None, user: str | None = None,
                          windows_python: Path | None = None, cancel: Event | None = None,
                          require_failing_baseline: bool = False) -> dict:
    if windows_python is None:
        if not distro or not user:
            raise ValueError("WSL regression requires a distro and user")
        baseline_exit, baseline = run_repo_test_revision(repo, base, allowed_paths, test_command, distro, user)
        candidate_exit, regression = run_repo_test_revision(store, candidate, allowed_paths, test_command, distro, user)
    else:
        if distro or user:
            raise ValueError("Select one regression backend")
        from tempfile import TemporaryDirectory
        from core.windows_regression import run_windows_test_revision, stage_python_runtime

        with TemporaryDirectory(prefix="pa-win-runtime-") as runtime_temp:
            staged_python = stage_python_runtime(windows_python, Path(runtime_temp) / "python")
            baseline_exit, baseline = run_windows_test_revision(
                repo, base, allowed_paths, test_command, staged_python=staged_python, cancel=cancel,
            )
            candidate_exit, regression = run_windows_test_revision(
                store, candidate, allowed_paths, test_command, staged_python=staged_python, cancel=cancel,
            )
    if require_failing_baseline and baseline_exit == 0:
        raise ValueError("Baseline unexpectedly passed when require_failing_baseline=True")

    def log_payload(raw: bytes) -> dict:
        return {"encoding": "base64", "data": base64.b64encode(raw).decode("ascii")}

    return {
        "command": " ".join(test_command),
        "baseline_log": log_payload(baseline),
        "candidate_log": log_payload(regression),
        "baseline_exit": baseline_exit,
        "candidate_exit": candidate_exit,
        "require_failing_baseline": require_failing_baseline,
    }
