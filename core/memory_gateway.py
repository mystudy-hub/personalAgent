"""Unified Memory Gateway backed by SQLite with versioned records, scoping, and escaped LIKE search."""

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
from uuid import uuid4


CATEGORIES = frozenset({"user", "project", "technical", "execution", "session"})
CREDIBILITY_LEVELS = frozenset({"confirmed_fact", "current_design", "hypothesis", "deprecated"})
STATUSES = frozenset({"active", "superseded", "archived"})


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class MemoryGateway:
    def __init__(self, database: Path):
        self.database = database

    @contextmanager
    def connection(self, *, write: bool = False):
        target = self.database if write else f"{self.database.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(target, uri=not write, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            if write:
                conn.execute("BEGIN IMMEDIATE")
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def _row(row) -> dict:
        return dict(row) | {"tags": json.loads(row["tags"])}

    def write(self, *, category: str, title: str, content: str, source: str,
              credibility: str = "confirmed_fact", memory_key: str | None = None,
              project_id: str | None = None, tags: list[str] | None = None,
              task_id: str | None = None, evidence_ref: str | None = None) -> dict:
        if category not in CATEGORIES:
            raise ValueError(f"Unsupported memory category: {category}")
        if credibility not in CREDIBILITY_LEVELS:
            raise ValueError(f"Unsupported credibility level: {credibility}")
        if category == "user" and project_id is not None:
            raise ValueError("User preference memory must not bind a project_id")
        if category in ("project", "execution") and not project_id:
            raise ValueError(f"{category} memory requires a registered project_id")
        clean_tags = sorted({t.strip() for t in (tags or []) if t.strip()})
        key = (memory_key or title).strip()
        if not key:
            raise ValueError("memory_key or title is required")

        with self.connection(write=True) as db:
            if project_id is not None:
                if db.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is None:
                    raise KeyError("Project not found")
            if task_id is not None:
                task_row = db.execute("SELECT project_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
                if task_row is None:
                    raise KeyError("Task not found")
                if project_id is not None and task_row["project_id"] != project_id:
                    raise ValueError("Task does not belong to the supplied project_id")

            # Supersede any active version sharing (category, project_id, memory_key).
            if project_id is None:
                prev = db.execute(
                    """SELECT id, version FROM memories
                       WHERE category=? AND project_id IS NULL AND memory_key=? AND status='active'
                       ORDER BY version DESC LIMIT 1""",
                    (category, key),
                ).fetchone()
            else:
                prev = db.execute(
                    """SELECT id, version FROM memories
                       WHERE category=? AND project_id=? AND memory_key=? AND status='active'
                       ORDER BY version DESC LIMIT 1""",
                    (category, project_id, key),
                ).fetchone()

            next_version = (prev["version"] + 1) if prev is not None else 1
            if prev is not None:
                db.execute(
                    "UPDATE memories SET status='superseded', updated_at=strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id=?",
                    (prev["id"],),
                )
            record_id = uuid4().hex
            db.execute(
                """INSERT INTO memories
                   (id, memory_key, category, project_id, title, content, tags, source,
                    credibility, version, status, task_id, evidence_ref)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)""",
                (record_id, key, category, project_id, title.strip(), content.strip(),
                 json.dumps(clean_tags, ensure_ascii=False), source.strip(),
                 credibility, next_version, task_id, evidence_ref),
            )
            row = db.execute("SELECT * FROM memories WHERE id = ?", (record_id,)).fetchone()
            return self._row(row)

    def update(self, memory_id: str, *, title: str | None = None, content: str | None = None,
               tags: list[str] | None = None, credibility: str | None = None,
               source: str | None = None, evidence_ref: str | None = None) -> dict:
        with self.connection(write=True) as db:
            current = db.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
            if current is None:
                raise KeyError("Memory record not found")
            if current["status"] != "active":
                raise ValueError(f"Only active memory can be updated (current status: {current['status']})")
            new_cred = credibility or current["credibility"]
            if new_cred not in CREDIBILITY_LEVELS:
                raise ValueError(f"Unsupported credibility level: {new_cred}")
            new_tags = (sorted({t.strip() for t in tags if t.strip()})
                        if tags is not None else json.loads(current["tags"]))
            db.execute(
                "UPDATE memories SET status='superseded', updated_at=strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id=?",
                (memory_id,),
            )
            new_id = uuid4().hex
            db.execute(
                """INSERT INTO memories
                   (id, memory_key, category, project_id, title, content, tags, source,
                    credibility, version, status, task_id, evidence_ref)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)""",
                (new_id, current["memory_key"], current["category"], current["project_id"],
                 (title if title is not None else current["title"]).strip(),
                 (content if content is not None else current["content"]).strip(),
                 json.dumps(new_tags, ensure_ascii=False),
                 (source if source is not None else current["source"]).strip(),
                 new_cred, current["version"] + 1, current["task_id"],
                 evidence_ref if evidence_ref is not None else current["evidence_ref"]),
            )
            row = db.execute("SELECT * FROM memories WHERE id = ?", (new_id,)).fetchone()
            return self._row(row)

    def archive(self, memory_id: str) -> dict:
        with self.connection(write=True) as db:
            current = db.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
            if current is None:
                raise KeyError("Memory record not found")
            if current["status"] != "archived":
                db.execute(
                    "UPDATE memories SET status='archived', updated_at=strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id=?",
                    (memory_id,),
                )
            row = db.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
            return self._row(row)

    def get(self, memory_id: str) -> dict:
        with self.connection() as db:
            row = db.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
            if row is None:
                raise KeyError("Memory record not found")
            return self._row(row)

    def list_by_project(self, project_id: str, *, include_archived: bool = False) -> list[dict]:
        with self.connection() as db:
            if db.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is None:
                raise KeyError("Project not found")
            if include_archived:
                rows = db.execute(
                    "SELECT * FROM memories WHERE project_id = ? ORDER BY updated_at DESC, rowid DESC",
                    (project_id,),
                )
            else:
                rows = db.execute(
                    "SELECT * FROM memories WHERE project_id = ? AND status = 'active' ORDER BY updated_at DESC, rowid DESC",
                    (project_id,),
                )
            return [self._row(row) for row in rows]

    def search(self, *, query: str = "", category: str | None = None,
               project_id: str | None = None, authorized_project_id: str | None = None,
               tags: list[str] | None = None, include_archived: bool = False,
               limit: int = 50) -> list[dict]:
        if category is not None and category not in CATEGORIES:
            raise ValueError(f"Unsupported memory category: {category}")
        clauses: list[str] = []
        params: list = []
        if not include_archived:
            clauses.append("status = 'active'")
        if category is not None:
            clauses.append("category = ?")
            params.append(category)

        # Enforce server-side project authorization scope first.
        if authorized_project_id is not None:
            if project_id is not None and project_id != authorized_project_id:
                return []
            clauses.append("(project_id = ? OR (category = 'user' AND project_id IS NULL))")
            params.append(authorized_project_id)
        elif project_id is not None:
            clauses.append("project_id = ?")
            params.append(project_id)

        cleaned_query = query.strip()
        if cleaned_query:
            pattern = f"%{_escape_like(cleaned_query)}%"
            clauses.append("(title LIKE ? ESCAPE '\\' OR content LIKE ? ESCAPE '\\' OR memory_key LIKE ? ESCAPE '\\')")
            params.extend([pattern, pattern, pattern])

        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM memories{where} ORDER BY updated_at DESC, rowid DESC LIMIT ?"
        params.append(max(1, min(limit, 200)))

        with self.connection() as db:
            rows = [self._row(r) for r in db.execute(sql, params)]
        if tags:
            required = {t.strip() for t in tags if t.strip()}
            rows = [r for r in rows if required.issubset(set(r["tags"]))]
        return rows
