"""Run an offline executable in an AppContainer and a kill-on-close Job Object."""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes as win
from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
from threading import Event, Thread
import time
from typing import BinaryIO, Callable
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
    stderr: bytes = b""


def _has_all_app_packages_rx(path: Path) -> bool:
    """Return True if path's DACL already grants ALL APPLICATION PACKAGES (AC) read/execute."""
    try:
        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel = _kernel()
        ptr = ctypes.c_void_p
        get_sec = _configure(
            advapi,
            "GetNamedSecurityInfoW",
            [win.LPCWSTR, win.DWORD, win.DWORD, ptr, ptr, ptr, ptr, ctypes.POINTER(ptr)],
            win.DWORD,
        )
        to_sddl = _configure(
            advapi,
            "ConvertSecurityDescriptorToStringSecurityDescriptorW",
            [ptr, win.DWORD, win.DWORD, ctypes.POINTER(win.LPWSTR), ptr],
            win.BOOL,
        )
        local_free = _configure(kernel, "LocalFree", [ptr], ptr)
        sd = ptr()
        if get_sec(str(path), 1, 4, None, None, None, None, ctypes.byref(sd)) != 0 or not sd.value:
            return False
        try:
            sddl = win.LPWSTR()
            if not to_sddl(sd, 1, 4, ctypes.byref(sddl), None) or not sddl.value:
                return False
            try:
                text = sddl.value
            finally:
                local_free(ctypes.cast(sddl, ptr))
        finally:
            local_free(sd)
        for token in text.split("("):
            if not token.endswith(")") and ")" not in token:
                continue
            body = token.split(")", 1)[0]
            parts = body.split(";")
            if len(parts) == 6 and parts[0] == "A" and parts[5] in {"AC", "S-1-15-2-1"}:
                rights = parts[2]
                if any(r in rights for r in ("0x1200a9", "FA", "GR", "GX", "0x1f01ff")):
                    return True
    except OSError:
        return False
    return False


