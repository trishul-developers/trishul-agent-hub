-- 0001_core: core coordination schema (spec H1 section 3).
-- Built-in nodes are seeded by the migration runner (ids come from IdFactory).

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    applied_at TEXT NOT NULL
);

CREATE TABLE projects (
    id TEXT NOT NULL PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    repo_path TEXT,
    base_branch TEXT,
    config_hash TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT
);

CREATE TABLE nodes (
    id TEXT NOT NULL PRIMARY KEY,
    identity TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN ('owner', 'controller', 'policy', 'runtime', 'gateway', 'orchestrator', 'specialist')),
    provider TEXT,
    role TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT
);

CREATE TABLE tasks (
    id TEXT NOT NULL PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects (id),
    parent_id TEXT REFERENCES tasks (id),
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    objective TEXT NOT NULL,
    acceptance TEXT NOT NULL CHECK (json_valid(acceptance)),
    risk_tier TEXT NOT NULL,
    owner_node TEXT REFERENCES nodes (id),
    owner_provider TEXT,
    status TEXT NOT NULL,
    blocked_from TEXT,
    status_reason TEXT,
    priority INTEGER NOT NULL DEFAULT 100,
    base_revision TEXT,
    branch TEXT,
    worktree TEXT,
    portable INTEGER NOT NULL DEFAULT 0,
    attempt_limit INTEGER NOT NULL DEFAULT 2,
    participants TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(participants)),
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE task_dependencies (
    task_id TEXT NOT NULL REFERENCES tasks (id),
    prerequisite_id TEXT NOT NULL REFERENCES tasks (id),
    PRIMARY KEY (task_id, prerequisite_id),
    CHECK (task_id <> prerequisite_id)
);

CREATE TABLE task_attempts (
    id TEXT NOT NULL PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks (id),
    n INTEGER NOT NULL,
    session_id TEXT,
    candidate_revision TEXT,
    outcome TEXT CHECK (outcome IN ('candidate', 'failed', 'abandoned')),
    failure_reason TEXT,
    started_at TEXT,
    ended_at TEXT,
    UNIQUE (task_id, n)
);

CREATE TABLE gates (
    id TEXT NOT NULL PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks (id),
    kind TEXT NOT NULL,
    spec TEXT NOT NULL CHECK (json_valid(spec)),
    state TEXT NOT NULL DEFAULT 'pending',
    bound_revision TEXT,
    version INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE artifacts (
    id TEXT NOT NULL PRIMARY KEY,
    task_id TEXT REFERENCES tasks (id),
    attempt_id TEXT REFERENCES task_attempts (id),
    kind TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    revision TEXT,
    meta TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(meta)),
    created_by TEXT NOT NULL REFERENCES nodes (id),
    created_at TEXT
);

CREATE INDEX idx_artifacts_sha256 ON artifacts (sha256);

CREATE TABLE events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT UNIQUE,
    entity TEXT,
    entity_id TEXT,
    type TEXT,
    actor_node TEXT NOT NULL REFERENCES nodes (id),
    at TEXT,
    details TEXT CHECK (json_valid(details))
);

CREATE INDEX idx_events_entity ON events (entity, entity_id, seq);

CREATE TABLE idempotency_records (
    caller_node TEXT NOT NULL REFERENCES nodes (id),
    operation TEXT NOT NULL,
    key TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    result TEXT NOT NULL CHECK (json_valid(result)),
    at TEXT,
    PRIMARY KEY (caller_node, operation, key)
);
