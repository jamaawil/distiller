"""The distiller CLI. See CLAUDE.md §9 for the full command contract.

Each subcommand is a stub for now (P1) — filled in prompt by prompt per
PROMPTS.md. Nothing here should grow business logic; that belongs in the
module the command delegates to.
"""

from __future__ import annotations

import sys
import traceback
from contextlib import contextmanager
from pathlib import Path

import click
from dotenv import load_dotenv

from distiller.config import load
from distiller.db import acquire_lock, connect, migrate, release_lock

load_dotenv()


@contextmanager
def _job_status(conn, config, job: str, detail: str = ""):
    """Hold the advisory run lock and write the status note at start and
    at completion or failure. CLAUDE.md §1: every job takes the lock, so
    an overlapping run fails loudly instead of corrupting checkpoints.
    CLAUDE.md §2b: a detached process's stdout goes nowhere, so this note
    — not the terminal — is what tells you the system's state."""
    from distiller.status import write_status

    run_id = acquire_lock(conn, job)
    write_status(conn, config, current=f"{job}" + (f" · {detail}" if detail else ""))
    try:
        yield
    except Exception as e:
        error_text = f"{job}: {e}\n{traceback.format_exc()}"
        release_lock(conn, run_id, "failed", note=str(e))
        write_status(conn, config, current="idle", last_error=error_text)
        raise
    else:
        release_lock(conn, run_id, "ok")
        write_status(conn, config, current="idle")


@click.group()
def cli() -> None:
    """Distiller — mine books for passages worth keeping."""


@cli.command()
def auth() -> None:
    """Verify the Readwise token (GET /api/v2/auth/)."""
    from distiller.readwise import Readwise

    if Readwise().auth():
        click.echo("Token valid (204)")
    else:
        click.echo("Token invalid", err=True)
        sys.exit(1)


@cli.command()
def init() -> None:
    """Create state/ and run pending migrations."""
    config = load()
    Path(config.paths.state).mkdir(parents=True, exist_ok=True)
    db_path = Path(config.paths.state) / "queue.db"
    conn = connect(db_path)
    version = migrate(conn)
    run_id = acquire_lock(conn, "init")
    release_lock(conn, run_id, "ok")
    click.echo(f"schema version {version}")


@cli.command()
@click.option("--path", "epub_path", required=True, type=click.Path(exists=True))
@click.option("--title", required=True)
@click.option("--author", required=True)
def register(epub_path: str, title: str, author: str) -> None:
    """Register a book directly, bypassing fuzzy matching — you supplied
    the canonical title and author yourself, so there's nothing to guess."""
    from distiller.discover import book_uid

    config = load()
    conn = connect(Path(config.paths.state) / "queue.db")
    migrate(conn)

    uid = book_uid(epub_path)
    conn.execute(
        """
        INSERT INTO books (book_uid, title, author, path, state, discovered_at)
        VALUES (?, ?, ?, ?, 'ready', datetime('now'))
        ON CONFLICT(book_uid) DO UPDATE SET
            title = excluded.title, author = excluded.author,
            path = excluded.path, state = 'ready'
        """,
        (uid, title, author, str(epub_path)),
    )
    conn.commit()
    click.echo(f"registered {uid} — {title} by {author}")


@cli.command()
@click.option("--dry-run", is_flag=True)
def discover(dry_run: bool) -> None:
    """Inventory Drive + Readwise, register newly discovered books."""
    from distiller.discover import discover as run_discover

    config = load()
    conn = connect(Path(config.paths.state) / "queue.db")
    migrate(conn)

    with _job_status(conn, config, "discover", "dry-run" if dry_run else ""):
        rows = run_discover(config=config, dry_run=dry_run)

    n_new = sum(1 for r in rows if r.action == "new")

    click.echo(f"{'uid':<26} {'title':<42} {'source':<8} {'state':<15} action")
    for r in rows:
        click.echo(f"{r.uid[:26]:<26} {r.title[:42]:<42} {r.source:<8} {r.state:<15} {r.action}")

    suffix = " (dry run — nothing written)" if dry_run else ""
    click.echo(f"\n{n_new} new book(s){suffix}")


