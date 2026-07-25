"""Cross-corpus linking. See CLAUDE.md §4 and §4c.

Retrieve, then classify — naive is O(n²), which at 5,000 claims x 100
new/day is 500,000 comparisons daily. ANN top-20 plus an entity-overlap
channel narrows that to a handful of real candidates per claim, classified
in one batched call each. The links table is the memo: a row with ANY
status — including 'none' — means the pair has been judged and must never
be re-asked, which is what makes repeat sweeps affordable.
"""

from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import structlog

from distiller.config import Config
from distiller.config import load as load_config
from distiller.llm import complete
from distiller.nodes import cosine_sim, extract_entities, load_embedding

log = structlog.get_logger()

INTER_PREDICATES = (
    "corroborates",
    "contradicts",
    "qualifies",
    "expands",
    "exemplifies",
    "responds-to",
)
PROJECT_PREDICATES = ("bears-on", "complicates")
ALL_PREDICATES = INTER_PREDICATES + PROJECT_PREDICATES

# ---------------------------------------------------------------------------
# Candidate generation
# ---------------------------------------------------------------------------


def _all_other_nodes(conn, exclude_node_id: str) -> list[tuple[str, str, str, np.ndarray]]:
    """(node_id, kind, text, embedding) for every node except the source,
    excluding kind='passage' (fiction). CLAUDE.md §3b: fiction never enters
    the evidence graph — "a novel corroborating a meta-analysis is a
    category error that would quietly degrade every confidence score in the
    system." Candidate generation is only ever called with a claim as the
    source, so a passage should never surface as its destination."""
    rows = conn.execute(
        "SELECT node_id, kind, text, embedding FROM nodes WHERE node_id != ? AND kind != 'passage'",
        (exclude_node_id,),
    ).fetchall()
    return [(r["node_id"], r["kind"], r["text"], load_embedding(r)) for r in rows]


def ann_candidates(
    conn, node_id: str, vec: np.ndarray, config: Config, *, top_n: int = 20
) -> list[tuple[str, str, str, float]]:
    """Top-N by cosine similarity within the link_candidate band. Returns
    (node_id, kind, text, similarity)."""
    low, high = config.thresholds.link_candidate_low, config.thresholds.link_candidate_high
    scored = []
    for other_id, kind, text, other_vec in _all_other_nodes(conn, node_id):
        sim = cosine_sim(vec, other_vec)
        if low <= sim <= high:
            scored.append((other_id, kind, text, sim))
    scored.sort(key=lambda x: -x[3])
    return scored[:top_n]


def entity_candidates(conn, node_id: str, text: str) -> list[tuple[str, str, str]]:
    """Candidates that share a named entity, regardless of embedding
    distance — catches cross-domain analogies embedding search misses
    (CLAUDE.md §4: "the single highest-value connection type")."""
    entities = extract_entities(text)
    if not entities:
        return []
    placeholders = ",".join("?" * len(entities))
    rows = conn.execute(
        f"""
        SELECT DISTINCT n.node_id, n.kind, n.text
        FROM entities e JOIN nodes n ON n.node_id = e.node_id
        WHERE e.entity IN ({placeholders}) AND e.node_id != ? AND n.kind != 'passage'
        """,
        (*entities, node_id),
    ).fetchall()
    return [(r["node_id"], r["kind"], r["text"]) for r in rows]


def _unjudged_pairs(conn, src_node_id: str, candidates: list[tuple]) -> list[tuple]:
    """Anti-join against links: a row with ANY status means judged — in
    EITHER direction. The pair (A, B) is one relationship, not two;
    checking only (src, dst) would let both directions get classified
    independently as separate candidate pairs, which then collide the
    first time someone flips one (the composite primary key can't hold
    both A->B and B->A at once)."""
    unjudged = []
    for cand in candidates:
        dst_node_id = cand[0]
        row = conn.execute(
            "SELECT 1 FROM links WHERE (src_node_id = ? AND dst_node_id = ?) "
            "OR (src_node_id = ? AND dst_node_id = ?)",
            (src_node_id, dst_node_id, dst_node_id, src_node_id),
        ).fetchone()
        if row is None:
            unjudged.append(cand)
    return unjudged


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

CLASSIFY_TOOL = {
    "name": "classify_candidates",
    "description": "Classify the relationship, if any, between the source claim and each candidate.",
    "input_schema": {
        "type": "object",
        "properties": {
            "classifications": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "candidate_index": {"type": "integer"},
                        "related": {
                            "type": "boolean",
                            "description": "false if there is no genuine relationship — most candidates have none",
                        },
                        "predicate": {"type": "string", "enum": list(ALL_PREDICATES)},
                        "strength": {"type": "number", "description": "0.0-1.0 confidence"},
                    },
                    "required": ["candidate_index", "related"],
                },
            }
        },
        "required": ["classifications"],
    },
}

