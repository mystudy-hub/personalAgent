"""Immutable, bounded authority and file deltas for the experimental tool path.

No CLI may issue or enlarge this grant. Callers bind it to a trusted task/attempt;
this module does not replace operator authentication or an OS sandbox.
"""

from dataclasses import asdict, dataclass, field
from typing import Callable
import math
import os
from pathlib import Path
import re
import stat
import time

from core.git_snapshot import SourceFile


_MAX_FILE_BYTES = 1 << 20
_MAX_TOTAL_BYTES = 4 << 20
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
             *(f"lpt{i}" for i in range(1, 10))}


def safe_project_path(path: str) -> str:
    """Portable relative path; never accept Git metadata or ambiguous components."""
    if (not isinstance(path, str) or not path or len(path) > 4096 or path.startswith("/")
            or "\\" in path or any(c in path for c in ':<>"|?*') or any(ord(c) < 32 for c in path)):
        raise ValueError("Invalid project-relative path")
    parts = path.split("/")
    if len(parts) > 32 or any(not part or len(part) > 255 or part in {".", ".."} or part.casefold() == ".git"
           or part.endswith((".", " ")) or part.split(".", 1)[0].casefold() in _RESERVED
           for part in parts):
        raise ValueError("Unsafe project-relative path")
    return path


@dataclass(frozen=True)
class ExecutionGrant:
    project_id: str
    attempt_id: str
    policy_version: int
    issued_at: float
    expires_at: float
    read_paths: tuple[str, ...]
    write_scopes: tuple[str, ...]
    model: str = "pa-tool-fixture"
    runtime: str = "wsl"
    cli_family: str = "codex"
    max_requests: int = 16
    max_file_bytes: int = _MAX_FILE_BYTES
    max_total_bytes: int = _MAX_TOTAL_BYTES
    max_files: int = 128

    def __post_init__(self):
        for value in (self.project_id, self.attempt_id, self.model):
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value):
                raise ValueError("Invalid grant identity")
        if type(self.policy_version) is not int or self.policy_version < 1:
            raise ValueError("Invalid policy version")
        for value in (self.issued_at, self.expires_at):
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError("Invalid grant clock")
        if not 0 < self.expires_at - self.issued_at <= 300:
            raise ValueError("Grant lifetime must be bounded to 300 seconds")
        if self.runtime != "wsl" or self.cli_family != "codex":
            raise ValueError("Experimental grant only supports WSL Codex")
        for value, maximum in ((self.max_requests, 32), (self.max_file_bytes, _MAX_FILE_BYTES),
                               (self.max_total_bytes, _MAX_TOTAL_BYTES), (self.max_files, 128)):
            if type(value) is not int or not 0 < value <= maximum:
                raise ValueError("Invalid grant budget")
        if (not isinstance(self.read_paths, tuple) or not self.read_paths
                or len(self.read_paths) > self.max_files or len(set(self.read_paths)) != len(self.read_paths)):
            raise ValueError("Invalid read manifest")
        if not isinstance(self.write_scopes, tuple) or not self.write_scopes:
            raise ValueError("Invalid write scopes")
        folded = set()
        for path in self.read_paths:
            safe_project_path(path)
            if path.casefold() in folded:
                raise ValueError("Case-colliding input paths")
            folded.add(path.casefold())
        for scope in self.write_scopes:
            if scope != "*":
                safe_project_path(scope.removesuffix("/"))
        if "*" in self.write_scopes and self.write_scopes != ("*",):
            raise ValueError("Wildcard scope must stand alone")

    def ensure_active(self, now: float | None = None):
        clock = time.time() if now is None else now
        if not self.issued_at <= clock < self.expires_at:
            raise PermissionError("Execution grant is not active")

    def permits_write(self, path: str) -> bool:
        safe_project_path(path)
        return any(scope == "*" or path == scope or
                   (scope.endswith("/") and path.startswith(scope)) for scope in self.write_scopes)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict):
        if not isinstance(data, dict):
            raise ValueError("Invalid execution grant")
        values = dict(data)
        for key in ("read_paths", "write_scopes"):
            if not isinstance(values.get(key), (list, tuple)):
                raise ValueError("Invalid grant path list")
            values[key] = tuple(values[key])
        try:
            return cls(**values)
        except TypeError as error:
            raise ValueError("Unknown or missing execution grant fields") from error


