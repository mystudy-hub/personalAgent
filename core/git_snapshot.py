"""Read approved regular files from a pinned Git commit for the M3 worker."""

from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess


@dataclass(frozen=True)
class SourceFile:
    path: str
    mode: str
    data: bytes


def read_source_files(repo: Path, commit: str, approved_paths: set[str]) -> list[SourceFile]:
    """Read Git object bytes without checkout filters or archive substitutions."""
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit):
        raise ValueError("expected a full commit object ID")

    environment = {key: value for key, value in os.environ.items()
                   if not key.upper().startswith("GIT_")}
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_NO_LAZY_FETCH="1")

    def git(*args: str) -> bytes:
        return subprocess.run(
            ["git", "--no-replace-objects", "-C", str(repo), *args],
            stdin=subprocess.DEVNULL, capture_output=True, check=True,
            env=environment, timeout=30,
        ).stdout

    if git("cat-file", "-t", commit).strip() != b"commit":
        raise ValueError("source must be a commit")
    files = []
    for entry in git("ls-tree", "-rz", commit).split(b"\0"):
        if not entry:
            continue
        header, path_bytes = entry.split(b"\t", 1)
        path = path_bytes.decode("utf-8", errors="surrogateescape")
        if path not in approved_paths:
            continue
        mode, kind, oid = header.decode("ascii").split()
        if kind != "blob" or mode not in {"100644", "100755"}:
            raise ValueError(f"unsupported source file mode at {path!r}")
        files.append(SourceFile(path, mode, git("cat-file", "blob", oid)))
    if len(files) != len(approved_paths):
        raise ValueError("approved source file missing from commit")
    return files