CLASSIFY_RUBRIC = (
    "You are classifying whether a source claim relates to each candidate. Most candidates "
    "have NO genuine relationship — set related=false for those and omit predicate/strength.\n\n"
    "When the candidate is itself a claim (a proposition), use one of:\n"
    "- corroborates: independent support for the same conclusion (a very confident, well-evidenced "
    "corroboration is still #corroborates, just at high strength — 'proves' is not a separate predicate)\n"
    "- contradicts: asserts the opposite\n"
    "- qualifies: true only under conditions the other omits\n"
    "- expands: same claim, adds mechanism or detail\n"
    "- exemplifies: a concrete instance of the other's abstract claim\n"
    "- responds-to: one explicitly engages the other\n\n"
    "When the candidate is a chunk of the user's own notes (not a claim), use:\n"
    "- bears-on: this claim is evidence for something in that note\n"
    "- complicates: this claim cuts against something in that note (the more valuable signal — "
    "a claim contradicting a draft is the most actionable thing this system can surface)\n\n"
    "strength is your confidence in the relationship, 0.0-1.0, independent of which predicate."
)


def classify_candidates(
    src_text: str, candidates: list[tuple], *, config: Config | None = None
) -> list[dict]:
    """One call classifying all of a claim's candidates at once."""
    config = config or load_config()
    if not candidates:
        return []

    # candidates are (node_id, kind, text, ...)
    numbered = "\n".join(f"[{i}] ({c[1]}) {c[2]}" for i, c in enumerate(candidates))

    result = complete(
        model=config.models.linker,
        max_tokens=2048,
        system=[{"type": "text", "text": CLASSIFY_RUBRIC}],
        messages=[
            {
                "role": "user",
                "content": f"Source claim:\n{src_text}\n\nCandidates:\n{numbered}",
            }
        ],
        tools=[CLASSIFY_TOOL],
        tool_choice={"type": "tool", "name": "classify_candidates"},
        job="link_classify",
        config=config,
    )

    items = result.get("classifications", []) if isinstance(result, dict) else []
    return items if isinstance(items, list) else []


# ---------------------------------------------------------------------------
# Sweep orchestration
# ---------------------------------------------------------------------------


