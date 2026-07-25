"""Claim dedup on top of the node model. See CLAUDE.md §3 (dedup
thresholds) and §4c (backfill, "keep the earlier node").

>= claim_dedup similarity to an existing claim attaches as additional
evidence rather than creating a second note — the near-duplicate becomes
proof of the same idea, which is the correct outcome anyway.
"""

from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import structlog

from distiller.config import Config
from distiller.config import load as load_config
from distiller.nodes import cosine_sim, embed_one, load_embedding, register_node

log = structlog.get_logger()


def _all_claim_embeddings(conn) -> list[tuple[str, np.ndarray]]:
    rows = conn.execute("SELECT node_id, embedding FROM nodes WHERE kind = 'claim'").fetchall()
    return [(r["node_id"], load_embedding(r)) for r in rows]


def find_best_match(conn, text: str, config: Config | None = None) -> tuple[str | None, float]:
    """Closest existing claim by cosine similarity, or (None, 0.0) if
    there are no claims yet. Linear scan — CLAUDE.md §4c: fine well past
    50k nodes, no vector database needed at this scale."""
    config = config or load_config()
    vec = embed_one(text, config=config)

    best_id, best_sim = None, -1.0
    for node_id, cand_vec in _all_claim_embeddings(conn):
        sim = cosine_sim(vec, cand_vec)
        if sim > best_sim:
            best_id, best_sim = node_id, sim

    return (best_id, best_sim) if best_id is not None else (None, 0.0)


def upsert_claim(
    conn,
    text: str,
    *,
    origin: str = "distiller",
    source_ref: str | None = None,
    doc_type: str | None = None,
    evidence_tier: str | None = None,
    first_seen: str | None = None,
    config: Config | None = None,
) -> str:
    """>= thresholds.claim_dedup similarity -> attach to the existing
    claim as additional evidence. Otherwise register a new claim node.
    Returns the claim_id either way."""
    config = config or load_config()
    threshold = config.thresholds.claim_dedup

    best_id, best_sim = find_best_match(conn, text, config=config)

    if best_id is not None and best_sim >= threshold:
        conn.execute("BEGIN")
        try:
            conn.execute(
                "UPDATE claims SET evidence_count = evidence_count + 1 WHERE claim_id = ?",
                (best_id,),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        log.info("claims.merged", claim_id=best_id, similarity=round(best_sim, 4))
        return best_id

    node_id = register_node(
        conn,
        text,
        kind="claim",
        origin=origin,
        source_ref=source_ref,
        doc_type=doc_type,
        evidence_tier=evidence_tier,
        config=config,
    )

    # register_node returns an existing id on an exact content_hash repeat
    # (e.g. re-collecting the same passage) — the claims row already
    # exists in that case, so only insert for a genuinely new node.
    already = conn.execute("SELECT claim_id FROM claims WHERE claim_id = ?", (node_id,)).fetchone()
    if already is None:
        conn.execute("BEGIN")
        try:
            conn.execute(
                "INSERT INTO claims (claim_id, note_path, evidence_count, recurrence, first_seen) "
                "VALUES (?, NULL, 1, 1, ?)",
                (node_id, first_seen or datetime.now(timezone.utc).isoformat()),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    return node_id


def claims_stats(conn) -> dict:
    total = conn.execute("SELECT COUNT(*) AS n FROM claims").fetchone()["n"]
    total_evidence = conn.execute("SELECT SUM(evidence_count) AS n FROM claims").fetchone()["n"] or 0
    by_origin = conn.execute(
        "SELECT n.origin, COUNT(*) AS n FROM claims c "
        "JOIN nodes n ON n.node_id = c.claim_id GROUP BY n.origin"
    ).fetchall()
    return {
        "total_claims": total,
        "total_evidence": total_evidence,
        "by_origin": {r["origin"]: r["n"] for r in by_origin},
    }
