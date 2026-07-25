"""Incremental discovery: Drive + Readwise registry, reduced to a set
difference against local state. See CLAUDE.md §0 and §1.

Never process a book twice. Identity is the content hash, never filename,
mtime, or Readwise book_id — see CLAUDE.md §1 for why each alternative
fails. Discovery is a set difference against durable local state, not a
timestamp query against the registry: `updated__gt` bumps whenever the
distiller itself pushes a highlight, which would create an infinite
reprocessing loop.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

import structlog
import yaml

from distiller.config import Config
from distiller.config import load as load_config
from distiller.db import connect, migrate
from distiller.match import match_score
from distiller.readwise import Readwise

log = structlog.get_logger()

BOOK_EXTENSIONS = (".epub", ".pdf")


def book_uid(path: str | Path) -> str:
    """sha256(file_size + first 64KB + last 64KB) — stable across renames
    and re-syncs, unlike filename or mtime."""
    data = Path(path).expanduser().read_bytes()
    size = len(data)
    head = data[:65536]
    tail = data[-65536:] if size > 65536 else b""
    h = hashlib.sha256()
    h.update(str(size).encode())
    h.update(head)
    h.update(tail)
    return h.hexdigest()


@dataclass
class DriveBook:
    path: Path
    uid: str


@dataclass
class RegistryBook:
    book_id: int
    title: str
    author: str
    category: str | None


@dataclass
class DiscoveryRow:
    uid: str
    title: str
    author: str
    path: str | None
    source: str  # both|drive|readwise
    state: str  # ready|awaiting_text
    action: str  # new|known
    readwise_book_id: int | None = None


def inventory_drive(config: Config) -> list[DriveBook]:
    library = Path(config.paths.library).expanduser()
    if not library.exists():
        return []
    return [
        DriveBook(path=path, uid=book_uid(path))
        for path in sorted(library.rglob("*"))
        if path.is_file() and path.suffix.lower() in BOOK_EXTENSIONS
    ]


def inventory_registry(config: Config) -> list[RegistryBook]:
    raw_books = Readwise().list_books()
    return [
        RegistryBook(
            book_id=b["id"],
            title=b.get("title") or "",
            author=b.get("author") or "",
            category=b.get("category"),
        )
        for b in raw_books
    ]


def _known_book_links(conn) -> dict[str, int]:
    """book_uid -> readwise_book_id for books already linked. Once a Drive
    file is matched to a Readwise book, the link is permanent: identity is
    the content hash, so a later rename must never require re-matching by
    filename — that would make identity depend on the filename after all."""
    rows = conn.execute(
        "SELECT book_uid, readwise_book_id FROM books WHERE readwise_book_id IS NOT NULL"
    ).fetchall()
    return {row["book_uid"]: row["readwise_book_id"] for row in rows}


def match_drive_to_registry(
    drive_books: list[DriveBook],
    registry_books: list[RegistryBook],
    config: Config,
    known_links: dict[str, int] | None = None,
) -> tuple[dict[str, RegistryBook], list[dict]]:
    """Returns (drive uid -> matched RegistryBook, unmatched entries).
    Already-linked books skip fuzzy matching entirely and reuse their
    stored link, so a rename can't break an established match."""
    threshold = config.thresholds.fuzzy_match
    known_links = known_links or {}
    registry_by_id = {r.book_id: r for r in registry_books}

    matched: dict[str, RegistryBook] = {}
    unmatched: list[dict] = []

    for d in drive_books:
        linked_id = known_links.get(d.uid)
        if linked_id is not None and linked_id in registry_by_id:
            matched[d.uid] = registry_by_id[linked_id]
            continue

        stem = d.path.stem
        best, best_score = None, -1.0
        for r in registry_books:
            candidate = f"{r.author} - {r.title}" if r.author else r.title
            score = match_score(stem, candidate)
            if score > best_score:
                best, best_score = r, score
        if best is not None and best_score >= threshold:
            matched[d.uid] = best
        else:
            unmatched.append(
                {
                    "path": str(d.path),
                    "uid": d.uid,
                    "best_guess": best.title if best else None,
                    "score": best_score,
                }
            )

    return matched, unmatched


def _write_unmatched(config: Config, unmatched: list[dict]) -> None:
    path = Path(config.paths.state) / "unmatched.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        yaml.safe_dump(unmatched, f, sort_keys=False)


def plan_discovery(config: Config) -> list[DiscoveryRow]:
    """Compute what's new without writing anything — the shared core of
    `discover` and `discover --dry-run`."""
    conn = connect(Path(config.paths.state) / "queue.db")
    migrate(conn)
    known_uids = {row["book_uid"] for row in conn.execute("SELECT book_uid FROM books")}
    known_links = _known_book_links(conn)

    drive_books = inventory_drive(config)
    registry_books = inventory_registry(config)
    matched, unmatched = match_drive_to_registry(drive_books, registry_books, config, known_links)

    if unmatched:
        _write_unmatched(config, unmatched)

    matched_registry_ids = {r.book_id for r in matched.values()}

    rows: list[DiscoveryRow] = []

    for d in drive_books:
        registry_match = matched.get(d.uid)
        title = registry_match.title if registry_match else d.path.stem
        author = registry_match.author if registry_match else ""
        rows.append(
            DiscoveryRow(
                uid=d.uid,
                title=title,
                author=author,
                path=str(d.path),
                source="both" if registry_match else "drive",
                state="ready",
                action="known" if d.uid in known_uids else "new",
                readwise_book_id=registry_match.book_id if registry_match else None,
            )
        )

    # Readwise-only: registry books with no matching Drive file. There's no
    # content to hash yet, so use a stable synthetic key tied to the
    # (immutable) Readwise book id rather than the title.
    for r in registry_books:
        if r.book_id in matched_registry_ids:
            continue
        uid = f"readwise-only:{r.book_id}"
        rows.append(
            DiscoveryRow(
                uid=uid,
                title=r.title,
                author=r.author,
                path=None,
                source="readwise",
                state="awaiting_text",
                action="known" if uid in known_uids else "new",
                readwise_book_id=r.book_id,
            )
        )

    return rows


def _upsert_book(conn, row: DiscoveryRow) -> None:
    conn.execute("BEGIN")
    try:
        conn.execute(
            """
            INSERT INTO books (book_uid, readwise_book_id, title, author, path, state, discovered_at)
            VALUES (?, ?, ?, ?, ?, ?, datetime('now'))
            ON CONFLICT(book_uid) DO UPDATE SET
                readwise_book_id = COALESCE(excluded.readwise_book_id, books.readwise_book_id),
                title = excluded.title, author = excluded.author,
                path = COALESCE(excluded.path, books.path)
            """,
            (row.uid, row.readwise_book_id, row.title, row.author, row.path, row.state),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def discover(config: Config | None = None, *, dry_run: bool = False) -> list[DiscoveryRow]:
    config = config or load_config()
    rows = plan_discovery(config)

    if not dry_run:
        conn = connect(Path(config.paths.state) / "queue.db")
        migrate(conn)
        # Upsert every row, not just new ones: a book that was previously
        # unmatched can become matched on a later run (e.g. once its
        # Readwise link exists), and that link needs to persist.
        for row in rows:
            _upsert_book(conn, row)

    n_new = sum(1 for r in rows if r.action == "new")
    log.info("discover.done", n_total=len(rows), n_new=n_new, dry_run=dry_run)
    return rows
