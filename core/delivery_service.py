"""Out-of-lock Git delivery orchestration with recoverable SQLite claim leases."""

from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from threading import Event
import json
from pathlib import Path
import subprocess
from uuid import uuid4

from core.git_candidate import import_reviewed_candidate
from core.execution_diagnostics import redact_diagnostic
from core.workflow_options import workflow
from core.git_delivery import (
    DeliveryConflict,
    check_delivery_digest,
    create_delivery_ref,
    read_delivery_ref,
)


DEFAULT_DELIVERY_LEASE_SECONDS = 60.0


@dataclass(frozen=True)
class DeliveryClaim:
    approval: dict
    claim_token: str
    lease_until: float
    claimed_at: float


@dataclass(frozen=True)
class DeliveryOutcome:
    kind: str  # "prepare" | "completed" | "interrupted" | "blocked" | "fenced"
    operation_id: str | None = None
    commit: str | None = None
    pending_action: str | None = None
    reason: str | None = None
    verified_runs: list[dict] | None = None


def claim_delivery(manager, project_ids=None, *,
                   lease_seconds: float = DEFAULT_DELIVERY_LEASE_SECONDS) -> DeliveryClaim | None:
    """Short write transaction: claim one approved, unleased (or lease-expired) delivery."""
    if not 0 < lease_seconds <= 86400:
        raise ValueError("Invalid delivery lease duration")
    scope = json.dumps(sorted(project_ids)) if project_ids is not None else None
    precheck_query = """SELECT a.id FROM delivery_approvals a
                        JOIN tasks t ON a.task_id=t.id AND a.project_id=t.project_id
                        WHERE a.decision='approve' AND a.receipt IS NULL AND t.status='RUNNING'
                        AND (? IS NULL OR t.project_id IN (SELECT value FROM json_each(?)))
                        AND (a.delivery_lease_until IS NULL OR a.delivery_lease_until <= ?)
                        ORDER BY a.rowid LIMIT 1"""
    with manager.connection() as db:
        pending = db.execute(precheck_query, (scope, scope, manager.clock())).fetchone()
    if pending is None:
        return None

    claim_query = """SELECT a.*, p.path, t.pending_action FROM delivery_approvals a
                     JOIN tasks t ON a.task_id=t.id AND a.project_id=t.project_id
                     JOIN projects p ON p.id=t.project_id
                     WHERE a.decision='approve' AND a.receipt IS NULL AND t.status='RUNNING'
                     AND (? IS NULL OR t.project_id IN (SELECT value FROM json_each(?)))
                     AND (a.delivery_lease_until IS NULL OR a.delivery_lease_until <= ?)
                     ORDER BY a.rowid LIMIT 1"""
    with manager.connection(write=True) as db:
        now = manager.clock()
        row = db.execute(claim_query, (scope, scope, now)).fetchone()
        if row is None:
            return None
        claim_token = uuid4().hex
        lease_until = now + lease_seconds
        updated = db.execute(
            """UPDATE delivery_approvals
               SET delivery_claim_token=?, delivery_lease_until=?
               WHERE id=? AND receipt IS NULL
                 AND (delivery_lease_until IS NULL OR delivery_lease_until <= ?)""",
            (claim_token, lease_until, row["id"], now),
        )
        if updated.rowcount != 1:
            return None
        return DeliveryClaim(
            approval=dict(row),
            claim_token=claim_token,
            lease_until=lease_until,
            claimed_at=now,
        )


def renew_and_check_delivery(
    manager,
    approval_id: str,
    claim_token: str,
    *,
    lease_seconds: float = DEFAULT_DELIVERY_LEASE_SECONDS,
) -> tuple[bool, str | None]:
    """Short write transaction: verify ownership & task control state, then extend delivery lease.

    Returns ``(owned, pending_action)``:
    - ``(False, None)`` when the claim token no longer owns the approval or the task is not RUNNING.
    - ``(True, pending_action)`` when cancel/pause was requested; caller must abort before mutating Git.
    - ``(True, None)`` when ownership is confirmed, no control action is pending, and lease was extended.
    """
    with manager.connection(write=True) as db:
        row = db.execute(
            """SELECT a.receipt, a.delivery_claim_token, t.status, t.pending_action
               FROM delivery_approvals a
               JOIN tasks t ON a.task_id=t.id AND a.project_id=t.project_id
               WHERE a.id=?""",
            (approval_id,),
        ).fetchone()
        if (row is None or row["receipt"] is not None
                or row["delivery_claim_token"] != claim_token
                or row["status"] != "RUNNING"):
            return False, None
        if row["pending_action"]:
            return True, row["pending_action"]
        lease_until = manager.clock() + lease_seconds
        updated = db.execute(
            """UPDATE delivery_approvals
               SET delivery_lease_until=?
               WHERE id=? AND delivery_claim_token=? AND receipt IS NULL""",
            (lease_until, approval_id, claim_token),
        )
        return updated.rowcount == 1, None


