-- 0004_catalog: catalog versions (PLAN_V2 section 4.2) and the escalations rebuild (section 5.1,
-- ruling R-P6a-7). catalog_versions.body is the only truth for the catalog: the row with the
-- highest version is live, and nothing else holds a copy.
--
-- escalations is rebuilt because SQLite cannot drop NOT NULL: task_id becomes nullable so that an
-- escalation can concern the catalog rather than a task, and the cause set gains the three
-- values of plan v2 (catalog_change is used in P6a; provider_limit and agent_stalled stay unused
-- until P6b2). Existing rows are copied unchanged.

CREATE TABLE catalog_versions (
    version INTEGER NOT NULL PRIMARY KEY CHECK (version >= 1),
    sha256 TEXT NOT NULL,
    body TEXT NOT NULL CHECK (json_valid(body)),
    applied_by TEXT NOT NULL REFERENCES nodes (id),
    note TEXT NOT NULL DEFAULT '',
    at TEXT NOT NULL
);

CREATE INDEX idx_catalog_versions_sha256 ON catalog_versions (sha256);

CREATE TABLE escalations_new (
    id TEXT NOT NULL PRIMARY KEY,
    task_id TEXT REFERENCES tasks (id),
    raised_by TEXT NOT NULL REFERENCES nodes (id),
    audience TEXT NOT NULL CHECK (audience IN ('controller', 'owner')),
    cause TEXT NOT NULL CHECK (cause IN (
        'explicit', 'exchange_limit', 'dead_letter', 'attempt_limit',
        'catalog_change', 'provider_limit', 'agent_stalled'
    )),
    question TEXT NOT NULL,
    options TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(options)),
    recommendation TEXT,
    source_message_id TEXT REFERENCES messages (id),
    state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'resolved')),
    resolution TEXT,
    resolved_by TEXT REFERENCES nodes (id),
    resolved_at TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT
);

INSERT INTO escalations_new (
    id, task_id, raised_by, audience, cause, question, options, recommendation,
    source_message_id, state, resolution, resolved_by, resolved_at, version, created_at
)
SELECT
    id, task_id, raised_by, audience, cause, question, options, recommendation,
    source_message_id, state, resolution, resolved_by, resolved_at, version, created_at
FROM escalations;

DROP TABLE escalations;

ALTER TABLE escalations_new RENAME TO escalations;
