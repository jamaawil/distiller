"""On-demand web research for a single claim — triggered by you, one claim
at a time, from a note you're actually looking at. Genuinely different from
link.py's corpus-internal candidates: results come from the open web, not
your own library, so they're a distinct node origin ('web') with their own
(low, unvetted) evidence tier. A claim you found via search should never
carry the same corroboration weight as your own curated library — see
CLAUDE.md §3b's evidence-tier table, extended here with a tier below trade.

Two calls, not one, on purpose — CLAUDE.md §9b: never parse free text.
The research call lets the model use the web_search tool freely (it may
search several times before concluding); the extraction call then forces
the record_web_connections tool over that transcript. Combining "let it
explore" with "force the schema" in a single call isn't reliable, so they're
split.
"""

from __future__ import annotations

from datetime import datetime, timezone

import structlog

from distiller.config import Config
from distiller.config import load as load_config
from distiller.link import INTER_PREDICATES
from distiller.llm import PRICES, _get_client, check_budget, extract_tool_input, log_spend
from distiller.verify import verify_claim

log = structlog.get_logger()

WEB_SEARCH_TOOL = {"type": "web_search_20250305", "name": "web_search", "max_uses": 6}

RESEARCH_RUBRIC = (
    "You are researching this claim on the open web to find OTHER sources that bear on "
    "it — sources that support it, contradict it, qualify it, extend it, or exemplify it. "
    "Search broadly, not just the first result. For each genuinely relevant source you "
    "find, note its URL, title, publisher, and the SOURCE'S OWN claim or finding in its "
    "own framing — extract, don't invent or paraphrase into something it didn't say. Stop "
    "once you have found up to 4 distinct, genuinely relevant sources, or once you've "
    "searched enough to conclude there's little out there worth citing. Fewer than 4 is "
    "fine — never pad with a weak or tangential source to reach a round number."
)

EXTRACT_TOOL = {
    "name": "record_web_connections",
    "description": "Record the external sources found in the research above, each with its own claim and how it relates to the original.",
    "input_schema": {
        "type": "object",
        "properties": {
            "connections": {
                "type": "array",
                "maxItems": 4,
                "items": {
                    "type": "object",
                    "properties": {
                        "url": {"type": "string"},
                        "title": {"type": "string"},
                        "publisher": {"type": "string"},
                        "claim": {
                            "type": "string",
                            "description": (
                                "The source's own claim or finding, in its own framing — "
                                "extracted from the research above, not generated. 5-14 "
                                "words if possible."
                            ),
                        },
                        "predicate": {"type": "string", "enum": list(INTER_PREDICATES)},
                        "strength": {
                            "type": "number",
                            "description": "0.0-1.0 confidence in the relationship",
                        },
                    },
                    "required": ["url", "claim", "predicate", "strength"],
                },
            }
        },
        "required": ["connections"],
    },
}


def _resolve_claim(conn, claim_ref: str) -> tuple[str, str]:
    """claim_ref may be a node_id or the exact claim text (what you'd copy
    from a note's frontmatter). Returns (node_id, text)."""
    row = conn.execute(
        "SELECT n.node_id AS node_id, n.text AS text FROM claims c "
        "JOIN nodes n ON n.node_id = c.claim_id WHERE c.claim_id = ?",
        (claim_ref,),
    ).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT n.node_id AS node_id, n.text AS text FROM claims c "
            "JOIN nodes n ON n.node_id = c.claim_id WHERE n.text = ?",
            (claim_ref,),
        ).fetchone()
    if row is None:
        raise ValueError(f"no claim matching {claim_ref!r}")
    return row["node_id"], row["text"]