def _launch(api, sid, command, work, timeout, cancel, max_output_bytes, internet_client, environment,
            *, readonly_dirs: tuple[Path, ...] = (), active_process_limit: int = 32,
            memory_limit_bytes: int = 1 << 30, stdin_path: Path | None = None,
            separate_stderr: bool = False, cwd: Path | None = None):
    import msvcrt

    process_cwd = work if cwd is None else cwd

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
    err_read_end = err_write_end = None
    reader = None
    err_reader = None
    output = bytearray()
    err_output = bytearray()
    over_limit = Event()
    read_errors: list[OSError] = []

    def read_stream(fd: int, buf: bytearray):
        try:
            with os.fdopen(fd, "rb", buffering=0) as pipe:
                while chunk := pipe.read(65536):
                    if len(buf) + len(chunk) > max_output_bytes:
                        over_limit.set()
                        return
                    buf.extend(chunk)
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
        path_entries = [str(work), *(str(item) for item in readonly_dirs)]
        env.update(TEMP=str(work), TMP=str(work), LOCALAPPDATA=str(work), PATH=";".join(path_entries))
        env.update(environment)
        block = ctypes.create_unicode_buffer("\0".join(f"{key}={value}" for key, value in sorted(env.items())) + "\0")
        read_end, write_end = os.pipe()
        write_handle = msvcrt.get_osfhandle(write_end)
        if separate_stderr:
            err_read_end, err_write_end = os.pipe()
            err_write_handle = msvcrt.get_osfhandle(err_write_end)
        else:
            err_write_handle = write_handle
        input_source = stdin_path if stdin_path is not None else os.devnull
        with open(input_source, "rb") as stdin:
            input_handle = msvcrt.get_osfhandle(stdin.fileno())
            if separate_stderr:
                handles = (win.HANDLE * 3)(input_handle, write_handle, err_write_handle)
            else:
                handles = (win.HANDLE * 2)(input_handle, write_handle)
            _check(update(attributes, 0, 0x00020002, handles, ctypes.sizeof(handles), None, None))
            startup.startup.flags = 0x100  # STARTF_USESTDHANDLES
            startup.startup.stdin = input_handle
            startup.startup.stdout = write_handle
            startup.startup.stderr = err_write_handle
            try:
                for handle in handles:
                    os.set_handle_inheritable(handle, True)
                _check(create(command[0], cmdline, None, None, True, 0x08080404,
                              block, str(process_cwd), ctypes.byref(startup), ctypes.byref(info)))
            finally:
                for handle in handles:
                    os.set_handle_inheritable(handle, False)
        os.close(write_end)
        write_end = None
        if err_write_end is not None:
            os.close(err_write_end)
            err_write_end = None
        try:
            _check(api.AssignProcessToJobObject(job, info.process))
        except OSError:
            terminate_process(info.process, 125)
            raise
        if resume(info.thread) != 1:
            raise OSError("could not resume AppContainer process")
        reader = Thread(target=read_stream, args=(read_end, output), daemon=True)
        reader.start()
        if err_read_end is not None:
            err_reader = Thread(target=read_stream, args=(err_read_end, err_output), daemon=True)
            err_reader.start()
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
            if err_write_end is not None:
                os.close(err_write_end)
            if reader is not None:
                reader.join(5)
                if reader.is_alive():
                    cleanup_err = CleanupUnconfirmed("AppContainer output pipe did not close")
                    if primary_error is not None:
                        raise cleanup_err from primary_error
                    raise cleanup_err
            elif read_end is not None:
                os.close(read_end)
            if err_reader is not None:
                err_reader.join(5)
                if err_reader.is_alive():
                    cleanup_err = CleanupUnconfirmed("AppContainer stderr pipe did not close")
                    if primary_error is not None:
                        raise cleanup_err from primary_error
                    raise cleanup_err
            elif err_read_end is not None:
                os.close(err_read_end)
    if over_limit.is_set():
        raise ValueError("AppContainer output limit exceeded")
    if read_errors:
        raise OSError("Could not capture AppContainer output") from read_errors[0]
    return OfflineResult(status.value, bytes(output), bytes(err_output))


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
                      memory_limit_bytes: int = 1 << 30, stdin_path: Path | None = None,
                      separate_stderr: bool = False, cwd: Path | None = None) -> OfflineResult:
    work = work.resolve(strict=True)
    resolved_cwd = work if cwd is None else Path(cwd).resolve(strict=True)
    if not resolved_cwd.is_dir() or not resolved_cwd.is_relative_to(work):
        raise ValueError("AppContainer cwd must be a directory inside work")
    resolved_readonly = tuple(Path(item).resolve(strict=True) for item in readonly_dirs)
    if not 0 < timeout <= 300 or not 0 < max_output_bytes <= 16 << 20 or not command:
        raise ValueError("invalid offline execution deadline or command")
    if cancel is not None and cancel.is_set():
        raise InterruptedError("AppContainer execution cancelled")
    environment = environment or {}
    if any(not key or "=" in key or "\0" in key or "\0" in value for key, value in environment.items()):
        raise ValueError("invalid AppContainer environment")
    resolved_stdin: Path | None = None
    if stdin_path is not None:
        resolved_stdin = Path(stdin_path).resolve(strict=True)
        if not resolved_stdin.is_file():
            raise ValueError("AppContainer stdin_path must be a regular file")
        if not (resolved_stdin.is_relative_to(work) or any(resolved_stdin.is_relative_to(d) for d in resolved_readonly)):
            raise ValueError("AppContainer stdin_path must live inside work or readonly_dirs")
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
    sid_text: str | None = None
    icacls: str | None = None
    granted_ro_dirs: list[Path] = []
    try:
        as_string = win.LPWSTR()
        _check(sid_string(sid, ctypes.byref(as_string)))
        try:
            sid_text = as_string.value
        finally:
            local_free(ctypes.cast(as_string, pointer))
        system = Path(os.environ["SystemRoot"]) / "System32"
        icacls = str(system / "icacls.exe")
        subprocess.run([icacls, str(work), "/grant", f"*{sid_text}:(OI)(CI)M"],
                       check=True, capture_output=True, timeout=10)
        for ro_dir in resolved_readonly:
            if ro_dir.is_relative_to(work) or _has_all_app_packages_rx(ro_dir):
                continue
            granted_ro_dirs.append(ro_dir)
            subprocess.run([icacls, str(ro_dir), "/grant", f"*{sid_text}:(OI)(CI)RX"],
                           check=True, capture_output=True, timeout=30)
        return _launch(
            api, sid, command, work, timeout, cancel, max_output_bytes, internet_client, environment,
            readonly_dirs=resolved_readonly, active_process_limit=active_process_limit,
            memory_limit_bytes=memory_limit_bytes, stdin_path=resolved_stdin,
            separate_stderr=separate_stderr, cwd=resolved_cwd,
        )
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        if icacls and sid_text:
            for ro_dir in granted_ro_dirs:
                try:
                    subprocess.run([icacls, str(ro_dir), "/remove", f"*{sid_text}"],
                                   check=False, capture_output=True, timeout=30)
                except (OSError, subprocess.SubprocessError):
                    pass
        free_sid(sid)
        result = delete_profile(name)
        if result != 0:
            cleanup_err = CleanupUnconfirmed(f"Disposable AppContainer profile cleanup failed (0x{result & 0xffffffff:08x})")
            if primary_error is not None:
                raise cleanup_err from primary_error
            raise cleanup_err


