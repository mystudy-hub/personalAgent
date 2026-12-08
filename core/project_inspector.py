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


def normalize_allowed_path(path: str) -> str:
    """A trailing slash denotes a recursive directory grant."""
    clean = validate_repo_relative_path(path)
    return clean + "/" if path.strip().endswith("/") else clean


def expand_allowed_paths(repo: Path, ref: str, rules: list[str]) -> list[str]:
    """Materialize directory grants from ordinary files in one Git revision."""
    files = dict.fromkeys(path for path in rules if not path.endswith("/"))
    directories = tuple(path for path in rules if path.endswith("/"))
    if directories:
        for path in inspect_project_structure(repo, ref, limit=None)["files"]:
            if path.startswith(directories):
                files[path] = None
    return list(files)


def inspect_project_structure(repo: Path, ref: str = "HEAD", *, limit: int | None = 300) -> dict:
    """Return pinned Git commit, tracked file listing, and extension counts without reading dirty checkout."""
    commit = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode("ascii").strip()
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
        try:
            rel = path_bytes.decode("utf-8")
            if validate_repo_relative_path(rel) != rel:
                continue
        except ValueError:
            continue
        files.append(rel)
        suffix = PurePosixPath(rel).suffix.lower() or "(no ext)"
        ext_counts[suffix] += 1
    files.sort()
    return {
        "branch": branch,
        "commit": commit,
        "file_count": len(files),
        "truncated": limit is not None and len(files) > limit,
        "extensions": dict(ext_counts.most_common(12)),
        "files": files[:limit],
    }
