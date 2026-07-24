"""The distiller CLI. See CLAUDE.md §9 for the full command contract.

Each subcommand is a stub for now (P1) — filled in prompt by prompt per
PROMPTS.md. Nothing here should grow business logic; that belongs in the
module the command delegates to.
"""

from __future__ import annotations

import sys
from pathlib import Path

import click
from dotenv import load_dotenv

from distiller.config import load
from distiller.db import acquire_lock, connect, migrate, release_lock

load_dotenv()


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
def discover() -> None:
    """Inventory Drive + Readwise, register newly discovered books."""
    raise NotImplementedError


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
def distill(epub_path: str | None, chapter_idx: int | None, dry: bool) -> None:
    """Select passages and write claims for pending chapters."""
    if not (epub_path and chapter_idx is not None and dry):
        raise NotImplementedError(
            "only `distill --path X --chapter N --dry` is implemented so far"
        )

    from distiller.chunk import parse
    from distiller.score import score_chapter

    book = parse(epub_path)
    if not (0 <= chapter_idx < len(book.chapters)):
        raise click.ClickException(
            f"book has {len(book.chapters)} chapters (0-indexed); no chapter {chapter_idx}"
        )
    chapter = book.chapters[chapter_idx]

    passages = score_chapter(book, chapter)
    click.echo(f"{book.title} ch{chapter_idx} ({chapter.title or ''}) — {len(passages)} passages\n")
    for p in passages:
        click.echo(f"[loc {p.location}] score={p.score:.2f} criterion={p.criterion}")
        click.echo(f"  claim: {p.claim}")
        click.echo(f"  text:  {p.text[:300]}")
        if p.why:
            click.echo(f"  why:   {p.why}")
        click.echo()


@cli.command()
@click.option("--path", "epub_path", type=click.Path(exists=True))
@click.option("--chapter", "chapter_idx", type=int)
@click.option("--limit", "limit_n", type=int, default=None)
def push(epub_path: str | None, chapter_idx: int | None, limit_n: int | None) -> None:
    """Push queued passages to Readwise as highlights."""
    if not (epub_path and chapter_idx is not None):
        raise NotImplementedError(
            "only `push --path X --chapter N [--limit N]` is implemented so far"
        )

    from distiller.push import push_chapter

    pushed = push_chapter(epub_path, chapter_idx, limit=limit_n)
    click.echo(f"pushed {len(pushed)} highlights")
    for p in pushed:
        click.echo(f"  [loc {p.location}] {p.claim}")


@cli.command()
def promote() -> None:
    """Diff Readwise review verdicts back into the queue."""
    raise NotImplementedError


@cli.command()
def link() -> None:
    """Generate and manage typed connections between claims."""
    raise NotImplementedError


@cli.command()
def materialize() -> None:
    """Write/merge claim and source notes into the vault."""
    raise NotImplementedError


@cli.command()
def learn() -> None:
    """Rebuild taste.md and recompute metrics."""
    raise NotImplementedError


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
def status() -> None:
    """Render and print the status note."""
    raise NotImplementedError


if __name__ == "__main__":
    cli()