def _write_link(
    conn, src: str, dst: str, scope: str, predicate: str, strength: float, status: str, sweep_id: str
) -> None:
    conn.execute("BEGIN")
    try:
        conn.execute(
            """
            INSERT INTO links (src_node_id, dst_node_id, scope, predicate, strength, status, sweep_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(src_node_id, dst_node_id) DO NOTHING
            """,
            (src, dst, scope, predicate, strength, status, sweep_id, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _scope_for_kind(kind: str) -> str:
    return "project" if kind == "note_chunk" else "inter"


_TIER_ALIASES = {"trade": "trade", "fiction": "fiction", "scholarship": "scholarship"}


def _tier_weight(config: Config, tier: str | None) -> float:
    if not tier:
        return config.evidence_tiers.trade
    return getattr(config.evidence_tiers, tier, config.evidence_tiers.trade)


def corroboration_weight(conn, claim_node_id: str, *, config: Config | None = None) -> float:
    """CLAUDE.md §3b: weighted by evidence_tier and CAPPED by the strongest
    single source — three tier-4 books never outweigh one tier-1 review.
    Confidence is driven by the best evidence, not the most abundant, so
    this is a max over corroborating sources, not a sum."""
    config = config or load_config()
    rows = conn.execute(
        """
        SELECT n.evidence_tier AS tier FROM links l
        JOIN nodes n ON n.node_id = l.src_node_id
        WHERE l.dst_node_id = ? AND l.predicate = 'corroborates' AND l.status IN ('accepted', 'suggested')
        """,
        (claim_node_id,),
    ).fetchall()
    if not rows:
        return 0.0
    return max(_tier_weight(config, r["tier"]) for r in rows)


def sweep_claims(
    conn,
    claim_node_ids: list[str],
    *,
    sweep_id: str,
    config: Config | None = None,
    queue_new: bool = False,
) -> dict:
    """Generate + classify candidates for the given claim nodes. Writes
    status='none' for judged-unrelated pairs (storing the negative IS the
    point — CLAUDE.md §4c) and 'accepted'/'queued'/'suggested' for real
    links. `queue_new`: True for --backfill (throttled, CLAUDE.md §4c),
    False for --incremental (surfaces immediately)."""
    config = config or load_config()

    n_pairs = 0
    n_skipped = 0
    n_linked = 0

    for src_id in claim_node_ids:
        row = conn.execute("SELECT text FROM nodes WHERE node_id = ?", (src_id,)).fetchone()
        if row is None:
            continue
        src_text = row["text"]
        vec = load_embedding(conn.execute("SELECT embedding FROM nodes WHERE node_id = ?", (src_id,)).fetchone())

        ann = ann_candidates(conn, src_id, vec, config)
        ent = entity_candidates(conn, src_id, src_text)
        seen = {c[0] for c in ann}
        combined = ann + [(nid, kind, text, 0.0) for nid, kind, text in ent if nid not in seen]

        total_candidates = len(combined)
        unjudged = _unjudged_pairs(conn, src_id, combined)
        n_pairs += total_candidates
        n_skipped += total_candidates - len(unjudged)

        if not unjudged:
            continue

        classifications = classify_candidates(src_text, unjudged, config=config)
        by_index = {int(c["candidate_index"]): c for c in classifications if isinstance(c, dict) and "candidate_index" in c}

        for i, cand in enumerate(unjudged):
            dst_id, kind = cand[0], cand[1]
            item = by_index.get(i)
            scope = _scope_for_kind(kind)

            if item is None or not item.get("related"):
                _write_link(conn, src_id, dst_id, scope, "none", 0.0, "none", sweep_id)
                continue

            predicate = item.get("predicate")
            valid_set = PROJECT_PREDICATES if scope == "project" else INTER_PREDICATES
            if predicate not in valid_set:
                _write_link(conn, src_id, dst_id, scope, "none", 0.0, "none", sweep_id)
                continue

            try:
                strength = float(item.get("strength", 0.5))
            except (TypeError, ValueError):
                strength = 0.5

            threshold = (
                config.thresholds.complicates
                if predicate == "complicates"
                else config.thresholds.bears_on
                if predicate == "bears-on"
                else config.thresholds.link_candidate_high
            )

            if predicate == "complicates":
                status = "suggested"  # bypasses the queue, surfaces immediately
            elif queue_new:
                status = "queued"
            elif strength >= threshold:
                status = "suggested"
            else:
                status = "queued"

            _write_link(conn, src_id, dst_id, scope, predicate, strength, status, sweep_id)
            n_linked += 1

    return {"n_pairs": n_pairs, "n_skipped": n_skipped, "n_linked": n_linked}


def _start_sweep(conn, kind: str, scope_filter: str | None, started_at: str) -> str:
    """Create the sweeps row FIRST and return its id, so links written
    during classification can reference the real sweep_id — not a
    placeholder that never gets backfilled."""
    import uuid

    sweep_id = str(uuid.uuid4())
    conn.execute("BEGIN")
    try:
        conn.execute(
            "INSERT INTO sweeps (sweep_id, kind, scope_filter, started_at) VALUES (?, ?, ?, ?)",
            (sweep_id, kind, scope_filter, started_at),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return sweep_id


def _finish_sweep(conn, sweep_id: str, report: dict) -> None:
    conn.execute("BEGIN")
    try:
        conn.execute(
            "UPDATE sweeps SET ended_at = ?, n_pairs = ?, n_skipped = ?, n_linked = ?, usd_spent = ? "
            "WHERE sweep_id = ?",
            (
                datetime.now(timezone.utc).isoformat(),
                report["n_pairs"],
                report["n_skipped"],
                report["n_linked"],
                0.0,
                sweep_id,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _all_claim_ids(conn) -> list[str]:
    return [r["claim_id"] for r in conn.execute("SELECT claim_id FROM claims")]


def _last_sweep_at(conn) -> str | None:
    row = conn.execute("SELECT MAX(started_at) AS t FROM sweeps").fetchone()
    return row["t"] if row and row["t"] else None


def sweep_incremental(conn, *, config: Config | None = None) -> dict:
    config = config or load_config()
    started_at = datetime.now(timezone.utc).isoformat()

    since = _last_sweep_at(conn)
    if since:
        new_ids = [
            r["claim_id"]
            for r in conn.execute(
                "SELECT cl.claim_id FROM claims cl JOIN nodes n ON n.node_id = cl.claim_id "
                "WHERE n.indexed_at > ?",
                (since,),
            )
        ]
    else:
        new_ids = _all_claim_ids(conn)

    sweep_id = _start_sweep(conn, "incremental", None, started_at)
    report = sweep_claims(conn, new_ids, sweep_id=sweep_id, config=config, queue_new=False)
    _finish_sweep(conn, sweep_id, report)
    log.info("sweep.incremental_done", sweep_id=sweep_id, n_new_claims=len(new_ids), **report)
    return {**report, "sweep_id": sweep_id, "n_new_claims": len(new_ids)}


def sweep_backfill(conn, *, config: Config | None = None, dry_run: bool = False) -> dict:
    config = config or load_config()
    all_ids = _all_claim_ids(conn)

    if dry_run:
        # Count unjudged pairs across every claim without spending anything.
        n_pairs = 0
        n_skipped = 0
        for src_id in all_ids:
            row = conn.execute("SELECT text, embedding FROM nodes WHERE node_id = ?", (src_id,)).fetchone()
            if row is None:
                continue
            vec = load_embedding(row)
            ann = ann_candidates(conn, src_id, vec, config)
            ent = entity_candidates(conn, src_id, row["text"])
            seen = {c[0] for c in ann}
            combined = ann + [(nid, kind, text, 0.0) for nid, kind, text in ent if nid not in seen]
            unjudged = _unjudged_pairs(conn, src_id, combined)
            n_pairs += len(combined)
            n_skipped += len(combined) - len(unjudged)

        from distiller.llm import PRICES

        n_to_classify = n_pairs - n_skipped
        price = PRICES[config.models.linker]
        batch = config.batch.enabled
        # ~150 tokens per candidate (claim + candidate text), tiny output
        est_usd = (
            n_to_classify * 150 * price["batch_input" if batch else "input"]
            + n_to_classify * 20 * price["batch_output" if batch else "output"]
        ) / 1_000_000
        return {"n_claims": len(all_ids), "n_pairs": n_pairs, "n_skipped": n_skipped, "estimated_usd": est_usd}

    started_at = datetime.now(timezone.utc).isoformat()
    sweep_id = _start_sweep(conn, "backfill", None, started_at)
    report = sweep_claims(conn, all_ids, sweep_id=sweep_id, config=config, queue_new=True)
    _finish_sweep(conn, sweep_id, report)
    log.info("sweep.backfill_done", sweep_id=sweep_id, **report)
    return {**report, "sweep_id": sweep_id}


def promote_queued(conn, *, config: Config | None = None, limit: int | None = None) -> int:
    """Promote up to review.link_queue_drip (or `limit`) queued links to
    'suggested', highest strength first. CLAUDE.md §4c: 'the first sweep
    writes status=queued... a nightly job promotes at most
    review.link_queue_drip per day into the review queue, highest
    strength first. The backlog drains over weeks at a rate you can
    actually think about.' #complicates links already bypass the queue
    entirely at write time (see sweep_claims) so they never need this."""
    config = config or load_config()
    n = limit if limit is not None else config.review.link_queue_drip

    rows = conn.execute(
        "SELECT src_node_id, dst_node_id FROM links WHERE status = 'queued' "
        "ORDER BY strength DESC LIMIT ?",
        (n,),
    ).fetchall()
    if not rows:
        return 0

    now = datetime.now(timezone.utc).isoformat()
    conn.execute("BEGIN")
    try:
        for r in rows:
            conn.execute(
                "UPDATE links SET status = 'suggested' WHERE src_node_id = ? AND dst_node_id = ?",
                (r["src_node_id"], r["dst_node_id"]),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    log.info("link.queue_drip", n_promoted=len(rows))
    return len(rows)


def sweep_reindex(conn, *, since: str, config: Config | None = None) -> dict:
    """Clear status='none' rows judged at/after `since` so they get a
    second look after a prompt or threshold change. Never touches links
    you personally rejected — CLAUDE.md §4c."""
    config = config or load_config()
    started_at = datetime.now(timezone.utc).isoformat()

    conn.execute("BEGIN")
    try:
        cur = conn.execute(
            "DELETE FROM links WHERE status = 'none' AND created_at >= ?", (since,)
        )
        n_cleared = cur.rowcount
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    all_ids = _all_claim_ids(conn)
    sweep_id = _start_sweep(conn, "reindex", since, started_at)
    report = sweep_claims(conn, all_ids, sweep_id=sweep_id, config=config, queue_new=True)
    _finish_sweep(conn, sweep_id, report)
    log.info("sweep.reindex_done", sweep_id=sweep_id, n_cleared=n_cleared, **report)
    return {**report, "sweep_id": sweep_id, "n_cleared": n_cleared}