@dataclass
class AppContainerStdioHandle:
    stdin: BinaryIO
    stdout: BinaryIO
    stderr_bytes: Callable[[], bytes]
    timed_out: Event
    cancelled: Event


@contextmanager
def appcontainer_stdio_process(
    command,
    work: Path,
    *,
    timeout: float = 120.0,
    cancel: Event | None = None,
    internet_client: bool = False,
    environment: dict[str, str] | None = None,
    readonly_dirs: tuple[Path, ...] = (),
    active_process_limit: int = 64,
    memory_limit_bytes: int = 4 << 30,
    max_stderr_bytes: int = 2 << 20,
    cwd: Path | None = None,
):
    """Run an interactive bidirectional-stdio process inside a disposable AppContainer + Job Object."""
    import msvcrt

    work = work.resolve(strict=True)
    resolved_cwd = work if cwd is None else Path(cwd).resolve(strict=True)
    if not resolved_cwd.is_dir() or not resolved_cwd.is_relative_to(work):
        raise ValueError("AppContainer cwd must be a directory inside work")
    resolved_readonly = tuple(Path(item).resolve(strict=True) for item in readonly_dirs)
    if not 0 < timeout <= 300 or not command:
        raise ValueError("invalid AppContainer stdio deadline or command")
    if cancel is not None and cancel.is_set():
        raise InterruptedError("AppContainer execution cancelled")
    environment = environment or {}
    if any(not key or "=" in key or "\0" in key or "\0" in value for key, value in environment.items()):
        raise ValueError("invalid AppContainer environment")
    executable = Path(command[0])
    if not executable.is_absolute():
        raise ValueError("stage the AppContainer executable inside work or readonly_dirs")
    executable_resolved = executable.resolve(strict=True)
    if not (executable_resolved.is_relative_to(work) or any(executable_resolved.is_relative_to(d) for d in resolved_readonly)):
        raise ValueError("stage the AppContainer executable inside work or readonly_dirs")

    api = _kernel()
    userenv = ctypes.WinDLL("userenv", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    ptr = ctypes.c_void_p
    create_profile = _configure(userenv, "CreateAppContainerProfile", [win.LPCWSTR] * 3 + [ptr, win.DWORD, ptr], win.LONG)
    delete_profile = _configure(userenv, "DeleteAppContainerProfile", [win.LPCWSTR], win.LONG)
    sid_string = _configure(advapi, "ConvertSidToStringSidW", [ptr, ptr], win.BOOL)
    free_sid = _configure(advapi, "FreeSid", [ptr], ptr)
    local_free = _configure(api, "LocalFree", [ptr], ptr)
    init = _configure(api, "InitializeProcThreadAttributeList", [ptr, win.DWORD, win.DWORD, ptr], win.BOOL)
    update = _configure(api, "UpdateProcThreadAttribute", [ptr, win.DWORD, ctypes.c_size_t, ptr, ctypes.c_size_t, ptr, ptr], win.BOOL)
    delete_attrs = _configure(api, "DeleteProcThreadAttributeList", [ptr], None)
    create_proc = _configure(api, "CreateProcessW", [win.LPCWSTR, win.LPWSTR, ptr, ptr, win.BOOL, win.DWORD, ptr, win.LPCWSTR, ptr, ptr], win.BOOL)
    resume = _configure(api, "ResumeThread", [win.HANDLE], win.DWORD)
    terminate_process = _configure(api, "TerminateProcess", [win.HANDLE, win.UINT], win.BOOL)
    terminate_job = _configure(api, "TerminateJobObject", [win.HANDLE, win.UINT], win.BOOL)

    name = "PA.AppContainer." + uuid4().hex
    sid = ptr()
    res = create_profile(name, name, "Disposable PA stdio worker", None, 0, ctypes.byref(sid))
    if res != 0:
        raise OSError(f"AppContainer profile creation failed (0x{res & 0xffffffff:08x})")

    primary_error: BaseException | None = None
    sid_text: str | None = None
    icacls: str | None = None
    granted_ro_dirs: list[Path] = []
    attributes = None
    job = None
    info = ProcessInfo()
    in_read = in_write = out_read = out_write = err_read = err_write = None
    stdin_file: BinaryIO | None = None
    stdout_file: BinaryIO | None = None
    err_reader: Thread | None = None
    watchdog: Thread | None = None
    done_event = Event()
    timed_out = Event()
    cancelled = Event()
    err_buf = bytearray()

    def drain_stderr(fd: int) -> None:
        try:
            with os.fdopen(fd, "rb", buffering=0) as pipe:
                while chunk := pipe.read(65536):
                    remaining = max_stderr_bytes - len(err_buf)
                    if remaining > 0:
                        err_buf.extend(chunk[:remaining])
        except OSError:
            pass

    try:
        as_string = win.LPWSTR()
        _check(sid_string(sid, ctypes.byref(as_string)))
        try:
            sid_text = as_string.value
        finally:
            local_free(ctypes.cast(as_string, ptr))
        system = Path(os.environ["SystemRoot"]) / "System32"
        icacls = str(system / "icacls.exe")
        subprocess.run([icacls, str(work), "/grant", f"*{sid_text}:(OI)(CI)M"],
                       check=True, capture_output=True, timeout=10)
        for ro_dir in resolved_readonly:
            if ro_dir.is_relative_to(work) or _has_all_app_packages_rx(ro_dir):
                continue
            granted_ro_dirs.append(ro_dir)
            subprocess.run([icacls, str(ro_dir), "/grant", f"*{sid_text}:(OI)(CI)RX"],
                           check=True, capture_output=True, timeout=30)

        length = ctypes.c_size_t()
        init(None, 2, 0, ctypes.byref(length))
        if not length.value:
            raise ctypes.WinError(ctypes.get_last_error())
        attributes = ctypes.create_string_buffer(length.value)
        _check(init(attributes, 2, 0, ctypes.byref(length)))

        limits = _ExtendedLimit()
        limits.BasicLimitInformation.LimitFlags = 0x2608
        limits.BasicLimitInformation.ActiveProcessLimit = active_process_limit
        limits.JobMemoryLimit = memory_limit_bytes
        job = _check(api.CreateJobObjectW(None, None))
        _check(api.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)))

        capability_sid = None
        capability = None
        if internet_client:
            well_known = _configure(advapi, "CreateWellKnownSid", [ctypes.c_int, ptr, ptr, ptr], win.BOOL)
            capability_sid = ctypes.create_string_buffer(68)
            size = win.DWORD(len(capability_sid))
            _check(well_known(85, None, capability_sid, ctypes.byref(size)))
            capability = SidAttributes(ctypes.addressof(capability_sid), 4)
        caps = SecurityCapabilities(sid, ctypes.addressof(capability) if capability is not None else None,
                                    int(capability is not None), 0)
        _check(update(attributes, 0, 0x00020009, ctypes.byref(caps), ctypes.sizeof(caps), None, None))

        startup = StartupEx(Startup(ctypes.sizeof(StartupEx)), ctypes.addressof(attributes))
        cmdline = ctypes.create_unicode_buffer(subprocess.list2cmdline(command))
        env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR", "COMSPEC") if key in os.environ}
        path_entries = [str(work), *(str(item) for item in resolved_readonly)]
        env.update(TEMP=str(work), TMP=str(work), LOCALAPPDATA=str(work), PATH=";".join(path_entries))
        env.update(environment)
        block = ctypes.create_unicode_buffer("\0".join(f"{key}={value}" for key, value in sorted(env.items())) + "\0")

        in_read, in_write = os.pipe()
        out_read, out_write = os.pipe()
        err_read, err_write = os.pipe()
        in_handle = msvcrt.get_osfhandle(in_read)
        out_handle = msvcrt.get_osfhandle(out_write)
        err_handle = msvcrt.get_osfhandle(err_write)
        handles = (win.HANDLE * 3)(in_handle, out_handle, err_handle)
        _check(update(attributes, 0, 0x00020002, handles, ctypes.sizeof(handles), None, None))
        startup.startup.flags = 0x100
        startup.startup.stdin = in_handle
        startup.startup.stdout = out_handle
        startup.startup.stderr = err_handle
        try:
            for h in handles:
                os.set_handle_inheritable(h, True)
            _check(create_proc(command[0], cmdline, None, None, True, 0x08080404,
                               block, str(resolved_cwd), ctypes.byref(startup), ctypes.byref(info)))
        finally:
            for h in handles:
                os.set_handle_inheritable(h, False)

        for fd_name in ("in_read", "out_write", "err_write"):
            fd_val = locals()[fd_name]
            if fd_val is not None:
                os.close(fd_val)
        in_read = out_write = err_write = None

        try:
            _check(api.AssignProcessToJobObject(job, info.process))
        except OSError:
            terminate_process(info.process, 125)
            raise
        if resume(info.thread) != 1:
            raise OSError("could not resume AppContainer stdio process")

        err_reader = Thread(target=drain_stderr, args=(err_read,), daemon=True)
        err_read = None
        err_reader.start()

        deadline = time.monotonic() + timeout

        def watch_limits() -> None:
            while not done_event.wait(0.05):
                if cancel is not None and cancel.is_set():
                    cancelled.set()
                    terminate_job(job, 125)
                    return
                if time.monotonic() >= deadline:
                    timed_out.set()
                    terminate_job(job, 124)
                    return

        watchdog = Thread(target=watch_limits, daemon=True)
        watchdog.start()

        stdin_file = os.fdopen(in_write, "wb", buffering=0)
        in_write = None
        stdout_file = os.fdopen(out_read, "rb", buffering=0)
        out_read = None

        yield AppContainerStdioHandle(
            stdin=stdin_file,
            stdout=stdout_file,
            stderr_bytes=lambda: bytes(err_buf),
            timed_out=timed_out,
            cancelled=cancelled,
        )
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        done_event.set()
        if watchdog is not None:
            watchdog.join(2)
        for stream in (stdin_file, stdout_file):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        for fd in (in_read, in_write, out_read, out_write, err_read, err_write):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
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
            if attributes is not None:
                delete_attrs(attributes)
            if err_reader is not None:
                err_reader.join(5)
                if err_reader.is_alive():
                    cleanup_err = CleanupUnconfirmed("AppContainer stdio stderr pipe did not close")
                    if primary_error is not None:
                        raise cleanup_err from primary_error
                    raise cleanup_err
            if icacls and sid_text:
                for ro_dir in granted_ro_dirs:
                    try:
                        subprocess.run([icacls, str(ro_dir), "/remove", f"*{sid_text}"],
                                       check=False, capture_output=True, timeout=30)
                    except (OSError, subprocess.SubprocessError):
                        pass
            free_sid(sid)
            del_res = delete_profile(name)
            if del_res != 0:
                cleanup_err = CleanupUnconfirmed(f"Disposable AppContainer profile cleanup failed (0x{del_res & 0xffffffff:08x})")
                if primary_error is not None:
                    raise cleanup_err from primary_error
                raise cleanup_err
