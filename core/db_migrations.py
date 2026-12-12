"""Versioned SQLite migrations for the task store."""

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

LATEST_VERSION = 19


def migrate_database(db, backfill_task_nodes):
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
            backfill_task_nodes(db, row)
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
        version = 14
    if version == 14:
        db.execute("""CREATE TABLE IF NOT EXISTS attempt_executions (
            attempt_id TEXT PRIMARY KEY REFERENCES attempts(id),
            task_id TEXT NOT NULL REFERENCES tasks(id),
            node_id TEXT NOT NULL,
            role TEXT NOT NULL,
            engine_mode TEXT,
            planned_engine TEXT,
            actual_engine TEXT,
            model_label TEXT,
            effort_hint TEXT,
            fallback_reason TEXT,
            handoff_json TEXT,
            updated_at REAL NOT NULL
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS attempt_executions_by_task ON attempt_executions(task_id, node_id)")
        db.execute("PRAGMA user_version = 15")
        version = 15
    if version == 15:
        existing_cols = {row[1] for row in db.execute("PRAGMA table_info(delivery_approvals)").fetchall()}
        if "delivery_claim_token" not in existing_cols:
            db.execute("ALTER TABLE delivery_approvals ADD COLUMN delivery_claim_token TEXT")
        if "delivery_lease_until" not in existing_cols:
            db.execute("ALTER TABLE delivery_approvals ADD COLUMN delivery_lease_until REAL")
        db.execute("PRAGMA user_version = 16")
        version = 16
    if version == 16:
        db.execute("""CREATE TABLE IF NOT EXISTS project_plan_profiles (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL REFERENCES projects(id),
            name TEXT NOT NULL,
            preset TEXT NOT NULL,
            include_research INTEGER NOT NULL DEFAULT 0,
            coding_engine TEXT,
            coding_mode TEXT NOT NULL DEFAULT 'auto',
            review_engine TEXT,
            review_mode TEXT NOT NULL DEFAULT 'auto',
            require_failing_baseline INTEGER NOT NULL DEFAULT 1,
            default_target_files TEXT NOT NULL DEFAULT '[]',
            default_parallel_groups TEXT NOT NULL DEFAULT '[]',
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
            UNIQUE(project_id, name)
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS project_plan_profiles_by_project ON project_plan_profiles(project_id)")
        db.execute("PRAGMA user_version = 17")
        version = 17
    if version == 17:
        cfg_cols = {row[1] for row in db.execute("PRAGMA table_info(project_configs)").fetchall()}
        if "allow_cross_runtime_fallback" not in cfg_cols:
            db.execute("ALTER TABLE project_configs ADD COLUMN allow_cross_runtime_fallback INTEGER NOT NULL DEFAULT 0")
        if "allowed_runtimes" not in cfg_cols:
            db.execute("ALTER TABLE project_configs ADD COLUMN allowed_runtimes TEXT")
        if "regression_runtime" not in cfg_cols:
            db.execute("ALTER TABLE project_configs ADD COLUMN regression_runtime TEXT NOT NULL DEFAULT 'wsl'")
        exec_cols = {row[1] for row in db.execute("PRAGMA table_info(attempt_executions)").fetchall()}
        for col in ("planned_runtime", "actual_runtime", "planned_cli", "actual_cli", "regression_runtime"):
            if col not in exec_cols:
                db.execute(f"ALTER TABLE attempt_executions ADD COLUMN {col} TEXT")
        db.execute("PRAGMA user_version = 18")
        version = 18
    if version == 18:
        db.execute("""CREATE TABLE IF NOT EXISTS cloud_memory_scopes (
            account TEXT NOT NULL, scope TEXT NOT NULL, project_id TEXT REFERENCES projects(id),
            category TEXT NOT NULL, mode TEXT NOT NULL CHECK(mode IN ('off','manual','auto')),
            revision TEXT NOT NULL, lease TEXT, lease_until REAL,
            PRIMARY KEY(account, scope)
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS cloud_memory_links (
            account TEXT NOT NULL, scope TEXT NOT NULL, memory_key TEXT NOT NULL,
            remote_ref TEXT NOT NULL, baseline TEXT NOT NULL, synced_at REAL NOT NULL,
            state TEXT NOT NULL, retries INTEGER NOT NULL DEFAULT 0, next_check REAL NOT NULL,
            PRIMARY KEY(account, scope, memory_key), UNIQUE(account, scope, remote_ref),
            FOREIGN KEY(account, scope) REFERENCES cloud_memory_scopes(account, scope)
        )""")
        db.execute("""CREATE INDEX IF NOT EXISTS cloud_memory_due
                      ON cloud_memory_links(account, next_check)""")
        db.execute("PRAGMA user_version = 19")
        version = 19
    if version != LATEST_VERSION:
        raise RuntimeError(f"Unsupported database schema version: {version}")