@cli.command()
@click.option("--path", "epub_path", required=True, type=click.Path(exists=True))
@click.option("--show", "show_n", default=0, type=int, help="print N sample paragraphs")
def chunk(epub_path: str, show_n: int) -> None:
    """Parse an EPUB/PDF into chapters and paragraphs."""
    from distiller.chunk import iter_paragraphs, parse

    book = parse(epub_path)
    click.echo(f"{book.title} — {book.author}")
    click.echo(f"chapters: {len(book.chapters)}\n")
    for ch in book.chapters:
        heading = ch.title or "(untitled)"
        click.echo(f"  ch{ch.idx:>3} [{ch.section_kind:>10}] {len(ch.paragraphs):>4}p  {heading}")

    if show_n:
        all_paras = list(iter_paragraphs(book))
        total = len(all_paras)
        n = min(show_n, total)
        indices = range(total) if n >= total else (int(i * total / n) for i in range(n))
        click.echo(f"\nsample paragraphs ({n} of {total}, evenly spaced):")
        for i in indices:
            chapter, para, location = all_paras[i]
            click.echo(f"\n[loc {location}] ch{chapter.idx} ({chapter.section_kind}) para{para.para_idx}:")
            click.echo(f"  {para.text[:400]}")


@cli.command()
@click.option("--path", "epub_path", type=click.Path(exists=True))
@click.option("--chapter", "chapter_idx", type=int)
@click.option("--dry", is_flag=True)
@click.option("--submit", "do_submit", is_flag=True)
@click.option("--collect", "do_collect", is_flag=True)
@click.option("--dry-run", "do_dry_run", is_flag=True, help="estimate cost, zero API calls")
@click.option("--limit", "limit_n", type=int, default=None)
@click.option("--json", "as_json", is_flag=True)
@click.option("--all-chapters", "all_chapters", is_flag=True)
def distill(
    epub_path: str | None,
    chapter_idx: int | None,
    dry: bool,
    do_submit: bool,
    do_collect: bool,
    do_dry_run: bool,
    limit_n: int | None,
    as_json: bool,
    all_chapters: bool,
) -> None:
    """Select passages and write claims for pending chapters."""
    from distiller.config import load
    from distiller.db import connect, migrate
    from distiller.llm import BudgetExceeded

    if all_chapters:
        if not epub_path:
            raise click.UsageError("--all-chapters requires --path")

        from distiller.chunk import parse
        from distiller.discover import book_uid as compute_book_uid
        from distiller.intrabook import run_post_pass
        from distiller.push import _persist_passage, highlight_url
        from distiller.score import score_chapter

        config = load()
        conn = connect(Path(config.paths.state) / "queue.db")
        migrate(conn)

        book = parse(epub_path)
        uid = compute_book_uid(epub_path)

        conn.execute(
            "INSERT INTO books (book_uid, title, author, path, state, discovered_at) "
            "VALUES (?, ?, ?, ?, 'ready', datetime('now')) "
            "ON CONFLICT(book_uid) DO UPDATE SET path = excluded.path",
            (uid, book.title, book.author, epub_path),
        )
        conn.commit()

        with _job_status(conn, config, "distill", f"all-chapters {book.title}"):
            for chapter in book.chapters:
                if chapter.section_kind in ("front", "back"):
                    click.echo(f"ch{chapter.idx} ({chapter.section_kind}): skipped")
                    continue
                prior_rows = conn.execute(
                    """
                    SELECT MIN(p.chapter_idx) AS ci, n.text AS text
                    FROM claims cl
                    JOIN nodes n ON n.node_id = cl.claim_id
                    JOIN passages p ON p.claim_id = cl.claim_id
                    WHERE p.book_uid = ? AND p.chapter_idx < ?
                    GROUP BY n.node_id ORDER BY ci
                    """,
                    (uid, chapter.idx),
                ).fetchall()
                prior_claims = [(r["ci"], r["text"]) for r in prior_rows]

                passages = score_chapter(book, chapter, config=config, prior_claims=prior_claims)
                for p in passages:
                    url = highlight_url(uid, p.text)
                    _persist_passage(conn, uid, chapter.idx, url, p, config)
                click.echo(f"ch{chapter.idx} ({chapter.title or ''}): {len(passages)} passages")

            report = run_post_pass(conn, uid, config=config)
            click.echo(report)
        return

    if do_dry_run:
        from distiller.score import dry_run_estimate

        config = load()
        conn = connect(Path(config.paths.state) / "queue.db")
        migrate(conn)
        est = dry_run_estimate(conn, config=config, limit=limit_n)

        if as_json:
            import json

            click.echo(json.dumps(est))
            return

        click.echo(
            f"{est['n_books']} book(s) · {est['n_chapters']} chapter(s) · "
            f"~{est['prefilter_tokens']:,} prefilter tokens · "
            f"~{est['selection_tokens']:,} selection tokens"
        )
        click.echo(f"estimated: ${est['estimated_usd']:.2f}   (cap: ${est['daily_cap']:.2f})")
        return

    if do_submit or do_collect:
        config = load()
        conn = connect(Path(config.paths.state) / "queue.db")
        migrate(conn)

        detail = "submit" if do_submit else ""
        detail += ("+" if detail and do_collect else "") + ("collect" if do_collect else "")
        try:
            with _job_status(conn, config, "distill", detail):
                if do_submit:
                    from distiller.score import submit_pending

                    batch_ids = submit_pending(conn, config=config, limit=limit_n)
                    if not batch_ids:
                        click.echo("nothing pending to submit")
                    else:
                        for batch_id in batch_ids:
                            click.echo(f"submitted batch {batch_id}")
                if do_collect:
                    from distiller.score import collect_pending

                    reports = collect_pending(conn, config=config)
                    if not reports:
                        click.echo("no submitted batches to collect")
                    for r in reports:
                        click.echo(r)
        except BudgetExceeded as e:
            click.echo(f"budget exceeded, aborting: {e}", err=True)
            sys.exit(1)
        return

    if not (epub_path and chapter_idx is not None and dry):
        raise NotImplementedError(
            "implemented: `distill --path X --chapter N --dry`, "
            "`distill --submit [--limit N]`, `distill --collect`"
        )

    from distiller.chunk import NeedsOcrError, parse, raw_text_sample
    from distiller.profiles import detect_type
    from distiller.score import score_chapter

    try:
        book = parse(epub_path)
    except NeedsOcrError as e:
        raise click.ClickException(str(e))
    if not (0 <= chapter_idx < len(book.chapters)):
        raise click.ClickException(
            f"book has {len(book.chapters)} chapters (0-indexed); no chapter {chapter_idx}"
        )
    chapter = book.chapters[chapter_idx]

    detection = detect_type(epub_path, raw_text_sample(epub_path))
    click.echo(f"detected: {detection.doc_type} ({detection.method}, signals: {', '.join(detection.signals) or 'none'})")

    if chapter.section_kind == "lit_review":
        click.echo(f"{book.title} ch{chapter_idx} ({chapter.title or ''}) — literature review, skipped for extraction\n")
        return

    passages = score_chapter(book, chapter, doc_type=detection.doc_type)
    click.echo(f"{book.title} ch{chapter_idx} ({chapter.title or ''}) — {len(passages)} passages\n")
    for p in passages:
        header = f"[loc {p.location}] score={p.score:.2f}"
        header += f" criterion={p.criterion}" if p.criterion else f" kind={p.kind}"
        click.echo(header)
        if p.claim:
            click.echo(f"  claim: {p.claim}")
        if p.note:
            click.echo(f"  note:  {p.note}")
        click.echo(f"  text:  {p.text[:300]}")
        if p.why:
            click.echo(f"  why:   {p.why}")
        if p.design or p.n or p.effect or p.replication or p.doi:
            click.echo(
                f"  design={p.design} n={p.n} effect={p.effect} replication={p.replication} doi={p.doi}"
            )
        click.echo()