def _research(claim_text: str, *, config: Config, run_id: str | None, max_new: int = 4) -> str:
    check_budget(config)
    client = _get_client()
    rubric = RESEARCH_RUBRIC.replace("up to 4 distinct", f"up to {max_new} distinct")
    resp = client.messages.create(
        model=config.models.selector,
        max_tokens=4096,
        system=[{"type": "text", "text": rubric}],
        messages=[{"role": "user", "content": f'Claim: "{claim_text}"'}],
        tools=[WEB_SEARCH_TOOL],
    )
    log_spend(config, run_id=run_id, job="web_research", model=config.models.selector, usage=resp.usage)

    # web_search billing (per search, not per token) isn't in llm.PRICES —
    # token spend above is tracked exactly as everywhere else, but the
    # additional per-query fee is not reflected in state/spend.jsonl.
    n_searches = sum(1 for b in resp.content if b.type == "server_tool_use" and b.name == "web_search")
    if n_searches:
        log.info("websearch.searches_used", n=n_searches)

    parts = []
    for block in resp.content:
        if block.type == "text":
            parts.append(block.text)
        elif block.type == "web_search_tool_result" and isinstance(block.content, list):
            for r in block.content:
                url = getattr(r, "url", None)
                title = getattr(r, "title", None)
                if url:
                    parts.append(f"[found] {title} — {url}")
    return "\n".join(parts)


def find_web_connections(
    conn,
    claim_ref: str,
    *,
    config: Config | None = None,
    run_id: str | None = None,
    max_new: int = 4,
) -> dict:
    """Research one claim on the open web, extract up to `max_new`
    connections, and write them straight to status='suggested' — this is
    an explicit, on-demand action, not a corpus sweep, so there's no
    queue-drip delay."""
    config = config or load_config()
    src_node_id, claim_text = _resolve_claim(conn, claim_ref)

    transcript = _research(claim_text, config=config, run_id=run_id, max_new=max_new)
    if not transcript.strip():
        return {"claim": claim_text, "connections": []}

    check_budget(config)
    client = _get_client()
    resp = client.messages.create(
        model=config.models.selector,
        max_tokens=2048,
        system=[{"type": "text", "text": "Extract structured connections from the research transcript below."}],
        messages=[
            {
                "role": "user",
                "content": f'Original claim: "{claim_text}"\n\nResearch transcript:\n{transcript}',
            }
        ],
        tools=[EXTRACT_TOOL],
        tool_choice={"type": "tool", "name": "record_web_connections"},
    )
    log_spend(config, run_id=run_id, job="web_extract", model=config.models.selector, usage=resp.usage)
    result = extract_tool_input(resp)

    raw_items = result.get("connections", []) if isinstance(result, dict) else []
    written = []
    for item in raw_items[:max_new]:
        if not isinstance(item, dict) or not item.get("url") or not item.get("claim"):
            continue
        ok, reason = verify_claim(item["claim"], config)
        if not ok:
            log.warning("websearch.rejected_claim", reason=reason, claim=item.get("claim"))
            continue
        predicate = item.get("predicate")
        if predicate not in INTER_PREDICATES:
            continue
        try:
            strength = float(item.get("strength", 0.5))
        except (TypeError, ValueError):
            strength = 0.5

        dst_node_id = _persist_web_connection(conn, src_node_id, item, config=config)
        if dst_node_id == src_node_id:
            # The web source's claim deduped (>= thresholds.claim_dedup)
            # straight back onto the claim we started from — it's the same
            # claim restated, not a distinct connection. upsert_claim
            # already recorded it as additional evidence; writing a link
            # here would just be a self-link.
            log.info("websearch.self_dedup", claim=claim_text, url=item.get("url"))
            continue
        _write_web_link(conn, src_node_id, dst_node_id, predicate, strength)
        written.append({**item, "predicate": predicate, "strength": strength})

    log.info("websearch.done", claim=claim_text, n_found=len(raw_items), n_written=len(written))
    return {"claim": claim_text, "connections": written}


