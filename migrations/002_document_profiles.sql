-- Document profiles (PROMPTS.md P25, CLAUDE.md §3b). Fiction passages are
-- schema-swapped (claim -> note plus kind) and never enter the evidence
-- graph, so they get their own table rather than overloading `passages`
-- (which is bound to Readwise review: pushed_at, readwise_id, verdict —
-- none of that applies to a commonplace-book passage). Mirrors the existing
-- `papers` table pattern: one row per node, keyed on node_id.

CREATE TABLE IF NOT EXISTS fiction_passages (
    node_id     TEXT PRIMARY KEY REFERENCES nodes(node_id),
    book_uid    TEXT NOT NULL REFERENCES books(book_uid),
    chapter_idx INTEGER NOT NULL,
    location    INTEGER NOT NULL,
    note        TEXT NOT NULL,
    kind        TEXT NOT NULL,          -- formulation|craft|image|turn
    score       REAL,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fiction_passages_book ON fiction_passages(book_uid);

INSERT OR IGNORE INTO schema_version (version, applied_at)
VALUES (2, datetime('now'));
