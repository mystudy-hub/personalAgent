"""Host-side Git ref operations for an already persisted delivery decision."""

import hashlib
import os
from pathlib import Path
import re
import subprocess


class DeliveryConflict(RuntimeError):
    pass


def delivery_diff(repo: Path, base: str, candidate: str) -> bytes:
    for oid in (base, candidate):
        if not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", oid):
            raise ValueError("expected full object ID")
    result = _git(repo, "diff", "--no-ext-diff", "--no-textconv", "--binary",
                  "--full-index", "--no-color", "--no-renames", base, candidate, "--")
    result.check_returncode()
    return result.stdout


def check_delivery_digest(repo, base, candidate, expected):
    if hashlib.sha256(delivery_diff(repo, base, candidate)).hexdigest() != expected:
        raise DeliveryConflict("candidate diff differs from the approved digest")


def delivery_paths(repo: Path, base: str, candidate: str) -> list[str]:
    for oid in (base, candidate):
        if not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", oid):
            raise ValueError("expected full object ID")
    result = _git(repo, "diff", "--name-only", "-z", "--no-renames", base, candidate, "--")
    result.check_returncode()
    return [item.decode("utf-8", errors="surrogateescape")
            for item in result.stdout.split(b"\0") if item]


def _git(repo: Path, *args: str, data: bytes | None = None):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
    return subprocess.run(
        ["git", "--no-replace-objects", "-c", f"core.hooksPath={os.devnull}",
         "-C", str(repo), *args],
        input=data, capture_output=True, env=env, timeout=30,
    )


def _check_branch(repo: Path, ref: str) -> None:
    if not ref.startswith("refs/heads/") or _git(repo, "check-ref-format", ref).returncode:
        raise ValueError("expected a full local branch reference")
    symbolic = _git(repo, "symbolic-ref", "--quiet", ref)
    if symbolic.returncode != 1:
        raise DeliveryConflict("expected a direct local branch")


def read_delivery_ref(repo: Path, target: str) -> str | None:
    _check_branch(repo, target)
    result = _git(repo, "rev-parse", "--verify", "--quiet", target)
    if result.returncode == 1:
        return None
    result.check_returncode()
    return result.stdout.strip().decode("ascii")


def create_delivery_ref(repo: Path, base_ref: str, base: str, target: str, candidate: str) -> str:
    """Atomically verify the baseline and create a new branch; never overwrite."""
    _check_branch(repo, base_ref)
    _check_branch(repo, target)
    if target == base_ref:
        raise ValueError("delivery requires a new branch")
    worktrees = _git(repo, "worktree", "list", "--porcelain", "-z")
    worktrees.check_returncode()
    if b"branch " + target.encode() in worktrees.stdout.split(b"\0"):
        raise DeliveryConflict("delivery branch is checked out in a worktree")
    for oid in (base, candidate):
        if not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", oid):
            raise ValueError("expected full object ID")
    parents = _git(repo, "rev-list", "--parents", "-n", "1", candidate)
    parents.check_returncode()
    if parents.stdout.decode("ascii").split() != [candidate, base]:
        raise DeliveryConflict("candidate must be a commit with exactly the approved parent")
    commands = f"start\nverify {base_ref} {base}\ncreate {target} {candidate}\nprepare\ncommit\n"
    result = _git(repo, "update-ref", "--no-deref", "--stdin", data=commands.encode())
    if result.returncode:
        raise DeliveryConflict("Git could not verify the baseline and create the new branch")
    if read_delivery_ref(repo, target) != candidate:
        raise DeliveryConflict("delivery branch readback differs from approved candidate")
    return candidate
