"""Construct repository and CSV candidates in host-owned Git storage."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryFile
import time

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
                    returned: list[SourceFile], *, operations=None) -> str:
    create = set(operations.additions) if operations else set()
    remove = set(operations.removals) if operations else set()
    baseline = {item.path: item for item in read_source_files(repo, base, (writable - create) | remove)}
    if create - writable or remove & writable:
        raise ValueError("Invalid file operation manifest")
    if len(returned) != len(writable) or {item.path for item in returned} != writable:
        raise ValueError("candidate paths differ from the authorized output set")
    if any(item.path not in create and item.mode != baseline[item.path].mode for item in returned):
        raise ValueError("This workflow does not authorize file mode changes")
    storage.mkdir(parents=True, exist_ok=False)
    object_format = "sha256" if len(base) == 64 else "sha1"
    _git(storage, "init", "--bare", "--template=", f"--object-format={object_format}")
    _transfer_pack(repo, storage, base + "\n")
    _git(storage, "read-tree", base)
    for path in sorted(remove):
        entry = b"0 " + b"0" * len(base) + b"\t" + path.encode() + b"\0"
        _git(storage, "update-index", "-z", "--index-info", data=entry)
    for item in returned:
        oid = _git(storage, "hash-object", "-w", "--stdin", data=item.data).strip()
        entry = item.mode.encode() + b" " + oid + b"\t" + item.path.encode() + b"\0"
        _git(storage, "update-index", "-z", "--index-info", data=entry)
    tree = _git(storage, "write-tree").strip().decode("ascii")
    if tree == _git(storage, "rev-parse", base + "^{tree}").strip().decode("ascii"):
        raise ValueError("candidate contains no changes")
    candidate = _git(storage, "-c", "user.name=PersonalAgent", "-c", "user.email=worker@localhost",
                     "commit-tree", tree, "-p", base, "-m", "Reviewed workflow candidate")
    candidate = candidate.strip().decode("ascii")
    if operations:
        operations.validate_diff(storage, base, candidate, writable | remove)
    _git(storage, "update-ref", "refs/heads/candidate", candidate)
    return candidate


def build_candidate_changes(repo: Path, storage: Path, base: str, grant, changes) -> str:
    """Experimental create/update/delete import; never delete filtered-out baseline files.

    The regular workflow requires separate explicit operations. Git history stays in host storage and
    the worker's synthetic tree or commits never become the source ancestry.
    """
    from core.execution_grant import FileChange, validate_input_files

    grant.ensure_active()
    inputs = read_source_files(repo, base, set(grant.read_paths))
    validate_input_files(inputs, grant)
    visible = {item.path: item for item in inputs}
    original = {}
    for entry in _git(repo, "ls-tree", "-rz", base).split(b"\0"):
        if entry:
            header, raw_path = entry.split(b"\t", 1)
            original[os.fsdecode(raw_path)] = header.split()[0].decode("ascii")
    folded_original = {path.casefold() for path in original}
    changes = tuple(changes)
    if (not changes or len(changes) > grant.max_files * 2
            or any(not isinstance(item, FileChange) for item in changes)
            or len({item.path for item in changes}) != len(changes)):
        raise ValueError("Invalid candidate change manifest")
    folded_changes = set()
    total = 0
    for item in changes:
        if not grant.permits_write(item.path) or item.path.casefold() in folded_changes:
            raise PermissionError("Unauthorized or case-colliding candidate path")
        folded_changes.add(item.path.casefold())
        if item.operation == "create":
            if item.path.casefold() in folded_original:
                raise PermissionError("Create cannot replace an existing or hidden baseline path")
        elif item.path not in visible:
            raise PermissionError("Update/delete requires a visible baseline file")
        if item.operation == "update" and item.mode != visible[item.path].mode:
            raise PermissionError("File mode change is not authorized")
        if item.operation == "update" and item.data == visible[item.path].data:
            raise ValueError("No-op update is not a candidate change")
        if item.data is not None:
            total += len(item.data)
            if len(item.data) > grant.max_file_bytes or total > grant.max_total_bytes:
                raise ValueError("Candidate changes exceed grant budget")
    deleted = {item.path for item in changes if item.operation == "delete"}
    remaining = {path.casefold() for path in original if path not in deleted}
    created = {item.path.casefold() for item in changes if item.operation == "create"}
    final_paths = remaining | created
    for path in final_paths:
        parts = path.split("/")
        if any("/".join(parts[:end]) in final_paths for end in range(1, len(parts))):
            raise PermissionError("Candidate file/directory conflict would affect baseline paths")
    storage.mkdir(parents=True, exist_ok=False)
    object_format = "sha256" if len(base) == 64 else "sha1"
    _git(storage, "init", "--bare", "--template=", f"--object-format={object_format}")
    _transfer_pack(repo, storage, base + "\n")
    _git(storage, "read-tree", base)
    for item in changes:
        if item.operation == "delete":
            entry = b"0 " + b"0" * len(base) + b"\t" + os.fsencode(item.path) + b"\0"
            _git(storage, "update-index", "-z", "--index-info", data=entry)
        else:
            oid = _git(storage, "hash-object", "-w", "--stdin", data=item.data).strip()
            entry = item.mode.encode("ascii") + b" " + oid + b"\t" + os.fsencode(item.path) + b"\0"
            _git(storage, "update-index", "-z", "--index-info", data=entry)
    tree = _git(storage, "write-tree").strip().decode("ascii")
    if tree == _git(repo, "rev-parse", base + "^{tree}").strip().decode("ascii"):
        raise ValueError("Candidate contains no changes")
    actual_paths = set(os.fsdecode(path) for path in _git(storage, "diff", "--no-renames", "--no-ext-diff",
                       "--no-textconv", "--name-only", "-z", base, tree).split(b"\0") if path)
    if actual_paths != {item.path for item in changes}:
        raise PermissionError("Imported Git tree differs from the authorized change manifest")
    grant.ensure_active()
    candidate = _git(storage, "-c", "user.name=PersonalAgent", "-c", "user.email=worker@localhost",
                     "commit-tree", tree, "-p", base, "-m", "Experimental isolated-tool candidate")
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


def _remove_readonly(func, path, _exc):
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    func(path)


def _norm_store_path(raw: str | Path) -> str:
    return os.path.normcase(str(Path(raw).resolve()))


def prune_candidate_stores(
    manager,
    *,
    min_age_seconds: float = 3600.0,
    now: float | None = None,
) -> list[Path]:
    """Safely reclaim terminal candidates/*.git stores while preserving all referenced or live stores."""
    if min_age_seconds < 0:
        raise ValueError("min_age_seconds must be non-negative")
    candidates_dir = manager.database.resolve().parent / "candidates"
    if not candidates_dir.is_dir():
        return []

    protected_paths: set[str] = set()
    active_attempt_ids: set[str] = set()
    with manager.connection() as db:
        # 1. Protect candidate_stores for active (non-terminal) approvals awaiting decision or delivery,
        #    plus any approval currently held under an unexpired delivery claim lease.
        clock_now = manager.clock()
        for row in db.execute(
            """SELECT a.candidate_store
               FROM delivery_approvals a
               JOIN tasks t ON a.task_id = t.id
               WHERE a.candidate_store IS NOT NULL
                 AND (
                     (t.status NOT IN ('SUCCEEDED', 'CANCELLED', 'FAILED')
                      AND (a.decision IS NULL OR (a.decision = 'approve' AND a.receipt IS NULL)))
                     OR (a.delivery_claim_token IS NOT NULL
                         AND a.delivery_lease_until IS NOT NULL
                         AND a.delivery_lease_until > ?)
                 )""",
            (clock_now,),
        ):
            protected_paths.add(_norm_store_path(row["candidate_store"]))

        # 2. Protect any candidate_store referenced in artifacts of non-terminal tasks
        #    (covers pending reviews, parallel partial candidates awaiting merge, and blocked tasks).
        for row in db.execute(
            """SELECT ar.payload
               FROM artifacts ar
               JOIN tasks t ON ar.task_id = t.id
               WHERE t.status NOT IN ('SUCCEEDED', 'CANCELLED', 'FAILED')"""
        ):
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError):
                continue
            store_path = payload.get("candidate_store") if isinstance(payload, dict) else None
            if isinstance(store_path, str) and store_path:
                protected_paths.add(_norm_store_path(store_path))

        # 3. Protect stores being created by currently open attempts.
        for row in db.execute("SELECT id FROM attempts WHERE outcome IS NULL"):
            active_attempt_ids.add(row["id"])

    cutoff = (time.time() if now is None else now) - min_age_seconds
    candidates_root = candidates_dir.resolve()
    removed: list[Path] = []
    for entry in sorted(candidates_dir.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_dir() or not entry.name.endswith(".git"):
            continue
        resolved = entry.resolve()
        if resolved.parent != candidates_root:
            continue
        if _norm_store_path(resolved) in protected_paths:
            continue
        stem = entry.name[:-4]
        if any(stem == aid or stem.startswith(aid + "-") for aid in active_attempt_ids):
            continue
        try:
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        if min_age_seconds > 0 and mtime > cutoff:
            continue
        if sys.version_info >= (3, 12):
            shutil.rmtree(entry, onexc=_remove_readonly)
        else:
            shutil.rmtree(entry, onerror=_remove_readonly)
        removed.append(entry)
    return removed
