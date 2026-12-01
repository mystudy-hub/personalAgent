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


class TaskManager:
    def __init__(self, database: Path, *, clock=time.time, review_limit=2):
        self.database = database
        self.clock = clock
        self.review_limit = review_limit

    @contextmanager
    def connection(self, *, write=False):
        if write:
            database = self.database
        else:
            database = f"{self.database.resolve().as_uri()}?mode=ro"
        connection = sqlite3.connect(database, uri=not write, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            if write:
                connection.execute("BEGIN IMMEDIATE")
            with connection:
                yield connection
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
            elif version != 11:
                raise RuntimeError(f"Unsupported database schema version: {version}")

    def deliver_next(self):
        query = """SELECT a.*, p.path FROM delivery_approvals a
                   JOIN tasks t ON a.task_id=t.id AND a.project_id=t.project_id
                   JOIN projects p ON p.id=t.project_id
                   WHERE a.decision='approve' AND a.receipt IS NULL AND t.status='RUNNING'
                   ORDER BY a.rowid LIMIT 1"""
        with self.connection() as db:
            pending = db.execute(query).fetchone()
        if pending is None:
            return False
        with self.connection(write=True) as db:
            approval = db.execute(query).fetchone()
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
        if {"plan", "checkpoint", "status", "active_attempt_id"} & updates.keys():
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
            task = {
                "id": uuid4().hex, "project_id": project_id, "submission_key": key,
                "title": title, "goal": goal, "status": "CREATED", "version": 1,
                "plan": json.dumps(plan) if plan is not None else None,
                "model_plan": model_plan,
            }
            db.execute(
                """INSERT INTO tasks (id, project_id, submission_key, title, goal, status, version, plan, model_plan)
                VALUES (:id, :project_id, :submission_key, :title, :goal, :status, :version, :plan, :model_plan)""",
                task,
            )
            task = self._load(db, task["id"])
            self._sync_task_nodes(db, task)
            self._event(db, task, "task.created")
            return task, True

    def get_task(self, task_id: str) -> dict:
        with self.connection() as db:
            return self._load(db, task_id)

    def list_tasks(self, limit: int) -> list[dict]:
        with self.connection() as db:
            return [self._task(row) for row in db.execute("SELECT * FROM tasks ORDER BY rowid DESC LIMIT ?", (limit,))]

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
                        "review_executor", "coding_attempt", "review_attempt", "review",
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

    def claim(self, worker: str, lease_seconds: float) -> Attempt | None:
        with self.connection(write=True) as db:
            now = self.clock()
            expired = db.execute(
                "SELECT id, task_id FROM attempts WHERE outcome IS NULL AND lease_until <= ?", (now,),
            ).fetchall()
            for row in expired:
                task = self._load(db, row["task_id"])
                external = db.execute(
                    """SELECT 1 FROM events WHERE task_id=? AND kind='coding.call_reserved'
                       AND json_extract(payload, '$.attempt_id')=?""",
                    (row["task_id"], row["id"]),
                ).fetchone()
                if external:
                    self._close_attempt(db, task, row["id"], "expired", now, status="BLOCKED",
                                        blocked_reason="Expired Coding lease; WSL cleanup unconfirmed")
                else:
                    self._close_attempt(db, task, row["id"], "expired", now)
            while True:
                row = db.execute(
                    "SELECT * FROM tasks WHERE status IN ('CREATED', 'READY') ORDER BY rowid LIMIT 1",
                ).fetchone()
                if row is None:
                    return None
                task = self._task(row)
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
                db.execute(
                    """INSERT INTO attempts (id, task_id, worker, checkpoint, lease_until, started_at)
                    VALUES (?, ?, ?, ?, ?, ?)""",
                    (attempt.id, attempt.task_id, worker, task["checkpoint"], now + lease_seconds, now),
                )
                detail = {"attempt_id": attempt.id, "worker": worker}
                if node_id:
                    detail["node_id"] = node_id
                if role:
                    detail["role"] = role
                status = {"main": "PLANNING", "review": "REVIEWING"}.get(role, "RUNNING")
                self._transition(db, task, "attempt.claimed", status=status, active_attempt_id=attempt.id,
                                 detail=detail)
                return attempt

    def _live_task(self, db, attempt, now):
        task = self._load(db, attempt.task_id)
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

    def reserve_coding_call(self, attempt: Attempt, engine: str, limit: int) -> bool:
        with self.connection(write=True) as db:
            task = self._live_task(db, attempt, self.clock())
            if not task or self._node_role(task) != "coding" or task["pending_action"]:
                return False
            count, duplicate = db.execute(
                """SELECT count(*) FILTER (WHERE json_extract(payload, '$.engine') = ?),
                          coalesce(max(json_extract(payload, '$.attempt_id') = ?), 0)
                   FROM events WHERE task_id=? AND kind='coding.call_reserved'""",
                (engine, attempt.id, attempt.task_id),
            ).fetchone()
            if duplicate or count >= limit:
                return False
            self._event(db, task, "coding.call_reserved", attempt_id=attempt.id, engine=engine)
            return True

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
            if task["pending_action"] and not cleanup_unconfirmed:
                self._close_attempt(db, task, attempt.id, "released", now)
            else:
                self._close_attempt(db, task, attempt.id, "blocked", now, status="BLOCKED",
                                    blocked_reason=reason)

    def record_tested_candidate(self, attempt, *, store, base_ref, base, candidate, target,
                                executor, baseline_log, candidate_log, baseline_exit, candidate_exit,
                                usage=None, command: str = "python -B -m unittest -v",
                                require_failing_baseline: bool = True):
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
        with self.connection(write=True) as db:
            now = self.clock()
            task = self._live_task(db, attempt, now)
            if task is None or self._node_role(task) != "coding" or task["pending_action"]:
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
                retry_checkpoint = task["checkpoint"] if exhausted else self._candidate_position(task, artifact)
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
            retry_checkpoint = task["checkpoint"] if blocked else self._candidate_position(task, candidate)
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
            if settling and task["pending_action"]:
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

    def recent_event_heads(self, task_id: str, limit: int) -> list[dict]:
        with self.connection() as db:
            rows = db.execute(
                "SELECT sequence, kind FROM events WHERE task_id=? ORDER BY sequence DESC LIMIT ?",
                (task_id, limit),
            ).fetchall()
            return [dict(row) for row in reversed(rows)]
