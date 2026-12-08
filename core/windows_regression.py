"""Evaluate a pinned Git revision using an isolated Windows Python toolchain."""

import ntpath
import os
from pathlib import Path, PureWindowsPath
import shutil
import subprocess
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Event

from core.git_snapshot import read_source_files
from core.project_inspector import validate_repo_relative_path
from core.windows_appcontainer import run_offline_appcontainer
from core.windows_cli_discovery import host_trusted_env, resolve_windows_command
from core.windows_job import supervise_windows


_RUNTIME_DIR = ".pa-python"


def stage_python_runtime(source: Path, destination: Path) -> Path:
    """Stage the standard library from a trusted full Windows CPython installation."""
    source = source.resolve(strict=True)
    if not (source / "python.exe").is_file() or not (source / "Lib").is_dir() or not (source / "DLLs").is_dir():
        raise ValueError("Windows regression requires a full Windows CPython installation")
    destination.mkdir()
    shutil.copy2(source / "python.exe", destination / "python.exe")
    for dll in source.glob("*.dll"):
        shutil.copy2(dll, destination / dll.name)
    shutil.copytree(source / "Lib", destination / "Lib",
                    ignore=shutil.ignore_patterns("site-packages", "__pycache__", "test", "tests"))
    shutil.copytree(source / "DLLs", destination / "DLLs")
    return destination / "python.exe"


def _windows_path(path: str) -> str:
    if path != validate_repo_relative_path(path):
        raise ValueError("Windows regression requires canonical Git paths")
    parts = path.split("/")
    reserved = getattr(ntpath, "isreserved", None)
    if (parts[0].casefold() == _RUNTIME_DIR or any(
        part.casefold() == ".git" or part.endswith((".", " "))
        or any(ch in '<>"|?*' or ord(ch) < 32 for ch in part)
        or (reserved(part) if reserved is not None else PureWindowsPath(part).is_reserved())
        for part in parts
    )):
        raise ValueError(f"Git path is unsafe on Windows: {path!r}")
    return path.casefold()


def run_windows_test_revision(repo: Path, commit: str, allowed_paths: list[str], test_command: list[str],
                              *, python_root: Path | None = None, staged_python: Path | None = None,
                              cancel: Event | None = None) -> tuple[int, bytes]:
    if os.name != "nt":
        raise OSError("Windows regression requires Windows")
    if not test_command or test_command[0].lower() not in {"python", "python3", "python.exe", "python3.exe"}:
        raise ValueError("Windows regression currently requires a Python test command")
    if (python_root is None) == (staged_python is None):
        raise ValueError("Provide either python_root or staged_python")
    if python_root is not None and not python_root.is_absolute():
        raise ValueError("Windows Python toolchain path must be absolute")
    if staged_python is not None and (not staged_python.is_absolute() or not staged_python.is_file()):
        raise ValueError("Windows staged Python executable must exist at an absolute path")
    if cancel is not None and cancel.is_set():
        raise InterruptedError("Windows regression cancelled")
    unique = {_windows_path(path) for path in allowed_paths}
    if len(unique) != len(allowed_paths):
        raise ValueError("Approved paths collide on Windows")
    files = read_source_files(repo, commit, set(allowed_paths))

    with TemporaryDirectory(prefix="pa-win-regression-") as temp:
        work = Path(temp)
        for item in files:
            target = work / item.path
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(item.data)
        if staged_python is not None:
            python = staged_python.resolve(strict=True)
            result = run_offline_appcontainer(
                [str(python), "-E", "-s", "-B", *test_command[1:]],
                work, timeout=60, cancel=cancel, readonly_dirs=(python.parent,),
            )
        else:
            with TemporaryDirectory(prefix="pa-win-runtime-") as runtime_temp:
                python = stage_python_runtime(python_root, Path(runtime_temp) / "python")
                result = run_offline_appcontainer(
                    [str(python), "-E", "-s", "-B", *test_command[1:]],
                    work, timeout=60, cancel=cancel, readonly_dirs=(python.parent,),
                )
        return result.exit_code, result.output


def run_windows_trusted_test_revision(
    repo: Path,
    commit: str,
    allowed_paths: list[str],
    test_command: list[str],
    *,
    cancel: Event | None = None,
    timeout: float = 60.0,
    max_output_bytes: int = 1 << 20,
) -> tuple[int, bytes]:
    """Run an arbitrary local Windows test command in an isolated temp copy under Job Object supervision (non-sandboxed)."""
    if os.name != "nt":
        raise OSError("Windows trusted regression requires Windows")
    if not test_command or not all(isinstance(part, str) and part for part in test_command) or test_command[0].startswith("-"):
        raise ValueError("Windows trusted regression requires a valid non-empty test_command")
    if cancel is not None and cancel.is_set():
        raise InterruptedError("Windows trusted regression cancelled")
    unique = {_windows_path(path) for path in allowed_paths}
    if len(unique) != len(allowed_paths):
        raise ValueError("Approved paths collide on Windows")
    env = host_trusted_env()
    resolved_cmd = resolve_windows_command(list(test_command), env=env)
    files = read_source_files(repo, commit, set(allowed_paths))

    with TemporaryDirectory(prefix="pa-win-trusted-reg-") as temp, TemporaryFile() as output:
        work = Path(temp)
        for item in files:
            target = work / item.path
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(item.data)
        code = supervise_windows(
            resolved_cmd,
            timeout=timeout,
            cwd=work,
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
            cancel=cancel,
            active_process_limit=128,
        )
        output.seek(0)
        raw = output.read(max_output_bytes + 1)
    if code == 124:
        raise TimeoutError("Windows trusted regression timed out")
    if code == 125 and cancel is not None and cancel.is_set():
        raise InterruptedError("Windows trusted regression cancelled")
    if len(raw) > max_output_bytes:
        raw = raw[:max_output_bytes]
    return code, raw
