-- Distiller initial schema.
-- Applied in numeric order on startup. NEVER edit a migration that has shipped —
-- add 002_*.sql instead. At 3,650 books you cannot afford to rebuild.

CREATE TABLE IF NOT EXISTS schema_version (
    version    INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

-- Identity is the CONTENT HASH, never the filename, mtime, or Readwise book_id.
-- See CLAUDE.md §1 for why each alternative fails.
CREATE TABLE IF NOT EXISTS books (
    book_uid          TEXT PRIMARY KEY,
    readwise_book_id  INTEGER,               -- mutable pointer, not identity
    title             TEXT NOT NULL,
    author            TEXT,
    path              TEXT,
    doc_type          TEXT,                  -- book|paper|thesis|fiction|unknown
    evidence_tier     TEXT,
    state             TEXT NOT NULL,         -- discovered|matched|chunked|scored|pushed
                                             -- |exhausted|awaiting_text|drm_blocked
                                             -- |parse_failed|needs_ocr|dormant
    last_chapter_done INTEGER DEFAULT -1,
    n_chapters        INTEGER,
    fidelity          REAL,                  -- distillation_fidelity, CLAUDE.md §4b
    discovered_at     TEXT NOT NULL,
    error             TEXT
);
CREATE INDEX IF NOT EXISTS idx_books_state ON books(state);

CREATE TABLE IF NOT EXISTS chapters (
    book_uid     TEXT NOT NULL REFERENCES books(book_uid),
    idx          INTEGER NOT NULL,
    title        TEXT,
    section_kind TEXT,                       -- body|front|back|lit_review|methods|results
                                             -- lit_review is SKIPPED for extraction (§3b)
    n_paragraphs INTEGER,
    state        TEXT NOT NULL,              -- pending|submitted|scored|failed|skipped
    batch_id     TEXT REFERENCES batches(batch_id),
    scored_at    TEXT,
    PRIMARY KEY (book_uid, idx)
);
CREATE INDEX IF NOT EXISTS idx_chapters_state ON chapters(state);

-- Batch state lives here, never in memory. `submit` and `collect` are separate
-- jobs precisely so a crash between them is recoverable.
CREATE TABLE IF NOT EXISTS batches (
    batch_id     TEXT PRIMARY KEY,
    kind         TEXT NOT NULL,              -- prefilter|select|link
    submitted_at TEXT NOT NULL,
    expires_at   TEXT NOT NULL,              -- +24h; unfinished requests come back `expired`
    status       TEXT NOT NULL,              -- submitted|ended|collected|failed
    n_requests   INTEGER,
    n_succeeded  INTEGER,
    n_errored    INTEGER,
    n_expired    INTEGER,
    collected_at TEXT
);

-- highlight_url is the upsert key against Readwise AND the local primary key.
-- distiller://{book_uid}/{sha256(text)[:16]}
CREATE TABLE IF NOT EXISTS passages (
    highlight_url   TEXT PRIMARY KEY,
    book_uid        TEXT NOT NULL REFERENCES books(book_uid),
    chapter_idx     INTEGER NOT NULL,
    text            TEXT NOT NULL,
    claim           TEXT,
    location        INTEGER NOT NULL,
    score           REAL,
    criterion       TEXT,
    prompt_version  TEXT NOT NULL,           -- without this your metrics silently mix
                                             -- two populations. See CLAUDE.md §9b.
    verified        INTEGER DEFAULT 0,
    pushed_at       TEXT,
    readwise_id     INTEGER,
    judged_at       TEXT,
    verdict         TEXT,                    -- kept|discarded|corrected
    corrected_claim TEXT,                    -- gold-standard training data
    claim_id        TEXT REFERENCES claims(claim_id)
);
CREATE INDEX IF NOT EXISTS idx_passages_book    ON passages(book_uid, chapter_idx);
CREATE INDEX IF NOT EXISTS idx_passages_pending ON passages(pushed_at) WHERE pushed_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_passages_verdict ON passages(verdict);

-- Everything linkable is a node: pipeline claims, fiction passages, and chunks
-- of your own vault notes. One embedding space, one link table. See CLAUDE.md §4c.
CREATE TABLE IF NOT EXISTS nodes (
    node_id       TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,           -- claim|passage|note_chunk
    text          TEXT NOT NULL,
    embedding     BLOB,
    origin        TEXT NOT NULL,           -- distiller|readwise_legacy|vault
    source_ref    TEXT,                    -- book_uid, readwise highlight id,
                                           -- or "path#heading@chunk"
    doc_type      TEXT,
    evidence_tier TEXT,
    indexed_at    TEXT NOT NULL,
    content_hash  TEXT NOT NULL            -- skip re-embedding unchanged notes
);
CREATE INDEX IF NOT EXISTS idx_nodes_kind   ON nodes(kind);
CREATE INDEX IF NOT EXISTS idx_nodes_origin ON nodes(origin);
CREATE UNIQUE INDEX IF NOT EXISTS idx_nodes_hash ON nodes(content_hash, origin);

-- Claim-specific fields. A claim is a node with propositional content.
CREATE TABLE IF NOT EXISTS claims (
    claim_id       TEXT PRIMARY KEY REFERENCES nodes(node_id),
    note_path      TEXT,
    secondhand     INTEGER DEFAULT 0,      -- from a lit review — tier of the ORIGINAL
    evidence_count INTEGER DEFAULT 1,
    recurrence     INTEGER DEFAULT 1,      -- appearances across chapters = thesis signal
    first_seen     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_claims_recurrence ON claims(recurrence DESC);

-- Paper-specific metadata. This is what makes the evidence graph trustworthy.
CREATE TABLE IF NOT EXISTS papers (
    claim_id    TEXT PRIMARY KEY REFERENCES claims(claim_id),
    design      TEXT,                        -- rct|cohort|case-control|qualitative
                                             -- |simulation|review|meta-analysis
    n           INTEGER,
    effect      TEXT,
    replication TEXT,                        -- original|replication|failed-replication
    doi         TEXT
);

-- Links span ALL node kinds. scope=intra uses §4b predicates, scope=inter uses
-- §4 predicates, and claim→note_chunk uses #bears-on. Never mix vocabularies
-- in one query.
--
-- THIS TABLE IS THE MEMO. A row here — any status, including 'rejected' —
-- means the pair has been judged. Never re-classify a pair that has a row.
-- That anti-join is what makes full-corpus sweeps affordable.
CREATE TABLE IF NOT EXISTS links (
    src_node_id  TEXT NOT NULL REFERENCES nodes(node_id),
    dst_node_id  TEXT NOT NULL REFERENCES nodes(node_id),
    scope        TEXT NOT NULL,              -- intra|inter|project
    predicate    TEXT NOT NULL,
    strength     REAL NOT NULL,
    status       TEXT NOT NULL,              -- suggested|queued|accepted|rejected
                                             -- |flipped|repredicated|none
    sweep_id     TEXT,                       -- which sweep produced it
    created_at   TEXT NOT NULL,
    judged_at    TEXT,
    PRIMARY KEY (src_node_id, dst_node_id)
);
CREATE INDEX IF NOT EXISTS idx_links_pending ON links(status) WHERE status = 'suggested';
CREATE INDEX IF NOT EXISTS idx_links_queued  ON links(status) WHERE status = 'queued';
CREATE INDEX IF NOT EXISTS idx_links_scope   ON links(scope, predicate);

-- Sweeps: any (re)linking pass over a subset of the corpus. §4c.
CREATE TABLE IF NOT EXISTS sweeps (
    sweep_id     TEXT PRIMARY KEY,
    kind         TEXT NOT NULL,              -- incremental|backfill|reindex
    scope_filter TEXT,
    started_at   TEXT NOT NULL,
    ended_at     TEXT,
    n_pairs      INTEGER,
    n_skipped    INTEGER,                    -- already had a links row
    n_linked     INTEGER,
    usd_spent    REAL
);

CREATE TABLE IF NOT EXISTS entities (
    entity   TEXT NOT NULL,
    node_id  TEXT NOT NULL REFERENCES nodes(node_id),
    PRIMARY KEY (entity, node_id)
);
CREATE INDEX IF NOT EXISTS idx_entities_node ON entities(node_id);

-- Advisory lock. Overlapping runs corrupt checkpoints; the second exits code 2.
CREATE TABLE IF NOT EXISTS runs (
    run_id     TEXT PRIMARY KEY,
    job        TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at   TEXT,
    status     TEXT NOT NULL,                -- running|ok|failed|aborted_budget
    usd_spent  REAL DEFAULT 0,
    note       TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_active ON runs(status) WHERE status = 'running';

INSERT OR IGNORE INTO schema_version (version, applied_at)
VALUES (1, datetime('now'));
