"""Push queued passages to Readwise as highlights. See CLAUDE.md §6.1, §8.

Persists to the DB before ever calling the API — "never push unpersisted
work" means a crash between the two can't lose the record of what was
sent. highlight_url doubles as the local primary key and the Readwise
upsert key (CLAUDE.md §1 layer 3), so re-pushing the same passage updates
in place on both sides rather than duplicating.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path

import structlog

from distiller.chunk import Book, parse
from distiller.config import Config
from distiller.config import load as load_config
from distiller.db import connect, migrate
from distiller.discover import book_uid
from distiller.readwise import Readwise
from distiller.score import Passage, score_chapter

log = structlog.get_logger()


def highlight_url(uid: str, text: str) -> str:
    text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    return f"distiller://{uid}/{text_hash}"


def truncate_title(title: str, max_chars: int) -> str:
    """Split on ':' and keep the main title; if still over the limit, cut on
    a word boundary and append '…'. Decide this format once — CLAUDE.md §8
    is explicit that changing it later means a migration."""
    main = title.split(":")[0].strip()
    if len(main) <= max_chars:
        return main
    truncated = main[:max_chars].rsplit(" ", 1)[0].rstrip()
    return f"{truncated}…"


def build_note(passage: Passage, book: Book, config: Config) -> str:
    title = truncate_title(book.title, config.cite.title_max_chars)
    cite = config.cite.format.format(author=book.author, title=title, location=passage.location)
    return f"**Claim:** {passage.claim}\n{cite}\n.{config.readwise.ai_tag}"


def split_long_text(text: str, max_chars: int) -> list[str]:
    """Split at a paragraph break if text exceeds max_chars. Never mid-sentence."""
    if len(text) <= max_chars:
        return [text]
    parts = text.split("\n\n")
    chunks: list[str] = []
    current = ""
    for part in parts:
        candidate = f"{current}\n\n{part}" if current else part
        if len(candidate) > max_chars and current:
            chunks.append(current)
            current = part
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def _existing_passages(conn, uid: str, chapter_idx: int) -> list[Passage] | None:
    """Passages already scored and persisted for this chapter, or None if
    this chapter has never been scored. Reusing these rather than calling
    score_chapter again is what makes push idempotent: the selector isn't
    deterministic across calls, so re-scoring on every push would pick a
    slightly different passage set each time and duplicate highlights."""
    rows = conn.execute(
        "SELECT text, claim, location, score, criterion, prompt_version "
        "FROM passages WHERE book_uid = ? AND chapter_idx = ? ORDER BY score DESC",
        (uid, chapter_idx),
    ).fetchall()
    if not rows:
        return None
    return [
        Passage(
            text=r["text"],
            claim=r["claim"],
            location=r["location"],
            score=r["score"],
            criterion=r["criterion"],
            prompt_version=r["prompt_version"],
        )
        for r in rows
    ]


def _ensure_book_row(conn, uid: str, book: Book, path: str) -> None:
    conn.execute("BEGIN")
    try:
        conn.execute(
            """
            INSERT INTO books (book_uid, title, author, path, state, discovered_at)
            VALUES (?, ?, ?, ?, 'ready', datetime('now'))
            ON CONFLICT(book_uid) DO NOTHING
            """,
            (uid, book.title, book.author, str(path)),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _persist_passage(
    conn, uid: str, chapter_idx: int, url: str, passage: Passage, config: Config
) -> None:
    from distiller.claims import upsert_claim
    from distiller.score import _persist_paper_metadata

    doc_type_row = conn.execute("SELECT doc_type, evidence_tier FROM books WHERE book_uid = ?", (uid,)).fetchone()
    doc_type = doc_type_row["doc_type"] if doc_type_row else None
    evidence_tier = doc_type_row["evidence_tier"] if doc_type_row else None

    claim_id = upsert_claim(
        conn,
        passage.claim,
        origin="distiller",
        source_ref=f"{uid}:{chapter_idx}:{passage.location}",
        doc_type=doc_type,
        evidence_tier=evidence_tier,
        config=config,
    )

    conn.execute("BEGIN")
    try:
        conn.execute(
            """
            INSERT INTO passages
                (highlight_url, book_uid, chapter_idx, text, claim, location,
                 score, criterion, prompt_version, verified, claim_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
            ON CONFLICT(highlight_url) DO UPDATE SET
                claim = excluded.claim, score = excluded.score, criterion = excluded.criterion,
                claim_id = excluded.claim_id
            """,
            (
                url,
                uid,
                chapter_idx,
                passage.text,
                passage.claim,
                passage.location,
                passage.score,
                passage.criterion,
                passage.prompt_version,
                claim_id,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    _persist_paper_metadata(conn, claim_id, passage)


def _record_push(conn, pushed: list[tuple[str, int | None]]) -> None:
    conn.execute("BEGIN")
    try:
        now = datetime.now(timezone.utc).isoformat()
        for url, readwise_id in pushed:
            conn.execute(
                "UPDATE passages SET pushed_at = ?, readwise_id = ? WHERE highlight_url = ?",
                (now, readwise_id, url),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def push_chapter(
    epub_path: str,
    chapter_idx: int,
    *,
    config: Config | None = None,
    limit: int | None = None,
) -> list[Passage]:
    """Score, persist, and push one chapter's passages to Readwise. Returns
    the passages that were pushed, capped by review.daily_highlight_cap and
    by `limit`."""
    config = config or load_config()

    book = parse(epub_path)
    chapter = book.chapters[chapter_idx]
    uid = book_uid(epub_path)

    conn = connect(Path(config.paths.state) / "queue.db")
    migrate(conn)
    _ensure_book_row(conn, uid, book, epub_path)

    doc_type_row = conn.execute("SELECT doc_type FROM books WHERE book_uid = ?", (uid,)).fetchone()
    doc_type = doc_type_row["doc_type"] if doc_type_row else None
    if doc_type == "fiction":
        # CLAUDE.md §3b: fiction never enters the evidence graph or the
        # claim model, and has no claim to hold up in Daily Review.
        raise ValueError("fiction is never pushed to Readwise — it materializes straight to 04-Passages/")

    passages = _existing_passages(conn, uid, chapter_idx)
    if passages is None:
        passages = score_chapter(book, chapter, config=config, doc_type=doc_type or "book")

    cap = config.review.daily_highlight_cap
    if limit is not None:
        cap = min(cap, limit)
    passages = passages[:cap]

    if not passages:
        return []

    rw = Readwise()
    title = truncate_title(book.title, config.cite.title_max_chars)

    persisted: list[tuple[str, Passage]] = []
    payload = []
    for p in passages:
        url = highlight_url(uid, p.text)
        _persist_passage(conn, uid, chapter_idx, url, p, config)
        persisted.append((url, p))
        payload.append(
            {
                "text": p.text,
                "title": title,
                "author": book.author,
                "note": build_note(p, book, config),
                "location": p.location,
                "location_type": "order",
                "category": "books",
                "source_type": config.readwise.source_type,
                "highlight_url": url,
                "highlighted_at": datetime.now(timezone.utc).isoformat(),
            }
        )

    push_started_at = datetime.now(timezone.utc).isoformat()
    rw.create_highlights(payload)

    # Match each submitted highlight to its Readwise id by its unique url,
    # never by response order: create_highlights' `modified_highlights` does
    # not reliably preserve submission order once a call mixes creates and
    # updates (confirmed empirically — see PROMPTS.md P9 idempotency test).
    submitted_urls = {url for url, _p in persisted}
    url_to_id: dict[str, int] = {
        h["url"]: h["id"]
        for h in rw.export(updated_after=push_started_at)
        if h.get("url") in submitted_urls
    }

    pushed_pairs = [(url, url_to_id.get(url)) for url, _p in persisted]
    missing = [url for url, rid in pushed_pairs if rid is None]
    if missing:
        log.warning("push.id_lookup_missing", urls=missing)

    _record_push(conn, pushed_pairs)

    # The inline ".AI-pick" line in the note is the documented way to tag on
    # create (CLAUDE.md §6.2), but it does not reliably apply server-side —
    # confirmed empirically against the live API. Tag explicitly so the
    # highlight is actually tagged, not just labeled in text.
    for _url, rid in pushed_pairs:
        if rid is not None:
            try:
                rw.add_tag(rid, config.readwise.ai_tag)
            except Exception:
                log.warning("push.tag_failed", readwise_id=rid)

    log.info("push.done", chapter=chapter_idx, n=len(persisted), book=book.title)
    return [p for _, p in persisted]


def _unpushed_rows(conn, limit: int) -> list:
    """Already-scored, unpushed passages across the whole library, best
    score first — the bulk counterpart to push_chapter's single-chapter
    form. CLAUDE.md §2: 'push | Drain queue -> up to 100 .AI-pick
    highlights into Readwise.' Fiction never reaches this table (it's
    registered as fiction_passages nodes instead, §3b), so no doc_type
    filter is needed here."""
    return conn.execute(
        """
        SELECT p.book_uid AS book_uid, p.chapter_idx AS chapter_idx, p.highlight_url AS highlight_url,
               p.text AS text, p.claim AS claim, p.location AS location,
               b.title AS title, b.author AS author
        FROM passages p JOIN books b ON b.book_uid = p.book_uid
        WHERE p.pushed_at IS NULL AND p.claim IS NOT NULL
        ORDER BY p.score DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()


