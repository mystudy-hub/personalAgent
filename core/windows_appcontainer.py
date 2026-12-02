"""Run an offline executable in an AppContainer and a kill-on-close Job Object."""

import ctypes
from ctypes import wintypes as win
from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
from threading import Event, Thread
import time
from uuid import uuid4

from core.codex_adapter import CleanupUnconfirmed
from core.windows_job import _check, _ExtendedLimit, _kernel, _terminate


class Startup(ctypes.Structure):
    _fields_ = [("size", win.DWORD), ("reserved", win.LPWSTR), ("desktop", win.LPWSTR),
                ("title", win.LPWSTR)] + [(name, win.DWORD) for name in (
                    "x", "y", "width", "height", "cols", "rows", "fill", "flags",
                )] + [("show", win.WORD), ("reserved_size", win.WORD), ("reserved_data", ctypes.c_void_p),
                      ("stdin", win.HANDLE), ("stdout", win.HANDLE), ("stderr", win.HANDLE)]


class StartupEx(ctypes.Structure):
    _fields_ = [("startup", Startup), ("attributes", ctypes.c_void_p)]


class ProcessInfo(ctypes.Structure):
    _fields_ = [("process", win.HANDLE), ("thread", win.HANDLE), ("pid", win.DWORD), ("tid", win.DWORD)]


class SecurityCapabilities(ctypes.Structure):
    _fields_ = [("sid", ctypes.c_void_p), ("capabilities", ctypes.c_void_p),
                ("count", win.DWORD), ("reserved", win.DWORD)]


class SidAttributes(ctypes.Structure):
    _fields_ = [("sid", ctypes.c_void_p), ("attributes", win.DWORD)]


def _configure(api, name, args, result):
    call = getattr(api, name)
    call.argtypes, call.restype = args, result
    return call


@dataclass(frozen=True)
class OfflineResult:
    exit_code: int
    output: bytes