def _connection_count(conn, claim_id: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) AS n FROM links WHERE src_node_id = ? AND status IN ('accepted', 'suggested') "
        "AND scope IN ('inter', 'project')",
        (claim_id,),
    ).fetchone()["n"]


def _claims_needing_connections(conn, *, min_connections: int) -> list[tuple[str, str, int]]:
    """(claim_id, text, current_count) for every non-web-origin claim under
    the threshold. Web-origin claims are excluded from the target list —
    otherwise a claim added BY this backfill could itself get backfilled
    in the same run, cascading indefinitely."""
    rows = conn.execute(
        "SELECT c.claim_id AS claim_id, n.text AS text FROM claims c "
        "JOIN nodes n ON n.node_id = c.claim_id WHERE n.origin != 'web'"
    ).fetchall()
    needing = []
    for r in rows:
        count = _connection_count(conn, r["claim_id"])
        if count < min_connections:
            needing.append((r["claim_id"], r["text"], count))
    return needing


def ensure_min_connections(
    conn,
    *,
    config: Config | None = None,
    min_connections: int = 5,
    limit: int | None = None,
    dry_run: bool = False,
) -> dict:
    """For every claim under `min_connections` (Related + Suggested
    combined), top up with web research until it reaches the target or the
    web genuinely has nothing more relevant to offer. Internal links
    always come first — this only ever ADDS web connections on top of
    whatever sweep_incremental already found; it never replaces or
    re-classifies existing links."""
    config = config or load_config()
    needing = _claims_needing_connections(conn, min_connections=min_connections)
    if limit is not None:
        needing = needing[:limit]

    if dry_run:
        return {"n_claims": len(needing), "min_connections": min_connections}

    results = []
    for i, (claim_id, text, current) in enumerate(needing):
        needed = min_connections - current
        try:
            result = find_web_connections(conn, claim_id, config=config, max_new=needed)
        except Exception as e:
            log.warning("websearch.backfill_claim_failed", claim=text[:80], error=str(e))
            continue
        if result["connections"]:
            from distiller.materialize import materialize_claim

            materialize_claim(conn, claim_id, config=config)
        results.append({"claim": text, "needed": needed, "found": len(result["connections"])})
        log.info(
            "websearch.backfill_progress",
            i=i + 1,
            total=len(needing),
            claim=text[:80],
            found=len(result["connections"]),
        )

    n_topped_up = sum(1 for r in results if r["found"] > 0)
    log.info("websearch.backfill_done", n_claims=len(needing), n_topped_up=n_topped_up)
    return {"n_claims": len(needing), "n_topped_up": n_topped_up, "results": results}


def _persist_web_connection(conn, src_node_id: str, item: dict, *, config: Config) -> str:
    from distiller.claims import upsert_claim

    claim_id = upsert_claim(
        conn,
        item["claim"],
        origin="web",
        source_ref=item["url"],
        doc_type="web",
        evidence_tier="web",
        config=config,
    )

    already = conn.execute("SELECT 1 FROM web_sources WHERE claim_id = ?", (claim_id,)).fetchone()
    if already is None:
        conn.execute("BEGIN")
        try:
            conn.execute(
                "INSERT INTO web_sources (claim_id, url, title, publisher, retrieved_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    claim_id,
                    item["url"],
                    item.get("title"),
                    item.get("publisher"),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return claim_id


def _write_web_link(conn, src_node_id: str, dst_node_id: str, predicate: str, strength: float) -> None:
    conn.execute("BEGIN")
    try:
        conn.execute(
            """
            INSERT INTO links (src_node_id, dst_node_id, scope, predicate, strength, status, sweep_id, created_at, judged_at)
            VALUES (?, ?, 'inter', ?, ?, 'suggested', 'web-research', ?, NULL)
            ON CONFLICT(src_node_id, dst_node_id) DO UPDATE SET
                predicate = excluded.predicate, strength = excluded.strength, status = 'suggested'
            """,
            (src_node_id, dst_node_id, predicate, strength, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
