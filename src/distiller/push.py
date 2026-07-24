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
from distiller.readwise import Readwise
from distiller.score import Passage, score_chapter

log = structlog.get_logger()


def book_uid(path: str | Path) -> str:
    """sha256(file_size + first 64KB + last 64KB). See CLAUDE.md §1 —
    identity is content, never filename, mtime, or Readwise book_id."""
    data = Path(path).expanduser().read_bytes()
    size = len(data)
    head = data[:65536]
    tail = data[-65536:] if size > 65536 else b""
    h = hashlib.sha256()
    h.update(str(size).encode())
    h.update(head)
    h.update(tail)
    return h.hexdigest()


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


def _persist_passage(conn, uid: str, chapter_idx: int, url: str, passage: Passage) -> None:
    conn.execute("BEGIN")
    try:
        conn.execute(
            """
            INSERT INTO passages
                (highlight_url, book_uid, chapter_idx, text, claim, location,
                 score, criterion, prompt_version, verified)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
            ON CONFLICT(highlight_url) DO UPDATE SET
                claim = excluded.claim, score = excluded.score, criterion = excluded.criterion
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
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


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

    passages = _existing_passages(conn, uid, chapter_idx)
    if passages is None:
        passages = score_chapter(book, chapter, config=config)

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
        _persist_passage(conn, uid, chapter_idx, url, p)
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