def renew_delivery_claim(manager, approval_id: str, claim_token: str, *,
                         lease_seconds: float = DEFAULT_DELIVERY_LEASE_SECONDS) -> bool:
    """Short write transaction: extend delivery lease only while owned, RUNNING, and uninterrupted."""
    owned, pending_action = renew_and_check_delivery(
        manager, approval_id, claim_token, lease_seconds=lease_seconds,
    )
    return owned and pending_action is None


def _interpret_renew(result) -> DeliveryOutcome | None:
    if isinstance(result, tuple):
        owned, pending_action = result
    else:
        owned, pending_action = bool(result), None
    if not owned:
        return DeliveryOutcome("fenced")
    if pending_action:
        return DeliveryOutcome("interrupted", pending_action=pending_action)
    return None


def _verify_import(claim, plan, env, renew, lease_seconds, recheck):
    """Run outside the SQLite lock. Cancel the supervised command on lost ownership or user control."""
    from core.repo_execution import retest_candidate

    snapshot = plan["execution_snapshot"]
    cfg = snapshot["config"]
    options = workflow(plan)
    approval = claim.approval
    if cfg["regression_runtime"] == "windows":
        if snapshot.get("trusted_direct") != env.get("windows_trusted_direct", False):
            raise DeliveryConflict("Windows 执行模式已变更，请重新预检。")
        backend = {k: env.get(k) for k in ("windows_python", "windows_trusted_direct")}
    else:
        backend = {k: env.get(k) for k in ("distro", "user")}
    commands = [cfg["test_command"], *options.additional_tests]
    paths = options.candidate_files(snapshot["read_files"])
    baseline = None
    if plan.get("require_failing_baseline"):
        summary = json.loads(approval["evidence"]).get("test_summary") or {}
        baseline = summary.get("baseline")
    cancel = Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(retest_candidate, Path(approval["path"]), approval["candidate"], paths,
                              commands, cancel=cancel, baseline=baseline, recheck=recheck, **backend)
        try:
            while not wait([pending], timeout=min(1, lease_seconds / 3)).done:
                interrupted = _interpret_renew(renew())
                if interrupted:
                    cancel.set()
                    try:
                        pending.result()
                    except InterruptedError:
                        pass
                    return interrupted
            return pending.result()
        finally:
            cancel.set()


def execute_delivery_git(
    claim: DeliveryClaim,
    *,
    clock,
    renew,
    read_ref=read_delivery_ref,
    check_digest=check_delivery_digest,
    import_candidate=import_reviewed_candidate,
    create_ref=create_delivery_ref,
    check_authorization=None,
    verify_import=None,
) -> DeliveryOutcome:
    """Run all external Git verification, pack import, and ref creation outside any SQLite lock."""
    approval = claim.approval
    repo = Path(approval["path"])
    try:
        actual = read_ref(repo, approval["target"])
        if actual is not None:
            if not approval["operation_id"] or actual != approval["candidate"]:
                raise DeliveryConflict(f"Delivery target already points to {actual}")
            return DeliveryOutcome("completed", commit=actual)
        if approval["pending_action"]:
            return DeliveryOutcome("interrupted", pending_action=approval["pending_action"])
        if check_authorization:
            check_authorization()
        if clock() >= approval["expires_at"]:
            raise DeliveryConflict("Delivery approval expired")
        if read_ref(repo, approval["base_ref"]) != approval["base"]:
            raise DeliveryConflict("Approved baseline has changed")
        store = Path(approval["candidate_store"]) if approval["candidate_store"] else repo
        check_digest(store, approval["base"], approval["candidate"], approval["diff_digest"])
        if not approval["operation_id"]:
            return DeliveryOutcome("prepare", operation_id=uuid4().hex)
        stop_outcome = _interpret_renew(renew())
        if stop_outcome is not None:
            return stop_outcome
        if approval["candidate_store"]:
            import_candidate(store, repo, approval["base"], approval["candidate"], approval["diff_digest"])
            stop_outcome = _interpret_renew(renew())
            if stop_outcome is not None:
                return stop_outcome
        if check_authorization:
            check_authorization()
        runs = None
        if verify_import:
            try:
                runs = verify_import(renew)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                raise DeliveryConflict("交付复测失败，未创建分支。 " + redact_diagnostic(str(error))) from error
            if isinstance(runs, DeliveryOutcome):
                return runs
            if not runs:
                raise DeliveryConflict("交付复测缺少记录，未创建分支。")
            if check_authorization:
                check_authorization()
            stop_outcome = _interpret_renew(renew())
            if stop_outcome is not None:
                return stop_outcome
        if clock() >= approval["expires_at"]:
            raise DeliveryConflict("Delivery approval expired")
        actual = create_ref(
            repo, approval["base_ref"], approval["base"],
            approval["target"], approval["candidate"],
        )
        return DeliveryOutcome("completed", commit=actual, verified_runs=runs)
    except (ValueError, DeliveryConflict, subprocess.SubprocessError, OSError) as error:
        return DeliveryOutcome("blocked", reason=str(error))


