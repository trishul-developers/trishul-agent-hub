-- 0007_messenger: the schema of the messenger (messenger.md section 12, PLAN v5 D22-D24).
--
-- Projects get a root, nodes belong to a project and have a name (the address is <project>/<name>),
-- roles live in the database, app credentials and session bindings are created for M2, and agents
-- get the execution settings M3 uses. The root of the existing project is derived from repo_path
-- by the migration runner (it normalises paths in Python, store/migrate.py), right after this
-- script and in the same transaction.

ALTER TABLE projects ADD COLUMN root TEXT;

CREATE UNIQUE INDEX idx_projects_root ON projects (root) WHERE root IS NOT NULL;

ALTER TABLE nodes ADD COLUMN project_id TEXT REFERENCES projects (id);
ALTER TABLE nodes ADD COLUMN name TEXT;

CREATE UNIQUE INDEX idx_nodes_project_name ON nodes (project_id, name) WHERE project_id IS NOT NULL;

-- The built-in kinds (owner, controller, policy, runtime) stay machine-wide. Every other existing
-- node joins the existing project and is addressable by its identity as its name.
UPDATE nodes
SET project_id = (SELECT id FROM projects ORDER BY created_at, id LIMIT 1),
    name = identity
WHERE kind NOT IN ('owner', 'controller', 'policy', 'runtime')
  AND EXISTS (SELECT 1 FROM projects);

CREATE TABLE roles (
    id TEXT NOT NULL PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects (id),
    name TEXT NOT NULL,
    instructions TEXT NOT NULL,
    manage INTEGER NOT NULL DEFAULT 0 CHECK (manage IN (0, 1)),
    version INTEGER NOT NULL DEFAULT 1,
    created_by TEXT NOT NULL REFERENCES nodes (id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (project_id, name)
);

CREATE TABLE app_credentials (
    id TEXT NOT NULL PRIMARY KEY,
    app TEXT NOT NULL,
    provider TEXT,
    token_sha256 TEXT NOT NULL UNIQUE,
    issued_at TEXT NOT NULL,
    revoked_at TEXT
);

CREATE TABLE session_bindings (
    id TEXT NOT NULL PRIMARY KEY,
    node_id TEXT NOT NULL REFERENCES nodes (id),
    app_credential_id TEXT NOT NULL REFERENCES app_credentials (id),
    provider TEXT,
    joined_at TEXT NOT NULL,
    last_seen_at TEXT,
    ended_at TEXT,
    end_reason TEXT,
    version INTEGER NOT NULL DEFAULT 1
);

CREATE UNIQUE INDEX idx_session_bindings_open ON session_bindings (node_id) WHERE ended_at IS NULL;

ALTER TABLE messages ADD COLUMN reply_to TEXT REFERENCES messages (id);

ALTER TABLE agents ADD COLUMN approval TEXT CHECK (approval IN ('read_only', 'workspace', 'full'));
ALTER TABLE agents ADD COLUMN max_turn_minutes INTEGER;
ALTER TABLE agents ADD COLUMN session_policy TEXT CHECK (session_policy IN ('fresh', 'resume'));
