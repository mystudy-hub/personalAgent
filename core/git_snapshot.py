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

    def git(*args: str, data=None) -> bytes:
        return subprocess.run(
            ["git", "--no-replace-objects", "-C", str(repo), *args],
            input=data, stdin=subprocess.DEVNULL if data is None else None, capture_output=True, check=True,
            env=environment, timeout=30,
        ).stdout

    if git("cat-file", "-t", commit).strip() != b"commit":
        raise ValueError("source must be a commit")
    entries = []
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
        entries.append((path, mode, oid))
    if len(entries) != len(approved_paths):
        raise ValueError("approved source file missing from commit")
    if not entries:
        return []

    # Only object IDs from authorized regular files ever enter the batch. Read by byte
    # length, never by line, because blobs may contain arbitrary binary data.
    ids = dict.fromkeys(oid.encode("ascii") for _, _, oid in entries)
    response = git("cat-file", "--batch", data=b"".join(oid + b"\n" for oid in ids))
    blobs = {}
    offset = 0
    for oid in ids:
        end = response.index(b"\n", offset)
        header = response[offset:end].split()
        if len(header) != 3 or header[:2] != [oid, b"blob"] or not header[2].isdigit():
            raise ValueError("Unexpected Git blob header")
        start = end + 1
        offset = start + int(header[2])
        if response[offset:offset + 1] != b"\n":
            raise ValueError("Incomplete Git blob")
        blobs[oid.decode("ascii")] = response[start:offset]
        offset += 1
    if offset != len(response):
        raise ValueError("Unexpected Git batch data")
    return [SourceFile(path, mode, blobs[oid]) for path, mode, oid in entries]
