"""Intra-book linking: reconstructing the argument. See CLAUDE.md §4b.

A genuinely easier problem than cross-book linking (§4/P22): order carries
meaning, there's one authorial intent, and the candidate space is tiny — a
book's ~20 claims are exhaustively comparable, no retrieval or thresholds
needed. Kept in its own module because scope='intra' uses a completely
different predicate vocabulary than scope='inter' (P22's link.py), and
CLAUDE.md is explicit that the two must never be mixed.
"""

from __future__ import annotations

from datetime import datetime, timezone

import structlog

from distiller.config import Config
from distiller.config import load as load_config
from distiller.llm import complete

log = structlog.get_logger()

INTRA_PREDICATES = (
    "builds-on",
    "pays-off",
    "qualifies-own",
    "reverses",
    "instantiates",
    "recurs",
)

INTRA_LINK_TOOL = {
    "name": "record_intra_links",
    "description": "Record every genuine relationship between pairs of a book's claims.",
    "input_schema": {
        "type": "object",
        "properties": {
            "links": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "src_index": {
                            "type": "integer",
                            "description": "index of the earlier claim in the numbered list (except for 'reverses', see rubric)",
                        },
                        "dst_index": {"type": "integer", "description": "index of the other claim"},
                        "predicate": {"type": "string", "enum": list(INTRA_PREDICATES)},
                        "strength": {"type": "number", "description": "0.0-1.0 confidence"},
                    },
                    "required": ["src_index", "dst_index", "predicate", "strength"],
                },
            }
        },
        "required": ["links"],
    },
}

INTRA_RUBRIC = (
    "You are reconstructing the argument of a nonfiction book from its extracted claims, "
    "listed in the order they first appear (lower index = earlier chapter). For every pair "
    "with a genuine relationship, record one link using exactly one predicate:\n"
    "- builds-on: the later claim depends on the earlier one\n"
    "- pays-off: the earlier claim set something up that the later one delivers\n"
    "- qualifies-own: the author narrows or complicates their own earlier claim\n"
    "- reverses: the author changes position across the book\n"
    "- instantiates: an abstract principle stated earlier, a concrete case later\n"
    "- recurs: substantially the same claim, restated elsewhere\n\n"
    "src_index is the earlier claim in the pair (lower index), except for 'reverses': there, "
    "src_index is the earlier position and dst_index the later reversal. Most pairs have no "
    "relationship at all — only record genuine ones. strength is your confidence, 0.0-1.0."
)


def _claims_for_book(conn, book_uid: str) -> list[dict]:
    rows = conn.execute(
        """
        SELECT n.node_id AS node_id, n.text AS text, MIN(p.chapter_idx) AS chapter_idx
        FROM claims cl
        JOIN nodes n ON n.node_id = cl.claim_id
        JOIN passages p ON p.claim_id = cl.claim_id
        WHERE p.book_uid = ?
        GROUP BY n.node_id
        ORDER BY chapter_idx, n.indexed_at
        """,
        (book_uid,),
    ).fetchall()
    return [{"node_id": r["node_id"], "text": r["text"], "chapter_idx": r["chapter_idx"]} for r in rows]


