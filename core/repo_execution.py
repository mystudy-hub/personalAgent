"""Host-side orchestration for general repository coding and isolated custom test commands (V1.1)."""

import asyncio
import base64
from dataclasses import dataclass
import json
import re
from pathlib import Path
from threading import Event
from tempfile import TemporaryDirectory

from core.claude_adapter import ClaudeCodeAdapter
from core.codex_adapter import CodexAdapter
from core.csv_coding import CsvCandidate
from core.execution_options import infer_cli_family
from core.git_candidate import build_candidate
from core.git_snapshot import SourceFile, read_source_files
from core.wsl_framed_adapter import WslFramedAdapter


RESERVED_SUPERVISION_EXITS = frozenset({124, 125})


@dataclass(frozen=True)
class RepoTestResult:
    exit_code: int
    output: bytes
    status: str = "exited"


class WslRepoAdapter(WslFramedAdapter):
    engine_id = "repo"
    worker_protocol = "pa-repo-v1"
    max_frame_bytes = 8 << 20

    async def run_coding(self, engine: str, frame: bytes, *, timeout: float = 140.0) -> tuple[dict, bytes]:
        return await self._run_framed(("--mode", "coding", "--cli", engine), frame, timeout=timeout)

    async def run_test(self, frame: bytes, *, timeout: float = 75.0) -> tuple[dict, bytes]:
        return await self._run_framed(("--mode", "test"), frame, timeout=timeout)


def _parse_repo_test_report(report: dict) -> RepoTestResult:
    if not isinstance(report, dict) or "exit" not in report or "output" not in report:
        raise ValueError("Invalid repo test worker report")
    raw_exit = report["exit"]
    if type(raw_exit) is not int:
        raise ValueError("Invalid repo test exit code")
    raw_output = report["output"]
    if not isinstance(raw_output, str):
        raise ValueError("Invalid repo test output payload")
    output = base64.b64decode(raw_output, validate=True)
    raw_status = report.get("status")
    if raw_status is None:
        status = "timeout" if report.get("timed_out") is True else "exited"
    elif raw_status in ("exited", "timeout"):
        status = raw_status
    else:
        raise ValueError(f"Invalid repo test status: {raw_status!r}")
    if report.get("timed_out") is True:
        status = "timeout"
    return RepoTestResult(exit_code=raw_exit, output=output, status=status)


async def edit_with_operations(edit, options, *, repo, store, base, allowed_paths, target_files, goal, test_command):
    """Prepare an isolated view for existing adapters, then reparent validated bytes to the real base."""
    seed = await asyncio.to_thread(options.initial_files, repo, base)
    moved = {op.destination for op in options.operations if op.kind == "rename"}
    editable = set(target_files) - set(options.removals) - moved
    if not editable:
        commit = await asyncio.to_thread(build_candidate, repo, store, base, moved, seed, operations=options)
        return CsvCandidate(commit, {}, b"", b"")
    with TemporaryDirectory(prefix="pa-files-") as temp:
        staged = Path(temp) / "staged.git"
        output = Path(temp) / "edited.git"
        revision = await asyncio.to_thread(build_candidate, repo, staged, base, set(options.additions), seed,
                                           operations=options)
        response = await edit(
            repo=staged, store=output, base=revision, allowed_paths=options.candidate_files(allowed_paths),
            target_files=sorted(editable), test_command=test_command,
            goal=goal + "\nThe host already applied these operations: " + ", ".join(options.describe())
            + ". Fill the empty new files and update only editable files. Do not repeat moves or deletions.",
        )
        files = await asyncio.to_thread(read_source_files, output, response.commit, editable | moved)
        if any(f.path in options.additions and f.path not in moved and not f.data.strip() for f in files):
            raise ValueError("新增文件尚未填写内容。")
        commit = await asyncio.to_thread(build_candidate, repo, store, base, editable | moved, files, operations=options)
        return CsvCandidate(commit, response.usage, response.events, response.stderr)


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
    cli_name = infer_cli_family(engine) or engine
    adapter = WslRepoAdapter(distro, user)
    report, diagnostics = await adapter.run_coding(cli_name, frame, timeout=140.0)
    events = base64.b64decode(report["events"], validate=True)
    returned = [
        SourceFile(path, modes[path], base64.b64decode(b64, validate=True))
        for path, b64 in report["files"].items()
    ]
    usage = (ClaudeCodeAdapter.extract_usage(events) if cli_name == "claude_code"
             else CodexAdapter.extract_usage(events))
    commit = await asyncio.to_thread(build_candidate, repo, store, base, set(target_files), returned)
    return CsvCandidate(commit, usage, events, diagnostics)