@cli.command()
@click.option("--path", "epub_path", type=click.Path(exists=True))
@click.option("--chapter", "chapter_idx", type=int)
@click.option("--all", "push_all_flag", is_flag=True, help="drain every scored, unpushed passage across the whole library")
@click.option("--limit", "limit_n", type=int, default=None)
def push(epub_path: str | None, chapter_idx: int | None, push_all_flag: bool, limit_n: int | None) -> None:
    """Push queued passages to Readwise as highlights."""
    config = load()
    conn = connect(Path(config.paths.state) / "queue.db")
    migrate(conn)

    if push_all_flag:
        from distiller.push import push_all

        with _job_status(conn, config, "push", "all"):
            pushed = push_all(config=config, limit=limit_n)
        click.echo(f"pushed {len(pushed)} highlights")
        for p in pushed:
            click.echo(f"  [{p['title']}] {p['claim']}")
        return

    if not (epub_path and chapter_idx is not None):
        raise click.UsageError("pass either --all, or --path X --chapter N [--limit N]")

    from distiller.push import push_chapter

    with _job_status(conn, config, "push", f"{epub_path} ch{chapter_idx}"):
        pushed = push_chapter(epub_path, chapter_idx, config=config, limit=limit_n)

    click.echo(f"pushed {len(pushed)} highlights")
    for p in pushed:
        click.echo(f"  [loc {p.location}] {p.claim}")


