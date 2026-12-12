"""Unified Memory Gateway backed by SQLite with versioned records, scoping, and event recall."""

from contextlib import contextmanager
from fnmatch import fnmatch
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from core.memory_guard import validate_guard_spec


CATEGORIES = frozenset({"user", "project", "technical", "execution", "session"})
CREDIBILITY_LEVELS = frozenset({"confirmed_fact", "current_design", "hypothesis", "deprecated"})
STATUSES = frozenset({"active", "superseded", "archived"})
TRIGGER_EVENTS = frozenset({"plan", "coding", "review"})
RECALLABLE_CREDIBILITY = frozenset({"confirmed_fact", "current_design"})


class MemoryConflict(ValueError):
    """A write cannot replace the current version without a fresh review."""


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _normalize_str_list(values: list[str] | None, *, allowed: frozenset[str] | None = None,
                        label: str = "items") -> list[str]:
    if not values:
        return []
    cleaned: list[str] = []
    for item in values:
        text = str(item).strip()
        if not text:
            continue
        if allowed is not None and text not in allowed:
            raise ValueError(f"Unsupported {label}: {text}")
        if text not in cleaned:
            cleaned.append(text)
    return cleaned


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
        data = dict(row)
        data["tags"] = json.loads(data["tags"])
        raw_triggers = data.get("trigger_events")
        data["trigger_events"] = json.loads(raw_triggers) if raw_triggers else []
        raw_paths = data.get("path_patterns")
        data["path_patterns"] = json.loads(raw_paths) if raw_paths else []
        raw_guard = data.get("guard_spec")
        data["guard_spec"] = json.loads(raw_guard) if raw_guard else None
        return data

    def write(self, *, category: str, title: str, content: str, source: str,
              credibility: str = "confirmed_fact", memory_key: str | None = None,
              project_id: str | None = None, tags: list[str] | None = None,
              task_id: str | None = None, evidence_ref: str | None = None,
              trigger_events: list[str] | None = None,
              path_patterns: list[str] | None = None,
              guard_spec: dict | None = None, expected_version: int | None = None) -> dict:
        if category not in CATEGORIES:
            raise ValueError(f"Unsupported memory category: {category}")
        if credibility not in CREDIBILITY_LEVELS:
            raise ValueError(f"Unsupported credibility level: {credibility}")
        if category == "user" and project_id is not None:
            raise ValueError("User preference memory must not bind a project_id")
        if category in ("project", "execution") and not project_id:
            raise ValueError(f"{category} memory requires a registered project_id")
        clean_tags = sorted({t.strip() for t in (tags or []) if t.strip()})
        clean_triggers = _normalize_str_list(trigger_events, allowed=TRIGGER_EVENTS, label="trigger event")
        clean_paths = _normalize_str_list(path_patterns, label="path pattern")
        validated_guard = validate_guard_spec(guard_spec)
        if validated_guard is not None and (not project_id or category == "user"):
            raise ValueError("Guard rules must belong to a specific non-user project scope")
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

            prev = db.execute(
                """SELECT * FROM memories
                   WHERE category=? AND project_id IS ? AND memory_key=? AND status='active'
                   ORDER BY version DESC LIMIT 1""", (category, project_id, key),
            ).fetchone()
            return self._store(db, self._row(prev) if prev else None, expected_version, {
                "category": category, "project_id": project_id, "memory_key": key,
                "title": title.strip(), "content": content.strip(), "source": source.strip(),
                "credibility": credibility, "tags": clean_tags, "task_id": task_id, "evidence_ref": evidence_ref,
                "trigger_events": clean_triggers, "path_patterns": clean_paths, "guard_spec": validated_guard,
            })

    @classmethod
    def _store(cls, db, previous, expected_version, fields, *, by_id=False):
        # Compare the entire normalized record, including evidence and rule metadata.
        if previous and all(previous[k] == v for k, v in fields.items()):
            return previous
        if expected_version is not None and expected_version != (previous["version"] if previous else 0):
            raise MemoryConflict("同键记忆已变化，请刷新并核对当前版本后再保存。")
        if previous and previous["guard_spec"] and not by_id:
            raise MemoryConflict("同键记忆包含守卫规则。请按当前记忆 ID 更新规则，或使用其他记忆键。")
        if previous:
            db.execute(
                "UPDATE memories SET status='superseded', updated_at=strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id=?",
                (previous["id"],),
            )
        # Include archived rows and databases created before version numbers were monotonic.
        version = db.execute(
            """SELECT coalesce(max(version), 0) + 1 FROM memories
               WHERE category=:category AND project_id IS :project_id AND memory_key=:memory_key""", fields,
        ).fetchone()[0]
        values = dict(fields, id=uuid4().hex, version=version)
        for name in ("tags", "trigger_events", "path_patterns", "guard_spec"):
            if values[name] is not None:
                values[name] = json.dumps(values[name], ensure_ascii=False)
        db.execute(
            """INSERT INTO memories
               (id, memory_key, category, project_id, title, content, tags, source,
                credibility, version, status, task_id, evidence_ref, trigger_events, path_patterns, guard_spec)
               VALUES (:id, :memory_key, :category, :project_id, :title, :content, :tags, :source,
                       :credibility, :version, 'active', :task_id, :evidence_ref, :trigger_events, :path_patterns,
                       :guard_spec)""", values,
        )
        return cls._row(db.execute("SELECT * FROM memories WHERE id=?", (values["id"],)).fetchone())

    @classmethod
    def import_reviewed(cls, db, category, project_id, current, document, ref):
        """Use only reviewed text from the remote. Never copy rules or claim prior task evidence."""
        retained = current or {}
        if retained.get("guard_spec") is not None:
            raise MemoryConflict("不能通过云端同步修改守卫规则。")
        return cls._store(db, current, None, {
            "category": category, "project_id": project_id, "memory_key": document["memory_key"],
            "title": document["title"], "content": document["content"], "source": "aisoulkeeper",
            "credibility": retained.get("credibility", "confirmed_fact"), "tags": retained.get("tags", []),
            "task_id": None, "evidence_ref": "aisoulkeeper:" + ref,
            "trigger_events": retained.get("trigger_events", []), "path_patterns": retained.get("path_patterns", []),
            "guard_spec": None,
        })

    def update(self, memory_id: str, *, title: str | None = None, content: str | None = None,
               tags: list[str] | None = None, credibility: str | None = None,
               source: str | None = None, evidence_ref: str | None = None,
               trigger_events: list[str] | None = None,
               path_patterns: list[str] | None = None,
               guard_spec: dict | None = None) -> dict:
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
            current_row = self._row(current)
            new_triggers = (
                _normalize_str_list(trigger_events, allowed=TRIGGER_EVENTS, label="trigger event")
                if trigger_events is not None else current_row["trigger_events"]
            )
            new_paths = (
                _normalize_str_list(path_patterns, label="path pattern")
                if path_patterns is not None else current_row["path_patterns"]
            )
            new_guard = (
                validate_guard_spec(guard_spec) if guard_spec is not None else current_row["guard_spec"]
            )
            if new_guard is not None and (not current["project_id"] or current["category"] == "user"):
                raise ValueError("Guard rules must belong to a specific non-user project scope")
            return self._store(db, current_row, None, {
                "category": current["category"], "project_id": current["project_id"], "memory_key": current["memory_key"],
                "title": (title if title is not None else current["title"]).strip(),
                "content": (content if content is not None else current["content"]).strip(),
                "source": (source if source is not None else current["source"]).strip(),
                "credibility": new_cred, "tags": new_tags, "task_id": current["task_id"],
                "evidence_ref": evidence_ref if evidence_ref is not None else current["evidence_ref"],
                "trigger_events": new_triggers, "path_patterns": new_paths, "guard_spec": new_guard,
            }, by_id=True)

    def archive(self, memory_id: str) -> dict:
        with self.connection(write=True) as db:
            current = db.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
            if current is None:
                raise KeyError("Memory record not found")
            if current["status"] == "superseded":
                raise MemoryConflict("该记忆已有新版本，请刷新并核对当前版本后再归档。")
            if current["status"] != "archived":
                # End the opt-in for this topic. A later local recreation requires fresh approval.
                db.execute("""DELETE FROM cloud_memory_links WHERE memory_key=? AND (account, scope) IN
                              (SELECT account,scope FROM cloud_memory_scopes WHERE category=? AND project_id IS ?)""",
                           (current["memory_key"], current["category"], current["project_id"]))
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

    def recall_for_event(self, project_id: str, *, event: str,
                         paths: list[str] | None = None,
                         keywords: list[str] | None = None,
                         limit: int = 8) -> list[dict]:
        """Recall active confirmed project memories relevant to a task lifecycle event."""
        if event not in TRIGGER_EVENTS:
            raise ValueError(f"Unsupported trigger event: {event}")
        clean_paths = _normalize_str_list(paths, label="path")
        terms = [t.strip().lower() for t in (keywords or []) if t and t.strip()]
        with self.connection() as db:
            if db.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is None:
                raise KeyError("Project not found")
            rows = db.execute(
                """SELECT * FROM memories
                   WHERE project_id = ? AND status = 'active'
                     AND credibility IN ('confirmed_fact', 'current_design')
                   ORDER BY updated_at DESC, rowid DESC""",
                (project_id,),
            ).fetchall()

        scored: list[tuple[int, str, dict]] = []
        for raw in rows:
            item = self._row(raw)
            triggers = item["trigger_events"]
            if triggers and event not in triggers:
                continue

            score = 0
            path_patterns = item["path_patterns"]
            if clean_paths and path_patterns:
                if any(fnmatch(p, pat) for p in clean_paths for pat in path_patterns):
                    score += 4

            spec = item["guard_spec"]
            if clean_paths and isinstance(spec, dict):
                when_paths = spec.get("when_path_matches") or []
                if any(fnmatch(p, pat) for p in clean_paths for pat in when_paths):
                    score += 3

            if terms:
                haystack = " ".join([
                    item["title"],
                    item["content"],
                    item["memory_key"],
                    " ".join(item["tags"]),
                ]).lower()
                for term in terms:
                    if term in haystack:
                        score += 1

            # Project-wide general confirmed memories (without path filters) remain eligible.
            if score == 0 and not path_patterns and not (isinstance(spec, dict) and spec.get("when_path_matches")):
                score = 1
            elif score == 0 and not clean_paths and not terms:
                score = 1

            if score > 0:
                scored.append((score, item["updated_at"], item))

        scored.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
        return [entry[2] for entry in scored[:max(1, min(limit, 50))]]

    @classmethod
    def active_guards_on(cls, db, project_id: str) -> list[dict]:
        """List active confirmed memories with guard_spec using an already open SQLite connection."""
        if db.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is None:
            raise KeyError("Project not found")
        rows = db.execute(
            """SELECT * FROM memories
               WHERE project_id = ? AND status = 'active'
                 AND credibility IN ('confirmed_fact', 'current_design')
                 AND guard_spec IS NOT NULL
               ORDER BY updated_at DESC, rowid DESC""",
            (project_id,),
        ).fetchall()
        return [cls._row(row) for row in rows]

    def active_guards(self, project_id: str) -> list[dict]:
        """List active confirmed memories that carry a host-enforced guard_spec for a project."""
        with self.connection() as db:
            return self.active_guards_on(db, project_id)