def run_repo_test_revision(
    repo: Path,
    commit: str,
    allowed_paths: list[str],
    test_command: list[str],
    distro: str,
    user: str,
    *,
    cancel: Event | None = None,
    timeout: float = 75.0,
) -> RepoTestResult:
    if cancel is not None and cancel.is_set():
        raise InterruptedError("WSL regression cancelled")
    files = read_source_files(repo, commit, set(allowed_paths))
    frame = json.dumps({
        "files": {item.path: {"mode": item.mode, "data": base64.b64encode(item.data).decode("ascii")}
                  for item in files},
        "test_command": test_command,
    }).encode("utf-8")
    if len(frame) > WslRepoAdapter.max_frame_bytes:
        raise ValueError("Repository test input exceeds worker frame size")
    if cancel is not None and cancel.is_set():
        raise InterruptedError("WSL regression cancelled")

    async def _execute() -> dict:
        adapter = WslRepoAdapter(distro, user)
        task = asyncio.create_task(adapter.run_test(frame, timeout=timeout))
        if cancel is None:
            report, _ = await task
            return report
        while not task.done():
            if cancel.is_set():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError as error:
                    raise InterruptedError("WSL regression cancelled") from error
                raise InterruptedError("WSL regression cancelled")
            await asyncio.wait({task}, timeout=0.05)
        report, _ = await task
        return report

    return _parse_repo_test_report(asyncio.run(_execute()))


def summarize_test_run(result: RepoTestResult) -> dict:
    text = result.output.decode("utf-8", "replace")
    counts = re.findall(r"(?im)^\s*(?:Ran |collected |ℹ tests )(\d+)(?: tests?| items?|\s*$)", text)
    failures = re.findall(r"(?m)^(?:FAIL: |ERROR: |FAILED |✖ )([^\n\r]{1,250})", text)
    zero = bool(re.search(r"(?i)\b(?:ran 0 tests?|collected 0 items?|no tests (?:ran|found|collected)|0 tests? collected)\b", text))
    setup_error = bool(re.search(
        r"(?im)ModuleNotFoundError:|ImportError:|Failed to import test module|"
        r"cannot find module|command not found|No module named |error collecting |"
        r"can't open file |No such file or directory|unrecognized arguments:", text))
    return {"status": result.status, "exit": result.exit_code, "tests": int(counts[-1]) if counts else None,
            "failed_cases": failures[:20], "zero_tests": zero or (bool(counts) and int(counts[-1]) == 0),
            "setup_error": setup_error}


def _validate_discovery(result: RepoTestResult, command: list[str], *, baseline: bool, required: bool) -> dict:
    summary = summarize_test_run(result)
    python_tests = any(item.replace("\\", "/").rsplit("/", 1)[-1] in ("unittest", "pytest", "pytest.exe") for item in command)
    if summary["zero_tests"] or (python_tests and result.exit_code == 5):
        raise ValueError("验证不足：没有发现测试，请检查测试命令和只读依赖。")
    if summary["setup_error"] or result.exit_code in (126, 127):
        raise ValueError("测试环境或依赖缺失，请检查命令和只读依赖。")
    if baseline and required and python_tests and (result.exit_code != 1 or not summary["failed_cases"]):
        raise ValueError("基线失败缺少具体用例，无法确认缺陷已复现。")
    return summary


def _baseline_summary(result: RepoTestResult, command: list[str], required: bool) -> dict:
    if result.status != "exited":
        raise ValueError(f"Baseline regression did not complete normally ({result.status}, exit {result.exit_code})")
    if required and result.exit_code in RESERVED_SUPERVISION_EXITS:
        raise ValueError(f"Baseline regression exited with reserved supervision status {result.exit_code}")
    summary = _validate_discovery(result, command, baseline=True, required=required and result.exit_code != 0)
    if required and result.exit_code == 0:
        raise ValueError("Baseline unexpectedly passed when require_failing_baseline=True")
    return summary


