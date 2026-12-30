-- 0003_reviews: review verdicts bound to a candidate revision (PLAN section 3.2).
-- findings is a JSON list of {severity: blocking|major|minor|nit, file?, line?, text}, validated
-- by the domain layer.

CREATE TABLE reviews (
    id TEXT NOT NULL PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks (id),
    reviewer_node TEXT NOT NULL REFERENCES nodes (id),
    revision TEXT NOT NULL,
    verdict TEXT NOT NULL CHECK (verdict IN ('approve', 'changes_requested')),
    summary TEXT NOT NULL,
    findings TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(findings)),
    created_at TEXT
);

CREATE INDEX idx_reviews_task_revision ON reviews (task_id, revision);