-- On-demand web research (extends the node/claim model, CLAUDE.md §4c).
-- A web-sourced claim is a real node/claim like any other — origin='web',
-- evidence_tier='web' (below trade: unvetted, automatically found rather
-- than curated) — but it needs its own provenance fields, same pattern as
-- `papers` extending `claims`.

CREATE TABLE IF NOT EXISTS web_sources (
    claim_id     TEXT PRIMARY KEY REFERENCES claims(claim_id),
    url          TEXT NOT NULL,
    title        TEXT,
    publisher    TEXT,
    retrieved_at TEXT NOT NULL
);

INSERT OR IGNORE INTO schema_version (version, applied_at)
VALUES (3, datetime('now'));
