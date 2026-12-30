-- 0005_agents: agents, runners and provider status (PLAN_V2 section 5.1), run ids on events, task-less
-- messages (ruling R-P6a-2) and the retirement of the unused gateway.unity node (section 7).
--
-- messages is rebuilt because SQLite cannot drop NOT NULL: task_id becomes nullable so that an
-- escalation about the catalog or a provider (no task) can still reach its audience's inbox.
-- deliveries and escalations reference messages, so foreign key checks are deferred to COMMIT
-- (the pragma resets itself when the transaction ends): the old table is dropped and the new one
-- refilled inside this one transaction, and every reference holds again when it commits.

ALTER TABLE events ADD COLUMN run_id TEXT;

CREATE INDEX idx_events_run ON events (run_id) WHERE run_id IS NOT NULL;

PRAGMA defer_foreign_keys = ON;

CREATE TEMP TABLE messages_copy AS SELECT * FROM messages;

DROP TABLE messages;

CREATE TABLE messages (
    id TEXT NOT NULL PRIMARY KEY,
    sender_node TEXT NOT NULL REFERENCES nodes (id),
    type TEXT NOT NULL,
    task_id TEXT REFERENCES tasks (id),
    correlation_id TEXT NOT NULL,
    revision TEXT,
    expected_response TEXT NOT NULL CHECK (expected_response IN ('none', 'answer', 'action')),
    respond_by TEXT,
    body TEXT NOT NULL CHECK (json_valid(body)),
    converted_from TEXT,
    created_at TEXT
);

INSERT INTO messages (
    id, sender_node, type, task_id, correlation_id, revision, expected_response, respond_by, body,
    converted_from, created_at
)
SELECT
    id, sender_node, type, task_id, correlation_id, revision, expected_response, respond_by, body,
    converted_from, created_at
FROM messages_copy;

DROP TABLE messages_copy;

CREATE INDEX idx_messages_thread ON messages (task_id, correlation_id, created_at);

CREATE TABLE runners (
    node_id TEXT NOT NULL PRIMARY KEY REFERENCES nodes (id),
    path_flavor TEXT NOT NULL CHECK (path_flavor IN ('windows', 'posix')),
    workdir_roots TEXT NOT NULL CHECK (json_valid(workdir_roots)),
    last_seen_at TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE agents (
    node_id TEXT NOT NULL PRIMARY KEY REFERENCES nodes (id),
    profile TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('headless', 'interactive', 'manual')),
    runner_node TEXT REFERENCES nodes (id),
    workdir TEXT,
    workdir_key TEXT,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused', 'retired')),
    version INTEGER NOT NULL DEFAULT 1,
    created_by TEXT NOT NULL REFERENCES nodes (id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (mode <> 'headless' OR (runner_node IS NOT NULL AND workdir IS NOT NULL AND workdir_key IS NOT NULL))
);

CREATE UNIQUE INDEX idx_agents_workdir ON agents (runner_node, workdir_key)
    WHERE status <> 'retired' AND workdir_key IS NOT NULL;

CREATE TABLE provider_status (
    provider TEXT NOT NULL PRIMARY KEY,
    state TEXT NOT NULL CHECK (state IN ('available', 'paused', 'exhausted', 'unknown')),
    until TEXT,
    reason TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL CHECK (source IN ('runner', 'owner', 'controller')),
    version INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

-- gateway.unity left the core (plan section 7): retire it, unless it has ever acted. Its token is
-- cleared and revoked_at reuses a timestamp the row already holds (a migration has no clock).
UPDATE nodes
SET status = 'retired',
    token_sha256 = NULL,
    revoked_at = COALESCE(token_issued_at, created_at)
WHERE identity = 'gateway.unity'
  AND kind = 'gateway'
  AND NOT EXISTS (SELECT 1 FROM events WHERE events.actor_node = nodes.id);
