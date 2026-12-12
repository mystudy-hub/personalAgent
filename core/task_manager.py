"""SQLite persistence for projects, tasks and their ordered events."""

import base64
import json
import hashlib
import os
import sqlite3
import subprocess
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError

from core.db_migrations import migrate_database
from core.execution_diagnostics import classify_failure_layer, redact_diagnostic
from core.delivery_service import DEFAULT_DELIVERY_LEASE_SECONDS, deliver_next_approval
from core.execution_options import REGRESSION_RUNTIMES, RUNTIMES, infer_cli_family, infer_runtime, normalize_target_id
from core.project_inspector import expand_target_scope, inspect_project_structure, path_matches_scope
from core.workflow_options import workflow
from core.task_usage import CallBudgetExceeded, check_budget, token_counts, usage_summary, validate_prices
from core.regression_evidence import regression_problem
from core.task_constraints import check_task_constraints, is_readonly_goal, write_scopes

from core.worker_protocol import CodingResult, RESULT_TYPES, defect_signature, evidence_problem, review_contract, review_problem
from core.git_delivery import check_delivery_digest, create_delivery_ref, delivery_diff, delivery_paths, read_delivery_ref
from core.git_candidate import import_reviewed_candidate


TERMINAL = {"SUCCEEDED", "CANCELLED", "FAILED"}
DELETABLE_STATUSES = frozenset({"SUCCEEDED", "CANCELLED", "FAILED", "BLOCKED"})
ACTIVE = {"RUNNING", "PLANNING", "REVIEWING"}
SIMULATED_STEPS = 2


@dataclass(frozen=True)
class Attempt:
    id: str
    task_id: str
    node_id: str | None = None
    role: str | None = None


class Conflict(Exception):
    """The request conflicts with the current task state."""


class _Connection(sqlite3.Connection):
    events_written = False


