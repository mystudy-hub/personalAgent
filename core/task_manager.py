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

from core.worker_protocol import CodingResult, RESULT_TYPES, evidence_problem
from core.git_delivery import DeliveryConflict, check_delivery_digest, create_delivery_ref, delivery_diff, delivery_paths, read_delivery_ref
from core.git_candidate import import_reviewed_candidate


SCHEMA = (
    """CREATE TABLE projects (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL,
        path_key TEXT NOT NULL UNIQUE
    )""",
    """CREATE TABLE tasks (
        id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
        submission_key TEXT NOT NULL, title TEXT NOT NULL, goal TEXT NOT NULL,
        status TEXT NOT NULL, version INTEGER NOT NULL,
        UNIQUE (project_id, submission_key)
    )""",
    """CREATE TABLE events (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL REFERENCES tasks(id),
        kind TEXT NOT NULL, payload TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    )""",
    "CREATE INDEX events_by_task ON events(task_id, sequence)",
)

EXECUTION_SCHEMA = (
    "ALTER TABLE tasks ADD COLUMN checkpoint INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE tasks ADD COLUMN pending_action TEXT",
    "ALTER TABLE tasks ADD COLUMN resume_status TEXT",
    "ALTER TABLE tasks ADD COLUMN active_attempt_id TEXT",
    """CREATE TABLE attempts (
        id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
        worker TEXT NOT NULL, checkpoint INTEGER NOT NULL, lease_until REAL NOT NULL,
        started_at REAL NOT NULL, finished_at REAL, outcome TEXT
    )""",
    "CREATE UNIQUE INDEX current_attempt ON attempts(task_id) WHERE outcome IS NULL",
    "CREATE INDEX tasks_queue ON tasks(status)",
    "CREATE INDEX attempts_expiry ON attempts(lease_until) WHERE outcome IS NULL",
)
PLAN_SCHEMA = "ALTER TABLE tasks ADD COLUMN plan TEXT"
ROLE_SCHEMA = (
    "ALTER TABLE tasks ADD COLUMN model_plan INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE tasks ADD COLUMN model_calls INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE tasks ADD COLUMN review_round INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE tasks ADD COLUMN blocked_reason TEXT",
    """CREATE TABLE artifacts (
        attempt_id TEXT PRIMARY KEY REFERENCES attempts(id),
        task_id TEXT NOT NULL REFERENCES tasks(id),
        node_id TEXT NOT NULL, payload TEXT NOT NULL
    )""",
    "CREATE INDEX artifacts_by_task ON artifacts(task_id, node_id)",
)
TERMINAL = {"SUCCEEDED", "CANCELLED", "FAILED"}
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
                 project_max_active=16):
        self.database = database
        self.clock = clock
        self.review_limit = review_limit
        self.on_change = on_change
        self.project_max_active = project_max_active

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
        with self.connection(write=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                for statement in SCHEMA:
                    db.execute(statement)
                version = 1
            if version == 1:
                for statement in EXECUTION_SCHEMA:
                    db.execute(statement)
                version = 2
            if version == 2:
                db.execute(PLAN_SCHEMA)
                version = 3
            if version == 3:
                for statement in ROLE_SCHEMA:
                    db.execute(statement)
                version = 4
            if version == 4:
                db.execute("""CREATE TABLE delivery_approvals (
                    id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
                    project_id TEXT NOT NULL REFERENCES projects(id), executor TEXT NOT NULL,
                    base_ref TEXT NOT NULL, base TEXT NOT NULL, target TEXT NOT NULL,
                    candidate TEXT NOT NULL, diff_digest TEXT NOT NULL, evidence TEXT NOT NULL,
                    expires_at REAL NOT NULL, decision TEXT, decided_at REAL,
                    decided_by TEXT, comment TEXT, receipt TEXT
                )""")
                db.execute("""CREATE UNIQUE INDEX pending_approval ON delivery_approvals(task_id)
                              WHERE decision IS NULL""")
                db.execute("PRAGMA user_version = 5")
                version = 5
            if version == 5:
                db.execute("ALTER TABLE delivery_approvals ADD COLUMN operation_id TEXT")
                db.execute("PRAGMA user_version = 6")
                version = 6
            if version == 6:
                db.execute("ALTER TABLE delivery_approvals ADD COLUMN candidate_store TEXT")
                db.execute("PRAGMA user_version = 7")
                version = 7
            if version == 7:
                db.execute("""CREATE TABLE memories (
                    id TEXT PRIMARY KEY, memory_key TEXT NOT NULL, category TEXT NOT NULL,
                    project_id TEXT REFERENCES projects(id), title TEXT NOT NULL,
                    content TEXT NOT NULL, tags TEXT NOT NULL, source TEXT NOT NULL,
                    credibility TEXT NOT NULL, version INTEGER NOT NULL, status TEXT NOT NULL,
                    task_id TEXT REFERENCES tasks(id), evidence_ref TEXT,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                )""")
                db.execute("CREATE INDEX memories_scope ON memories(status, category, project_id)")
                db.execute("CREATE INDEX memories_key ON memories(memory_key, version)")
                db.execute("PRAGMA user_version = 8")
                version = 8
            if version == 8:
                db.execute("""CREATE TABLE project_configs (
                    project_id TEXT PRIMARY KEY REFERENCES projects(id),
                    base_ref TEXT NOT NULL,
                    test_command TEXT NOT NULL,
                    allowed_paths TEXT NOT NULL,
                    coding_engine TEXT,
                    review_engine TEXT,
                    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                )""")
                db.execute("PRAGMA user_version = 9")
                version = 9
            if version == 9:
                db.execute("ALTER TABLE memories ADD COLUMN trigger_events TEXT NOT NULL DEFAULT '[]'")
                db.execute("ALTER TABLE memories ADD COLUMN path_patterns TEXT NOT NULL DEFAULT '[]'")
                db.execute("ALTER TABLE memories ADD COLUMN guard_spec TEXT")
                db.execute("PRAGMA user_version = 10")
                version = 10
            if version == 10:
                db.execute("""CREATE TABLE task_nodes (
                    task_id TEXT NOT NULL REFERENCES tasks(id), node_id TEXT NOT NULL,
                    position INTEGER NOT NULL, role TEXT NOT NULL, status TEXT NOT NULL,
                    attempt_id TEXT REFERENCES attempts(id), artifact_attempt_id TEXT REFERENCES artifacts(attempt_id),
                    input_attempts TEXT NOT NULL, PRIMARY KEY (task_id, node_id), UNIQUE(task_id, position)
                )""")
                tasks = db.execute("SELECT * FROM tasks WHERE plan IS NOT NULL").fetchall()
                for row in tasks:
                    self._sync_task_nodes(db, self._task(row))
                db.execute("PRAGMA user_version = 11")
                version = 11
            if version == 11:
                db.execute("ALTER TABLE tasks ADD COLUMN parallel_read INTEGER NOT NULL DEFAULT 0")
                db.execute("ALTER TABLE attempts ADD COLUMN node_id TEXT")
                db.execute("ALTER TABLE attempts ADD COLUMN parallel_read INTEGER NOT NULL DEFAULT 0")
                db.execute("""WITH claimed AS (
                        SELECT json_extract(payload, '$.attempt_id') AS attempt_id,
                               json_extract(payload, '$.node_id') AS node_id
                        FROM events WHERE kind='attempt.claimed'
                    )
                    UPDATE attempts SET node_id=claimed.node_id
                    FROM claimed WHERE attempts.id=claimed.attempt_id""")
                db.execute("DROP INDEX current_attempt")
                db.execute("""CREATE UNIQUE INDEX current_attempt ON attempts(task_id)
                              WHERE outcome IS NULL AND parallel_read=0""")
                db.execute("""CREATE UNIQUE INDEX current_node_attempt ON attempts(task_id, node_id)
                              WHERE outcome IS NULL AND parallel_read=1""")
                db.execute("PRAGMA user_version = 12")
                version = 12
            if version == 12:
                db.execute("ALTER TABLE tasks RENAME COLUMN parallel_read TO parallel_nodes")
                db.execute("ALTER TABLE attempts RENAME COLUMN parallel_read TO parallel_nodes")
                db.execute("PRAGMA user_version = 13")
                version = 13
            if version == 13:
                db.execute("""CREATE TABLE project_dispatch (
                    project_id TEXT PRIMARY KEY REFERENCES projects(id),
                    last_claim INTEGER NOT NULL
                )""")
                db.execute("""INSERT INTO project_dispatch
                    SELECT t.project_id, max(a.rowid) FROM attempts a JOIN tasks t ON t.id=a.task_id
                    GROUP BY t.project_id""")
                db.execute("PRAGMA user_version = 14")
            elif version != 14:
                raise RuntimeError(f"Unsupported database schema version: {version}")

    def deliver_next(self, project_ids=None):
        query = """SELECT a.*, p.path FROM delivery_approvals a
                   JOIN tasks t ON a.task_id=t.id AND a.project_id=t.project_id
                   JOIN projects p ON p.id=t.project_id
                   WHERE a.decision='approve' AND a.receipt IS NULL AND t.status='RUNNING'
                   AND (? IS NULL OR t.project_id IN (SELECT value FROM json_each(?)))
                   ORDER BY a.rowid LIMIT 1"""
        scope = json.dumps(sorted(project_ids)) if project_ids is not None else None
        with self.connection() as db:
            pending = db.execute(query, (scope, scope)).fetchone()
        if pending is None:
            return False
        with self.connection(write=True) as db:
            approval = db.execute(query, (scope, scope)).fetchone()
            if approval is None:
                return False
            repo = Path(approval["path"])
            task = self._load(db, approval["task_id"])
            try:
                actual = read_delivery_ref(repo, approval["target"])
                if actual is not None:
                    if not approval["operation_id"] or actual != approval["candidate"]:
                        raise DeliveryConflict(f"Delivery target already points to {actual}")
                elif task["pending_action"]:
                    paused = task["pending_action"] == "pause"
                    self._transition(db, task, "delivery.interrupted",
                                     status="PAUSED" if paused else "CANCELLED",
                                     resume_status="RUNNING" if paused else None, pending_action=None)
                    return True
                elif self.clock() >= approval["expires_at"]:
                    raise DeliveryConflict("Delivery approval expired")
                else:
                    if read_delivery_ref(repo, approval["base_ref"]) != approval["base"]:
                        raise DeliveryConflict("Approved baseline has changed")
                    store = Path(approval["candidate_store"]) if approval["candidate_store"] else repo
                    check_delivery_digest(store, approval["base"], approval["candidate"], approval["diff_digest"])
                    if not approval["operation_id"]:
                        db.execute("UPDATE delivery_approvals SET operation_id=? WHERE id=?",
                                   (uuid4().hex, approval["id"]))
                        return True
                    if approval["candidate_store"]:
                        import_reviewed_candidate(store, repo, approval["base"], approval["candidate"],
                                                  approval["diff_digest"])
                    actual = create_delivery_ref(repo, approval["base_ref"], approval["base"],
                                                 approval["target"], approval["candidate"])
            except (ValueError, DeliveryConflict, subprocess.SubprocessError, OSError) as error:
                self._transition(db, task, "delivery.blocked", status="BLOCKED",
                                 pending_action=None, blocked_reason=str(error))
                return True
            db.execute("UPDATE delivery_approvals SET receipt=? WHERE id=?", (actual, approval["id"]))
            self._transition(db, task, "delivery.completed", status="SUCCEEDED", pending_action=None,
                             detail={"operation_id": approval["operation_id"], "ref": approval["target"],
                                     "commit": actual})
            return True

    def list_approvals(self, limit: int = 100) -> list[dict]:
        with self.connection() as db:
            rows = db.execute(
                """SELECT a.*, t.title AS task_title, t.status AS task_status
                   FROM delivery_approvals a JOIN tasks t ON a.task_id = t.id
                   ORDER BY a.rowid DESC LIMIT ?""",
                (limit,),
            )
            return [dict(row) | {"evidence": json.loads(row["evidence"])} for row in rows]

    def approval(self, task_id):
        with self.connection() as db:
            self._load(db, task_id)
            row = db.execute("""SELECT * FROM delivery_approvals WHERE task_id = ?
                                ORDER BY rowid DESC LIMIT 1""", (task_id,)).fetchone()
            if row is None:
                raise KeyError("No delivery approval for this task")
            return dict(row) | {"evidence": json.loads(row["evidence"])}

    def decide_approval(self, task_id, approval_id, decision, comment):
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
                changes.update(status="BLOCKED" if exhausted else "READY", checkpoint=retry_checkpoint,
                               review_round=rounds, blocked_reason="Review limit reached" if exhausted else None)
            else:
                changes["status"] = "RUNNING" if decision == "approve" else "CANCELLED"
            db.execute("""UPDATE delivery_approvals SET decision=?, decided_at=?, decided_by=?,
                          comment=? WHERE id=?""", (decision, now, "local_operator", comment, approval_id))
            return self._transition(db, task, "delivery_decision",
                                    detail={"approval_id": approval_id, "decision": decision}, **changes)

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

    def set_project_config(self, project_id: str, *, base_ref: str, test_command: list[str],
                           allowed_paths: list[str], coding_engine: str | None = None,
                           review_engine: str | None = None) -> dict:
        if not base_ref.startswith("refs/heads/"):
            raise ValueError("base_ref must be a full local branch reference (refs/heads/...)")
        if not test_command or not all(isinstance(part, str) and part.strip() for part in test_command):
            raise ValueError("test_command must be a non-empty list of command arguments")
        if not allowed_paths:
            raise ValueError("allowed_paths must contain at least one repository relative path")
        with self.connection(write=True) as db:
            if db.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is None:
                raise KeyError("Project not found")
            db.execute(
                """INSERT INTO project_configs
                   (project_id, base_ref, test_command, allowed_paths, coding_engine, review_engine)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(project_id) DO UPDATE SET
                     base_ref=excluded.base_ref,
                     test_command=excluded.test_command,
                     allowed_paths=excluded.allowed_paths,
                     coding_engine=excluded.coding_engine,
                     review_engine=excluded.review_engine,
                     updated_at=strftime('%Y-%m-%dT%H:%M:%fZ', 'now')""",
                (project_id, base_ref, json.dumps(test_command, ensure_ascii=False),
                 json.dumps(allowed_paths, ensure_ascii=False), coding_engine, review_engine),
            )
            row = db.execute("SELECT * FROM project_configs WHERE project_id = ?", (project_id,)).fetchone()
            return dict(row) | {
                "test_command": json.loads(row["test_command"]),
                "allowed_paths": json.loads(row["allowed_paths"]),
            }

    def get_project_config(self, project_id: str) -> dict | None:
        with self.connection() as db:
            if db.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is None:
                raise KeyError("Project not found")
            row = db.execute("SELECT * FROM project_configs WHERE project_id = ?", (project_id,)).fetchone()
            if row is None:
                return None
            return dict(row) | {
                "test_command": json.loads(row["test_command"]),
                "allowed_paths": json.loads(row["allowed_paths"]),
            }

    def submit(self, project_id: str, key: str, title: str, goal: str, *,
               plan=None, model_plan: bool = False) -> tuple[dict, bool]:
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
                if (task["title"], task["goal"], comparable_plan, bool(task["model_plan"])) != (
                    title, goal, plan, model_plan
                ):
                    raise Conflict("Submission key already binds a different task")
                return task, False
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

    def list_tasks(self, limit: int, project_id=None) -> list[dict]:
        with self.connection() as db:
            rows = db.execute("""SELECT * FROM tasks WHERE (? IS NULL OR project_id=?)
                                 ORDER BY rowid DESC LIMIT ?""", (project_id, project_id, limit))
            return [self._task(row) for row in rows]

    def control(self, task_id: str, action: str) -> dict:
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

    def summary(self, task_id: str) -> dict:
        with self.connection() as db:
            task = self._load(db, task_id)
            rows = db.execute(
                "SELECT attempt_id, node_id, payload FROM artifacts WHERE task_id=? ORDER BY rowid",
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
                        "review_executor", "coding_attempt", "review_attempt", "review", "sources",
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
            return {key: task[key] for key in ("id", "status", "checkpoint", "review_round",
                                               "blocked_reason", "model_calls")} | {
                "plan": task["plan"], "artifacts": artifacts, "deliveries": delivery_history,
                "recalled_memories": recalled_memories,
                "nodes": [
                    dict(row) | {"input_attempts": json.loads(row["input_attempts"])}
                    for row in db.execute(
                        """SELECT node_id, position, role, status, attempt_id, artifact_attempt_id, input_attempts
                           FROM task_nodes WHERE task_id=? ORDER BY position""", (task_id,),
                    )
                ],
            }

    def _close_attempt(self, db, task, attempt_id, outcome, now, *, checkpoint=None, **overrides):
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
                    """SELECT 1 FROM events WHERE task_id=? AND kind='coding.call_reserved'
                       AND json_extract(payload, '$.attempt_id')=?""",
                    (row["task_id"], row["id"]),
                ).fetchone()
                if row["parallel_nodes"]:
                    self._close_parallel(db, task, row["id"], row["node_id"], now, outcome="expired",
                                         blocked_reason="Expired Coding lease; WSL cleanup unconfirmed",
                                         cleanup_unconfirmed=bool(external))
                    continue
                if external:
                    self._close_attempt(db, task, row["id"], "expired", now, status="BLOCKED",
                                        blocked_reason="Expired Coding lease; WSL cleanup unconfirmed")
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

    def reserve_main_call(self, attempt: Attempt) -> bool:
        with self.connection(write=True) as db:
            task = self._live_task(db, attempt, self.clock())
            if (task is None or task["status"] != "PLANNING" or task["pending_action"]
                    or task["model_calls"] >= 2):
                return False
            self._transition(db, task, "main.call_reserved", model_calls=task["model_calls"] + 1)
            return True

    def reserve_coding_call(self, attempt: Attempt, engine: str, limit: int, *, fallback=False) -> bool:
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
            self._event(db, task, "coding.call_reserved", attempt_id=attempt.id, engine=engine,
                        node_id=attempt.node_id)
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

    def reserve_research_call(self, attempt, limit):
        with self.connection(write=True) as db:
            task = self._live_task(db, attempt, self.clock())
            if (not task or self._node_role(task) != "research" or task["pending_action"]
                    or task["model_calls"] >= limit):
                return False
            self._transition(db, task, "research.call_reserved", model_calls=task["model_calls"] + 1)
            return True

    def reserve_review_call(self, attempt, limit):
        with self.connection(write=True) as db:
            task = self._live_task(db, attempt, self.clock())
            if (not task or self._node_role(task) != "review" or task["pending_action"]
                    or task["model_calls"] >= limit):
                return False
            self._transition(db, task, "review.call_reserved", model_calls=task["model_calls"] + 1)
            return True

    def block_attempt(self, attempt, reason, *, cleanup_unconfirmed=False):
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
                                require_failing_baseline: bool = True, sources=None):
        """Called by the host after isolated regressions; no public candidate submission API."""
        diff = delivery_diff(store, base, candidate)
        payload = {
            "kind": "tested_git_candidate", "candidate_store": str(store.resolve(strict=True)),
            "base_ref": base_ref, "base": base, "candidate": candidate, "target": target,
            "executor": executor, "diff_digest": hashlib.sha256(diff).hexdigest(),
            "diff": diff.decode("utf-8", errors="backslashreplace"),
            "command": command, "baseline_exit": baseline_exit,
            "candidate_exit": candidate_exit, "baseline_log": baseline_log, "candidate_log": candidate_log,
            "usage": usage, "require_failing_baseline": require_failing_baseline,
        }
        if sources is not None:
            payload["sources"] = sources
        self._record_coding_artifact(attempt, payload)

    def record_partial_candidate(self, attempt, *, store, base_ref, base, candidate, executor, usage):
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
        output = RESULT_TYPES["review"].model_validate(review)
        if not 0 < ttl <= 86400:
            raise ValueError("Invalid approval lifetime")
        with self.connection(write=True) as db:
            now = self.clock()
            task = self._live_task(db, attempt, now)
            if task is None or self._node_role(task) != "review" or task["pending_action"]:
                raise Conflict("Review attempt cannot sign off")
            artifact = self._bound_review_candidate(db, task, self._bound_inputs(db, attempt))
            if (not artifact or artifact["attempt_id"] != output.candidate_id
                    or artifact["payload"].get("kind") != "tested_git_candidate"):
                raise Conflict("Review must identify the current tested Git candidate")
            evidence = artifact["payload"]
            require_fail = evidence.get("require_failing_baseline", True)
            if (require_fail and evidence["baseline_exit"] == 0) or evidence["candidate_exit"] != 0:
                output = output.model_copy(update={"verdict": "revise", "reason": "Regression evidence failed"})
            if output.verdict == "pass":
                from core.memory_gateway import MemoryGateway
                from core.memory_guard import evaluate_delivery_guards

                guards = MemoryGateway(self.database).active_guards(task["project_id"])
                if guards:
                    raw_log = evidence.get("candidate_log")
                    if isinstance(raw_log, dict) and raw_log.get("encoding") == "base64":
                        candidate_log_text = base64.b64decode(raw_log.get("data", "")).decode("utf-8", errors="replace")
                    elif isinstance(raw_log, str):
                        candidate_log_text = raw_log
                    else:
                        candidate_log_text = ""
                    diff_text = evidence.get("diff", "")
                    try:
                        changed_paths = delivery_paths(Path(evidence["candidate_store"]),
                                                       evidence["base"], evidence["candidate"])
                    except (OSError, ValueError, subprocess.SubprocessError):
                        self._close_attempt(db, task, attempt.id, "blocked", now, status="BLOCKED",
                                            blocked_reason="Cannot verify candidate paths for memory guards")
                        return None
                    violations = evaluate_delivery_guards(
                        guards,
                        changed_paths=changed_paths,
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
                        self._event(db, task, "memory.guard_blocked", violations=violations)
                        output = output.model_copy(update={"verdict": "revise", "reason": guard_reason})
            review_node_id = self._node_id(task) or "review"
            db.execute("INSERT INTO artifacts VALUES (?, ?, ?, ?)",
                       (attempt.id, task["id"], review_node_id, output.model_dump_json()))
            if output.verdict == "revise":
                rounds = task["review_round"] + 1
                exhausted = rounds >= self.review_limit
                retry_checkpoint = task["checkpoint"] if exhausted else self._candidate_retry_checkpoint(
                    task, self._candidate_position(task, artifact))
                self._close_attempt(db, task, attempt.id, "returned", now, checkpoint=retry_checkpoint,
                                    review_round=rounds,
                                    status="BLOCKED" if exhausted else "READY",
                                    blocked_reason=output.reason if exhausted else None)
                return None
            approval_id = uuid4().hex
            evidence_doc = {
                **{k: evidence[k] for k in ("command", "diff", "baseline_exit", "candidate_exit",
                                            "baseline_log", "candidate_log")},
                "coding_attempt": artifact["attempt_id"], "review_attempt": attempt.id,
                "coding_executor": evidence.get("executor"),
                "usage": evidence.get("usage"),
                "review": output.model_dump(),
            }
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
            if problem and output.verdict == "pass":
                output = output.model_copy(update={"verdict": "revise", "reason": problem})
        db.execute("INSERT INTO artifacts VALUES (?, ?, ?, ?)",
                   (attempt.id, task["id"], node_id, output.model_dump_json()))
        if role == "review" and output.verdict == "revise":
            rounds = task["review_round"] + 1
            blocked = rounds >= self.review_limit
            paused = not blocked and task["pending_action"] == "pause"
            retry_checkpoint = task["checkpoint"] if blocked else self._candidate_retry_checkpoint(
                task, self._candidate_position(task, candidate))
            self._close_attempt(
                db, task, attempt.id, "returned", now, checkpoint=retry_checkpoint, review_round=rounds,
                status="BLOCKED" if blocked else "PAUSED" if paused else "READY",
                resume_status="READY" if paused else None,
                blocked_reason=output.reason if blocked else None,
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