def _launch(api, sid, command, cwd, timeout, cancel, max_output_bytes, internet_client, environment,
            *, readonly_dirs: tuple[Path, ...] = (), active_process_limit: int = 32,
            memory_limit_bytes: int = 1 << 30):
    import msvcrt

    ptr = ctypes.c_void_p
    init = _configure(api, "InitializeProcThreadAttributeList", [ptr, win.DWORD, win.DWORD, ptr], win.BOOL)
    update = _configure(api, "UpdateProcThreadAttribute", [ptr, win.DWORD, ctypes.c_size_t,
                                                          ptr, ctypes.c_size_t, ptr, ptr], win.BOOL)
    delete = _configure(api, "DeleteProcThreadAttributeList", [ptr], None)
    create = _configure(api, "CreateProcessW", [win.LPCWSTR, win.LPWSTR, ptr, ptr, win.BOOL, win.DWORD,
                                                ptr, win.LPCWSTR, ptr, ptr], win.BOOL)
    resume = _configure(api, "ResumeThread", [win.HANDLE], win.DWORD)
    wait = _configure(api, "WaitForSingleObject", [win.HANDLE, win.DWORD], win.DWORD)
    exit_code = _configure(api, "GetExitCodeProcess", [win.HANDLE, ptr], win.BOOL)
    terminate_process = _configure(api, "TerminateProcess", [win.HANDLE, win.UINT], win.BOOL)

    length = ctypes.c_size_t()
    init(None, 2, 0, ctypes.byref(length))
    if not length.value:
        raise ctypes.WinError(ctypes.get_last_error())
    attributes = ctypes.create_string_buffer(length.value)
    _check(init(attributes, 2, 0, ctypes.byref(length)))
    job = None
    info = ProcessInfo()
    read_end = write_end = None
    reader = None
    output = bytearray()
    over_limit = Event()
    read_errors = []

    def read_output():
        try:
            with os.fdopen(read_end, "rb", buffering=0) as pipe:
                while chunk := pipe.read(65536):
                    if len(output) + len(chunk) > max_output_bytes:
                        over_limit.set()
                        return
                    output.extend(chunk)
        except OSError as error:
            read_errors.append(error)

    primary_error: BaseException | None = None
    try:
        limits = _ExtendedLimit()
        limits.BasicLimitInformation.LimitFlags = 0x2608  # KILL_ON_JOB_CLOSE | DIE_ON_UNHANDLED_EXCEPTION | JOB_MEMORY | ACTIVE_PROCESS
        limits.BasicLimitInformation.ActiveProcessLimit = active_process_limit
        limits.JobMemoryLimit = memory_limit_bytes
        job = _check(api.CreateJobObjectW(None, None))
        _check(api.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
        capability_sid = None
        capability = None
        if internet_client:
            advapi = ctypes.WinDLL("advapi32", use_last_error=True)
            well_known = _configure(advapi, "CreateWellKnownSid", [ctypes.c_int, ptr, ptr, ptr], win.BOOL)
            capability_sid = ctypes.create_string_buffer(68)  # SECURITY_MAX_SID_SIZE
            size = win.DWORD(len(capability_sid))
            _check(well_known(85, None, capability_sid, ctypes.byref(size)))  # WinCapabilityInternetClientSid
            capability = SidAttributes(ctypes.addressof(capability_sid), 4)  # SE_GROUP_ENABLED
        caps = SecurityCapabilities(sid, ctypes.addressof(capability) if capability is not None else None,
                                    int(capability is not None), 0)
        _check(update(attributes, 0, 0x00020009, ctypes.byref(caps), ctypes.sizeof(caps), None, None))
        startup = StartupEx(Startup(ctypes.sizeof(StartupEx)), ctypes.addressof(attributes))
        cmdline = ctypes.create_unicode_buffer(subprocess.list2cmdline(command))
        # Attach the suspended process to the job before running its first instruction.
        env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR", "COMSPEC") if key in os.environ}
        path_entries = [str(cwd), *(str(item) for item in readonly_dirs)]
        env.update(TEMP=str(cwd), TMP=str(cwd), LOCALAPPDATA=str(cwd), PATH=";".join(path_entries))
        env.update(environment)
        block = ctypes.create_unicode_buffer("\0".join(f"{key}={value}" for key, value in sorted(env.items())) + "\0")
        read_end, write_end = os.pipe()
        write_handle = msvcrt.get_osfhandle(write_end)
        with open(os.devnull, "rb") as stdin:
            input_handle = msvcrt.get_osfhandle(stdin.fileno())
            handles = (win.HANDLE * 2)(input_handle, write_handle)
            _check(update(attributes, 0, 0x00020002, handles, ctypes.sizeof(handles), None, None))
            startup.startup.flags = 0x100  # STARTF_USESTDHANDLES
            startup.startup.stdin = input_handle
            startup.startup.stdout = startup.startup.stderr = write_handle
            try:
                for handle in handles:
                    os.set_handle_inheritable(handle, True)
                _check(create(command[0], cmdline, None, None, True, 0x08080404,
                              block, str(cwd), ctypes.byref(startup), ctypes.byref(info)))
            finally:
                for handle in handles:
                    os.set_handle_inheritable(handle, False)
        os.close(write_end)
        write_end = None
        try:
            _check(api.AssignProcessToJobObject(job, info.process))
        except OSError:
            terminate_process(info.process, 125)
            raise
        if resume(info.thread) != 1:
            raise OSError("could not resume AppContainer process")
        reader = Thread(target=read_output, daemon=True)
        reader.start()
        deadline = time.monotonic() + timeout
        while (state := wait(info.process, 50)) != 0:
            if state != 258:
                raise ctypes.WinError(ctypes.get_last_error())
            if over_limit.is_set():
                raise ValueError("AppContainer output limit exceeded")
            if cancel is not None and cancel.is_set():
                raise InterruptedError("AppContainer execution cancelled")
            if time.monotonic() >= deadline:
                raise TimeoutError("AppContainer execution timed out")
        status = win.DWORD()
        _check(exit_code(info.process, ctypes.byref(status)))
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        try:
            if job:
                try:
                    _terminate(api, job)
                except CleanupUnconfirmed as cleanup_err:
                    if primary_error is not None:
                        raise cleanup_err from primary_error
                    raise
        finally:
            for handle in (info.process, info.thread, job):
                if handle:
                    api.CloseHandle(handle)
            delete(attributes)
            if write_end is not None:
                os.close(write_end)
            if reader is not None:
                reader.join(5)
                if reader.is_alive():
                    cleanup_err = CleanupUnconfirmed("AppContainer output pipe did not close")
                    if primary_error is not None:
                        raise cleanup_err from primary_error
                    raise cleanup_err
            elif read_end is not None:
                os.close(read_end)
    if over_limit.is_set():
        raise ValueError("AppContainer output limit exceeded")
    if read_errors:
        raise OSError("Could not capture AppContainer output") from read_errors[0]
    return OfflineResult(status.value, bytes(output))


def run_offline_appcontainer(command, work: Path, *, timeout: float = 15,
                             cancel: Event | None = None, max_output_bytes: int = 1 << 20,
                             readonly_dirs: tuple[Path, ...] = (), active_process_limit: int = 32,
                             memory_limit_bytes: int = 1 << 30) -> OfflineResult:
    """Run inside caller-owned scratch space using a new profile with no capabilities."""
    return _run_appcontainer(
        command, work, timeout=timeout, cancel=cancel, max_output_bytes=max_output_bytes,
        readonly_dirs=readonly_dirs, active_process_limit=active_process_limit,
        memory_limit_bytes=memory_limit_bytes,
    )


def _run_appcontainer(command, work: Path, *, timeout: float, cancel: Event | None,
                      max_output_bytes: int, internet_client: bool = False,
                      environment: dict[str, str] | None = None,
                      readonly_dirs: tuple[Path, ...] = (), active_process_limit: int = 32,
                      memory_limit_bytes: int = 1 << 30) -> OfflineResult:
    work = work.resolve(strict=True)
    resolved_readonly = tuple(Path(item).resolve(strict=True) for item in readonly_dirs)
    if not 0 < timeout <= 300 or not 0 < max_output_bytes <= 16 << 20 or not command:
        raise ValueError("invalid offline execution deadline or command")
    if cancel is not None and cancel.is_set():
        raise InterruptedError("AppContainer execution cancelled")
    environment = environment or {}
    if any(not key or "=" in key or "\0" in key or "\0" in value for key, value in environment.items()):
        raise ValueError("invalid AppContainer environment")
    executable = Path(command[0])
    if not executable.is_absolute():
        raise ValueError("stage the offline executable in the scratch directory")
    executable_resolved = executable.resolve(strict=True)
    if not (executable_resolved.is_relative_to(work) or any(executable_resolved.is_relative_to(d) for d in resolved_readonly)):
        raise ValueError("stage the offline executable in the scratch directory")
    api = _kernel()
    userenv = ctypes.WinDLL("userenv", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    pointer = ctypes.c_void_p
    create_profile = _configure(userenv, "CreateAppContainerProfile", [win.LPCWSTR] * 3 + [pointer, win.DWORD, pointer], win.LONG)
    delete_profile = _configure(userenv, "DeleteAppContainerProfile", [win.LPCWSTR], win.LONG)
    sid_string = _configure(advapi, "ConvertSidToStringSidW", [pointer, pointer], win.BOOL)
    free_sid = _configure(advapi, "FreeSid", [pointer], pointer)
    local_free = _configure(api, "LocalFree", [pointer], pointer)
    name = "PA.AppContainer." + uuid4().hex
    sid = pointer()
    result = create_profile(name, name, "Disposable PA worker", None, 0, ctypes.byref(sid))
    if result != 0:
        raise OSError(f"AppContainer profile creation failed (0x{result & 0xffffffff:08x})")
    primary_error: BaseException | None = None
    try:
        as_string = win.LPWSTR()
        _check(sid_string(sid, ctypes.byref(as_string)))
        try:
            system = Path(os.environ["SystemRoot"]) / "System32"
            icacls = str(system / "icacls.exe")
            subprocess.run([icacls, str(work), "/grant", f"*{as_string.value}:(OI)(CI)M"],
                           check=True, capture_output=True, timeout=10)
            for ro_dir in resolved_readonly:
                subprocess.run([icacls, str(ro_dir), "/grant", f"*{as_string.value}:(OI)(CI)RX"],
                               check=True, capture_output=True, timeout=10)
        finally:
            local_free(ctypes.cast(as_string, pointer))
        return _launch(
            api, sid, command, work, timeout, cancel, max_output_bytes, internet_client, environment,
            readonly_dirs=resolved_readonly, active_process_limit=active_process_limit,
            memory_limit_bytes=memory_limit_bytes,
        )
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        free_sid(sid)
        result = delete_profile(name)
        if result != 0:
            cleanup_err = CleanupUnconfirmed(f"Disposable AppContainer profile cleanup failed (0x{result & 0xffffffff:08x})")
            if primary_error is not None:
                raise cleanup_err from primary_error
            raise cleanup_err
