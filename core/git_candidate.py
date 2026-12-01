"""Construct the fixed CSV workflow's candidate in host-owned Git storage."""

import os
from pathlib import Path
import subprocess
from tempfile import TemporaryFile

from core.git_snapshot import SourceFile, read_source_files
from core.git_delivery import DeliveryConflict, check_delivery_digest, delivery_paths


def _git(repo, *args, data=None):
    environment = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
    return subprocess.run(
        ["git", "--no-replace-objects", "-c", f"core.hooksPath={os.devnull}",
         "-C", str(repo), *args], input=data, capture_output=True,
        env=environment, check=True, timeout=120,
    ).stdout


def _transfer_pack(source, destination, revisions):
    # Spool on the trusted host so repository history never enters worker memory.
    environment = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
    with TemporaryFile() as pack:
        subprocess.run(["git", "--no-replace-objects", "-C", str(source), "pack-objects",
                        "--stdout", "--revs"], input=revisions.encode("ascii"), stdout=pack,
                       stderr=subprocess.PIPE, env=environment, check=True, timeout=120)
        pack.seek(0)
        subprocess.run(["git", "--no-replace-objects", "-C", str(destination), "index-pack",
                        "--stdin", "--strict"], stdin=pack, capture_output=True,
                       env=environment, check=True, timeout=120)


def build_candidate(repo: Path, storage: Path, base: str, writable: set[str],
                    returned: list[SourceFile]) -> str:
    baseline = {item.path: item for item in read_source_files(repo, base, writable)}
    if len(returned) != len(writable) or {item.path for item in returned} != writable:
        raise ValueError("candidate paths differ from the authorized output set")
    if any(item.mode != baseline[item.path].mode for item in returned):
        raise ValueError("CSV workflow does not authorize file mode changes")
    storage.mkdir(parents=True, exist_ok=False)
    object_format = "sha256" if len(base) == 64 else "sha1"
    _git(storage, "init", "--bare", "--template=", f"--object-format={object_format}")
    _transfer_pack(repo, storage, base + "\n")
    _git(storage, "read-tree", base)
    for item in returned:
        oid = _git(storage, "hash-object", "-w", "--stdin", data=item.data).strip()
        entry = item.mode.encode() + b" " + oid + b"\t" + os.fsencode(item.path) + b"\0"
        _git(storage, "update-index", "-z", "--index-info", data=entry)
    tree = _git(storage, "write-tree").strip().decode("ascii")
    if tree == _git(storage, "rev-parse", base + "^{tree}").strip().decode("ascii"):
        raise ValueError("candidate contains no changes")
    candidate = _git(storage, "-c", "user.name=PersonalAgent", "-c", "user.email=worker@localhost",
                     "commit-tree", tree, "-p", base, "-m", "Reviewed workflow candidate")
    candidate = candidate.strip().decode("ascii")
    _git(storage, "update-ref", "refs/heads/candidate", candidate)
    return candidate


def import_reviewed_candidate(storage: Path, repo: Path, base: str, candidate: str, digest: str):
    check_delivery_digest(storage, base, candidate, digest)
    parents = _git(storage, "rev-list", "--parents", "-n", "1", candidate).decode().split()
    if parents != [candidate, base]:
        raise DeliveryConflict("stored candidate ancestry differs from approval")
    _transfer_pack(storage, repo, f"{candidate}\n^{base}\n")


def combine_candidates(repo: Path, storage: Path, base: str,
                       sources: list[tuple[Path, str, str, set[str]]]) -> str:
    """Build one delivery candidate from disjoint edits against the same parent."""
    changes = {}
    for source, candidate, digest, authorized_paths in sources:
        check_delivery_digest(source, base, candidate, digest)
        parents = _git(source, "rev-list", "--parents", "-n", "1", candidate).decode().split()
        if parents != [candidate, base]:
            raise DeliveryConflict("candidate ancestry differs from the integration baseline")
        paths = set(delivery_paths(source, base, candidate))
        if not paths or not paths <= authorized_paths or paths.intersection(changes):
            raise DeliveryConflict("candidate paths overlap or exceed the node's write scope")
        changes.update((item.path, item) for item in read_source_files(source, candidate, paths))
    return build_candidate(repo, storage, base, set(changes), list(changes.values()))
