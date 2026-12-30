-- 0006_runs: sessions and runs (PLAN_V2 section 5.1) and the run that claimed a delivery.

ALTER TABLE deliveries ADD COLUMN claimed_by_run TEXT;

CREATE INDEX idx_deliveries_run ON deliveries (claimed_by_run) WHERE claimed_by_run IS NOT NULL;

CREATE TABLE sessions (
    id TEXT NOT NULL PRIMARY KEY,
    agent_node TEXT NOT NULL REFERENCES agents (node_id),
    task_id TEXT REFERENCES tasks (id),
    provider_session_ref TEXT,
    state TEXT NOT NULL CHECK (state IN ('idle', 'running', 'archived')),
    run_count INTEGER NOT NULL DEFAULT 0,
    last_run_at TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE UNIQUE INDEX idx_sessions_agent_task ON sessions (agent_node, task_id)
    WHERE state <> 'archived' AND task_id IS NOT NULL;

CREATE TABLE runs (
    id TEXT NOT NULL PRIMARY KEY,
    agent_node TEXT NOT NULL REFERENCES agents (node_id),
    session_id TEXT NOT NULL REFERENCES sessions (id),
    runner_node TEXT NOT NULL REFERENCES nodes (id),
    provider TEXT NOT NULL,
    profile TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN (
        'starting', 'running', 'succeeded', 'failed', 'limited', 'timed_out', 'spawn_failed',
        'lost', 'abandoned'
    )),
    token_sha256 TEXT NOT NULL UNIQUE,
    expires_at TEXT NOT NULL,
    pid INTEGER,
    exit_code INTEGER,
    hub_mutations INTEGER,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    detail TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(detail))
);

CREATE UNIQUE INDEX idx_runs_one_active ON runs (agent_node) WHERE state IN ('starting', 'running');

CREATE INDEX idx_runs_provider_started ON runs (provider, started_at);

CREATE INDEX idx_runs_agent_started ON runs (agent_node, started_at);