@cli.command()
@click.option("--since", "since_iso", default=None, help="ISO 8601 watermark override")
def promote(since_iso: str | None) -> None:
    """Diff Readwise review verdicts back into the queue."""
    from distiller.config import load
    from distiller.db import connect, migrate
    from distiller.promote import promote as run_promote

    config = load()
    conn = connect(Path(config.paths.state) / "queue.db")
    migrate(conn)

    with _job_status(conn, config, "promote"):
        counts = run_promote(conn, config=config, since=since_iso)
    click.echo(
        f"kept={counts['kept']} discarded={counts['discarded']} "
        f"corrected={counts['corrected']} unchanged={counts['unchanged']} "
        f"unknown={counts['unknown']}"
    )


@cli.command(name="review-sync")
@click.option("--since", "since_iso", default=None, help="ISO 8601 watermark override for promote")
def review_sync(since_iso: str | None) -> None:
    """promote -> sweep --incremental -> materialize, chained. CLAUDE.md
    §2: these always run together; splitting them into separate triggers
    just means forgetting the third."""
    from distiller.config import load
    from distiller.db import connect, migrate
    from distiller.link import sweep_incremental
    from distiller.materialize import materialize_all
    from distiller.promote import promote as run_promote

    config = load()
    conn = connect(Path(config.paths.state) / "queue.db")
    migrate(conn)

    with _job_status(conn, config, "review-sync"):
        counts = run_promote(conn, config=config, since=since_iso)
        sweep_report = sweep_incremental(conn, config=config)
        paths = materialize_all(conn, config=config)

    click.echo(
        f"promote: kept={counts['kept']} discarded={counts['discarded']} "
        f"corrected={counts['corrected']} unchanged={counts['unchanged']} unknown={counts['unknown']}"
    )
    click.echo(
        f"sweep: {sweep_report['n_new_claims']} new claim(s), {sweep_report['n_linked']} linked, "
        f"{sweep_report['n_skipped']} already judged"
    )
    click.echo(f"materialize: {len(paths)} note(s) written")


@cli.command(name="process-new")
def process_new() -> None:
    """discover -> distill --collect -> push --all -> distill --submit,
    chained. The manual, one-button counterpart to the nightly
    launchd/submit.sh job — run this any time instead of waiting for
    02:00. Safe to run repeatedly: each step is already idempotent on its
    own (discover only registers what's new, collect no-ops if nothing's
    ready, push only drains what's scored, submit only picks up pending
    chapters)."""
    from distiller.discover import discover as run_discover
    from distiller.llm import BudgetExceeded
    from distiller.push import push_all
    from distiller.score import collect_pending, submit_pending

    config = load()
    conn = connect(Path(config.paths.state) / "queue.db")
    migrate(conn)

    try:
        with _job_status(conn, config, "process-new"):
            discovered = run_discover(config)
            n_new = sum(1 for r in discovered if r.action == "new")

            collect_reports = collect_pending(conn, config=config)

            pushed = push_all(config=config)

            batch_ids = submit_pending(conn, config=config)
    except BudgetExceeded as e:
        click.echo(f"budget exceeded, aborting: {e}", err=True)
        sys.exit(1)

    click.echo(f"discover: {n_new} new book(s) registered")
    click.echo(f"collect: {len(collect_reports)} batch(es) processed — {collect_reports}")
    click.echo(f"push: {len(pushed)} highlight(s) sent to Readwise")
    click.echo(f"submit: {len(batch_ids)} new batch(es) submitted")


@cli.command()
@click.option("--stats", "show_stats", is_flag=True)
def nodes(show_stats: bool) -> None:
    """Report node counts by kind and origin."""
    from distiller.nodes import nodes_stats

    config = load()
    conn = connect(Path(config.paths.state) / "queue.db")
    migrate(conn)
    for key, n in sorted(nodes_stats(conn).items()):
        click.echo(f"{key}: {n}")


