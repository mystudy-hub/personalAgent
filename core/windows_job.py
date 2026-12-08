"""Windows process-tree supervision for the native Worker acceptance checks."""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import os
import subprocess
import sys
import time

from core.codex_adapter import CleanupUnconfirmed

_JOB_BASE_FLAGS = 0x2408  # KILL_ON_JOB_CLOSE | DIE_ON_UNHANDLED_EXCEPTION | ACTIVE_PROCESS


class _BasicLimit(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _ExtendedLimit(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimit), ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _Accounting(ctypes.Structure):
    _fields_ = [
        ("Times", ctypes.c_longlong * 4), ("TotalPageFaultCount", wintypes.DWORD),
        ("TotalProcesses", wintypes.DWORD), ("ActiveProcesses", wintypes.DWORD),
        ("TotalTerminatedProcesses", wintypes.DWORD),
    ]


_START_GATE = """
import os, subprocess, sys
if os.read(0, 1) != b'1':
    raise SystemExit(125)
if sys.argv[1]:
    with open(sys.argv[1], 'rb') as data:
        raise SystemExit(subprocess.call(sys.argv[2:], stdin=data))
raise SystemExit(subprocess.call(sys.argv[2:]))
"""


def _kernel():
    if os.name != "nt":
        raise OSError("Windows Job Objects require Windows")
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    pointer = ctypes.c_void_p
    for name, args, result in (
        ("CreateJobObjectW", (pointer, wintypes.LPCWSTR), wintypes.HANDLE),
        ("SetInformationJobObject", (wintypes.HANDLE, ctypes.c_int, pointer, wintypes.DWORD), wintypes.BOOL),
        ("QueryInformationJobObject", (wintypes.HANDLE, ctypes.c_int, pointer, wintypes.DWORD, pointer), wintypes.BOOL),
        ("OpenProcess", (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD), wintypes.HANDLE),
        ("AssignProcessToJobObject", (wintypes.HANDLE, wintypes.HANDLE), wintypes.BOOL),
        ("TerminateJobObject", (wintypes.HANDLE, wintypes.UINT), wintypes.BOOL),
        ("CloseHandle", (wintypes.HANDLE,), wintypes.BOOL),
    ):
        function = getattr(api, name)
        function.argtypes = args
        function.restype = result
    return api


def _check(value):
    if not value:
        raise ctypes.WinError(ctypes.get_last_error())
    return value


def _terminate(api, job):
    try:
        _check(api.TerminateJobObject(job, 125))
        deadline = time.monotonic() + 5
        accounting = _Accounting()
        while True:
            _check(api.QueryInformationJobObject(job, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None))
            if accounting.ActiveProcesses == 0:
                return
            if time.monotonic() >= deadline:
                raise CleanupUnconfirmed("Windows Job Object still has active processes")
            time.sleep(0.02)
    except OSError as error:
        raise CleanupUnconfirmed("Could not verify Windows Job Object cleanup") from error


@contextmanager
def windows_job_guard(pid: int, *, active_process_limit: int = 32):
    """Bind an existing process to a kill-on-close Job Object and clean up its tree on exit."""
    api = _kernel()
    job = _check(api.CreateJobObjectW(None, None))
    assigned = False
    primary_error: BaseException | None = None
    try:
        limits = _ExtendedLimit()
        limits.BasicLimitInformation.LimitFlags = _JOB_BASE_FLAGS
        limits.BasicLimitInformation.ActiveProcessLimit = active_process_limit
        _check(api.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
        process = _check(api.OpenProcess(0x101, False, pid))  # SET_QUOTA | TERMINATE
        try:
            _check(api.AssignProcessToJobObject(job, process))
        finally:
            api.CloseHandle(process)
        assigned = True
        yield
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        try:
            if assigned:
                try:
                    _terminate(api, job)
                except CleanupUnconfirmed as cleanup_err:
                    if primary_error is not None:
                        raise cleanup_err from primary_error
                    raise
        finally:
            api.CloseHandle(job)


@contextmanager
def gated_windows_popen(command: list[str], *, cwd, env, active_process_limit: int = 32,
                        binary: bool = False, capture_stderr: bool = False):
    """Launch a child behind _START_GATE so it cannot execute or spawn before Job attachment."""
    from contextlib import suppress

    api = _kernel()
    job = _check(api.CreateJobObjectW(None, None))
    assigned = False
    primary_error: BaseException | None = None
    launcher = None
    try:
        limits = _ExtendedLimit()
        limits.BasicLimitInformation.LimitFlags = _JOB_BASE_FLAGS
        limits.BasicLimitInformation.ActiveProcessLimit = active_process_limit
        _check(api.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
        popen_kwargs: dict = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE if capture_stderr else subprocess.DEVNULL,
            "cwd": cwd,
            "env": env,
        }
        if not binary:
            popen_kwargs["encoding"] = "utf-8"
            popen_kwargs["errors"] = "replace"
        launcher = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", _START_GATE, "", *command],
            **popen_kwargs,
        )
        process = _check(api.OpenProcess(0x101, False, launcher.pid))  # SET_QUOTA | TERMINATE
        try:
            _check(api.AssignProcessToJobObject(job, process))
        finally:
            api.CloseHandle(process)
        assigned = True
        launcher.terminate_job = lambda exit_code=125: api.TerminateJobObject(job, exit_code)
        launcher.stdin.write(b"1" if binary else "1")
        launcher.stdin.flush()
        yield launcher
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        try:
            if launcher is not None and launcher.stdin is not None:
                with suppress(OSError, ValueError):
                    launcher.stdin.close()
            if assigned:
                try:
                    _terminate(api, job)
                except CleanupUnconfirmed as cleanup_err:
                    if primary_error is not None:
                        raise cleanup_err from primary_error
                    raise
            elif launcher is not None and launcher.poll() is None:
                with suppress(OSError):
                    launcher.kill()
            if launcher is not None:
                with suppress(subprocess.TimeoutExpired, OSError):
                    launcher.wait(timeout=3)
                if launcher.stdout is not None:
                    with suppress(OSError, ValueError):
                        launcher.stdout.close()
                if launcher.stderr is not None:
                    with suppress(OSError, ValueError):
                        launcher.stderr.close()
        finally:
            api.CloseHandle(job)


def supervise_windows(command, *, timeout, cwd, env, stdout, stderr, stdin_path=None, cancel=None,
                      active_process_limit: int = 64) -> int:
    """Run a trusted launch command. The caller supplies the filesystem and network isolation."""
    api = _kernel()
    job = _check(api.CreateJobObjectW(None, None))
    try:
        limits = _ExtendedLimit()
        limits.BasicLimitInformation.LimitFlags = _JOB_BASE_FLAGS
        limits.BasicLimitInformation.ActiveProcessLimit = active_process_limit
        _check(api.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
        with subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", _START_GATE, str(stdin_path or ""), *command], cwd=cwd, env=env,
            stdin=subprocess.PIPE, stdout=stdout, stderr=stderr,
        ) as launcher:
            # The bootstrap only executes the command after successful job assignment.
            try:
                process = _check(api.OpenProcess(0x101, False, launcher.pid))  # SET_QUOTA | TERMINATE
                try:
                    _check(api.AssignProcessToJobObject(job, process))
                finally:
                    api.CloseHandle(process)
                launcher.stdin.write(b"1")
                launcher.stdin.close()
                deadline = time.monotonic() + timeout
                while launcher.poll() is None:
                    if cancel is not None and cancel.is_set():
                        return 125
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return 124
                    time.sleep(min(remaining, 0.05))
                return launcher.returncode
            finally:
                try:
                    if not launcher.stdin.closed:
                        launcher.stdin.close()
                finally:
                    _terminate(api, job)
    finally:
        api.CloseHandle(job)