def _merge_recurs(conn, earlier_node: str) -> None:
    """The same idea recurring is the thesis detector (CLAUDE.md §4b) —
    increment recurrence on the earlier (surviving) claim. Deliberately not
    a full node merge (re-keying passages, deleting the later node): the
    two claims keep their own distinct wording, which is nearer neighbors
    for embedding search than collapsing them, and a book's ~20 claims are
    cheap enough that some duplication here is a non-issue."""
    conn.execute("BEGIN")
    try:
        conn.execute(
            "UPDATE claims SET recurrence = recurrence + 1 WHERE claim_id = ?", (earlier_node,)
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _upsert_intra_link(conn, src: str, dst: str, predicate: str, strength: float, status: str) -> None:
    conn.execute("BEGIN")
    try:
        conn.execute(
            """
            INSERT INTO links (src_node_id, dst_node_id, scope, predicate, strength, status, created_at)
            VALUES (?, ?, 'intra', ?, ?, ?, ?)
            ON CONFLICT(src_node_id, dst_node_id) DO UPDATE SET
                predicate = excluded.predicate, strength = excluded.strength, status = excluded.status
            """,
            (src, dst, predicate, strength, status, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _compute_fidelity(conn, claims: list[dict]) -> float:
    """CLAUDE.md §4b: density of the dependency graph, tension count, and
    the builds-on ratio. A book that's mostly independent evidence
    distills cleanly (high fidelity); one sustained argument produces a
    dense chain (low fidelity) — that's the system telling you to read it
    yourself. No canonical formula is given, so this is a documented,
    reasonable heuristic, not a literal spec."""
    n = len(claims)
    if n < 2:
        return 1.0

    node_ids = {c["node_id"] for c in claims}
    placeholders = ",".join("?" * len(node_ids))
    rows = conn.execute(
        f"SELECT predicate FROM links WHERE scope = 'intra' AND status != 'none' "
        f"AND src_node_id IN ({placeholders})",
        tuple(node_ids),
    ).fetchall()

    n_links = len(rows)
    n_builds_on = sum(1 for r in rows if r["predicate"] == "builds-on")
    n_tension = sum(1 for r in rows if r["predicate"] == "reverses")

    max_pairs = n * (n - 1) / 2
    density = n_links / max_pairs if max_pairs else 0.0
    builds_on_ratio = n_builds_on / n
    tension_ratio = min(1.0, n_tension / n)

    fidelity = 1.0 - (0.5 * density + 0.3 * builds_on_ratio + 0.2 * tension_ratio)
    return max(0.0, min(1.0, fidelity))


def run_post_pass(conn, book_uid: str, *, config: Config | None = None) -> dict:
    """Exhaustive pairwise comparison over one book's claims — cheap on
    Haiku even at ~20 claims (190 pairs). Auto-accepts above
    intra_book_autoaccept; only #reverses (and low-confidence pairs) go to
    manual review, since intra-book precision is much higher than
    cross-book (shared authorial context, exhaustive not retrieved)."""
    config = config or load_config()

    claims = _claims_for_book(conn, book_uid)
    if len(claims) < 2:
        conn.execute("UPDATE books SET fidelity = 1.0 WHERE book_uid = ?", (book_uid,))
        conn.commit()
        return {"n_claims": len(claims), "n_links": 0, "fidelity": 1.0}

    numbered = "\n".join(f"[{i}] (ch{c['chapter_idx']}) {c['text']}" for i, c in enumerate(claims))
    result = complete(
        model=config.models.linker,
        max_tokens=4096,
        system=[{"type": "text", "text": INTRA_RUBRIC}],
        messages=[{"role": "user", "content": f"Claims:\n\n{numbered}"}],
        tools=[INTRA_LINK_TOOL],
        tool_choice={"type": "tool", "name": "record_intra_links"},
        job="intrabook_postpass",
        config=config,
    )

    raw_links = result.get("links", []) if isinstance(result, dict) else []
    if not isinstance(raw_links, list):
        raw_links = []

    n_links = 0
    n_recurs = 0
    for item in raw_links:
        if not isinstance(item, dict):
            continue
        try:
            src_i, dst_i = int(item["src_index"]), int(item["dst_index"])
            predicate = str(item["predicate"])
            strength = float(item["strength"])
        except (KeyError, TypeError, ValueError):
            continue
        if predicate not in INTRA_PREDICATES:
            continue
        if src_i == dst_i or not (0 <= src_i < len(claims)) or not (0 <= dst_i < len(claims)):
            continue

        src_node, dst_node = claims[src_i]["node_id"], claims[dst_i]["node_id"]

        if predicate == "recurs":
            _merge_recurs(conn, src_node)
            n_recurs += 1
            n_links += 1
            continue

        # #reverses always goes to manual review regardless of strength —
        # it's a tension signal, not a routine relationship.
        auto_accept = strength >= config.thresholds.intra_book_autoaccept and predicate != "reverses"
        status = "accepted" if auto_accept else "suggested"

        _upsert_intra_link(conn, src_node, dst_node, predicate, strength, status)
        n_links += 1

    fidelity = _compute_fidelity(conn, claims)
    conn.execute("UPDATE books SET fidelity = ? WHERE book_uid = ?", (fidelity, book_uid))
    conn.commit()

    log.info(
        "intrabook.postpass_done",
        book_uid=book_uid,
        n_claims=len(claims),
        n_links=n_links,
        n_recurs=n_recurs,
        fidelity=round(fidelity, 3),
    )
    return {"n_claims": len(claims), "n_links": n_links, "n_recurs": n_recurs, "fidelity": fidelity}
