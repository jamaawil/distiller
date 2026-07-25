"""Diff Readwise review verdicts back into the queue. See CLAUDE.md §6.3
and §4 (the claim's "third signal").

Favorite → kept. Discard → discarded. A note whose claim line no longer
matches what we pushed → corrected — the highest-value training signal in
the system: it shows the shape of the right answer, not just the boundary
of the wrong one. Checked in that priority order, since a rewritten claim
is more informative than a bare favorite even when both are set.

`updatedAfter` is the one place in this codebase where a timestamp
watermark against the Readwise registry is safe (CLAUDE.md §6.3) — unlike
book discovery, re-seeing an already-promoted highlight here is harmless,
because the tag swap and verdict write are both idempotent.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

import structlog

from distiller.config import Config
from distiller.config import load as load_config
from distiller.readwise import Readwise

log = structlog.get_logger()

_CLAIM_RE = re.compile(r"^\*\*Claim:\*\*\s*(.+)$", re.MULTILINE)


def _extract_claim(note: str | None) -> str | None:
    if not note:
        return None
    m = _CLAIM_RE.search(note)
    return m.group(1).strip() if m else None


def _last_promoted_at(conn) -> str | None:
    row = conn.execute(
        "SELECT MAX(judged_at) AS last FROM passages WHERE judged_at IS NOT NULL"
    ).fetchone()
    return row["last"] if row and row["last"] else None


def _swap_tags(rw: Readwise, highlight: dict, *, add: str, remove: str) -> None:
    hid = highlight["id"]
    existing = {t["name"]: t["id"] for t in highlight.get("tags", [])}
    if remove in existing:
        rw.remove_tag(hid, existing[remove])
    if add not in existing:
        rw.add_tag(hid, add)


def promote(conn, *, config: Config | None = None, since: str | None = None) -> dict:
    config = config or load_config()
    rw = Readwise()

    updated_after = since or _last_promoted_at(conn)
    counts = {"kept": 0, "discarded": 0, "corrected": 0, "unchanged": 0, "unknown": 0}

    for h in rw.export(updated_after=updated_after):
        url = h.get("url")
        if not url or not url.startswith("distiller://"):
            continue  # not one of ours

        row = conn.execute("SELECT * FROM passages WHERE highlight_url = ?", (url,)).fetchone()
        if row is None:
            counts["unknown"] += 1
            continue

        current_claim = _extract_claim(h.get("note"))
        pushed_claim = row["claim"]

        if current_claim and current_claim != pushed_claim:
            verdict = "corrected"
        elif h.get("is_discard"):
            verdict = "discarded"
        elif h.get("is_favorite"):
            verdict = "kept"
        else:
            counts["unchanged"] += 1
            continue

        corrected_claim = current_claim if verdict == "corrected" else None
        judged_at = datetime.now(timezone.utc).isoformat()

        conn.execute("BEGIN")
        try:
            conn.execute(
                "UPDATE passages SET verdict = ?, corrected_claim = ?, "
                "judged_at = ? WHERE highlight_url = ?",
                (verdict, corrected_claim, judged_at, url),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

        counts[verdict] += 1

        if verdict == "kept":
            # Dedicated endpoints, not inline note editing — inline tags
            # don't recreate after deletion (CLAUDE.md §6.2).
            _swap_tags(
                rw, h, add=config.readwise.approved_tag, remove=config.readwise.ai_tag
            )

    log.info("promote.done", **counts)
    return counts
