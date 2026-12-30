-- 0002_messaging_auth: tokens on nodes, messages, deliveries, escalations (spec H2 section 3).
-- SQLite cannot add a UNIQUE column with ALTER TABLE, so the unique constraint on
-- nodes.token_sha256 is a unique index (same enforcement).

ALTER TABLE nodes ADD COLUMN token_sha256 TEXT;
ALTER TABLE nodes ADD COLUMN token_issued_at TEXT;
ALTER TABLE nodes ADD COLUMN revoked_at TEXT;

CREATE UNIQUE INDEX idx_nodes_token_sha256 ON nodes (token_sha256);

CREATE TABLE messages (
    id TEXT NOT NULL PRIMARY KEY,
    sender_node TEXT NOT NULL REFERENCES nodes (id),
    type TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks (id),
    correlation_id TEXT NOT NULL,
    revision TEXT,
    expected_response TEXT NOT NULL CHECK (expected_response IN ('none', 'answer', 'action')),
    respond_by TEXT,
    body TEXT NOT NULL CHECK (json_valid(body)),
    converted_from TEXT,
    created_at TEXT
);

CREATE INDEX idx_messages_thread ON messages (task_id, correlation_id, created_at);

CREATE TABLE deliveries (
    id TEXT NOT NULL PRIMARY KEY,
    message_id TEXT NOT NULL REFERENCES messages (id),
    recipient_node TEXT NOT NULL REFERENCES nodes (id),
    state TEXT NOT NULL CHECK (state IN ('PENDING', 'CLAIMED', 'ACKNOWLEDGED', 'DEAD_LETTER')),
    claim_token TEXT,
    visible_after TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    acked_at TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    UNIQUE (message_id, recipient_node)
);

CREATE INDEX idx_deliveries_recipient ON deliveries (recipient_node, state, visible_after);

CREATE TABLE escalations (
    id TEXT NOT NULL PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks (id),
    raised_by TEXT NOT NULL REFERENCES nodes (id),
    audience TEXT NOT NULL CHECK (audience IN ('controller', 'owner')),
    cause TEXT NOT NULL CHECK (cause IN ('explicit', 'exchange_limit', 'dead_letter', 'attempt_limit')),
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
