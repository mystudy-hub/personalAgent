"""Read-only Git repository structure inspection and safe relative path validation (V1.1)."""

from collections import Counter
import os
from pathlib import Path, PurePosixPath
import subprocess


def validate_repo_relative_path(path: str) -> str:
    """Validate a clean POSIX relative path inside a Git repository without traversal."""
    cleaned = path.strip()
    if not cleaned or cleaned.startswith("/") or "\\" in cleaned or ":" in cleaned:
        raise ValueError(f"Invalid repository relative path: {path!r}")
    posix = PurePosixPath(cleaned)
    parts = posix.parts
    if not parts or any(part in ("", ".", "..", ".git") for part in parts):
        raise ValueError(f"Unsafe repository path component: {path!r}")
    return "/".join(parts)


def _git(repo: Path, *args: str) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
    return subprocess.run(
        ["git", "--no-replace-objects", "-C", str(repo), *args],
        stdin=subprocess.DEVNULL, capture_output=True, check=True, env=env, timeout=20,
    ).stdout


def inspect_project_structure(repo: Path, ref: str = "HEAD", *, limit: int = 300) -> dict:
    """Return pinned Git commit, tracked file listing, and extension counts without reading dirty checkout."""
    commit = _git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").decode("ascii").strip()
    try:
        branch = _git(repo, "symbolic-ref", "--quiet", "HEAD").decode("ascii").strip()
    except subprocess.CalledProcessError:
        branch = "HEAD"
    raw = _git(repo, "ls-tree", "-rz", commit)
    files: list[str] = []
    ext_counts: Counter[str] = Counter()
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        header, path_bytes = entry.split(b"\t", 1)
        mode, kind, _oid = header.decode("ascii").split()
        if kind != "blob" or mode not in {"100644", "100755"}:
            continue
        rel = path_bytes.decode("utf-8", errors="replace")
        files.append(rel)
        suffix = PurePosixPath(rel).suffix.lower() or "(no ext)"
        ext_counts[suffix] += 1
    files.sort()
    return {
        "branch": branch,
        "commit": commit,
        "file_count": len(files),
        "truncated": len(files) > limit,
        "extensions": dict(ext_counts.most_common(12)),
        "files": files[:limit],
    }
