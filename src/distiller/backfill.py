"""Backfill the existing corpus into the node/claim graph. See CLAUDE.md
§4c — three independent sources, each runnable and verifiable on its own.

Without this the link graph only ever knows about the last book
processed. Every hand-made Readwise highlight is by definition a keep —
you chose it yourself, no model involved — which makes the corpus a
cold-start seed for the taste model and link targets from day one.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

import structlog
import yaml

from distiller.claims import upsert_claim
from distiller.config import Config
from distiller.config import load as load_config
from distiller.llm import PRICES, collect_raw, submit
from distiller.nodes import register_node
from distiller.readwise import Readwise
from distiller.score import CLAIM_RULES, estimate_tokens
from distiller.verify import verify_claim

log = structlog.get_logger()

# ---------------------------------------------------------------------------
# 1. Readwise — generate a claim per pre-existing (non-pipeline) highlight.
# ---------------------------------------------------------------------------

BACKFILL_CLAIM_TOOL = {
    "name": "record_claim",
    "description": "Record the declarative claim this highlight is evidence for.",
    "input_schema": {
        "type": "object",
        "properties": {
            "claim": {
                "type": "string",
                "description": "A declarative proposition about the world this highlight is evidence for.",
            }
        },
        "required": ["claim"],
    },
}

# Readwise's `category` field doesn't distinguish evidence quality — this is
# honest about that rather than inventing a fake distinction. CLAUDE.md §4c:
# "default to trade where you can't [infer a tier]. Don't let an unknown
# tier default to something authoritative."
_CATEGORY_TO_TIER = {}


def _evidence_tier_for(category: str | None) -> str:
    return _CATEGORY_TO_TIER.get(category, "trade")


def _build_claim_request(config: Config, text: str) -> dict:
    return {
        "model": config.models.selector,
        "max_tokens": 200,
        "system": [{"type": "text", "text": CLAIM_RULES}],
        "messages": [
            {
                "role": "user",
                "content": f"Highlight:\n\n{text}\n\nRecord the claim this highlight is evidence for.",
            }
        ],
        "tools": [BACKFILL_CLAIM_TOOL],
        "tool_choice": {"type": "tool", "name": "record_claim"},
    }


def _legacy_highlights(config: Config) -> list[dict]:
    rw = Readwise()
    # Only pre-existing (hand-made) highlights are "legacy" — anything the
    # pipeline itself created already has a claim via the normal flow.
    # Already-tagged .JA-picks means already backfilled: that tag is what
    # every successfully processed highlight gets, whether its claim ended
    # up as a new node or merged into an existing one — so it's a more
    # reliable "done" marker than any local node lookup (a merge never
    # creates its own node, so a content- or id-based DB check would keep
    # reprocessing it forever).
    approved = config.readwise.approved_tag
    return [
        h
        for h in rw.export()
        if h.get("source") != config.readwise.source_type
        and approved not in {t["name"] for t in h.get("tags", [])}
    ]


def backfill_readwise(
    conn, *, config: Config | None = None, limit: int | None = None, dry_run: bool = False
) -> dict:
    config = config or load_config()

    pending = _legacy_highlights(config)
    to_process = pending[:limit] if limit is not None else pending

    if dry_run:
        total_in_tokens = sum(estimate_tokens(h["text"]) for h in to_process) + len(to_process) * len(
            CLAIM_RULES
        ) // 4
        total_out_tokens = len(to_process) * 30
        price = PRICES[config.models.selector]
        batch = config.batch.enabled
        in_rate = price["batch_input" if batch else "input"]
        out_rate = price["batch_output" if batch else "output"]
        est_usd = (total_in_tokens * in_rate + total_out_tokens * out_rate) / 1_000_000
        return {
            "n_total": len(pending),
            "n_to_process": len(to_process),
            "estimated_usd": est_usd,
        }

    if not to_process:
        return {"n_processed": 0, "n_rejected": 0}

    items = [(str(h["id"]), _build_claim_request(config, h["text"])) for h in to_process]
    by_id = {str(h["id"]): h for h in to_process}

    batch_id = submit(conn, "backfill_readwise", items, config=config)
    log.info("backfill.readwise_submitted", batch_id=batch_id, n=len(items))

    # One-time job — block and poll rather than exposing submit/collect
    # separately. Run this via the detached QuickAdd launcher for a large
    # corpus so it doesn't tie up the terminal.
    while True:
        raw = collect_raw(batch_id, config=config, job="backfill_readwise")
        if raw["status"] == "ended":
            break
        time.sleep(config.batch.poll_interval_sec)

    rw = Readwise()
    n_processed = 0
    n_rejected = 0

    for result in raw["results"]:
        if result.result_type != "succeeded":
            n_rejected += 1
            continue
        h = by_id.get(result.custom_id)
        if h is None:
            continue

        claim_text = result.tool_input.get("claim") if isinstance(result.tool_input, dict) else None
        if not claim_text:
            n_rejected += 1
            continue
        ok, reason = verify_claim(claim_text, config)
        if not ok:
            n_rejected += 1
            log.warning("backfill.rejected_claim", reason=reason, claim=claim_text)
            continue

        tier = _evidence_tier_for(h.get("book_category"))
        upsert_claim(
            conn,
            claim_text,
            origin="readwise_legacy",
            source_ref=str(h["id"]),
            evidence_tier=tier,
            first_seen=h.get("highlighted_at"),
            config=config,
        )

        try:
            rw.add_tag(h["id"], config.readwise.approved_tag)
        except Exception:
            log.warning("backfill.tag_failed", highlight_id=h["id"])

        n_processed += 1

    conn.execute(
        "UPDATE batches SET status = 'collected', collected_at = datetime('now'), "
        "n_succeeded = ?, n_errored = ? WHERE batch_id = ?",
        (n_processed, n_rejected, batch_id),
    )
    conn.commit()

    log.info("backfill.readwise_done", n_processed=n_processed, n_rejected=n_rejected)
    return {"n_processed": n_processed, "n_rejected": n_rejected}


# ---------------------------------------------------------------------------
# 2. Vault — chunk every note in index_paths by H2/H3. Read-only by
# construction: this function never writes to a note, regardless of
# whether the path is inside the distiller vault or an external one.
# ---------------------------------------------------------------------------

_HEADING_RE = re.compile(r"^(#{2,3})\s+(.*)$", re.MULTILINE)


def _split_by_headings(text: str, split_on: tuple[str, ...]) -> list[tuple[str | None, str]]:
    levels = {int(s[1]) for s in split_on}  # "h2" -> 2, "h3" -> 3
    matches = [m for m in _HEADING_RE.finditer(text) if len(m.group(1)) in levels]

    if not matches:
        return [(None, text)] if text.strip() else []

    sections = []
    if matches[0].start() > 0:
        pre = text[: matches[0].start()].strip()
        if pre:
            sections.append((None, pre))

    for i, m in enumerate(matches):
        heading = m.group(2).strip()
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        if body:
            sections.append((heading, body))

    return sections


def _cap_words(text: str, max_words: int) -> list[str]:
    words = text.split()
    if len(words) <= max_words:
        return [text]
    return [" ".join(words[i : i + max_words]) for i in range(0, len(words), max_words)]


def _chunk_note(path: Path, config: Config) -> list[tuple[str | None, str]]:
    """Returns (heading_or_None, embedded_text) pairs, one per chunk."""
    text = path.read_text(errors="ignore")
    sections = _split_by_headings(text, config.note_index.split_on)

    chunks = []
    for heading, body in sections:
        for piece in _cap_words(body, config.note_index.chunk_max_words):
            embedded = (
                f"{heading}\n\n{piece}"
                if heading and config.note_index.include_heading_in_embedding
                else piece
            )
            chunks.append((heading, embedded))
    return chunks


_EXCLUDED_DIR_PREFIXES = ("_meta", "_scripts", ".obsidian", "_Architecture")


def _dedupe_nested_paths(paths: list[Path]) -> list[Path]:
    """Drop any path that's a subdirectory of another path already in the
    list — CLAUDE.md's own index_paths example nests the vault's own
    01-Claims/03-Notes inside a broader external-vault entry, which would
    otherwise scan the same files twice in one run."""
    kept: list[Path] = []
    for p in sorted(paths, key=lambda p: len(p.parts)):
        if not any(p == k or k in p.parents for k in kept):
            kept.append(p)
    return kept


def _is_excluded(md_path: Path) -> bool:
    return any(part in _EXCLUDED_DIR_PREFIXES for part in md_path.parts)


def backfill_vault(conn, *, config: Config | None = None) -> dict:
    config = config or load_config()

    n_scanned = 0
    n_new = 0
    n_skipped = 0

    index_paths = _dedupe_nested_paths(
        [Path(p).expanduser() for p in config.paths.index_paths]
    )

    for index_path in index_paths:
        if not index_path.exists():
            continue

        for md_path in sorted(index_path.rglob("*.md")):
            if _is_excluded(md_path):
                continue
            n_scanned += 1
            for idx, (heading, embedded_text) in enumerate(_chunk_note(md_path, config)):
                source_ref = f"{md_path}#{heading or ''}@{idx}"
                before = conn.total_changes
                register_node(
                    conn,
                    embedded_text,
                    kind="note_chunk",
                    origin="vault",
                    source_ref=source_ref,
                    config=config,
                )
                if conn.total_changes > before:
                    n_new += 1
                else:
                    n_skipped += 1

    log.info("backfill.vault_done", n_scanned=n_scanned, n_new=n_new, n_skipped=n_skipped)
    return {"n_scanned": n_scanned, "n_new": n_new, "n_skipped": n_skipped}


# ---------------------------------------------------------------------------
# 3. Claims folder — pick up hand-written or pre-schema-change claim notes
# the claims table doesn't know about yet.
# ---------------------------------------------------------------------------

_FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n", re.DOTALL)


def _parse_frontmatter(text: str) -> dict:
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return {}
    try:
        return yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError:
        return {}


def backfill_claims_folder(conn, *, config: Config | None = None) -> dict:
    config = config or load_config()
    claims_dir = Path(config.paths.vault).expanduser() / "01-Claims"
    if not claims_dir.exists():
        return {"n_scanned": 0, "n_new": 0}

    n_scanned = 0
    n_new = 0

    for md_path in sorted(claims_dir.glob("*.md")):
        n_scanned += 1
        note_path = str(md_path)

        already = conn.execute(
            "SELECT claim_id FROM claims WHERE note_path = ?", (note_path,)
        ).fetchone()
        if already:
            continue

        fm = _parse_frontmatter(md_path.read_text(errors="ignore"))
        claim_text = fm.get("claim")
        if not claim_text:
            continue

        claim_id = upsert_claim(conn, claim_text, origin="vault", source_ref=note_path, config=config)
        conn.execute("UPDATE claims SET note_path = ? WHERE claim_id = ?", (note_path, claim_id))
        conn.commit()
        n_new += 1

    log.info("backfill.claims_folder_done", n_scanned=n_scanned, n_new=n_new)
    return {"n_scanned": n_scanned, "n_new": n_new}