@dataclass(frozen=True)
class ExecutionLease:
    """Worker interpretation of a host-issued grant without shared UTC assumptions.

    Only the trusted control transport supplies remaining_seconds. The host must
    enforce its own deadline and close control EOF on expiry/cancel; active_check
    lets workers reject that closure immediately, including in model gateways.
    Original identity, scopes and budgets are forwarded unchanged.
    """
    grant: ExecutionGrant
    deadline: float
    clock: Callable[[], float] = field(default=time.monotonic, repr=False, compare=False)
    active_check: Callable[[], bool] | None = field(default=None, repr=False, compare=False)

    @classmethod
    def from_parent(cls, grant, remaining_seconds, *, clock=time.monotonic, active_check=None):
        if (type(remaining_seconds) not in (int, float) or not math.isfinite(remaining_seconds)
                or not 0 < remaining_seconds <= grant.expires_at - grant.issued_at):
            raise ValueError("Invalid parent-issued remaining lease")
        return cls(grant, clock() + remaining_seconds, clock, active_check)

    def __getattr__(self, name):
        return getattr(self.grant, name)

    def ensure_active(self, now=None):
        if ((self.active_check is not None and not self.active_check())
                or (self.clock() if now is None else now) >= self.deadline):
            raise PermissionError("Worker execution lease is not active")

    def remaining_seconds(self):
        return max(0, self.deadline - self.clock())


@dataclass(frozen=True)
class FileChange:
    operation: str
    path: str
    mode: str | None = None
    data: bytes | None = None

    def __post_init__(self):
        safe_project_path(self.path)
        if self.operation not in {"create", "update", "delete"}:
            raise ValueError("Invalid file operation")
        if self.operation == "delete":
            if self.mode is not None or self.data is not None:
                raise ValueError("Deletion cannot include file content")
        elif self.mode not in {"100644", "100755"} or not isinstance(self.data, bytes):
            raise ValueError("Expected ordinary file bytes and mode")


def validate_input_files(files: list[SourceFile], grant: ExecutionGrant):
    if (len(files) != len(grant.read_paths) or {item.path for item in files} != set(grant.read_paths)
            or any(item.mode not in {"100644", "100755"} or not isinstance(item.data, bytes)
                   or len(item.data) > grant.max_file_bytes for item in files)
            or sum(len(item.data) for item in files) > grant.max_total_bytes):
        raise ValueError("Inputs differ from grant manifest or budget")


def collect_file_changes(work: Path, inputs: list[SourceFile], grant: ExecutionGrant) -> list[FileChange]:
    """Collect only a quiesced private tree, rejecting links, types and out-of-scope edits.

    This is an output acceptance boundary, not a substitute for execution-time permissions.
    The native prototype rejects narrow write scopes because its OS profile grants the
    whole isolated copy; callers must not claim narrow scope enforcement from this check.
    """
    grant.ensure_active()
    validate_input_files(inputs, grant)
    baseline = {item.path: item for item in inputs}
    found = {}
    folded = set()
    total = 0
    nodes = 0
    for directory, dirs, names in os.walk(work, followlinks=False):
        nodes += len(dirs) + len(names)
        if nodes > grant.max_files * 32 + 128:
            raise ValueError("Candidate directory inventory exceeds grant budget")
        grant.ensure_active()
        for name in dirs:
            info = (Path(directory) / name).lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise ValueError("Linked directory in candidate")
            safe_project_path((Path(directory) / name).relative_to(work).as_posix())
        for name in names:
            full = Path(directory) / name
            rel = safe_project_path(full.relative_to(work).as_posix())
            info = full.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or getattr(info, "st_file_attributes", 0) & 0x400):
                raise ValueError("Expected private ordinary candidate file")
            if rel.casefold() in folded or info.st_size > grant.max_file_bytes:
                raise ValueError("Case collision or oversized candidate file")
            folded.add(rel.casefold())
            # No command is running during collection. O_NOFOLLOW also rejects a replaced leaf.
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            fd = os.open(full, flags)
            try:
                current = os.fstat(fd)
                if (not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
                        or (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)):
                    raise ValueError("Unstable candidate file")
                with os.fdopen(fd, "rb", closefd=False) as stream:
                    data = stream.read(grant.max_file_bytes + 1)
                if len(data) != current.st_size or len(data) > grant.max_file_bytes:
                    raise ValueError("Unstable or oversized candidate content")
            finally:
                os.close(fd)
            mode = baseline[rel].mode if os.name == "nt" and rel in baseline else (
                "100755" if os.name != "nt" and current.st_mode & 0o111 else "100644")
            found[rel] = SourceFile(rel, mode, data)
            total += len(data)
            if len(found) > grant.max_files or total > grant.max_total_bytes:
                raise ValueError("Candidate exceeds grant budget")
    changes = []
    for path in sorted(set(baseline) | set(found)):
        old, new = baseline.get(path), found.get(path)
        if old == new:
            continue
        if not grant.permits_write(path):
            raise PermissionError("Candidate modified a non-writable path")
        if old is not None and new is not None and old.mode != new.mode:
            raise PermissionError("File mode changes are not authorized")
        if new is None:
            changes.append(FileChange("delete", path))
        else:
            changes.append(FileChange("update" if old else "create", path, new.mode, new.data))
    grant.ensure_active()
    return changes