def collect_repo_evidence(*, test_command, additional_tests=(), require_failing_baseline=False, **kwargs):
    """Every configured check must pass on the candidate. Only the primary command must reproduce a bug."""
    runs = []
    for i, command in enumerate([test_command, *additional_tests]):
        try:
            runs.append(_collect_single(test_command=command,
                                        require_failing_baseline=require_failing_baseline and i == 0, **kwargs))
        except ValueError as error:
            raise ValueError(f"{' '.join(command)} — {error}") from error
    result = dict(runs[0])
    if len(runs) > 1:
        result["test_summary"] = {**runs[0]["test_summary"], "runs": [
            {"command": run["command"], **run["test_summary"]} for run in runs
        ]}
        for run in runs:
            if run["candidate_exit"] or run["candidate_status"] != "exited":
                result.update(candidate_exit=run["candidate_exit"], candidate_status=run["candidate_status"])
                break
        for key in ("baseline_log", "candidate_log"):
            log = b"\n".join(run["command"].encode() + b"\n" + base64.b64decode(run[key]["data"]) for run in runs)
            result[key] = {"encoding": "base64", "data": base64.b64encode(log).decode("ascii")}
    return result


def _collect_single(*, candidate_paths=None, repo: Path, store: Path, base: str, candidate: str,
                          allowed_paths: list[str], test_command: list[str],
                          distro: str | None = None, user: str | None = None,
                          windows_python: Path | None = None,
                          windows_trusted_direct: bool = False,
                          cancel: Event | None = None,
                          require_failing_baseline: bool = False) -> dict:
    if cancel is not None and cancel.is_set():
        raise InterruptedError("Repository regression cancelled")
    if windows_trusted_direct:
        if distro or user:
            raise ValueError("Select one regression backend")
        from core.windows_regression import run_windows_trusted_test_revision

        base_exit, base_out = run_windows_trusted_test_revision(
            repo, base, allowed_paths, test_command, cancel=cancel,
        )
        baseline_res = RepoTestResult(exit_code=base_exit, output=base_out, status="exited")
        if cancel is not None and cancel.is_set():
            raise InterruptedError("Windows trusted regression cancelled")
        baseline_summary = _baseline_summary(baseline_res, test_command, require_failing_baseline)
        cand_exit, cand_out = run_windows_trusted_test_revision(
            store, candidate, candidate_paths if candidate_paths is not None else allowed_paths, test_command, cancel=cancel,
        )
        candidate_res = RepoTestResult(exit_code=cand_exit, output=cand_out, status="exited")
    elif windows_python is None:
        if not distro or not user:
            raise ValueError("WSL regression requires a distro and user")
        baseline_res = run_repo_test_revision(
            repo, base, allowed_paths, test_command, distro, user, cancel=cancel,
        )
        if cancel is not None and cancel.is_set():
            raise InterruptedError("WSL regression cancelled")
        baseline_summary = _baseline_summary(baseline_res, test_command, require_failing_baseline)
        candidate_res = run_repo_test_revision(
            store, candidate, candidate_paths if candidate_paths is not None else allowed_paths, test_command, distro, user, cancel=cancel,
        )
    else:
        if distro or user:
            raise ValueError("Select one regression backend")
        from core.windows_regression import run_windows_test_revision, stage_python_runtime

        with TemporaryDirectory(prefix="pa-win-runtime-") as runtime_temp:
            staged_python = stage_python_runtime(windows_python, Path(runtime_temp) / "python")
            base_exit, base_out = run_windows_test_revision(
                repo, base, allowed_paths, test_command, staged_python=staged_python, cancel=cancel,
            )
            baseline_res = RepoTestResult(exit_code=base_exit, output=base_out, status="exited")
            if cancel is not None and cancel.is_set():
                raise InterruptedError("Windows regression cancelled")
            baseline_summary = _baseline_summary(baseline_res, test_command, require_failing_baseline)
            cand_exit, cand_out = run_windows_test_revision(
                store, candidate, candidate_paths if candidate_paths is not None else allowed_paths, test_command, staged_python=staged_python, cancel=cancel,
            )
            candidate_res = RepoTestResult(exit_code=cand_exit, output=cand_out, status="exited")

    def log_payload(raw: bytes) -> dict:
        return {"encoding": "base64", "data": base64.b64encode(raw).decode("ascii")}

    candidate_summary = _validate_discovery(candidate_res, test_command, baseline=False, required=False)
    result = {
        "test_summary": {"baseline": baseline_summary, "candidate": candidate_summary},
        "command": " ".join(test_command),
        "baseline_log": log_payload(baseline_res.output),
        "candidate_log": log_payload(candidate_res.output),
        "baseline_exit": baseline_res.exit_code,
        "candidate_exit": candidate_res.exit_code,
        "baseline_status": baseline_res.status,
        "candidate_status": candidate_res.status,
        "require_failing_baseline": require_failing_baseline,
        "regression_runtime": "windows" if (windows_trusted_direct or windows_python is not None) else "wsl",
    }
    if windows_trusted_direct:
        result["regression_isolation"] = "trusted_direct"
    return result