class TaskManager:
    def __init__(self, database: Path, *, clock=time.time, review_limit=2, on_change=None,
                 project_max_active=16, wal_mode: bool | None = None, retry_limit=3, model_prices=None):
        self.database = database
        self.clock = clock
        self.review_limit = review_limit
        self.retry_limit = retry_limit
        self.model_prices = validate_prices(model_prices or {})
        self.on_change = on_change
        self.project_max_active = project_max_active
        self.wal_mode = wal_mode

    def _effective_wal_mode(self) -> bool | None:
        if self.wal_mode is not None:
            return self.wal_mode
        raw = os.environ.get("PA_SQLITE_WAL", "").strip().lower()
        if raw in {"1", "true", "yes", "on"}:
            return True
        if raw in {"0", "false", "no", "off"}:
            return False
        return None

    @contextmanager
    def connection(self, *, write=False):
        if write:
            database = self.database
        else:
            database = f"{self.database.resolve().as_uri()}?mode=ro"
        connection = sqlite3.connect(database, uri=not write, timeout=5, factory=_Connection)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            if write:
                connection.execute("BEGIN IMMEDIATE")
            with connection:
                yield connection
            if connection.events_written and self.on_change is not None:
                self.on_change()
        finally:
            connection.close()

    def migrate(self):
        self.database.parent.mkdir(parents=True, exist_ok=True)
        wal = self._effective_wal_mode()
        if wal is not None:
            conn = sqlite3.connect(self.database, timeout=5, isolation_level=None)
            try:
                if wal:
                    conn.execute("PRAGMA journal_mode = WAL")
                    conn.execute("PRAGMA synchronous = NORMAL")
                else:
                    conn.execute("PRAGMA journal_mode = DELETE")
                    conn.execute("PRAGMA synchronous = FULL")
            finally:
                conn.close()
        with self.connection(write=True) as db:
            migrate_database(db, self._backfill_task_nodes)

    def _backfill_task_nodes(self, db, row):
        self._sync_task_nodes(db, self._task(row))

    def deliver_next(self, project_ids=None, *, lease_seconds: float = DEFAULT_DELIVERY_LEASE_SECONDS, regression_env=None):
        return deliver_next_approval(
            self,
            project_ids=project_ids,
            lease_seconds=lease_seconds,
            read_ref=read_delivery_ref,
            check_digest=check_delivery_digest,
            import_candidate=import_reviewed_candidate,
            create_ref=create_delivery_ref, regression_env=regression_env,
        )

    def list_approvals(self, limit: int = 100, *, include_evidence: bool = True) -> list[dict]:
        if not include_evidence:
            with self.connection() as db:
                return [dict(row) for row in db.execute(
                    """SELECT a.id, a.task_id, a.project_id, a.target, a.candidate, a.decision, a.receipt,
                              a.executor, t.title AS task_title, t.status AS task_status
                       FROM delivery_approvals a JOIN tasks t ON a.task_id=t.id
                       ORDER BY a.rowid DESC LIMIT ?""", (limit,),
                )]
        with self.connection() as db:
            rows = db.execute(
                """SELECT a.*, t.title AS task_title, t.status AS task_status
                   FROM delivery_approvals a JOIN tasks t ON a.task_id = t.id
                   ORDER BY a.rowid DESC LIMIT ?""",
                (limit,),
            )
            return [dict(row) | {"evidence": json.loads(row["evidence"])} for row in rows]

    def approval(self, task_id, approval_id=None):
        with self.connection() as db:
            self._load(db, task_id)
            row = db.execute("""SELECT * FROM delivery_approvals WHERE task_id = ?
                                AND (? IS NULL OR id = ?)
                                ORDER BY rowid DESC LIMIT 1""", (task_id, approval_id, approval_id)).fetchone()
            if row is None:
                raise KeyError("No delivery approval for this task")
            return dict(row) | {"evidence": json.loads(row["evidence"])}

    def decide_approval(self, task_id, approval_id, decision, comment, *, rerun_nodes: list[str] | None = None):
        if decision not in {"approve", "reject", "return"}:
            raise ValueError("Invalid approval decision")
        if decision == "return" and not comment.strip():
            raise ValueError("Returning a candidate requires a comment")
        with self.connection(write=True) as db:
            task = self._load(db, task_id)
            row = db.execute("""SELECT * FROM delivery_approvals
                                WHERE id = ? AND task_id = ? AND project_id = ?""",
                             (approval_id, task_id, task["project_id"])).fetchone()
            if row is None:
                raise KeyError("Approval not found")
            if row["decision"] == decision and row["comment"] == comment:
                return task
            if row["decision"] is not None or task["status"] != "WAITING_APPROVAL":
                raise Conflict("Approval is no longer pending")
            now = self.clock()
            changes = {}
            actual_rerun_nodes: list[str] | None = None
            preserved_nodes: list[str] = []
            if row["expires_at"] <= now:
                decision = "expired"
                changes.update(status="BLOCKED", blocked_reason="Delivery approval expired")
            elif decision == "return":
                rounds = task["review_round"] + 1
                exhausted = rounds >= self.review_limit
                evidence = json.loads(row["evidence"])
                source = db.execute(
                    "SELECT checkpoint FROM attempts WHERE id=? AND task_id=?",
                    (evidence.get("review_attempt" if exhausted else "coding_attempt"), task_id),
                ).fetchone()
                retry_checkpoint = (source["checkpoint"] if source else
                                    max(0, task["checkpoint"] - 1) if exhausted else
                                    self._coding_checkpoint_for_review(task))
                if not exhausted:
                    retry_checkpoint = self._candidate_retry_checkpoint(task, retry_checkpoint)
                    task, actual_rerun_nodes, preserved_nodes = self._reset_parallel_for_retry(
                        db, task, retry_checkpoint, target_nodes=rerun_nodes,
                    )
                changes.update(status="BLOCKED" if exhausted else "READY", checkpoint=retry_checkpoint,
                               review_round=rounds, blocked_reason="Review limit reached" if exhausted else None)
            else:
                changes["status"] = "RUNNING" if decision == "approve" else "CANCELLED"
            db.execute("""UPDATE delivery_approvals SET decision=?, decided_at=?, decided_by=?,
                          comment=? WHERE id=?""", (decision, now, "local_operator", comment, approval_id))
            detail = {"approval_id": approval_id, "decision": decision}
            if actual_rerun_nodes:
                detail["rerun_nodes"] = actual_rerun_nodes
            if preserved_nodes:
                detail["preserved_nodes"] = preserved_nodes
            return self._transition(db, task, "delivery_decision", detail=detail, **changes)

    @staticmethod
    def _task(row):
        return dict(row) | {"plan": json.loads(row["plan"]) if row["plan"] is not None else None}

    @staticmethod
    def _load(db, task_id):
        row = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(task_id)
        return TaskManager._task(row)

    @staticmethod
    def _event(db, task, kind, **details):
        payload = {key: task[key] for key in ("status", "version", "checkpoint", "pending_action")}
        db.execute("INSERT INTO events (task_id, kind, payload) VALUES (?, ?, ?)",
                   (task["id"], kind, json.dumps(payload | details)))
        db.events_written = True

    @staticmethod
    def _sync_task_nodes(db, task):
        nodes = (task["plan"] or {}).get("nodes") or []
        if not nodes:
            return
        artifacts = {
            row["node_id"]: row["attempt_id"]
            for row in db.execute("SELECT node_id, attempt_id FROM artifacts WHERE task_id=? ORDER BY rowid",
                                  (task["id"],))
        }
        completed = {}
        by_id = {node["id"]: node for node in nodes}
        rows = []
        for position, node in enumerate(nodes):
            node_id = node["id"]
            stage = "PENDING"
            active = artifact = None
            inputs = {}
            if position < task["checkpoint"]:
                stage = "SUCCEEDED"
                artifact = artifacts.get(node_id)
                completed[node_id] = artifact
            elif task["status"] in {"CANCELLED", "FAILED"}:
                stage = task["status"]
            elif position == task["checkpoint"]:
                if task["active_attempt_id"] and task["status"] in {"RUNNING", "REVIEWING"}:
                    stage, active = "RUNNING", task["active_attempt_id"]
                elif task["status"] in {"READY", "BLOCKED", "PAUSED"}:
                    stage = task["status"]
            if stage in {"RUNNING", "SUCCEEDED"}:
                inputs = {dep: completed[dep] for dep in node.get("depends_on", [])
                          if completed.get(dep) is not None}
            role = node.get("role") or node_id
            if role.lower() == "review" and stage in {"RUNNING", "SUCCEEDED"}:
                coding = TaskManager._review_coding_dependency(node, by_id, completed)
                if coding is not None:
                    inputs[coding] = completed[coding]
            rows.append((task["id"], node_id, position, role, stage, active, artifact, json.dumps(inputs)))
        db.executemany(
            """INSERT INTO task_nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(task_id, node_id) DO UPDATE SET
                 status=excluded.status, attempt_id=excluded.attempt_id,
                 artifact_attempt_id=excluded.artifact_attempt_id,
                 input_attempts=CASE
                   WHEN task_nodes.attempt_id IS NOT NULL AND
                        (task_nodes.attempt_id=excluded.attempt_id OR
                         task_nodes.attempt_id=excluded.artifact_attempt_id)
                     THEN task_nodes.input_attempts
                   WHEN task_nodes.artifact_attempt_id IS NOT NULL AND
                        task_nodes.artifact_attempt_id=excluded.artifact_attempt_id
                     THEN task_nodes.input_attempts
                   ELSE excluded.input_attempts END""",
            rows,
        )

    @staticmethod
    def _review_coding_dependency(node, by_id, completed):
        pending = list(reversed(node.get("depends_on", [])))
        seen = set()
        while pending:
            dependency = pending.pop(0)
            if dependency in seen or not completed.get(dependency):
                continue
            seen.add(dependency)
            upstream = by_id[dependency]
            if (upstream.get("role") or dependency).lower() == "coding":
                return dependency
            pending.extend(reversed(upstream.get("depends_on", [])))
        return None

    def _transition(self, db, task, kind, *, detail=None, **updates):
        task = task | updates | {"version": task["version"] + 1}
        db.execute(
            """UPDATE tasks SET status=:status, version=:version, checkpoint=:checkpoint,
            pending_action=:pending_action, resume_status=:resume_status,
            active_attempt_id=:active_attempt_id, plan=:stored_plan, model_calls=:model_calls,
            review_round=:review_round, blocked_reason=:blocked_reason WHERE id=:id""",
            task | {"stored_plan": json.dumps(task["plan"]) if task["plan"] is not None else None},
        )
        if not task.get("parallel_nodes") and {"plan", "checkpoint", "status", "active_attempt_id"} & updates.keys():
            self._sync_task_nodes(db, task)
        self._event(db, task, kind, **(detail or {}))
        return task

    def register_project(self, name: str, path: Path) -> dict:
        canonical = str(path.resolve(strict=True))
        key = os.path.normcase(canonical)
        with self.connection(write=True) as db:
            db.execute(
                "INSERT INTO projects VALUES (?, ?, ?, ?) ON CONFLICT(path_key) DO NOTHING",
                (uuid4().hex, name, canonical, key),
            )
            row = db.execute(
                "SELECT id, name, path FROM projects WHERE path_key = ?", (key,),
            ).fetchone()
            return dict(row)

    def list_projects(self) -> list[dict]:
        with self.connection() as db:
            return [dict(row) for row in db.execute("SELECT id, name, path FROM projects ORDER BY name, id")]

    def project_exists(self, project_id: str) -> bool:
        with self.connection() as db:
            return db.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is not None

    def get_project(self, project_id: str) -> dict:
        with self.connection() as db:
            row = db.execute("SELECT id, name, path FROM projects WHERE id = ?", (project_id,)).fetchone()
            if row is None:
                raise KeyError("Project not found")
            return dict(row)

    def set_project_config(self, project_id: str, **settings) -> dict:
        with self.connection(write=True) as db:
            return self._write_project_config(db, project_id, **settings)

    def _write_project_config(self, db, project_id: str, *, base_ref: str, test_command: list[str],
                           allowed_paths: list[str], coding_engine: str | None = None,
                           review_engine: str | None = None,
                           allow_cross_runtime_fallback: bool = False,
                           allowed_runtimes: list[str] | None = None,
                           regression_runtime: str = "wsl") -> dict:
        if not base_ref.startswith("refs/heads/"):
            raise ValueError("base_ref must be a full local branch reference (refs/heads/...)")
        if not test_command or not all(isinstance(part, str) and part.strip() for part in test_command):
            raise ValueError("test_command must be a non-empty list of command arguments")
        if test_command[0].strip().startswith("-"):
            raise ValueError("test_command executable must not start with '-'")
        if not allowed_paths:
            raise ValueError("allowed_paths must contain at least one repository relative path")
        if regression_runtime not in REGRESSION_RUNTIMES:
            raise ValueError(f"regression_runtime must be one of {REGRESSION_RUNTIMES}")
        cleaned_runtimes: list[str] | None = None
        if allowed_runtimes is not None:
            cleaned_runtimes = list(dict.fromkeys(str(item).strip() for item in allowed_runtimes if str(item).strip()))
            if not cleaned_runtimes or not set(cleaned_runtimes) <= set(RUNTIMES):
                raise ValueError(f"allowed_runtimes must be a non-empty subset of {RUNTIMES}")
        norm_coding = normalize_target_id(coding_engine)
        norm_review = normalize_target_id(review_engine)
        if db.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is None:
            raise KeyError("Project not found")
        db.execute(
            """INSERT INTO project_configs
               (project_id, base_ref, test_command, allowed_paths, coding_engine, review_engine,
                allow_cross_runtime_fallback, allowed_runtimes, regression_runtime)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(project_id) DO UPDATE SET
                 base_ref=excluded.base_ref,
                 test_command=excluded.test_command,
                 allowed_paths=excluded.allowed_paths,
                 coding_engine=excluded.coding_engine,
                 review_engine=excluded.review_engine,
                 allow_cross_runtime_fallback=excluded.allow_cross_runtime_fallback,
                 allowed_runtimes=excluded.allowed_runtimes,
                 regression_runtime=excluded.regression_runtime,
                 updated_at=strftime('%Y-%m-%dT%H:%M:%fZ', 'now')""",
            (project_id, base_ref, json.dumps(test_command, ensure_ascii=False),
             json.dumps(allowed_paths, ensure_ascii=False), norm_coding, norm_review,
             int(bool(allow_cross_runtime_fallback)),
             json.dumps(cleaned_runtimes) if cleaned_runtimes is not None else None,
             regression_runtime),
        )
        row = db.execute("SELECT * FROM project_configs WHERE project_id = ?", (project_id,)).fetchone()
        return self._project_config_dict(row)

    @staticmethod
    def _project_config_dict(row) -> dict:
        raw_runtimes = row["allowed_runtimes"] if "allowed_runtimes" in row.keys() else None
        return dict(row) | {
            "test_command": json.loads(row["test_command"]),
            "allowed_paths": json.loads(row["allowed_paths"]),
            "allow_cross_runtime_fallback": bool(row["allow_cross_runtime_fallback"]) if "allow_cross_runtime_fallback" in row.keys() else False,
            "allowed_runtimes": json.loads(raw_runtimes) if raw_runtimes else None,
            "regression_runtime": (row["regression_runtime"] if "regression_runtime" in row.keys() and row["regression_runtime"] else "wsl"),
        }

    def get_project_config(self, project_id: str) -> dict | None:
        with self.connection() as db:
            if db.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is None:
                raise KeyError("Project not found")
            row = db.execute("SELECT * FROM project_configs WHERE project_id = ?", (project_id,)).fetchone()
            if row is None:
                return None
            return self._project_config_dict(row)

    @staticmethod
    def _plan_profile(row) -> dict:
        return dict(row) | {
            "include_research": bool(row["include_research"]),
            "require_failing_baseline": bool(row["require_failing_baseline"]),
            "default_target_files": json.loads(row["default_target_files"]),
            "default_parallel_groups": json.loads(row["default_parallel_groups"]),
        }

    def list_plan_profiles(self, project_id: str) -> list[dict]:
        with self.connection() as db:
            if db.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is None:
                raise KeyError("Project not found")
            rows = db.execute(
                "SELECT * FROM project_plan_profiles WHERE project_id = ? ORDER BY updated_at DESC, name ASC",
                (project_id,),
            ).fetchall()
            return [self._plan_profile(row) for row in rows]

    def save_plan_profile(
        self,
        project_id: str,
        *,
        name: str,
        preset: str,
        include_research: bool = False,
        coding_engine: str | None = None,
        coding_mode: str = "auto",
        review_engine: str | None = None,
        review_mode: str = "auto",
        require_failing_baseline: bool = True,
        default_target_files: list[str] | None = None,
        default_parallel_groups: list[list[str]] | None = None,
    ) -> dict:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Profile name is required")
        if preset not in {"standard", "parallel"}:
            raise ValueError("Profile preset must be 'standard' or 'parallel'")
        if coding_mode not in {"auto", "prefer", "lock"} or review_mode not in {"auto", "prefer", "lock"}:
            raise ValueError("Invalid engine mode")
        coding_engine = normalize_target_id(coding_engine)
        review_engine = normalize_target_id(review_engine)
        if coding_mode != "auto" and not coding_engine:
            raise ValueError("coding_engine is required when coding_mode is prefer or lock")
        if review_mode != "auto" and not review_engine:
            raise ValueError("review_engine is required when review_mode is prefer or lock")
        targets = list(default_target_files or [])
        groups = [list(g) for g in (default_parallel_groups or []) if g]
        with self.connection(write=True) as db:
            if db.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is None:
                raise KeyError("Project not found")
            existing = db.execute(
                "SELECT id FROM project_plan_profiles WHERE project_id = ? AND name = ?",
                (project_id, clean_name),
            ).fetchone()
            profile_id = existing["id"] if existing is not None else uuid4().hex
            db.execute(
                """INSERT INTO project_plan_profiles (
                       id, project_id, name, preset, include_research,
                       coding_engine, coding_mode, review_engine, review_mode,
                       require_failing_baseline, default_target_files, default_parallel_groups
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(project_id, name) DO UPDATE SET
                       preset=excluded.preset,
                       include_research=excluded.include_research,
                       coding_engine=excluded.coding_engine,
                       coding_mode=excluded.coding_mode,
                       review_engine=excluded.review_engine,
                       review_mode=excluded.review_mode,
                       require_failing_baseline=excluded.require_failing_baseline,
                       default_target_files=excluded.default_target_files,
                       default_parallel_groups=excluded.default_parallel_groups,
                       updated_at=strftime('%Y-%m-%dT%H:%M:%fZ', 'now')""",
                (
                    profile_id, project_id, clean_name, preset, int(bool(include_research)),
                    coding_engine if coding_mode != "auto" else None, coding_mode,
                    review_engine if review_mode != "auto" else None, review_mode,
                    int(bool(require_failing_baseline)),
                    json.dumps(targets, ensure_ascii=False),
                    json.dumps(groups, ensure_ascii=False),
                ),
            )
            row = db.execute("SELECT * FROM project_plan_profiles WHERE id = ?", (profile_id,)).fetchone()
            return self._plan_profile(row)

    def delete_plan_profile(self, project_id: str, profile_id: str) -> None:
        with self.connection(write=True) as db:
            if db.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is None:
                raise KeyError("Project not found")
            deleted = db.execute(
                "DELETE FROM project_plan_profiles WHERE id = ? AND project_id = ?",
                (profile_id, project_id),
            )
            if deleted.rowcount != 1:
                raise KeyError("Plan profile not found")

    @staticmethod
    def _config_on(db, project_id):
        row = db.execute("SELECT * FROM project_configs WHERE project_id=?", (project_id,)).fetchone()
        return TaskManager._project_config_dict(row) if row else None

    @staticmethod
    def config_version(config: dict | None) -> str:
        return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()

    def execution_config(self, task: dict) -> dict:
        """Recheck revocations without letting later grants expand a queued task."""
        snapshot = (task["plan"] or {}).get("execution_snapshot")
        if not snapshot:
            raise ValueError("任务缺少提交时的授权快照，请复核后重新派发。")
        cfg = snapshot["config"]
        current = self.get_project_config(task["project_id"])
        previous = snapshot["defaults"]
        if current != previous:
            if current is None:
                raise ValueError("项目授权已撤销，请复核任务。")
            revoked = [p for p in snapshot["read_files"]
                       if not any(path_matches_scope(p, rule) for rule in current["allowed_paths"])]
            if revoked:
                raise ValueError(f"项目读取授权已收窄，请复核：{revoked[:5]}")
            for key in ("base_ref", "test_command", "regression_runtime", "allowed_runtimes",
                        "allow_cross_runtime_fallback", "coding_engine", "review_engine"):
                if current.get(key) != (previous or {}).get(key) and current.get(key) != cfg.get(key):
                    raise ValueError(f"项目配置 {key} 已变更，请复核后重新派发。")
        repo = Path(self.get_project(task["project_id"])["path"])
        actual = read_delivery_ref(repo, cfg["base_ref"])
        if actual != snapshot["base_commit"]:
            raise ValueError(f"基线已变更 {snapshot['base_commit'][:12]} → {(actual or 'missing')[:12]}，请复核。")
        return {**cfg, "allowed_paths": snapshot["read_files"], "base_commit": actual}

    def submit(self, project_id: str, key: str, title: str, goal: str, *,
               plan=None, model_plan: bool = False, execution_config=None, save_as_default=False,
               expected_base=None, expected_defaults=None, trusted_direct=None) -> tuple[dict, bool]:
        repository_task = (plan or {}).get("template") in ("multi_step", "repo_change")
        if (model_plan or self._has_coding_node({"plan": plan})) and is_readonly_goal(goal):
            raise ValueError("只读任务不能执行编码计划。")
        defaults = self.get_project_config(project_id) if repository_task else None
        cfg = execution_config or defaults
        snapshot = None
        if repository_task and cfg:
            repo = Path(self.get_project(project_id)["path"])
            structure = inspect_project_structure(repo, cfg["base_ref"], limit=None)
            if expected_base and structure["commit"] != expected_base:
                raise Conflict("基线在预检后发生变化，请重新预检。")
            files = expand_target_scope(cfg["allowed_paths"], structure["files"])
            options = workflow(plan)
            options.validate_plan(repo, structure["commit"], files, plan)
            eligible = files + options.additions
            check_task_constraints(goal, plan, eligible)
            snapshot = {
                "base_commit": structure["commit"], "read_files": files,
                "write_files": expand_target_scope(write_scopes(plan), eligible),
                "config": cfg, "defaults": defaults, "trusted_direct": trusted_direct,
                "override": execution_config, "save_as_default": save_as_default,
            }
        with self.connection(write=True) as db:
            if db.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is None:
                raise KeyError(project_id)
            current = db.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND submission_key = ?",
                (project_id, key),
            ).fetchone()
            if current is not None:
                task = self._task(current)
                comparable_plan = None if task["model_plan"] else task["plan"]
                if comparable_plan and "execution_snapshot" in comparable_plan:
                    comparable_plan = dict(comparable_plan)
                    bound = comparable_plan.pop("execution_snapshot")
                    if (bound["override"], bound["save_as_default"]) != (execution_config, save_as_default):
                        raise Conflict("Submission key already binds different execution settings")
                if (task["title"], task["goal"], comparable_plan, bool(task["model_plan"])) != (
                    title, goal, plan, model_plan
                ):
                    raise Conflict("Submission key already binds a different task")
                return task, False
            if snapshot:
                if expected_defaults and expected_defaults != self.config_version(defaults):
                    raise Conflict("预检后项目默认配置已更改，请重新预检并核对授权。")
                if self._config_on(db, project_id) != defaults:
                    raise Conflict("项目授权在派发时发生变化，请重新预检。")
                if save_as_default:
                    snapshot["defaults"] = self._write_project_config(db, project_id, **execution_config)
                plan = {**plan, "execution_snapshot": snapshot}
            nodes = (plan or {}).get("nodes") or []
            parallel_nodes = ((plan or {}).get("template") == "multi_step" and bool(nodes)
                              and (all(node["role"].lower() == "research" for node in nodes)
                                   or any(node.get("merge_candidates") for node in nodes)))
            task = {
                "id": uuid4().hex, "project_id": project_id, "submission_key": key,
                "title": title, "goal": goal, "status": "CREATED", "version": 1,
                "plan": json.dumps(plan) if plan is not None else None,
                "model_plan": model_plan,
                "parallel_nodes": parallel_nodes,
            }
            db.execute(
                """INSERT INTO tasks (id, project_id, submission_key, title, goal, status, version, plan, model_plan, parallel_nodes)
                VALUES (:id, :project_id, :submission_key, :title, :goal, :status, :version, :plan, :model_plan, :parallel_nodes)""",
                task,
            )
            task = self._load(db, task["id"])
            self._sync_task_nodes(db, task)
            self._event(db, task, "task.created")
            return task, True

    def get_task(self, task_id: str) -> dict:
        with self.connection() as db:
            return self._load(db, task_id)

    @staticmethod
    def _derive_task_stage_and_wait(task: dict, node_rows: list[dict]) -> tuple[str, str | None]:
        status = task["status"]
        if status == "SUCCEEDED":
            return "已完成", None
        if status == "CANCELLED":
            return "已取消", None
        if status == "FAILED":
            return "已失败", task.get("blocked_reason") or "执行失败"
        if status == "BLOCKED":
            return "已阻塞", task.get("blocked_reason") or "任务被阻塞"
        if status == "WAITING_APPROVAL":
            return "待人工审批", "待人工审批"
        if status == "PAUSED":
            return "已暂停", "已暂停"
        if status == "PLANNING":
            return "生成计划中", None

        plan_nodes = (task.get("plan") or {}).get("nodes") or []
        plan_by_id = {n["id"]: n for n in plan_nodes}
        running = [n for n in node_rows if n["status"] == "RUNNING"]
        if task.get("parallel_nodes"):
            if running:
                names = ", ".join(n["node_id"] for n in running)
                return f"并行执行 · {names}", f"等待 {names} 完成"
            pending = [
                n for n in node_rows
                if n["status"] in ("PENDING", "READY")
                and not plan_by_id.get(n["node_id"], {}).get("merge_candidates")
                and n["role"].lower() != "review"
            ]
            if pending:
                return f"等待并行领取 · {pending[0]['node_id']}", f"等待 {pending[0]['role']} 领取 ({pending[0]['node_id']})"

        idx = task["checkpoint"]
        if 0 <= idx < len(plan_nodes):
            cur = plan_nodes[idx]
            if cur.get("merge_candidates"):
                stage = "宿主汇聚回归"
            else:
                stage = {
                    "research": "调研中",
                    "coding": "编码中",
                    "review": "独立审查中",
                }.get((cur.get("role") or "").lower(), cur.get("role") or "执行中")
            if status in ("CREATED", "READY"):
                return stage, f"等待 {cur.get('role')} 领取 ({cur['id']})"
            return f"{stage} · {cur['id']}", f"执行中: {cur['id']}"
        if status in ("CREATED", "READY"):
            return "队列等待", "等待 Worker 领取"
        return status, None

    def list_tasks(self, limit: int, project_id=None) -> list[dict]:
        with self.connection() as db:
            rows = db.execute(
                """SELECT * FROM tasks WHERE (? IS NULL OR project_id=?)
                   ORDER BY rowid DESC LIMIT ?""",
                (project_id, project_id, limit),
            ).fetchall()
            tasks = [self._task(row) for row in rows]
            if not tasks:
                return []

            placeholders = ",".join("?" * len(tasks))
            task_ids = [t["id"] for t in tasks]

            event_times = {
                row["task_id"]: (row["created_at"], row["updated_at"])
                for row in db.execute(
                    f"""SELECT task_id, min(created_at) AS created_at, max(created_at) AS updated_at
                        FROM events WHERE task_id IN ({placeholders}) GROUP BY task_id""",
                    task_ids,
                )
            }
            attempt_times = {
                row["task_id"]: dict(row)
                for row in db.execute(
                    f"""SELECT task_id, min(started_at) AS first_started,
                               max(finished_at) AS last_finished,
                               max(CASE WHEN outcome IS NULL THEN 1 ELSE 0 END) AS has_active
                        FROM attempts WHERE task_id IN ({placeholders}) GROUP BY task_id""",
                    task_ids,
                )
            }
            nodes_by_task: dict[str, list[dict]] = {tid: [] for tid in task_ids}
            for row in db.execute(
                f"""SELECT task_id, node_id, position, role, status, attempt_id
                    FROM task_nodes WHERE task_id IN ({placeholders}) ORDER BY position""",
                task_ids,
            ):
                nodes_by_task[row["task_id"]].append(dict(row))

            pending_approvals = {
                row["task_id"]: row["id"]
                for row in db.execute(
                    f"""SELECT task_id, id FROM delivery_approvals
                        WHERE decision IS NULL AND task_id IN ({placeholders})""",
                    task_ids,
                )
            }
            engines_by_task: dict[str, list[str]] = {tid: [] for tid in task_ids}
            for row in db.execute(
                f"""SELECT task_id, actual_engine FROM attempt_executions
                    WHERE actual_engine IS NOT NULL AND task_id IN ({placeholders})
                    ORDER BY rowid""",
                task_ids,
            ):
                eng = row["actual_engine"]
                if eng and eng not in engines_by_task[row["task_id"]]:
                    engines_by_task[row["task_id"]].append(eng)

            now = self.clock()
            enriched: list[dict] = []
            for task in tasks:
                tid = task["id"]
                created_at, updated_at = event_times.get(tid, (None, None))
                att = attempt_times.get(tid)
                elapsed_seconds: float | None = None
                if att and att["first_started"] is not None:
                    if att["has_active"] or task["status"] in ACTIVE:
                        elapsed_seconds = max(0.0, round(now - att["first_started"], 1))
                    elif att["last_finished"] is not None:
                        elapsed_seconds = max(0.0, round(att["last_finished"] - att["first_started"], 1))
                stage, waiting_reason = self._derive_task_stage_and_wait(task, nodes_by_task.get(tid, []))
                enriched.append(
                    task
                    | {
                        "created_at": created_at,
                        "updated_at": updated_at,
                        "elapsed_seconds": elapsed_seconds,
                        "current_stage": stage,
                        "waiting_reason": waiting_reason,
                        "needs_attention": task["status"] in {"WAITING_APPROVAL", "BLOCKED", "FAILED"},
                        "pending_approval_id": pending_approvals.get(tid),
                        "engines_used": engines_by_task.get(tid, []),
                    }
                )
            return enriched

    def _delete_task_rows(self, db, task_id: str) -> None:
        # Preserve memories extracted from this task by detaching task_id.
        db.execute("UPDATE memories SET task_id=NULL WHERE task_id=?", (task_id,))
        db.execute("DELETE FROM attempt_executions WHERE task_id=?", (task_id,))
        db.execute("DELETE FROM task_nodes WHERE task_id=?", (task_id,))
        db.execute("DELETE FROM delivery_approvals WHERE task_id=?", (task_id,))
        db.execute("DELETE FROM artifacts WHERE task_id=?", (task_id,))
        db.execute("DELETE FROM attempts WHERE task_id=?", (task_id,))
        db.execute("DELETE FROM events WHERE task_id=?", (task_id,))
        db.execute("DELETE FROM tasks WHERE id=?", (task_id,))
        db.events_written = True

    def delete_task(self, task_id: str) -> dict:
        with self.connection(write=True) as db:
            task = self._load(db, task_id)
            if task["status"] not in DELETABLE_STATUSES:
                raise Conflict(
                    f"Cannot delete task in status {task['status']}; cancel or wait for completion first"
                )
            self._delete_task_rows(db, task_id)
            return {"deleted": True, "id": task_id}

    def prune_tasks(
        self,
        *,
        statuses: tuple[str, ...] = ("FAILED", "CANCELLED", "BLOCKED"),
        project_id: str | None = None,
    ) -> dict:
        target_statuses = tuple(dict.fromkeys(statuses))
        if not target_statuses or any(s not in DELETABLE_STATUSES for s in target_statuses):
            raise ValueError(f"statuses must be a non-empty subset of {sorted(DELETABLE_STATUSES)}")
        with self.connection(write=True) as db:
            placeholders = ",".join("?" for _ in target_statuses)
            params: list[object] = list(target_statuses)
            sql = f"SELECT id FROM tasks WHERE status IN ({placeholders})"
            if project_id:
                sql += " AND project_id=?"
                params.append(project_id)
            ids = [row["id"] for row in db.execute(sql, params).fetchall()]
            for tid in ids:
                self._delete_task_rows(db, tid)
            return {"deleted_ids": ids, "deleted_count": len(ids)}

    def _retries_left(self, db, task_id):
        used = db.execute("SELECT count(*) FROM events WHERE task_id=? AND kind='task.retried'",
                          (task_id,)).fetchone()[0]
        return max(0, self.retry_limit - used)

    def _retry_nodes(self, db, task, remaining):
        """Only retry failed work. Never reset approval, cleanup, review or model-call limits."""
        reason = (task.get("blocked_reason") or "").lower()
        if (not remaining or task["status"] != "BLOCKED" or not (task.get("plan") or {}).get("execution_snapshot")
                or task["review_round"] >= self.review_limit or task["pending_action"]
                or any(token in reason for token in ("cleanup", "budget unavailable", "budget exhausted",
                                                     "基线已变更", "授权已收窄", "已撤销", "已变更"))
                or db.execute("SELECT 1 FROM delivery_approvals WHERE task_id=? AND "
                              "(decision IS NULL OR decision IN ('approve','expired'))", (task["id"],)).fetchone()):
            return []
        try:
            check_budget(db, task)
        except CallBudgetExceeded:
            return []
        return [row["node_id"] for row in db.execute(
            "SELECT node_id FROM task_nodes WHERE task_id=? AND status='BLOCKED' ORDER BY position", (task["id"],)
        )]

    def retry_blocked(self, task_id):
        task = self.get_task(task_id)
        try:
            self.execution_config(task)
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
            raise Conflict(str(error)) from error
        with self.connection(write=True) as db:
            current = self._load(db, task_id)
            remaining = self._retries_left(db, task_id)
            if not remaining:
                raise Conflict("任务重试次数已用完，请核对失败原因后重新预检。")
            failed = self._retry_nodes(db, current, remaining)
            if not failed or current["version"] != task["version"]:
                raise Conflict("当前任务不能原地重试，请核对执行状态后重新预检。")
            if task["parallel_nodes"]:
                db.execute("UPDATE task_nodes SET status='PENDING', attempt_id=NULL, artifact_attempt_id=NULL, "
                           "input_attempts='{}' WHERE task_id=? AND status='BLOCKED'", (task_id,))
            return self._transition(db, current, "task.retried", status="READY", blocked_reason=None,
                                    detail={"rerun_nodes": failed, "previous_reason": current["blocked_reason"]})

    def control(self, task_id: str, action: str) -> dict:
        if action == "retry":
            return self.retry_blocked(task_id)
        with self.connection(write=True) as db:
            task = self._load(db, task_id)
            status, pending = task["status"], task["pending_action"]
            if status in TERMINAL:
                return task
            if action == "cancel":
                if status in ACTIVE:
                    if pending == "cancel":
                        return task
                    return self._transition(db, task, "task.cancel_requested", pending_action="cancel")
                if task["parallel_nodes"]:
                    self._cancel_parallel_nodes(db, task["id"])
                db.execute(
                    """UPDATE delivery_approvals SET decision='revoked', decided_at=?,
                       decided_by='local_operator' WHERE task_id=? AND decision IS NULL""",
                    (self.clock(), task_id),
                )
                return self._transition(db, task, "task.cancelled", status="CANCELLED",
                                        pending_action=None, resume_status=None)
            if action == "pause":
                if pending == "cancel":
                    raise Conflict("Task cancellation is pending")
                if status == "PAUSED" or pending == "pause":
                    return task
                if status in ACTIVE:
                    return self._transition(db, task, "task.pause_requested", pending_action="pause")
                if status in ("CREATED", "READY", "WAITING_APPROVAL"):
                    return self._transition(db, task, "task.paused", status="PAUSED", resume_status=status)
            if action == "resume" and status == "PAUSED":
                return self._transition(db, task, "task.resumed", status=task["resume_status"], resume_status=None)
            raise Conflict(f"Cannot {action} task in {status}")

    @staticmethod
    def _current_node(task) -> dict | None:
        if task["status"] == "PLANNING" or not task["plan"]:
            return None
        nodes = task["plan"].get("nodes") or []
        idx = task["checkpoint"]
        return nodes[idx] if 0 <= idx < len(nodes) else None

    @staticmethod
    def _node_id(task):
        if task["status"] == "PLANNING":
            return "main"
        node = TaskManager._current_node(task)
        return node["id"] if node is not None else None

    @staticmethod
    def _node_role(task) -> str | None:
        if task["status"] == "PLANNING":
            return "main"
        node = TaskManager._current_node(task)
        if node is None:
            return None
        role = node.get("role")
        return role.lower() if isinstance(role, str) else node["id"]

    @staticmethod
    def _has_coding_node(task) -> bool:
        if not task["plan"]:
            return False
        return any((node.get("role") or "").lower() == "coding" for node in task["plan"].get("nodes", []))

    @staticmethod
    def _coding_checkpoint_for_review(task) -> int:
        if not task["plan"]:
            return 1
        nodes = task["plan"].get("nodes") or []
        index_by_id = {node["id"]: idx for idx, node in enumerate(nodes)}
        current = TaskManager._current_node(task)
        if current is not None:
            for dep in reversed(current.get("depends_on") or []):
                dep_idx = index_by_id.get(dep)
                if dep_idx is not None and (nodes[dep_idx].get("role") or "").lower() == "coding":
                    return dep_idx
        for idx in range(len(nodes) - 1, -1, -1):
            if (nodes[idx].get("role") or "").lower() == "coding":
                return idx
        return 1

    @staticmethod
    def _artifact(db, task_id, node_id):
        row = db.execute(
            """SELECT attempt_id, node_id, payload FROM artifacts WHERE task_id=? AND node_id=?
            ORDER BY rowid DESC LIMIT 1""", (task_id, node_id),
        ).fetchone()
        return dict(row) | {"payload": json.loads(row["payload"])} if row is not None else None

    @staticmethod
    def _bound_inputs(db, attempt):
        row = db.execute(
            "SELECT input_attempts FROM task_nodes WHERE task_id=? AND node_id=? AND attempt_id=?",
            (attempt.task_id, attempt.node_id, attempt.id),
        ).fetchone()
        return json.loads(row["input_attempts"]) if row else None

    @staticmethod
    def _bound_artifact(db, task_id, node_id, attempt_id):
        row = db.execute(
            "SELECT attempt_id, node_id, payload FROM artifacts WHERE task_id=? AND node_id=? AND attempt_id=?",
            (task_id, node_id, attempt_id),
        ).fetchone()
        return dict(row) | {"payload": json.loads(row["payload"])} if row else None

    @classmethod
    def _bound_review_candidate(cls, db, task, inputs):
        current = cls._current_node(task)
        if current is None or inputs is None:
            return None
        coding_ids = {node["id"] for node in task["plan"]["nodes"]
                      if (node.get("role") or node["id"]).lower() == "coding"}
        direct = reversed(current.get("depends_on", []))
        node_id = next((dep for dep in direct if dep in coding_ids and dep in inputs), None)
        if node_id is None:
            node_id = next((dep for dep in inputs if dep in coding_ids), None)
        return cls._bound_artifact(db, task["id"], node_id, inputs[node_id]) if node_id else None

    @staticmethod
    def _candidate_position(task, candidate):
        return next(position for position, node in enumerate(task["plan"]["nodes"])
                    if node["id"] == candidate["node_id"])

    @staticmethod
    def _candidate_retry_checkpoint(task, checkpoint):
        nodes = (task.get("plan") or {}).get("nodes", [])
        if 0 <= checkpoint < len(nodes) and nodes[checkpoint].get("merge_candidates"):
            sources = set(nodes[checkpoint]["depends_on"])
            return next(index for index, node in enumerate(nodes) if node["id"] in sources)
        return checkpoint

    @staticmethod
    def _reset_parallel_for_retry(
        db,
        task,
        retry_checkpoint,
        *,
        affected_files: list[str] | None = None,
        target_nodes: list[str] | None = None,
    ) -> tuple[dict, list[str] | None, list[str]]:
        nodes = (task.get("plan") or {}).get("nodes", [])
        merge_idx = next((idx for idx, node in enumerate(nodes) if node.get("merge_candidates")), None)
        if merge_idx is None:
            return task, None, []
        merge_node = nodes[merge_idx]
        sources = list(merge_node.get("depends_on") or [])
        source_set = set(sources)
        if retry_checkpoint > merge_idx and nodes[retry_checkpoint]["id"] not in source_set:
            return task, None, []

        # Selective branch invalidation: only reset branches owning affected files or explicitly requested nodes.
        selected_sources: list[str] = []
        if target_nodes:
            requested = set(target_nodes)
            selected_sources = [nid for nid in sources if nid in requested]
        elif affected_files:
            cleaned_files = [
                f.strip().replace("\\", "/").removeprefix("./")
                for f in affected_files
                if isinstance(f, str) and f.strip()
            ]
            nodes_by_id = {node["id"]: node for node in nodes}
            for nid in sources:
                node_scopes = list(nodes_by_id.get(nid, {}).get("target_files") or [])
                matched = False
                for raw_file in cleaned_files:
                    for scope in node_scopes:
                        if path_matches_scope(raw_file, scope) or (
                            raw_file.endswith("/") and scope.startswith(raw_file)
                        ):
                            matched = True
                            break
                    if matched:
                        break
                if matched:
                    selected_sources.append(nid)

        selected_set = set(selected_sources) if selected_sources else source_set
        preserved_ids = [nid for nid in sources if nid not in selected_set]
        rerun_ids = [
            node["id"]
            for node in nodes
            if node["id"] in selected_set or node.get("merge_candidates") or (node.get("role") or "").lower() == "review"
        ]
        if not rerun_ids:
            return task, None, []
        db.execute("UPDATE tasks SET parallel_nodes=1 WHERE id=?", (task["id"],))
        for nid in rerun_ids:
            db.execute(
                """UPDATE task_nodes SET status='PENDING', attempt_id=NULL,
                   artifact_attempt_id=NULL, input_attempts='{}'
                   WHERE task_id=? AND node_id=?""",
                (task["id"], nid),
            )
        return task | {"parallel_nodes": 1}, rerun_ids, preserved_ids

    @staticmethod
    def _check_review_convergence(db, task_id: str, review_node_id: str, output) -> dict | None:
        """Compare consecutive revise reviews with structured defects to detect non-convergence."""
        curr_defects = [d.model_dump() for d in getattr(output, "defects", ()) or ()]
        if not curr_defects:
            return None
        prev_row = db.execute(
            """SELECT payload FROM artifacts WHERE task_id=? AND node_id=?
               ORDER BY rowid DESC LIMIT 1""",
            (task_id, review_node_id),
        ).fetchone()
        if prev_row is None:
            return {
                "stalled": False,
                "previous_count": 0,
                "current_count": len(curr_defects),
                "repeated_count": 0,
            }
        prev_payload = json.loads(prev_row["payload"])
        if prev_payload.get("verdict") != "revise":
            return {
                "stalled": False,
                "previous_count": 0,
                "current_count": len(curr_defects),
                "repeated_count": 0,
            }
        prev_defects = prev_payload.get("defects") or []
        if not prev_defects:
            return {
                "stalled": False,
                "previous_count": 0,
                "current_count": len(curr_defects),
                "repeated_count": 0,
            }
        prev_sigs = {defect_signature(d) for d in prev_defects if isinstance(d, dict)}
        curr_sigs = {defect_signature(d) for d in curr_defects}
        repeated = sorted(prev_sigs & curr_sigs)
        stalled = bool(repeated) and len(curr_defects) >= len(prev_defects)
        return {
            "stalled": stalled,
            "previous_count": len(prev_defects),
            "current_count": len(curr_defects),
            "repeated_count": len(repeated),
        }

    def role_input(self, attempt: Attempt) -> dict | None:
        with self.connection() as db:
            task = self._load(db, attempt.task_id)
            nodes = (task.get("plan") or {}).get("nodes") or []
            current = next((n for n in nodes if n["id"] == attempt.node_id), None)
            if current is None:
                dependency = {"coding": "research", "review": "coding"}.get(attempt.node_id)
                return self._artifact(db, attempt.task_id, dependency) if dependency else None
            inputs = self._bound_inputs(db, attempt)
            if inputs is None:
                return None
            role = (current.get("role") or "").lower()
            if role == "review":
                return self._bound_review_candidate(db, task, inputs)
            deps = list(current.get("depends_on") or [])
            if not deps:
                return None
            upstream: dict[str, dict] = {}
            primary = None
            for dep in deps:
                art = self._bound_artifact(db, attempt.task_id, dep, inputs.get(dep))
                if art is not None:
                    upstream[dep] = art
                    primary = art
            if primary is None:
                return None
            if len(upstream) == 1:
                return primary
            return primary | {"upstream": upstream}

    @staticmethod
    def _summarize_handoff_payload(payload: dict) -> str:
        kind = payload.get("kind") or "artifact"
        if kind == "tested_git_candidate":
            commit = str(payload.get("candidate") or "")[:12]
            executor = payload.get("executor") or "-"
            b_exit = payload.get("baseline_exit")
            c_exit = payload.get("candidate_exit")
            diff_bytes = len((payload.get("diff") or "").encode("utf-8", errors="replace"))
            return (
                f"commit={commit}, executor={executor}, "
                f"baseline_exit={b_exit} -> candidate_exit={c_exit}, diff={diff_bytes}B"
            )
        if kind == "partial_git_candidate":
            commit = str(payload.get("candidate") or "")[:12]
            executor = payload.get("executor") or "-"
            return f"partial commit={commit}, executor={executor}"
        text = payload.get("finding") or payload.get("reason") or payload.get("change") or ""
        text = str(text).strip()
        if len(text) > 320:
            text = text[:317] + "..."
        if "verdict" in payload:
            return f"verdict={payload['verdict']}: {text}" if text else f"verdict={payload['verdict']}"
        return text or kind

    def completed_coding_executors(self, task_id: str, *, exclude_node: str | None = None) -> tuple[str, ...]:
        with self.connection() as db:
            rows = db.execute(
                """SELECT json_extract(a.payload, '$.executor') AS executor
                   FROM task_nodes n
                   JOIN artifacts a ON a.attempt_id = n.artifact_attempt_id
                   WHERE n.task_id=? AND lower(n.role)='coding' AND n.status='SUCCEEDED'
                     AND (? IS NULL OR n.node_id != ?)
                   ORDER BY n.position""",
                (task_id, exclude_node, exclude_node),
            ).fetchall()
            seen: list[str] = []
            for row in rows:
                executor = row["executor"]
                if isinstance(executor, str) and executor and executor != "host_merge" and executor not in seen:
                    seen.append(executor)
            return tuple(seen)

    def build_node_handoff(self, attempt: Attempt) -> dict:
        with self.connection() as db:
            task = self._load(db, attempt.task_id)
            plan = task.get("plan") or {}
            nodes = plan.get("nodes") or []
            current = next((n for n in nodes if n["id"] == attempt.node_id), None)
            node_id = attempt.node_id or self._node_id(task) or "unknown"
            role = (current.get("role") if current else None) or attempt.role or "coding"
            acceptance = current.get("acceptance") if current else task["goal"]
            write_scope = (
                list(current.get("target_files") or [])
                if current and str(role).lower() == "coding" and not current.get("merge_candidates")
                else []
            )
            if not write_scope and str(role).lower() == "coding" and not (current and current.get("merge_candidates")):
                write_scope = list(plan.get("target_files") or [])

            inputs = self._bound_inputs(db, attempt) or {}
            if not inputs and current is not None:
                deps = list(current.get("depends_on") or [])
                if deps:
                    for dep in deps:
                        row = db.execute(
                            "SELECT artifact_attempt_id FROM task_nodes WHERE task_id=? AND node_id=?",
                            (attempt.task_id, dep),
                        ).fetchone()
                        if row and row["artifact_attempt_id"]:
                            inputs[dep] = row["artifact_attempt_id"]

            upstream_artifacts: list[dict] = []
            dep_order = list(current.get("depends_on") or []) if current else list(inputs.keys())
            for dep in dep_order:
                dep_attempt_id = inputs.get(dep)
                if not dep_attempt_id:
                    continue
                art = self._bound_artifact(db, attempt.task_id, dep, dep_attempt_id)
                if art is None:
                    continue
                payload = art["payload"]
                upstream_artifacts.append({
                    "node_id": dep,
                    "attempt_id": dep_attempt_id,
                    "kind": payload.get("kind") or "artifact",
                    "executor": payload.get("executor"),
                    "summary": self._summarize_handoff_payload(payload),
                })

            prior_revision = self._latest_revision_context(db, task["id"])
            return {
                "node_id": node_id,
                "role": str(role),
                "acceptance": acceptance,
                "authorized_write_scope": write_scope,
                "upstream_artifacts": upstream_artifacts,
                "prior_revision": prior_revision,
            }

    @staticmethod
    def _latest_revision_context(db, task_id: str) -> dict | None:
        rev_row = db.execute(
            """SELECT a.rowid AS seq, a.attempt_id, a.node_id, a.payload
               FROM artifacts a
               WHERE a.task_id=? AND json_extract(a.payload, '$.verdict') = 'revise'
               ORDER BY a.rowid DESC LIMIT 1""",
            (task_id,),
        ).fetchone()
        ret_row = db.execute(
            """SELECT rowid AS seq, id, comment, evidence
               FROM delivery_approvals
               WHERE task_id=? AND decision='return'
               ORDER BY rowid DESC LIMIT 1""",
            (task_id,),
        ).fetchone()
        guard_row = db.execute(
            """SELECT sequence, payload FROM events
               WHERE task_id=? AND kind='memory.guard_blocked'
                 AND (json_extract(payload, '$.attempt_id') IS NULL
                      OR json_extract(payload, '$.attempt_id')=?)
               ORDER BY sequence DESC LIMIT 1""",
            (task_id, rev_row["attempt_id"] if rev_row is not None else None),
        ).fetchone()
        rerun_row = db.execute(
            """SELECT sequence, kind, payload FROM events
               WHERE task_id=? AND (kind='attempt.returned' OR (kind='delivery_decision' AND json_extract(payload, '$.decision')='return'))
               ORDER BY sequence DESC LIMIT 1""",
            (task_id,),
        ).fetchone()

        if rev_row is None and ret_row is None and guard_row is None:
            return None

        missing_evidence: list[str] = []
        if guard_row is not None:
            g_payload = json.loads(guard_row["payload"])
            for v in g_payload.get("violations") or []:
                for item in v.get("missing") or []:
                    text = str(item).strip()
                    if text and text not in missing_evidence:
                        missing_evidence.append(text)
                if not v.get("missing") and v.get("message"):
                    missing_evidence.append(str(v["message"])[:200])

        rerun_nodes: list[str] = []
        preserved_nodes: list[str] = []
        latest_kind = None
        if rerun_row is not None:
            latest_kind = rerun_row["kind"]
            r_payload = json.loads(rerun_row["payload"])
            for nid in r_payload.get("rerun_nodes") or []:
                if isinstance(nid, str) and nid not in rerun_nodes:
                    rerun_nodes.append(nid)
            for nid in r_payload.get("preserved_nodes") or []:
                if isinstance(nid, str) and nid not in preserved_nodes:
                    preserved_nodes.append(nid)

        def _decode_log_tail(raw_log) -> str:
            if not raw_log:
                return ""
            if isinstance(raw_log, str):
                return raw_log[-800:]
            if isinstance(raw_log, dict) and raw_log.get("encoding") == "base64" and isinstance(raw_log.get("data"), str):
                try:
                    return base64.b64decode(raw_log["data"]).decode("utf-8", errors="replace")[-800:]
                except Exception:
                    return ""
            return ""

        defects: list[dict] = []
        previous_diff_excerpt = ""
        previous_test_excerpt = ""
        candidate_attempt_id: str | None = None

        prefer_human = ret_row is not None and (latest_kind == "delivery_decision" or rev_row is None)
        if prefer_human:
            ev = json.loads(ret_row["evidence"])
            reason = (ret_row["comment"] or "").strip()
            source = "human_return"
            prev_attempt = ev.get("review_attempt") or ev.get("coding_attempt")
            candidate_attempt_id = ev.get("coding_attempt")
            missing_evidence = []
            previous_diff_excerpt = str(ev.get("diff") or "")[:1500]
            if ev.get("candidate_exit") not in (None, 0):
                tail = _decode_log_tail(ev.get("candidate_log"))
                previous_test_excerpt = (
                    f"baseline_exit={ev.get('baseline_exit')}, candidate_exit={ev.get('candidate_exit')}"
                    + (f"\n{tail}" if tail else "")
                )
        elif rev_row is not None:
            rev_payload = json.loads(rev_row["payload"])
            source = "guard_blocked" if guard_row is not None else "review_revise"
            reason = str(rev_payload.get("reason") or "")
            prev_attempt = rev_row["attempt_id"]
            candidate_attempt_id = rev_payload.get("candidate_id")
            raw_defects = rev_payload.get("defects") or []
            if isinstance(raw_defects, list):
                defects = [d for d in raw_defects if isinstance(d, dict)][:10]
        else:
            source = "guard_blocked"
            reason = "; ".join(missing_evidence)
            prev_attempt = None

        if not previous_diff_excerpt:
            cand_row = None
            if candidate_attempt_id:
                cand_row = db.execute(
                    "SELECT payload FROM artifacts WHERE task_id=? AND attempt_id=? LIMIT 1",
                    (task_id, candidate_attempt_id),
                ).fetchone()
            if cand_row is None:
                cand_row = db.execute(
                    """SELECT payload FROM artifacts WHERE task_id=?
                       AND json_extract(payload, '$.kind') IN ('tested_git_candidate', 'git_candidate', 'candidate')
                       ORDER BY rowid DESC LIMIT 1""",
                    (task_id,),
                ).fetchone()
            if cand_row is not None:
                c_payload = json.loads(cand_row["payload"])
                previous_diff_excerpt = str(c_payload.get("diff") or c_payload.get("change") or "")[:1500]
                if not previous_test_excerpt and c_payload.get("candidate_exit") not in (None, 0):
                    tail = _decode_log_tail(c_payload.get("candidate_log"))
                    previous_test_excerpt = (
                        f"command={c_payload.get('command') or ''}, "
                        f"baseline_exit={c_payload.get('baseline_exit')}, "
                        f"candidate_exit={c_payload.get('candidate_exit')}"
                        + (f"\n{tail}" if tail else "")
                    )

        return {
            "source": source,
            "reason": reason[:500] if reason else "",
            "defects": defects,
            "missing_evidence": missing_evidence[:8],
            "previous_attempt_id": prev_attempt,
            "rerun_nodes": rerun_nodes,
            "preserved_nodes": preserved_nodes,
            "previous_diff_excerpt": previous_diff_excerpt,
            "previous_test_excerpt": previous_test_excerpt[:900],
        }

    def record_attempt_execution(
        self,
        attempt: Attempt,
        *,
        role: str,
        engine_mode: str | None,
        planned_engine: str | None,
        actual_engine: str | None,
        model_label: str | None,
        effort_hint: str | None = None,
        fallback_reason: str | None = None,
        handoff: dict | None = None,
        planned_runtime: str | None = None,
        actual_runtime: str | None = None,
        planned_cli: str | None = None,
        actual_cli: str | None = None,
        regression_runtime: str | None = None,
    ) -> None:
        now = self.clock()
        eff_planned_rt = planned_runtime or infer_runtime(planned_engine)
        eff_actual_rt = actual_runtime or infer_runtime(actual_engine)
        eff_planned_cli = planned_cli or infer_cli_family(planned_engine)
        eff_actual_cli = actual_cli or infer_cli_family(actual_engine)
        with self.connection(write=True) as db:
            task = self._load(db, attempt.task_id)
            if db.execute("SELECT 1 FROM attempts WHERE id=? AND task_id=?", (attempt.id, attempt.task_id)).fetchone() is None:
                raise KeyError(attempt.id)
            node_id = attempt.node_id or self._node_id(task) or role
            handoff_json = json.dumps(handoff, ensure_ascii=False) if handoff is not None else None
            db.execute(
                """INSERT INTO attempt_executions
                   (attempt_id, task_id, node_id, role, engine_mode, planned_engine,
                    actual_engine, model_label, effort_hint, fallback_reason, handoff_json,
                    planned_runtime, actual_runtime, planned_cli, actual_cli, regression_runtime,
                    updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(attempt_id) DO UPDATE SET
                     engine_mode=excluded.engine_mode,
                     planned_engine=excluded.planned_engine,
                     actual_engine=excluded.actual_engine,
                     model_label=excluded.model_label,
                     effort_hint=excluded.effort_hint,
                     fallback_reason=excluded.fallback_reason,
                     handoff_json=excluded.handoff_json,
                     planned_runtime=excluded.planned_runtime,
                     actual_runtime=excluded.actual_runtime,
                     planned_cli=excluded.planned_cli,
                     actual_cli=excluded.actual_cli,
                     regression_runtime=excluded.regression_runtime,
                     updated_at=excluded.updated_at""",
                (
                    attempt.id, attempt.task_id, node_id, role, engine_mode,
                    planned_engine, actual_engine, model_label, effort_hint,
                    fallback_reason, handoff_json, eff_planned_rt, eff_actual_rt,
                    eff_planned_cli, eff_actual_cli, regression_runtime, now,
                ),
            )
            self._event(
                db,
                task,
                "attempt.execution_recorded",
                attempt_id=attempt.id,
                node_id=node_id,
                role=role,
                engine_mode=engine_mode,
                planned_engine=planned_engine,
                actual_engine=actual_engine,
                planned_runtime=eff_planned_rt,
                actual_runtime=eff_actual_rt,
                planned_cli=eff_planned_cli,
                actual_cli=eff_actual_cli,
                regression_runtime=regression_runtime,
                fallback_reason=fallback_reason,
            )

    def record_memory_recall(self, task_id: str, *, stage: str, memories: list[dict]) -> None:
        if not memories:
            return
        compact = [
            {
                "id": m["id"],
                "version": m["version"],
                "title": m["title"],
                "memory_key": m.get("memory_key"),
            }
            for m in memories
        ]
        with self.connection(write=True) as db:
            task = self._load(db, task_id)
            self._event(db, task, "memory.recalled", stage=stage, memories=compact)

    def task_artifact(self, task_id: str, attempt_id: str) -> dict:
        with self.connection() as db:
            row = db.execute(
                "SELECT attempt_id, node_id, payload FROM artifacts WHERE task_id=? AND attempt_id=?",
                (task_id, attempt_id),
            ).fetchone()
            if row is None:
                raise KeyError(attempt_id)
            return dict(row) | {"payload": json.loads(row["payload"])}

    def summary(self, task_id: str, *, include_evidence: bool = True) -> dict:
        with self.connection() as db:
            task = self._load(db, task_id)
            payload = ("payload" if include_evidence else
                       "json_remove(payload, '$.diff', '$.baseline_log', '$.candidate_log')")
            rows = db.execute(
                f"SELECT attempt_id, node_id, {payload} AS payload FROM artifacts WHERE task_id=? ORDER BY rowid",
                (task_id,),
            )
            artifacts = [dict(row) | {"payload": json.loads(row["payload"])} for row in rows]
            deliveries = db.execute(
                """SELECT id, base, candidate, target, diff_digest, decision, receipt, evidence
                   FROM delivery_approvals WHERE task_id=? ORDER BY rowid""", (task_id,),
            ).fetchall()
            delivery_history = []
            for row in deliveries:
                delivery = dict(row)
                evidence = json.loads(delivery.pop("evidence"))
                delivery["evidence"] = {
                    key: evidence[key] for key in (
                        "command", "baseline_exit", "candidate_exit", "coding_executor",
                        "review_executor", "coding_attempt", "review_attempt", "review", "sources", "contract", "test_summary", "retest_before_delivery",
                    ) if key in evidence
                }
                delivery_history.append(delivery)
            recall_rows = db.execute(
                "SELECT sequence, payload, created_at FROM events WHERE task_id=? AND kind='memory.recalled' ORDER BY sequence",
                (task_id,),
            ).fetchall()
            recalled_memories = []
            for row in recall_rows:
                payload = json.loads(row["payload"])
                recalled_memories.append({
                    "sequence": row["sequence"],
                    "stage": payload.get("stage"),
                    "memories": payload.get("memories") or [],
                    "created_at": row["created_at"],
                })

            raw_node_rows = [
                dict(row) | {"input_attempts": json.loads(row["input_attempts"])}
                for row in db.execute(
                    """SELECT node_id, position, role, status, attempt_id, artifact_attempt_id, input_attempts
                       FROM task_nodes WHERE task_id=? ORDER BY position""",
                    (task_id,),
                )
            ]
            exec_rows = {
                row["attempt_id"]: {
                    "attempt_id": row["attempt_id"],
                    "node_id": row["node_id"],
                    "role": row["role"],
                    "engine_mode": row["engine_mode"],
                    "planned_engine": row["planned_engine"],
                    "actual_engine": row["actual_engine"],
                    "planned_runtime": (
                        row["planned_runtime"]
                        if "planned_runtime" in row.keys() and row["planned_runtime"]
                        else infer_runtime(row["planned_engine"])
                    ),
                    "actual_runtime": (
                        row["actual_runtime"]
                        if "actual_runtime" in row.keys() and row["actual_runtime"]
                        else infer_runtime(row["actual_engine"])
                    ),
                    "planned_cli": (
                        row["planned_cli"]
                        if "planned_cli" in row.keys() and row["planned_cli"]
                        else infer_cli_family(row["planned_engine"])
                    ),
                    "actual_cli": (
                        row["actual_cli"]
                        if "actual_cli" in row.keys() and row["actual_cli"]
                        else infer_cli_family(row["actual_engine"])
                    ),
                    "regression_runtime": (
                        row["regression_runtime"]
                        if "regression_runtime" in row.keys()
                        else None
                    ),
                    "model_label": row["model_label"],
                    "effort_hint": row["effort_hint"],
                    "fallback_reason": row["fallback_reason"],
                    "handoff": json.loads(row["handoff_json"]) if row["handoff_json"] else None,
                    "updated_at": row["updated_at"],
                }
                for row in db.execute(
                    "SELECT * FROM attempt_executions WHERE task_id=? ORDER BY rowid",
                    (task_id,),
                )
            }
            now = self.clock()
            attempts_by_node: dict[str, list[dict]] = {}
            first_started: float | None = None
            last_finished: float | None = None
            has_active = False
            for a_row in db.execute(
                """SELECT id, worker, checkpoint, started_at, finished_at, outcome, node_id
                   FROM attempts WHERE task_id=? ORDER BY started_at ASC, rowid ASC""",
                (task_id,),
            ):
                if first_started is None or a_row["started_at"] < first_started:
                    first_started = a_row["started_at"]
                if a_row["finished_at"] is not None and (last_finished is None or a_row["finished_at"] > last_finished):
                    last_finished = a_row["finished_at"]
                if a_row["outcome"] is None:
                    has_active = True
                nid = a_row["node_id"] or ""
                end_t = a_row["finished_at"] if a_row["finished_at"] is not None else now
                attempts_by_node.setdefault(nid, []).append({
                    "attempt_id": a_row["id"],
                    "worker": a_row["worker"],
                    "started_at": a_row["started_at"],
                    "finished_at": a_row["finished_at"],
                    "elapsed_seconds": max(0.0, round(end_t - a_row["started_at"], 1)),
                    "outcome": a_row["outcome"],
                    "execution": exec_rows.get(a_row["id"]),
                })

            plan_nodes = (task["plan"] or {}).get("nodes") or []
            plan_by_id = {n["id"]: n for n in plan_nodes}
            node_status_map = {n["node_id"]: n["status"] for n in raw_node_rows}
            enriched_nodes: list[dict] = []
            for n_row in raw_node_rows:
                nid = n_row["node_id"]
                p_node = plan_by_id.get(nid, {})
                deps = list(p_node.get("depends_on") or [])
                node_attempts = attempts_by_node.get(nid, [])
                latest_exec = (
                    exec_rows.get(n_row["attempt_id"])
                    or exec_rows.get(n_row["artifact_attempt_id"])
                    or (node_attempts[-1]["execution"] if node_attempts else None)
                )
                n_wait: str | None = None
                if n_row["status"] in ("PENDING", "READY"):
                    unfinished = [d for d in deps if node_status_map.get(d) != "SUCCEEDED"]
                    if unfinished:
                        n_wait = f"等待 {', '.join(unfinished)} 完成"
                    elif n_row["status"] == "READY" or task["status"] in ("CREATED", "READY"):
                        n_wait = f"等待 {n_row['role']} Worker 领取"
                elif n_row["status"] == "RUNNING":
                    n_wait = "执行中"
                elif n_row["status"] == "BLOCKED":
                    n_wait = task["blocked_reason"]

                enriched_nodes.append(
                    n_row
                    | {
                        "depends_on": deps,
                        "target_files": list(p_node.get("target_files") or []),
                        "acceptance": p_node.get("acceptance"),
                        "merge_candidates": bool(p_node.get("merge_candidates")),
                        "engine_mode": p_node.get("engine_mode"),
                        "preferred_engine": p_node.get("preferred_engine"),
                        "effort": p_node.get("effort"),
                        "waiting_reason": n_wait,
                        "execution": latest_exec,
                        "attempts": node_attempts,
                    }
                )

            elapsed_seconds: float | None = None
            if first_started is not None:
                if has_active or task["status"] in ACTIVE:
                    elapsed_seconds = max(0.0, round(now - first_started, 1))
                elif last_finished is not None:
                    elapsed_seconds = max(0.0, round(last_finished - first_started, 1))
            stage, waiting_reason = self._derive_task_stage_and_wait(task, raw_node_rows)
            recent_engine_failures: list[dict] = []
            for ef_row in db.execute(
                """SELECT sequence, payload, created_at FROM events
                   WHERE task_id=? AND kind='engine.failed'
                   ORDER BY sequence DESC LIMIT 3""",
                (task_id,),
            ):
                ef = json.loads(ef_row["payload"])
                fl = ef.get("failure_layer") or classify_failure_layer(
                    phase=ef.get("phase"),
                    error_type=ef.get("error_type"),
                    message=ef.get("error_summary"),
                )
                recent_engine_failures.append({
                    "sequence": ef_row["sequence"],
                    "node_id": ef.get("node_id"),
                    "engine": ef.get("engine"),
                    "phase": ef.get("phase"),
                    "error_type": ef.get("error_type"),
                    "error_summary": ef.get("error_summary"),
                    "layer": fl["layer"],
                    "layer_label": fl["label"],
                    "hint": fl["hint"],
                    "created_at": ef_row["created_at"],
                })
            verified_runs = []
            if task["status"] == "SUCCEEDED" and workflow(task["plan"]).retest_before_delivery:
                row = db.execute("SELECT payload FROM events WHERE task_id=? AND kind='delivery.completed' "
                                 "ORDER BY sequence DESC LIMIT 1", (task_id,)).fetchone()
                if row:
                    verified_runs = json.loads(row["payload"]).get("verified_runs", [])
            retry_remaining = self._retries_left(db, task_id)
            failure_diagnosis: dict | None = None
            if task["blocked_reason"]:
                fl = classify_failure_layer(message=task["blocked_reason"])
                failure_diagnosis = {
                    "layer": fl["layer"],
                    "label": fl["label"],
                    "hint": fl["hint"],
                    "reason": task["blocked_reason"],
                }
            elif recent_engine_failures and task["status"] in ("FAILED", "BLOCKED"):
                top = recent_engine_failures[0]
                failure_diagnosis = {
                    "layer": top["layer"],
                    "label": top["layer_label"],
                    "hint": top["hint"],
                    "reason": top["error_summary"] or "",
                }
            return {
                key: task[key]
                for key in ("id", "status", "checkpoint", "review_round", "blocked_reason", "model_calls")
            } | {
                "plan": {k: v for k, v in task["plan"].items() if k != "execution_snapshot"} if task["plan"] else None,
                "execution_snapshot": (task["plan"] or {}).get("execution_snapshot"),
                "artifacts": artifacts,
                "deliveries": delivery_history,
                "recalled_memories": recalled_memories,
                "usage": usage_summary(db, task),
                "nodes": enriched_nodes,
                "latest_revision": self._latest_revision_context(db, task_id),
                "final_approval_id": delivery_history[-1]["id"] if delivery_history else None,
                "elapsed_seconds": elapsed_seconds,
                "current_stage": stage,
                "waiting_reason": waiting_reason,
                "failure_diagnosis": failure_diagnosis,
                "retry_nodes": self._retry_nodes(db, task, retry_remaining),
                "retry_remaining": retry_remaining,
                "retry_limit": self.retry_limit,
                "verified_runs": verified_runs,
                "recent_engine_failures": recent_engine_failures,
            }

    def _close_attempt(self, db, task, attempt_id, outcome, now, *, checkpoint=None, detail_extra=None, **overrides):
        db.execute("UPDATE attempts SET outcome=?, finished_at=? WHERE id=?", (outcome, now, attempt_id))
        pending = task["pending_action"]
        next_checkpoint = task["checkpoint"] if checkpoint is None else checkpoint
        status = "CREATED" if task["status"] == "PLANNING" else "READY"
        if pending == "cancel":
            status = "CANCELLED"
        elif task["plan"] and next_checkpoint == len(task["plan"]["nodes"]):
            status = "WAITING_APPROVAL" if self._has_coding_node(task) else "SUCCEEDED"
        elif not task["plan"] and next_checkpoint == SIMULATED_STEPS:
            status = "SUCCEEDED"
        elif pending == "pause":
            overrides.setdefault("resume_status", status)
            status = "PAUSED"
        detail = {"attempt_id": attempt_id}
        node_id = self._node_id(task)
        if node_id:
            detail["node_id"] = node_id
        if detail_extra:
            detail.update(detail_extra)
        updates = {"status": status, "checkpoint": next_checkpoint, "pending_action": None,
                   "active_attempt_id": None, "resume_status": None}
        return self._transition(
            db, task, f"attempt.{outcome}", detail=detail, **(updates | overrides),
        )

    @staticmethod
    def _cancel_parallel_nodes(db, task_id):
        db.execute("""UPDATE task_nodes SET status='CANCELLED' WHERE task_id=?
                      AND status IN ('PENDING', 'READY')""", (task_id,))

    @staticmethod
    def _record_project_claim(db, task, sequence):
        db.execute("""INSERT INTO project_dispatch VALUES (?, ?)
                      ON CONFLICT(project_id) DO UPDATE SET last_claim=excluded.last_claim""",
                   (task["project_id"], sequence))

    def _claim_parallel(self, db, task, worker, now, lease_seconds, roles):
        node_rows = {item["node_id"]: item for item in db.execute(
                "SELECT * FROM task_nodes WHERE task_id=? ORDER BY position", (task["id"],),
        )}
        if task["blocked_reason"]:
            return None
        for node in task["plan"]["nodes"]:
            role = node["role"].lower()
            if node.get("merge_candidates") or role == "review" or (roles is not None and role not in roles):
                continue
            node_id = node["id"]
            node_row = node_rows[node_id]
            if node_row["status"] not in {"PENDING", "READY"}:
                continue
            inputs = {
                dep: node_rows[dep]["artifact_attempt_id"] for dep in node.get("depends_on", [])
                if node_rows[dep]["status"] == "SUCCEEDED" and node_rows[dep]["artifact_attempt_id"]
            }
            if len(inputs) != len(node.get("depends_on", [])):
                continue
            attempt = Attempt(uuid4().hex, task["id"], node_id, role=role)
            claim = db.execute("""INSERT INTO attempts (id, task_id, worker, checkpoint, lease_until, started_at,
                              node_id, parallel_nodes) VALUES (?, ?, ?, ?, ?, ?, ?, 1)""",
                           (attempt.id, task["id"], worker, node_row["position"], now + lease_seconds, now, node_id))
            self._record_project_claim(db, task, claim.lastrowid)
            db.execute("""UPDATE task_nodes SET status='RUNNING', attempt_id=?, input_attempts=?
                              WHERE task_id=? AND node_id=?""",
                           (attempt.id, json.dumps(inputs), task["id"], node_id))
            self._transition(db, task, "attempt.claimed", status="RUNNING",
                                 detail={"attempt_id": attempt.id, "worker": worker,
                                         "node_id": node_id, "role": attempt.role})
            return attempt
        return None

    def _close_parallel(self, db, task, attempt_id, node_id, now, *, outcome, result=None,
                        candidate=None, blocked_reason=None, cleanup_unconfirmed=False):
        pending = task["pending_action"]
        node_status = "PENDING"
        reason = task["blocked_reason"]
        artifact = None
        if cleanup_unconfirmed and "cleanup" not in (blocked_reason or "").lower():
            blocked_reason = f"Process cleanup unconfirmed. {blocked_reason or ''}"
        if cleanup_unconfirmed or (outcome == "blocked" and not pending):
            outcome, node_status, reason = "blocked", "BLOCKED", blocked_reason
        elif pending == "cancel":
            outcome, node_status = "cancelled", "CANCELLED"
            self._cancel_parallel_nodes(db, task["id"])
        elif outcome == "completed" and not pending:
            role = db.execute("SELECT role FROM task_nodes WHERE task_id=? AND node_id=?",
                              (task["id"], node_id)).fetchone()["role"].lower()
            try:
                if role == "coding" and candidate is None:
                    raise ValueError("Coding requires a host candidate")
                payload = json.dumps(candidate) if role == "coding" else (
                    RESULT_TYPES["research"].model_validate(result).model_dump_json()
                )
            except ValueError:
                outcome, node_status = "blocked", "BLOCKED"
                reason = f"Invalid {node_id} result"
            else:
                db.execute("INSERT INTO artifacts VALUES (?, ?, ?, ?)",
                           (attempt_id, task["id"], node_id, payload))
                artifact, node_status = attempt_id, "SUCCEEDED"
        elif outcome == "completed":
            outcome = "released"
        if "cleanup" in (task["blocked_reason"] or "").lower():
            reason = task["blocked_reason"]
        db.execute("UPDATE attempts SET outcome=?, finished_at=? WHERE id=?", (outcome, now, attempt_id))
        db.execute("""UPDATE task_nodes SET status=?, attempt_id=NULL, artifact_attempt_id=?,
                      input_attempts=CASE WHEN ?='SUCCEEDED' THEN input_attempts ELSE '{}' END
                      WHERE task_id=? AND node_id=? AND attempt_id=?""",
                   (node_status, artifact, node_status, task["id"], node_id, attempt_id))
        states = [row["status"] for row in db.execute(
            "SELECT status FROM task_nodes WHERE task_id=?", (task["id"],),
        )]
        complete = states.count("SUCCEEDED")
        nodes = task["plan"]["nodes"]
        merge_position = next((i for i, node in enumerate(nodes) if node.get("merge_candidates")), None)
        resume = None
        if "RUNNING" in states:
            status = "RUNNING"
        elif pending == "cancel" and "BLOCKED" not in states:
            status, pending = "CANCELLED", None
        elif "BLOCKED" in states:
            status, pending = "BLOCKED", None
        elif pending == "pause":
            status, pending, resume = "PAUSED", None, "READY"
        else:
            status = "SUCCEEDED" if complete == len(states) else "READY"
        if status == "READY" and complete == merge_position:
            db.execute("UPDATE tasks SET parallel_nodes=0 WHERE id=?", (task["id"],))
            task = task | {"parallel_nodes": 0}
        self._transition(db, task, f"attempt.{outcome}", status=status, pending_action=pending,
                         resume_status=resume, checkpoint=complete, blocked_reason=reason,
                         detail={"attempt_id": attempt_id, "node_id": node_id})

    def claim(self, worker: str, lease_seconds: float, *, roles=None, project_ids=None) -> Attempt | None:
        with self.connection(write=True) as db:
            now = self.clock()
            expired = db.execute(
                """SELECT id, task_id, node_id, parallel_nodes FROM attempts
                   WHERE outcome IS NULL AND lease_until <= ?""", (now,),
            ).fetchall()
            for row in expired:
                task = self._load(db, row["task_id"])
                external = db.execute(
                    """SELECT kind FROM events WHERE task_id=?
                       AND (kind='coding.call_reserved' OR (kind='review.call_reserved'
                            AND json_extract(payload, '$.engine') != 'host_model'))
                       AND json_extract(payload, '$.attempt_id')=? LIMIT 1""",
                    (row["task_id"], row["id"]),
                ).fetchone()
                if row["parallel_nodes"]:
                    self._close_parallel(db, task, row["id"], row["node_id"], now, outcome="expired",
                                         blocked_reason="Expired Coding lease; WSL cleanup unconfirmed",
                                         cleanup_unconfirmed=bool(external))
                    continue
                if external:
                    role = "Review" if external["kind"] == "review.call_reserved" else "Coding"
                    self._close_attempt(db, task, row["id"], "expired", now, status="BLOCKED",
                                        blocked_reason=f"Expired {role} lease. Process cleanup unconfirmed")
                else:
                    self._close_attempt(db, task, row["id"], "expired", now)
            scope = json.dumps(sorted(project_ids)) if project_ids is not None else None
            rows = db.execute(
                """WITH queued AS (
                       SELECT rowid, * FROM tasks WHERE pending_action IS NULL
                       AND (status IN ('CREATED', 'READY') OR (parallel_nodes=1 AND status='RUNNING'))
                       AND (? IS NULL OR project_id IN (SELECT value FROM json_each(?)))
                   ), load AS (
                       SELECT t.project_id, count(*) AS active
                       FROM attempts a JOIN tasks t ON t.id=a.task_id
                       WHERE a.outcome IS NULL AND t.project_id IN (SELECT project_id FROM queued)
                       GROUP BY t.project_id
                   )
                   SELECT queued.* FROM queued LEFT JOIN load USING(project_id)
                   LEFT JOIN project_dispatch USING(project_id)
                   WHERE coalesce(load.active, 0) < ?
                   ORDER BY coalesce(load.active, 0), coalesce(project_dispatch.last_claim, 0), queued.rowid""",
                (scope, scope, self.project_max_active),
            ).fetchall()
            for row in rows:
                task = self._task(row)
                if task["parallel_nodes"]:
                    attempt = self._claim_parallel(db, task, worker, now, lease_seconds, roles)
                    if attempt is not None:
                        return attempt
                    continue
                first_plan = task["status"] == "CREATED" and task["model_plan"] and task["plan"] is None
                role = "main" if first_plan else self._node_role(task)
                if roles is not None and (role or "simulation") not in roles:
                    continue
                if task["status"] == "CREATED":
                    task = self._transition(db, task, "task.planning", status="PLANNING")
                    if not task["model_plan"] or task["plan"] is not None:
                        task = self._transition(db, task, "task.ready", status="READY")
                current_node = self._current_node(task)
                if current_node is not None:
                    missing_deps = [
                        dep for dep in (current_node.get("depends_on") or [])
                        if db.execute("""SELECT 1 FROM task_nodes WHERE task_id=? AND node_id=?
                                         AND status='SUCCEEDED' AND artifact_attempt_id IS NOT NULL""",
                                      (task["id"], dep)).fetchone() is None
                    ]
                    if missing_deps:
                        self._transition(
                            db, task, "task.blocked", status="BLOCKED",
                            blocked_reason=f"Node {current_node['id']} missing completed dependencies: {missing_deps}",
                        )
                        continue
                node_id = self._node_id(task)
                role = self._node_role(task)
                attempt = Attempt(uuid4().hex, task["id"], node_id, role=role)
                claim = db.execute(
                    """INSERT INTO attempts (id, task_id, worker, checkpoint, lease_until, started_at, node_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (attempt.id, attempt.task_id, worker, task["checkpoint"], now + lease_seconds, now, node_id),
                )
                self._record_project_claim(db, task, claim.lastrowid)
                detail = {"attempt_id": attempt.id, "worker": worker}
                if node_id:
                    detail["node_id"] = node_id
                if role:
                    detail["role"] = role
                status = {"main": "PLANNING", "review": "REVIEWING"}.get(role, "RUNNING")
                self._transition(db, task, "attempt.claimed", status=status, active_attempt_id=attempt.id,
                                 detail=detail)
                return attempt
        return None

    def _live_task(self, db, attempt, now):
        task = self._load(db, attempt.task_id)
        if task["parallel_nodes"]:
            live = db.execute("""SELECT 1 FROM task_nodes n JOIN attempts a ON a.id=n.attempt_id
                                 WHERE n.task_id=? AND n.node_id=? AND n.attempt_id=? AND n.status='RUNNING'
                                 AND a.outcome IS NULL AND a.lease_until>?""",
                              (attempt.task_id, attempt.node_id, attempt.id, now)).fetchone()
            return task if live else None
        if task["status"] not in ACTIVE or task["active_attempt_id"] != attempt.id:
            return None
        lease = db.execute("SELECT lease_until FROM attempts WHERE id = ?", (attempt.id,)).fetchone()
        return task if lease["lease_until"] > now else None

    def _call_details(self, db, task, attempt, role, engine, required_calls=1):
        check_budget(db, task, required_calls)
        return {"attempt_id": attempt.id, "node_id": attempt.node_id, "call_id": uuid4().hex,
                "role": role, "engine": engine, "prices": self.model_prices.get(engine)}

    def record_call_usage(self, attempt: Attempt, call_id: str, raw) -> None:
        tokens = token_counts(raw)
        if not tokens:
            return
        with self.connection(write=True) as db:
            task = self._live_task(db, attempt, self.clock())
            if task is None:
                return
            reservation = db.execute(
                """SELECT kind FROM events WHERE task_id=? AND json_extract(payload, '$.attempt_id')=?
                   AND json_extract(payload, '$.call_id')=? ORDER BY sequence DESC LIMIT 1""",
                (attempt.task_id, attempt.id, call_id),
            ).fetchone()
            if reservation and reservation["kind"].endswith(".call_reserved"):
                self._event(db, task, "usage.recorded", attempt_id=attempt.id, node_id=attempt.node_id,
                            call_id=call_id, tokens=tokens)

    def _reserve_model_call(self, attempt, role, limit, *, cli_engine=None, required_calls=1):
        with self.connection(write=True) as db:
            task = self._live_task(db, attempt, self.clock())
            if not task or task["pending_action"] or task["blocked_reason"]:
                return None
            current = attempt.role if task["parallel_nodes"] else self._node_role(task)
            if current != role or (cli_engine is None and task["model_calls"] + required_calls > limit):
                return None
            details = self._call_details(db, task, attempt, role, cli_engine or "host_model", required_calls)
            if cli_engine is None:
                self._transition(db, task, f"{role}.call_reserved", detail=details,
                                 model_calls=task["model_calls"] + 1)
            else:
                self._event(db, task, f"{role}.call_reserved", **details)
            return details["call_id"]

    def reserve_main_call(self, attempt: Attempt):
        return self._reserve_model_call(attempt, "main", 2)

    def reserve_research_call(self, attempt, limit, *, remaining_rounds=1):
        return self._reserve_model_call(attempt, "research", limit, required_calls=max(1, remaining_rounds))

    def reserve_review_call(self, attempt, limit, *, cli_engine=None):
        return self._reserve_model_call(attempt, "review", limit, cli_engine=cli_engine)

    def reserve_coding_call(self, attempt: Attempt, engine: str, limit: int, *, fallback=False, local=False):
        with self.connection(write=True) as db:
            task = self._live_task(db, attempt, self.clock())
            if not task or task["pending_action"] or task["blocked_reason"]:
                return False
            role = attempt.role if task["parallel_nodes"] else self._node_role(task)
            if role != "coding":
                return False
            scoped_node = attempt.node_id if any(
                node.get("merge_candidates") for node in (task.get("plan") or {}).get("nodes", ())
            ) else None
            count, duplicate = db.execute(
                """SELECT count(*) FILTER (WHERE json_extract(payload, '$.engine') = ?),
                          coalesce(max(json_extract(payload, '$.attempt_id') = ?
                                       AND (NOT ? OR json_extract(payload, '$.engine') = ?)), 0)
                   FROM events WHERE task_id=? AND kind='coding.call_reserved'
                   AND (? IS NULL OR json_extract(payload, '$.node_id')=?)""",
                (engine, attempt.id, fallback, engine, attempt.task_id, scoped_node, scoped_node),
            ).fetchone()
            if duplicate or count >= limit:
                return False
            if local:
                # Preserve the regression cleanup fence for deterministic host operations.
                self._event(db, task, "coding.call_reserved", attempt_id=attempt.id, engine=engine,
                            node_id=attempt.node_id)
                return True
            details = self._call_details(db, task, attempt, "coding", engine)
            self._event(db, task, "coding.call_reserved", **details)
            return details["call_id"]

    def record_engine_failure(self, attempt: Attempt, *, engine: str, phase: str,
                              error: Exception, elapsed_seconds: float) -> bool:
        """Append each failed engine before fallback, fenced by the live attempt lease."""
        with self.connection(write=True) as db:
            task = self._live_task(db, attempt, self.clock())
            if not task:
                return False
            summary = redact_diagnostic(str(error))
            failure_layer = classify_failure_layer(
                phase=phase,
                error_type=type(error).__name__,
                message=summary,
            )
            self._event(
                db, task, "engine.failed", attempt_id=attempt.id, node_id=attempt.node_id,
                engine=engine, phase=phase, error_type=type(error).__name__,
                elapsed_seconds=round(max(0, elapsed_seconds), 3),
                error_summary=summary,
                diagnostics=redact_diagnostic(getattr(error, "diagnostics", "")),
                failure_layer=failure_layer,
            )
            return True

    def pin_coding_baseline(self, attempt, base_ref, base):
        with self.connection(write=True) as db:
            task = self._live_task(db, attempt, self.clock())
            if not task or task["pending_action"] or task["blocked_reason"]:
                raise Conflict("Coding attempt cannot pin baseline")
            row = db.execute(
                "SELECT payload FROM events WHERE task_id=? AND kind='coding.baseline_pinned' LIMIT 1",
                (attempt.task_id,),
            ).fetchone()
            if row:
                pinned = json.loads(row["payload"])
                if (pinned["base_ref"], pinned["base"]) != (base_ref, base):
                    raise ValueError("Registered baseline changed after Coding began")
            else:
                self._event(db, task, "coding.baseline_pinned", base_ref=base_ref, base=base)

    def block_attempt(self, attempt, reason, *, cleanup_unconfirmed=False):
        if cleanup_unconfirmed and "cleanup" not in reason.lower():
            reason = f"Process cleanup unconfirmed. {reason}"
        with self.connection(write=True) as db:
            now = self.clock()
            task = self._live_task(db, attempt, now)
            if task is None:
                return
            if task["parallel_nodes"]:
                self._close_parallel(db, task, attempt.id, attempt.node_id, now, outcome="blocked",
                                     blocked_reason=reason, cleanup_unconfirmed=cleanup_unconfirmed)
            elif task["pending_action"] and not cleanup_unconfirmed:
                self._close_attempt(db, task, attempt.id, "released", now)
            else:
                self._close_attempt(db, task, attempt.id, "blocked", now, status="BLOCKED",
                                    blocked_reason=reason)

    def record_tested_candidate(self, attempt, *, store, base_ref, base, candidate, target,
                                executor, baseline_log, candidate_log, baseline_exit, candidate_exit,
                                usage=None, command: str = "python -B -m unittest -v",
                                require_failing_baseline: bool = True, sources=None,
                                baseline_status: str = "exited", candidate_status: str = "exited",
                                regression_runtime: str | None = None,
                                regression_isolation: str | None = None, test_summary: dict | None = None):
        """Called by the host after isolated regressions; no public candidate submission API."""
        self._check_candidate_scope(attempt, store, base_ref, base, candidate)
        diff = delivery_diff(store, base, candidate)
        payload = {
            "kind": "tested_git_candidate", "candidate_store": str(store.resolve(strict=True)),
            "base_ref": base_ref, "base": base, "candidate": candidate, "target": target,
            "executor": executor,
            "executor_runtime": infer_runtime(executor),
            "executor_cli": infer_cli_family(executor),
            "diff_digest": hashlib.sha256(diff).hexdigest(),
            "diff": diff.decode("utf-8", errors="backslashreplace"),
            "command": command, "baseline_exit": baseline_exit,
            "candidate_exit": candidate_exit, "baseline_status": baseline_status,
            "candidate_status": candidate_status, "baseline_log": baseline_log,
            "candidate_log": candidate_log,
            "usage": usage, "require_failing_baseline": require_failing_baseline,
        }
        if test_summary is not None:
            payload["test_summary"] = test_summary
        if regression_runtime is not None:
            payload["regression_runtime"] = regression_runtime
        if regression_isolation is not None:
            payload["regression_isolation"] = regression_isolation
        if sources is not None:
            payload["sources"] = sources
        self._record_coding_artifact(attempt, payload)

    def _check_candidate_scope(self, attempt, store, base_ref, base, candidate):
        task = self.get_task(attempt.task_id)
        plan = task.get("plan") or {}
        snapshot = plan.get("execution_snapshot")
        if snapshot:
            self.execution_config(task)
            options = workflow(plan)
            allowed = set(snapshot["write_files"])
            node = next((n for n in plan["nodes"] if n["id"] == attempt.node_id), {})
            if node.get("target_files"):
                allowed.intersection_update(expand_target_scope(node["target_files"], snapshot["read_files"] + options.additions))
            if base_ref != snapshot["config"]["base_ref"] or base != snapshot["base_commit"]:
                raise ValueError("候选提交与任务基线或可写范围不符。")
            options.validate_diff(store, base, candidate, allowed)

    def record_partial_candidate(self, attempt, *, store, base_ref, base, candidate, executor, usage):
        self._check_candidate_scope(attempt, store, base_ref, base, candidate)
        payload = {
            "kind": "partial_git_candidate", "candidate_store": str(store.resolve(strict=True)),
            "base_ref": base_ref, "base": base, "candidate": candidate, "executor": executor,
            "diff_digest": hashlib.sha256(delivery_diff(store, base, candidate)).hexdigest(),
            "usage": usage,
        }
        self._record_coding_artifact(attempt, payload)

    def _record_coding_artifact(self, attempt, payload):
        with self.connection(write=True) as db:
            now = self.clock()
            task = self._live_task(db, attempt, now)
            if task is None or task["pending_action"] or task["blocked_reason"]:
                raise Conflict("Coding attempt cannot publish candidate")
            if task["parallel_nodes"] and attempt.role == "coding" and payload["kind"] == "partial_git_candidate":
                self._close_parallel(db, task, attempt.id, attempt.node_id, now, outcome="completed",
                                     candidate=payload)
                return
            if self._node_role(task) != "coding" or task["parallel_nodes"]:
                raise Conflict("Coding attempt cannot publish candidate")
            node_id = self._node_id(task) or "coding"
            db.execute("INSERT INTO artifacts VALUES (?, ?, ?, ?)",
                       (attempt.id, task["id"], node_id, json.dumps(payload)))
            self._close_attempt(db, task, attempt.id, "completed", now, checkpoint=task["checkpoint"] + 1)

    def finish_git_review(self, attempt, review, *, ttl, review_executor: str | None = None):
        """Atomically fence the review lease and bind the operator decision to host evidence."""
        base_output = RESULT_TYPES["review"].model_validate(review)
        if not 0 < ttl <= 86400:
            raise ValueError("Invalid approval lifetime")
        from core.memory_gateway import MemoryGateway
        from core.memory_guard import evaluate_delivery_guards

        cached_paths_key: tuple[str, str, str] | None = None
        cached_paths: list[str] | None = None
        cached_paths_error = False

        def _preload_paths(store_path: str, base_oid: str, candidate_oid: str) -> None:
            nonlocal cached_paths_key, cached_paths, cached_paths_error
            cached_paths_key = (store_path, base_oid, candidate_oid)
            try:
                cached_paths = delivery_paths(Path(store_path), base_oid, candidate_oid)
                cached_paths_error = False
            except (OSError, ValueError, subprocess.SubprocessError):
                cached_paths = None
                cached_paths_error = True

        # Pre-compute Git diff paths outside the SQLite write lock when active guards exist.
        if base_output.verdict == "pass":
            preload_target: tuple[str, str, str] | None = None
            with self.connection() as ro_db:
                ro_task = self._live_task(ro_db, attempt, self.clock())
                if ro_task is not None and self._node_role(ro_task) == "review" and not ro_task["pending_action"]:
                    ro_art = self._bound_review_candidate(ro_db, ro_task, self._bound_inputs(ro_db, attempt))
                    if (ro_art and ro_art["attempt_id"] == base_output.candidate_id
                            and ro_art["payload"].get("kind") == "tested_git_candidate"):
                        if MemoryGateway.active_guards_on(ro_db, ro_task["project_id"]):
                            ev = ro_art["payload"]
                            preload_target = (ev["candidate_store"], ev["base"], ev["candidate"])
            if ro_task and (ro_task.get("plan") or {}).get("execution_snapshot"):
                self.execution_config(ro_task)
            if preload_target is not None:
                _preload_paths(*preload_target)

        for _ in range(2):
            missing_paths_target: tuple[str, str, str] | None = None
            with self.connection(write=True) as db:
                now = self.clock()
                task = self._live_task(db, attempt, now)
                if task is None or self._node_role(task) != "review" or task["pending_action"]:
                    raise Conflict("Review attempt cannot sign off")
                artifact = self._bound_review_candidate(db, task, self._bound_inputs(db, attempt))
                if (not artifact or artifact["attempt_id"] != base_output.candidate_id
                        or artifact["payload"].get("kind") != "tested_git_candidate"):
                    raise Conflict("Review must identify the current tested Git candidate")
                evidence = artifact["payload"]
                output = base_output
                contract = review_contract(task)
                problem = review_problem(output, contract["requirements"])
                if problem and output.verdict == "pass":
                    output = output.model_copy(update={"verdict": "revise", "reason": problem})
                require_fail = contract["require_failing_baseline"] or evidence.get("require_failing_baseline", True)
                cfg = ((task["plan"] or {}).get("execution_snapshot") or {}).get("config", {})
                problem = regression_problem(evidence, require_fail, workflow(task["plan"]).additional_tests,
                                             cfg.get("test_command"))
                if problem:
                    output = output.model_copy(update={"verdict": "revise", "reason": problem})
                if output.verdict == "pass":
                    guards = MemoryGateway.active_guards_on(db, task["project_id"])
                    if guards:
                        paths_key = (evidence["candidate_store"], evidence["base"], evidence["candidate"])
                        if cached_paths_key != paths_key:
                            missing_paths_target = paths_key
                        elif cached_paths_error or cached_paths is None:
                            self._close_attempt(db, task, attempt.id, "blocked", now, status="BLOCKED",
                                                blocked_reason="Cannot verify candidate paths for memory guards")
                            return None
                        else:
                            raw_log = evidence.get("candidate_log")
                            if isinstance(raw_log, dict) and raw_log.get("encoding") == "base64":
                                candidate_log_text = base64.b64decode(raw_log.get("data", "")).decode("utf-8", errors="replace")
                            elif isinstance(raw_log, str):
                                candidate_log_text = raw_log
                            else:
                                candidate_log_text = ""
                            diff_text = evidence.get("diff", "")
                            violations = evaluate_delivery_guards(
                                guards,
                                changed_paths=cached_paths,
                                diff_text=diff_text,
                                baseline_exit=evidence["baseline_exit"],
                                candidate_exit=evidence["candidate_exit"],
                                candidate_log_text=candidate_log_text,
                            )
                            if violations:
                                parts = [
                                    f"{v['title']} (memory={v['memory_id'][:8]}): {v['message']} [missing: {', '.join(v['missing'])}]"
                                    for v in violations
                                ]
                                guard_reason = "; ".join(parts)[:1000]
                                self._event(db, task, "memory.guard_blocked", violations=violations,
                                            attempt_id=attempt.id)
                                output = output.model_copy(update={"verdict": "revise", "reason": guard_reason})
                if missing_paths_target is None:
                    review_node_id = self._node_id(task) or "review"
                    convergence = (
                        self._check_review_convergence(db, task["id"], review_node_id, output)
                        if output.verdict == "revise"
                        else None
                    )
                    db.execute("INSERT INTO artifacts VALUES (?, ?, ?, ?)",
                               (attempt.id, task["id"], review_node_id, output.model_dump_json()))
                    if output.verdict == "revise":
                        rounds = task["review_round"] + 1
                        stalled = bool(convergence and convergence.get("stalled"))
                        exhausted = rounds >= self.review_limit or stalled
                        retry_checkpoint = task["checkpoint"] if exhausted else self._candidate_retry_checkpoint(
                            task, self._candidate_position(task, artifact))
                        rerun_nodes = None
                        preserved_nodes: list[str] = []
                        if not exhausted:
                            affected_files = [d.file for d in output.defects if d.file]
                            task, rerun_nodes, preserved_nodes = self._reset_parallel_for_retry(
                                db, task, retry_checkpoint, affected_files=affected_files or None,
                            )
                        blocked_msg = None
                        if exhausted:
                            if stalled:
                                blocked_msg = (
                                    f"Review defects did not converge (round {rounds}: "
                                    f"{convergence['previous_count']} -> {convergence['current_count']} unresolved): "
                                    f"{output.reason}"
                                )[:500]
                            else:
                                blocked_msg = output.reason
                        detail_extra: dict = {}
                        if rerun_nodes:
                            detail_extra["rerun_nodes"] = rerun_nodes
                        if preserved_nodes:
                            detail_extra["preserved_nodes"] = preserved_nodes
                        if convergence:
                            detail_extra["defect_trend"] = convergence
                        self._close_attempt(db, task, attempt.id, "returned", now, checkpoint=retry_checkpoint,
                                            review_round=rounds,
                                            status="BLOCKED" if exhausted else "READY",
                                            blocked_reason=blocked_msg,
                                            detail_extra=detail_extra or None)
                        return None
                    approval_id = uuid4().hex
                    evidence_doc = {
                        **{k: evidence[k] for k in ("command", "diff", "baseline_exit", "candidate_exit",
                                                    "baseline_log", "candidate_log")},
                        "coding_attempt": artifact["attempt_id"], "review_attempt": attempt.id,
                        "coding_executor": evidence.get("executor"),
                        "usage": evidence.get("usage"),
                        "review": output.model_dump(),
                        "contract": contract,
                        "test_summary": evidence.get("test_summary"),
                    }
                    if workflow(task["plan"]).retest_before_delivery:
                        evidence_doc["retest_before_delivery"] = True
                    if evidence.get("sources"):
                        evidence_doc["sources"] = evidence["sources"]
                    if review_executor is not None:
                        evidence_doc["review_executor"] = review_executor
                    binding = dict(evidence, id=approval_id, task_id=task["id"], project_id=task["project_id"],
                                   expires_at=now + ttl, evidence=json.dumps(evidence_doc))
                    db.execute("""INSERT INTO delivery_approvals
                        (id,task_id,project_id,executor,base_ref,base,target,candidate,diff_digest,evidence,expires_at,candidate_store)
                        VALUES (:id,:task_id,:project_id,:executor,:base_ref,:base,:target,:candidate,:diff_digest,
                                :evidence,:expires_at,:candidate_store)""", binding)
                    self._close_attempt(db, task, attempt.id, "completed", now, checkpoint=task["checkpoint"] + 1)
                    return approval_id
            if missing_paths_target is not None:
                _preload_paths(*missing_paths_target)
        raise Conflict("Review guard paths could not be verified")

    def _finish_role(self, db, task, attempt, result, now):
        node_id = self._node_id(task)
        role = self._node_role(task)
        if role == "main":
            if result is None or "plan" not in result:
                reason = result.get("error", "Main did not produce a plan") if result else "Main did not produce a plan"
                self._close_attempt(db, task, attempt.id, "blocked", now, status="BLOCKED",
                                    blocked_reason=reason, resume_status=None)
            else:
                paused = task["pending_action"] == "pause"
                self._close_attempt(db, task, attempt.id, "completed", now, plan=result["plan"],
                                    status="PAUSED" if paused else "READY",
                                    resume_status="READY" if paused else None)
            return
        if role is None:
            self._close_attempt(db, task, attempt.id, "completed", now, checkpoint=task["checkpoint"] + 1)
            return
        try:
            output = RESULT_TYPES[role].model_validate(result)
        except ValidationError:
            self._close_attempt(db, task, attempt.id, "blocked", now, status="BLOCKED",
                                blocked_reason=f"Invalid {node_id} result", resume_status=None)
            return
        if role == "review":
            candidate = self._bound_review_candidate(db, task, self._bound_inputs(db, attempt))
            if candidate is None or output.candidate_id != candidate["attempt_id"]:
                self._close_attempt(db, task, attempt.id, "blocked", now, status="BLOCKED",
                                    blocked_reason="Review did not identify the current candidate", resume_status=None)
                return
            problem = evidence_problem(CodingResult.model_validate(candidate["payload"]))
            if not problem and (output.defects or output.checks):
                problem = review_problem(output, review_contract(task)["requirements"])
            if problem and output.verdict == "pass":
                output = output.model_copy(update={"verdict": "revise", "reason": problem})
        convergence = (
            self._check_review_convergence(db, task["id"], node_id, output)
            if role == "review" and output.verdict == "revise"
            else None
        )
        db.execute("INSERT INTO artifacts VALUES (?, ?, ?, ?)",
                   (attempt.id, task["id"], node_id, output.model_dump_json()))
        if role == "review" and output.verdict == "revise":
            rounds = task["review_round"] + 1
            stalled = bool(convergence and convergence.get("stalled"))
            blocked = rounds >= self.review_limit or stalled
            paused = not blocked and task["pending_action"] == "pause"
            retry_checkpoint = task["checkpoint"] if blocked else self._candidate_retry_checkpoint(
                task, self._candidate_position(task, candidate))
            rerun_nodes = None
            preserved_nodes: list[str] = []
            if not blocked:
                affected_files = [d.file for d in output.defects if d.file]
                task, rerun_nodes, preserved_nodes = self._reset_parallel_for_retry(
                    db, task, retry_checkpoint, affected_files=affected_files or None,
                )
            blocked_msg = None
            if blocked:
                if stalled:
                    blocked_msg = (
                        f"Review defects did not converge (round {rounds}: "
                        f"{convergence['previous_count']} -> {convergence['current_count']} unresolved): "
                        f"{output.reason}"
                    )[:500]
                else:
                    blocked_msg = output.reason
            detail_extra: dict = {}
            if rerun_nodes:
                detail_extra["rerun_nodes"] = rerun_nodes
            if preserved_nodes:
                detail_extra["preserved_nodes"] = preserved_nodes
            if convergence:
                detail_extra["defect_trend"] = convergence
            self._close_attempt(
                db, task, attempt.id, "returned", now, checkpoint=retry_checkpoint, review_round=rounds,
                status="BLOCKED" if blocked else "PAUSED" if paused else "READY",
                resume_status="READY" if paused else None,
                blocked_reason=blocked_msg,
                detail_extra=detail_extra or None,
            )
        else:
            self._close_attempt(db, task, attempt.id, "completed", now, checkpoint=task["checkpoint"] + 1)

    def advance(self, attempt: Attempt, lease_seconds: float, *, finished=False, release=False,
                result=None, settling=False, cleaning=False) -> bool:
        """Advance a live attempt. A settling caller closes its stream before acknowledging control."""
        with self.connection(write=True) as db:
            now = self.clock()
            task = self._live_task(db, attempt, now)
            if task is None:
                return False
            if cleaning:
                db.execute("UPDATE attempts SET lease_until=? WHERE id=?", (now + lease_seconds, attempt.id))
                return True
            if settling and (task["pending_action"] or (task["parallel_nodes"] and task["blocked_reason"])):
                return False
            if task["parallel_nodes"] and (finished or release or task["pending_action"]):
                self._close_parallel(db, task, attempt.id, attempt.node_id, now,
                                     outcome="completed" if finished else "released", result=result)
                return False
            if task["pending_action"] == "cancel":
                self._close_attempt(db, task, attempt.id, "cancelled", now)
            elif finished:
                self._finish_role(db, task, attempt, result, now)
            elif release:
                self._close_attempt(db, task, attempt.id, "released", now)
            else:
                db.execute("UPDATE attempts SET lease_until = ? WHERE id = ?", (now + lease_seconds, attempt.id))
                return True
            return False

    def events(self, task_id: str, after: int, limit: int) -> list[dict]:
        with self.connection() as db:
            if db.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone() is None:
                raise KeyError(task_id)
            rows = db.execute(
                "SELECT * FROM events WHERE task_id = ? AND sequence > ? ORDER BY sequence LIMIT ?",
                (task_id, after, limit),
            )
            return [dict(row) | {"payload": json.loads(row["payload"])} for row in rows]

    def project_events(self, project_id: str, after: int, limit: int, *, latest=False) -> list[dict]:
        direction = "DESC" if latest else "ASC"
        with self.connection() as db:
            rows = db.execute(
                f"""SELECT e.* FROM events e JOIN tasks t ON t.id=e.task_id
                    WHERE t.project_id=? AND e.sequence>? ORDER BY e.sequence {direction} LIMIT ?""",
                (project_id, after, limit),
            )
            return [dict(row) | {"payload": json.loads(row["payload"])} for row in rows]

    def recent_event_heads(self, task_id: str, limit: int) -> list[dict]:
        with self.connection() as db:
            rows = db.execute(
                "SELECT sequence, kind FROM events WHERE task_id=? ORDER BY sequence DESC LIMIT ?",
                (task_id, limit),
            ).fetchall()
            return [dict(row) for row in reversed(rows)]