def push_all(*, config: Config | None = None, limit: int | None = None) -> list[dict]:
    """Drain the queue across every book at once, capped at
    review.daily_highlight_cap (or `limit`, if lower). Same persist-before-
    push and match-by-url discipline as push_chapter, just spanning
    however many books currently have scored, unpushed passages."""
    config = config or load_config()
    conn = connect(Path(config.paths.state) / "queue.db")
    migrate(conn)

    cap = config.review.daily_highlight_cap
    if limit is not None:
        cap = min(cap, limit)

    rows = _unpushed_rows(conn, cap)
    if not rows:
        return []

    rw = Readwise()
    payload = []
    summaries = []
    for r in rows:
        title = truncate_title(r["title"] or "", config.cite.title_max_chars)
        cite = config.cite.format.format(author=r["author"] or "", title=title, location=r["location"])
        note = f"**Claim:** {r['claim']}\n{cite}\n.{config.readwise.ai_tag}"
        payload.append(
            {
                "text": r["text"],
                "title": title,
                "author": r["author"],
                "note": note,
                "location": r["location"],
                "location_type": "order",
                "category": "books",
                "source_type": config.readwise.source_type,
                "highlight_url": r["highlight_url"],
                "highlighted_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        summaries.append(
            {
                "book_uid": r["book_uid"],
                "chapter_idx": r["chapter_idx"],
                "title": r["title"],
                "claim": r["claim"],
            }
        )

    push_started_at = datetime.now(timezone.utc).isoformat()
    rw.create_highlights(payload)

    submitted_urls = {r["highlight_url"] for r in rows}
    url_to_id: dict[str, int] = {
        h["url"]: h["id"]
        for h in rw.export(updated_after=push_started_at)
        if h.get("url") in submitted_urls
    }

    pushed_pairs = [(r["highlight_url"], url_to_id.get(r["highlight_url"])) for r in rows]
    missing = [url for url, rid in pushed_pairs if rid is None]
    if missing:
        log.warning("push.id_lookup_missing", urls=missing)

    _record_push(conn, pushed_pairs)

    for _url, rid in pushed_pairs:
        if rid is not None:
            try:
                rw.add_tag(rid, config.readwise.ai_tag)
            except Exception:
                log.warning("push.tag_failed", readwise_id=rid)

    log.info("push.all_done", n=len(rows))
    return summaries