def finalize_delivery(manager, claim: DeliveryClaim, outcome: DeliveryOutcome) -> bool:
    """Short write transaction: conditionally commit delivery outcome fenced by claim_token."""
    if outcome.kind == "fenced":
        return False
    approval_id = claim.approval["id"]
    with manager.connection(write=True) as db:
        row = db.execute("SELECT * FROM delivery_approvals WHERE id=?", (approval_id,)).fetchone()
        if row is None or row["receipt"] is not None or row["delivery_claim_token"] != claim.claim_token:
            return False
        task = manager._load(db, row["task_id"])
        if task["status"] != "RUNNING":
            db.execute(
                """UPDATE delivery_approvals
                   SET delivery_claim_token=NULL, delivery_lease_until=NULL
                   WHERE id=? AND delivery_claim_token=?""",
                (approval_id, claim.claim_token),
            )
            return False

        if outcome.kind == "prepare":
            if task["pending_action"]:
                paused = task["pending_action"] == "pause"
                db.execute(
                    """UPDATE delivery_approvals
                       SET delivery_claim_token=NULL, delivery_lease_until=NULL
                       WHERE id=? AND delivery_claim_token=?""",
                    (approval_id, claim.claim_token),
                )
                manager._transition(
                    db, task, "delivery.interrupted",
                    status="PAUSED" if paused else "CANCELLED",
                    resume_status="RUNNING" if paused else None,
                    pending_action=None,
                )
                return True
            db.execute(
                """UPDATE delivery_approvals
                   SET operation_id=COALESCE(operation_id, ?),
                       delivery_claim_token=NULL, delivery_lease_until=NULL
                   WHERE id=? AND delivery_claim_token=?""",
                (outcome.operation_id, approval_id, claim.claim_token),
            )
            return True

        if outcome.kind == "interrupted":
            paused = (task["pending_action"] or outcome.pending_action) == "pause"
            db.execute(
                """UPDATE delivery_approvals
                   SET delivery_claim_token=NULL, delivery_lease_until=NULL
                   WHERE id=? AND delivery_claim_token=?""",
                (approval_id, claim.claim_token),
            )
            manager._transition(
                db, task, "delivery.interrupted",
                status="PAUSED" if paused else "CANCELLED",
                resume_status="RUNNING" if paused else None,
                pending_action=None,
            )
            return True

        if outcome.kind == "blocked":
            db.execute(
                """UPDATE delivery_approvals
                   SET delivery_claim_token=NULL, delivery_lease_until=NULL
                   WHERE id=? AND delivery_claim_token=?""",
                (approval_id, claim.claim_token),
            )
            manager._transition(
                db, task, "delivery.blocked", status="BLOCKED",
                pending_action=None, blocked_reason=outcome.reason,
            )
            return True

        if outcome.kind == "completed":
            db.execute(
                """UPDATE delivery_approvals
                   SET receipt=?, delivery_claim_token=NULL, delivery_lease_until=NULL
                   WHERE id=? AND delivery_claim_token=?""",
                (outcome.commit, approval_id, claim.claim_token),
            )
            detail = {
                "operation_id": row["operation_id"],
                "ref": row["target"],
                "commit": outcome.commit,
            }
            if outcome.verified_runs:
                detail["verified_runs"] = outcome.verified_runs
            if task["pending_action"]:
                detail["superseded_pending_action"] = task["pending_action"]
            manager._transition(
                db, task, "delivery.completed", status="SUCCEEDED", pending_action=None,
                detail=detail,
            )
            return True

        raise ValueError(f"Unsupported delivery outcome: {outcome.kind!r}")


def deliver_next_approval(
    manager,
    *,
    project_ids=None,
    lease_seconds: float = DEFAULT_DELIVERY_LEASE_SECONDS,
    read_ref=read_delivery_ref,
    check_digest=check_delivery_digest,
    import_candidate=import_reviewed_candidate,
    create_ref=create_delivery_ref,
    regression_env=None,
) -> bool:
    claim = claim_delivery(manager, project_ids=project_ids, lease_seconds=lease_seconds)
    if claim is None:
        return False
    task = manager.get_task(claim.approval["task_id"])
    plan = task.get("plan") or {}
    requested = workflow(plan).retest_before_delivery

    def recheck():
        if plan.get("template") in ("multi_step", "repo_change"):
            manager.execution_config(task)
        if requested and not json.loads(claim.approval["evidence"]).get("retest_before_delivery"):
            raise DeliveryConflict("审批记录缺少交付复测授权。")

    def verify(renew):
        def check_command():
            recheck()
            if manager.clock() >= claim.approval["expires_at"]:
                raise DeliveryConflict("Delivery approval expired")
        return _verify_import(claim, plan, regression_env or {}, renew, lease_seconds, check_command)

    outcome = execute_delivery_git(
        claim,
        check_authorization=recheck,
        verify_import=verify if requested else None,
        clock=manager.clock,
        renew=lambda: renew_and_check_delivery(
            manager, claim.approval["id"], claim.claim_token, lease_seconds=lease_seconds,
        ),
        read_ref=read_ref,
        check_digest=check_digest,
        import_candidate=import_candidate,
        create_ref=create_ref,
    )
    return finalize_delivery(manager, claim, outcome)