@cli.command()
@click.option("--stats", "show_stats", is_flag=True)
def claims(show_stats: bool) -> None:
    """Report claim counts and evidence totals."""
    from distiller.claims import claims_stats

    config = load()
    conn = connect(Path(config.paths.state) / "queue.db")
    migrate(conn)
    stats = claims_stats(conn)
    click.echo(f"total_claims: {stats['total_claims']}")
    click.echo(f"total_evidence: {stats['total_evidence']}")
    for origin, n in sorted(stats["by_origin"].items()):
        click.echo(f"  {origin}: {n}")


@cli.command()
@click.option("--pending", "show_pending", is_flag=True)
@click.option("--json", "as_json", is_flag=True)
@click.option("--limit", "limit_n", type=int, default=None)
@click.option("--set", "set_args", nargs=2, type=str, default=None, help="<id> <verdict>")
@click.option("--predicate", "new_predicate", default=None)
@click.option(
    "--promote-queued",
    "do_promote_queued",
    is_flag=True,
    help="promote up to review.link_queue_drip queued links to 'suggested' (normally runs nightly inside `learn`)",
)
@click.option(
    "--web",
    "web_claim_ref",
    default=None,
    help="research one claim (node_id or exact claim text) on the open web, add up to 4 connections",
)
@click.option(
    "--ensure-connections",
    "do_ensure_connections",
    is_flag=True,
    help="top up every claim under --min connections (default 5) with web research",
)
@click.option("--min", "min_connections", type=int, default=5, help="threshold for --ensure-connections")
@click.option("--dry-run", "dry_run", is_flag=True, help="for --ensure-connections: count only, no API calls")
def link(
    show_pending: bool,
    as_json: bool,
    limit_n: int | None,
    set_args: tuple | None,
    new_predicate: str | None,
    do_promote_queued: bool,
    web_claim_ref: str | None,
    do_ensure_connections: bool,
    min_connections: int,
    dry_run: bool,
) -> None:
    """Generate and manage typed connections between claims."""
    config = load()
    conn = connect(Path(config.paths.state) / "queue.db")
    migrate(conn)

    if do_ensure_connections:
        from distiller.websearch import ensure_min_connections

        if dry_run:
            report = ensure_min_connections(
                conn, config=config, min_connections=min_connections, limit=limit_n, dry_run=True
            )
            click.echo(f"{report['n_claims']} claim(s) under {min_connections} connections (no API calls made)")
            return

        with _job_status(conn, config, "link", f"ensure-connections min={min_connections}"):
            report = ensure_min_connections(
                conn, config=config, min_connections=min_connections, limit=limit_n
            )
        click.echo(
            f"{report['n_claims']} claim(s) processed, {report['n_topped_up']} topped up with web connections"
        )
        return

    if web_claim_ref:
        from distiller.materialize import materialize_claim
        from distiller.websearch import find_web_connections

        with _job_status(conn, config, "link", f"web {web_claim_ref[:60]}"):
            result = find_web_connections(conn, web_claim_ref, config=config)
            if result["connections"]:
                src_node_id = conn.execute(
                    "SELECT node_id FROM nodes WHERE text = ?", (result["claim"],)
                ).fetchone()["node_id"]
                materialize_claim(conn, src_node_id, config=config)

        if as_json:
            import json

            click.echo(json.dumps(result))
            return

        click.echo(f'"{result["claim"]}" — {len(result["connections"])} connection(s) found:')
        for c in result["connections"]:
            click.echo(f"  #{c['predicate']} ({c['strength']:.2f}) {c['claim']}")
            click.echo(f"    {c.get('title', '')} — {c['url']}")
        return

    if do_promote_queued:
        from distiller.link import promote_queued
        from distiller.materialize import materialize_all

        n = promote_queued(conn, config=config, limit=limit_n)
        if n:
            materialize_all(conn, config=config)
        click.echo(f"promoted {n} queued link(s) to suggested")
        return

    if set_args:
        link_id, verdict = set_args
        src, dst = link_id.split(":", 1)

        VERDICT_TO_STATUS = {
            "accept": "accepted",
            "reject": "rejected",
            "flip": "flipped",
            "repredicate": "repredicated",
        }
        if verdict not in VERDICT_TO_STATUS:
            raise click.UsageError(f"verdict must be one of {list(VERDICT_TO_STATUS)}")

        row = conn.execute(
            "SELECT * FROM links WHERE src_node_id = ? AND dst_node_id = ?", (src, dst)
        ).fetchone()
        if row is None:
            raise click.ClickException(f"no link {link_id!r}")

        from datetime import datetime, timezone

        now = datetime.now(timezone.utc).isoformat()
        status = VERDICT_TO_STATUS[verdict]

        if verdict == "flip":
            # The target (dst, src) key may already exist — e.g. the sweep
            # classified both directions independently as separate
            # candidate pairs. A deliberate human flip is more authoritative
            # than an auto-generated reverse entry, so it wins: drop
            # whatever was there and move this row into its place.
            row_data = dict(row)
            conn.execute(
                "DELETE FROM links WHERE src_node_id = ? AND dst_node_id = ?", (src, dst)
            )
            conn.execute("DELETE FROM links WHERE src_node_id = ? AND dst_node_id = ?", (dst, src))
            conn.execute(
                """
                INSERT INTO links (src_node_id, dst_node_id, scope, predicate, strength, status, sweep_id, created_at, judged_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    dst,
                    src,
                    row_data["scope"],
                    row_data["predicate"],
                    row_data["strength"],
                    status,
                    row_data["sweep_id"],
                    row_data["created_at"],
                    now,
                ),
            )
        elif verdict == "repredicate":
            if not new_predicate:
                raise click.UsageError("repredicate requires --predicate")
            conn.execute(
                "UPDATE links SET predicate = ?, status = ?, judged_at = ? "
                "WHERE src_node_id = ? AND dst_node_id = ?",
                (new_predicate, status, now, src, dst),
            )
        else:
            conn.execute(
                "UPDATE links SET status = ?, judged_at = ? WHERE src_node_id = ? AND dst_node_id = ?",
                (status, now, src, dst),
            )
        conn.commit()
        click.echo(f"{link_id}: {status}")
        return

    if show_pending:
        query = (
            "SELECT src_node_id, dst_node_id, scope, predicate, strength, status FROM links "
            "WHERE status = 'suggested' ORDER BY strength DESC"
        )
        if limit_n is not None:
            query += f" LIMIT {int(limit_n)}"
        rows = conn.execute(query).fetchall()

        pending = []
        for r in rows:
            src_text = conn.execute("SELECT text FROM nodes WHERE node_id = ?", (r["src_node_id"],)).fetchone()
            dst_text = conn.execute("SELECT text FROM nodes WHERE node_id = ?", (r["dst_node_id"],)).fetchone()
            pending.append(
                {
                    "id": f"{r['src_node_id']}:{r['dst_node_id']}",
                    "src": src_text["text"] if src_text else None,
                    "dst": dst_text["text"] if dst_text else None,
                    "scope": r["scope"],
                    "predicate": r["predicate"],
                    "strength": r["strength"],
                }
            )

        if as_json:
            import json

            click.echo(json.dumps(pending))
        else:
            for p in pending:
                click.echo(f"[{p['strength']:.2f}] {p['predicate']}: {p['src']} -> {p['dst']}")
        return

    raise NotImplementedError("use `link --pending [--json] [--limit N]` or `link --set <id> <verdict>`")


@cli.command()
@click.option("--incremental", "do_incremental", is_flag=True)
@click.option("--backfill", "do_backfill", is_flag=True)
@click.option("--reindex", "do_reindex", is_flag=True)
@click.option("--since", "since_iso", default=None)
@click.option("--dry-run", "dry_run", is_flag=True)
def sweep(do_incremental: bool, do_backfill: bool, do_reindex: bool, since_iso: str | None, dry_run: bool) -> None:
    """(Re)link claims and note chunks across the whole corpus."""
    from distiller.link import sweep_backfill, sweep_incremental, sweep_reindex

    config = load()
    conn = connect(Path(config.paths.state) / "queue.db")
    migrate(conn)

    with _job_status(conn, config, "sweep"):
        if do_incremental:
            click.echo(sweep_incremental(conn, config=config))
        elif do_backfill:
            click.echo(sweep_backfill(conn, config=config, dry_run=dry_run))
        elif do_reindex:
            if not since_iso:
                raise click.UsageError("--reindex requires --since <ISO 8601 timestamp>")
            click.echo(sweep_reindex(conn, since=since_iso, config=config))
        else:
            raise click.UsageError("pass one of --incremental, --backfill, --reindex")


@cli.command()
@click.option("--claim", "claim_id", default=None)
def materialize(claim_id: str | None) -> None:
    """Write/merge claim and source notes into the vault."""
    from distiller.materialize import materialize_all, materialize_claim

    config = load()
    conn = connect(Path(config.paths.state) / "queue.db")
    migrate(conn)

    with _job_status(conn, config, "materialize"):
        if claim_id:
            path = materialize_claim(conn, claim_id, config=config)
            click.echo(str(path))
        else:
            paths = materialize_all(conn, config=config)
            click.echo(f"materialized {len(paths)} claim note(s)")


@cli.command()
@click.option("--readwise", "do_readwise", is_flag=True)
@click.option("--vault", "do_vault", is_flag=True)
@click.option("--claims-folder", "do_claims_folder", is_flag=True)
@click.option("--limit", "limit_n", type=int, default=None)
@click.option("--dry-run", "dry_run", is_flag=True)
def backfill(
    do_readwise: bool, do_vault: bool, do_claims_folder: bool, limit_n: int | None, dry_run: bool
) -> None:
    """One-time backfill of the existing corpus into the node/claim graph."""
    from distiller.backfill import backfill_claims_folder, backfill_readwise, backfill_vault

    config = load()
    conn = connect(Path(config.paths.state) / "queue.db")
    migrate(conn)

    with _job_status(conn, config, "backfill"):
        if do_readwise:
            result = backfill_readwise(conn, config=config, limit=limit_n, dry_run=dry_run)
            click.echo(result)
        if do_vault:
            result = backfill_vault(conn, config=config)
            click.echo(result)
        if do_claims_folder:
            result = backfill_claims_folder(conn, config=config)
            click.echo(result)
        if not (do_readwise or do_vault or do_claims_folder):
            raise click.UsageError("pass at least one of --readwise, --vault, --claims-folder")


@cli.command()
def learn() -> None:
    """Rebuild taste.md and recompute metrics."""
    from distiller.learn import learn as run_learn

    config = load()
    conn = connect(Path(config.paths.state) / "queue.db")
    migrate(conn)

    with _job_status(conn, config, "learn"):
        path = run_learn(conn, config=config)
    click.echo(str(path))


@cli.command()
@click.option("--today", "show_today", is_flag=True)
@click.option("--month", "show_month", is_flag=True)
def cost(show_today: bool, show_month: bool) -> None:
    """Report spend from the ledger."""
    from distiller.llm import cost_summary

    summary = cost_summary(load())
    if not show_today and not show_month:
        show_today = show_month = True
    if show_today:
        click.echo(f"today: ${summary['today']:.4f}")
    if show_month:
        click.echo(f"month: ${summary['month']:.4f}")


@cli.command()
@click.option("--json", "as_json", is_flag=True)
def status(as_json: bool) -> None:
    """Render and print the status note."""
    from distiller.config import load
    from distiller.db import connect, migrate
    from distiller.status import status_data, write_status

    config = load()
    conn = connect(Path(config.paths.state) / "queue.db")
    migrate(conn)

    if as_json:
        import json

        write_status(conn, config)  # keep the vault note current too
        click.echo(json.dumps(status_data(conn, config)))
        return

    text = write_status(conn, config)
    click.echo(text)


@cli.command()
def backup() -> None:
    """Back up state/*.db via sqlite3's online backup API, prune >30 days."""
    from distiller.backup import run_backup

    config = load()
    conn = connect(Path(config.paths.state) / "queue.db")
    migrate(conn)

    with _job_status(conn, config, "backup"):
        report = run_backup(config)
    click.echo(f"wrote {len(report['written'])} backup(s), pruned {len(report['pruned'])}")


@cli.command()
@click.option("--json", "as_json", is_flag=True)
def doctor(as_json: bool) -> None:
    """Health check: tokens, paths, schema, disk space, last runs, backup freshness."""
    from distiller.doctor import run_doctor

    config = load()
    checks = run_doctor(config)

    if as_json:
        import json

        click.echo(json.dumps([{"name": c.name, "ok": c.ok, "detail": c.detail} for c in checks]))
    else:
        for c in checks:
            mark = "OK  " if c.ok else "FAIL"
            click.echo(f"[{mark}] {c.name}: {c.detail}")

    if not all(c.ok for c in checks):
        sys.exit(1)


if __name__ == "__main__":
    cli()
