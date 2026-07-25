"""Write/merge claim and source notes into the vault. See CLAUDE.md §4
and §8.

Marker-delimited regions are the whole point: read the existing file,
replace ONLY between markers, write back. Everything else — including a
hand-written "## My notes" section — is inviolable. A file that already
has content but no markers gets the marker blocks appended, never
overwritten: some previous run, or a human, may have created it before
this schema existed.
"""

from __future__ import annotations

import re
from pathlib import Path

import structlog

from distiller.config import Config
from distiller.config import load as load_config
from distiller.push import truncate_title

log = structlog.get_logger()

MARKERS = {
    "evidence": ("<!-- distiller:evidence:start -->", "<!-- distiller:evidence:end -->"),
    "links": ("<!-- distiller:links:start -->", "<!-- distiller:links:end -->"),
    "suggested": ("<!-- distiller:suggested:start -->", "<!-- distiller:suggested:end -->"),
}


def sanitize_filename(text: str, strip_chars: str) -> str:
    result = text
    for ch in strip_chars:
        result = result.replace(ch, "")
    return result.strip()


def _replace_marker_region(content: str, region: str, new_body: str) -> str:
    start, end = MARKERS[region]
    pattern = re.compile(re.escape(start) + r".*?" + re.escape(end), re.DOTALL)
    replacement = f"{start}\n{new_body}\n{end}"
    return pattern.sub(replacement, content, count=1)


def _has_all_markers(content: str) -> bool:
    return all(start in content and end in content for start, end in MARKERS.values())


def _append_marker_blocks(content: str, evidence_body: str, links_body: str, suggested_body: str) -> str:
    """A file with real content but no markers — append, never clobber."""
    e_start, e_end = MARKERS["evidence"]
    l_start, l_end = MARKERS["links"]
    s_start, s_end = MARKERS["suggested"]
    addition = (
        "\n\n## Evidence\n"
        f"{e_start}\n{evidence_body}\n{e_end}\n\n"
        "## Related\n"
        f"{l_start}\n{links_body}\n{l_end}\n\n"
        "## Suggested\n"
        f"{s_start}\n{suggested_body}\n{s_end}\n"
    )
    return content.rstrip("\n") + "\n" + addition


def _fresh_claim_note(
    claim_text: str, evidence_count: int, first_seen: str, sources: list[str], tags: list[str]
) -> str:
    sources_yaml = ", ".join(f'"{s}"' for s in sources)
    tags_yaml = ", ".join(tags)
    e_start, e_end = MARKERS["evidence"]
    l_start, l_end = MARKERS["links"]
    s_start, s_end = MARKERS["suggested"]
    return (
        "---\n"
        f'claim: "{claim_text}"\n'
        f"evidence_count: {evidence_count}\n"
        f"first_seen: {first_seen}\n"
        f"sources: [{sources_yaml}]\n"
        f"tags: [{tags_yaml}]\n"
        "---\n\n"
        f"# {claim_text}\n\n"
        "## Evidence\n"
        f"{e_start}\n{e_end}\n\n"
        "## Related\n"
        f"{l_start}\n{l_end}\n\n"
        "## Suggested\n"
        f"{s_start}\n{s_end}\n\n"
        "## My notes\n"
    )


def _evidence_and_sources(conn, claim_id: str, config: Config) -> tuple[str, list[str]]:
    rows = conn.execute(
        """
        SELECT p.text AS text, p.location AS location, b.title AS title, b.author AS author
        FROM passages p JOIN books b ON b.book_uid = p.book_uid
        WHERE p.claim_id = ?
        ORDER BY p.pushed_at
        """,
        (claim_id,),
    ).fetchall()

    lines = []
    sources = []
    for r in rows:
        title = truncate_title(r["title"] or "", config.cite.title_max_chars)
        cite = config.cite.format.format(author=r["author"] or "", title=title, location=r["location"])
        lines.append(f"> {r['text']}\n> — {cite}")
        src = f"{r['author']} — {r['title']}"
        if src not in sources:
            sources.append(src)

    if not rows:
        # No passage evidence — a claim found via on-demand web research
        # (CLAUDE.md §4c extension) has no quoted passage, just a source
        # to point at. evidence_tier='web' is the marker; render a link
        # rather than leaving the section silently empty.
        web = conn.execute(
            "SELECT url, title, publisher FROM web_sources WHERE claim_id = ?", (claim_id,)
        ).fetchone()
        if web is not None:
            label = web["title"] or web["url"]
            publisher = f" ({web['publisher']})" if web["publisher"] else ""
            lines.append(f"> [{label}]({web['url']}){publisher}")
            sources.append(web["title"] or web["url"])

    return "\n\n".join(lines), sources


def _source_label(conn, node_id: str, config: Config) -> str | None:
    """Where a linked claim's own evidence comes from — a book citation to
    go find the quote in, or a URL to go read. Shown inline so 'Suggested'
    doesn't require opening the target note just to see if it's worth
    following."""
    passage = conn.execute(
        """
        SELECT b.author AS author, b.title AS title, p.location AS location
        FROM passages p JOIN books b ON b.book_uid = p.book_uid
        WHERE p.claim_id = ? ORDER BY p.pushed_at LIMIT 1
        """,
        (node_id,),
    ).fetchone()
    if passage is not None:
        title = truncate_title(passage["title"] or "", config.cite.title_max_chars)
        return config.cite.format.format(author=passage["author"] or "", title=title, location=passage["location"])

    web = conn.execute(
        "SELECT url, title FROM web_sources WHERE claim_id = ?", (node_id,)
    ).fetchone()
    if web is not None:
        return f"[{web['title'] or web['url']}]({web['url']})"

    return None


def _wikilink_target(row, config: Config) -> str:
    """A claim IS its own note, so its text sanitizes straight to a
    filename. A note_chunk is NOT its own note — CLAUDE.md §4c: 'links
    point at the heading anchor, not the whole file' — so this renders
    [[Basename#Heading]] from source_ref (path#heading@idx) instead of the
    full (up to 300-word) chunk text, which would otherwise build a
    wikilink to a note that could never exist."""
    if row["kind"] == "note_chunk" and row["source_ref"]:
        path_part, _, rest = row["source_ref"].partition("#")
        heading, _, _ = rest.rpartition("@")
        basename = Path(path_part).stem
        return f"{basename}#{heading}" if heading else basename
    return sanitize_filename(row["text"], config.claim.strip_chars)


def _related_links_body(conn, claim_id: str, config: Config, *, status: str, limit: int | None = None) -> str:
    query = (
        "SELECT n.node_id AS node_id, n.text AS text, n.kind AS kind, n.source_ref AS source_ref, "
        "l.predicate AS predicate, l.strength AS strength "
        "FROM links l JOIN nodes n ON n.node_id = l.dst_node_id "
        "WHERE l.src_node_id = ? AND l.status = ? AND l.scope IN ('inter', 'project') "
        "ORDER BY l.strength DESC"
    )
    if limit is not None:
        query += f" LIMIT {int(limit)}"
    rows = conn.execute(query, (claim_id, status)).fetchall()

    lines = []
    for r in rows:
        if r["kind"] == "note_chunk":
            snippet = r["text"][:120] + ("…" if len(r["text"]) > 120 else "")
            suffix = f" — {snippet}"
        else:
            source = _source_label(conn, r["node_id"], config)
            suffix = f" — {source}" if source else ""
        lines.append(
            f"- [[{_wikilink_target(r, config)}]] "
            f"#{r['predicate']} ({r['strength']:.2f}){suffix}"
        )
    return "\n".join(lines)


def materialize_claim(conn, claim_id: str, *, config: Config | None = None) -> Path:
    config = config or load_config()

    claim_row = conn.execute(
        "SELECT n.text AS text, n.origin AS origin, cl.evidence_count AS evidence_count, "
        "cl.first_seen AS first_seen "
        "FROM claims cl JOIN nodes n ON n.node_id = cl.claim_id WHERE cl.claim_id = ?",
        (claim_id,),
    ).fetchone()
    if claim_row is None:
        raise ValueError(f"no claim {claim_id!r}")

    claim_text = claim_row["text"]
    evidence_body, sources = _evidence_and_sources(conn, claim_id, config)
    links_body = _related_links_body(conn, claim_id, config, status="accepted")
    suggested_body = _related_links_body(
        conn, claim_id, config, status="suggested", limit=config.review.link_suggestions_per_claim
    )

    filename = sanitize_filename(claim_text, config.claim.strip_chars) + ".md"
    path = Path(config.paths.vault).expanduser() / "01-Claims" / filename

    if path.exists():
        content = path.read_text()
        if _has_all_markers(content):
            content = _replace_marker_region(content, "evidence", evidence_body)
            content = _replace_marker_region(content, "links", links_body)
            content = _replace_marker_region(content, "suggested", suggested_body)
        else:
            content = _append_marker_blocks(content, evidence_body, links_body, suggested_body)
    else:
        # JA-picks means "came through Readwise review" — a web-research
        # claim never did, so it gets its own tag rather than a misleading
        # one.
        tags = ["JA-picks"] if claim_row["origin"] != "web" else ["web-research"]
        content = _fresh_claim_note(
            claim_text, claim_row["evidence_count"], claim_row["first_seen"] or "", sources, tags
        )
        content = _replace_marker_region(content, "evidence", evidence_body)
        content = _replace_marker_region(content, "links", links_body)
        content = _replace_marker_region(content, "suggested", suggested_body)

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    log.info("materialize.claim_written", claim_id=claim_id, path=str(path))
    return path


def materialize_passage(conn, node_id: str, *, config: Config | None = None) -> Path:
    """Fiction passages, CLAUDE.md §3b: schema swaps claim -> note plus
    kind and writes to 04-Passages/ rather than 01-Claims/ — the passage IS
    the artifact, there's no evidence graph to merge with, so this is a
    fresh-write, not a marker-merge like materialize_claim."""
    config = config or load_config()

    row = conn.execute(
        """
        SELECT n.text AS text, fp.note AS note, fp.kind AS kind, fp.location AS location,
               b.title AS title, b.author AS author
        FROM fiction_passages fp
        JOIN nodes n ON n.node_id = fp.node_id
        JOIN books b ON b.book_uid = fp.book_uid
        WHERE fp.node_id = ?
        """,
        (node_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"no fiction passage {node_id!r}")

    title = truncate_title(row["title"] or "", config.cite.title_max_chars)
    cite = config.cite.format.format(author=row["author"] or "", title=title, location=row["location"])
    heading = f"{row['author']} — {title} [{row['location']}]"
    filename = sanitize_filename(heading, config.claim.strip_chars) + ".md"
    path = Path(config.paths.vault).expanduser() / "04-Passages" / filename

    content = (
        "---\n"
        f"kind: {row['kind']}\n"
        f'source: "{row["author"]} — {row["title"]}"\n'
        "evidence_tier: fiction\n"
        "tags: [JA-picks]\n"
        "---\n\n"
        f"# {heading}\n\n"
        f"> {row['text']}\n> — {cite}\n\n"
        f"## Note\n{row['note']}\n\n"
        "## My notes\n"
    )

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    log.info("materialize.passage_written", node_id=node_id, path=str(path))
    return path


def materialize_all(conn, *, config: Config | None = None) -> list[Path]:
    config = config or load_config()
    claim_ids = [r["claim_id"] for r in conn.execute("SELECT claim_id FROM claims")]
    paths = [materialize_claim(conn, cid, config=config) for cid in claim_ids]

    passage_node_ids = [r["node_id"] for r in conn.execute("SELECT node_id FROM fiction_passages")]
    paths.extend(materialize_passage(conn, nid, config=config) for nid in passage_node_ids)

    book_uids = [r["book_uid"] for r in conn.execute("SELECT book_uid FROM books")]
    for uid in book_uids:
        p = materialize_source(conn, uid, config=config)
        if p is not None:
            paths.append(p)

    return paths


# ---------------------------------------------------------------------------
# Source notes — the reconstructed argument, CLAUDE.md §4b.
# ---------------------------------------------------------------------------


def _book_thesis(conn, book_uid: str) -> dict | None:
    """The highest-recurrence claim for this book — the thesis detector."""
    row = conn.execute(
        """
        SELECT n.node_id AS node_id, n.text AS text, cl.recurrence AS recurrence,
               MIN(p.chapter_idx) AS chapter_idx
        FROM claims cl
        JOIN nodes n ON n.node_id = cl.claim_id
        JOIN passages p ON p.claim_id = cl.claim_id
        WHERE p.book_uid = ?
        GROUP BY n.node_id
        ORDER BY cl.recurrence DESC, chapter_idx
        LIMIT 1
        """,
        (book_uid,),
    ).fetchone()
    return dict(row) if row else None


def _book_argument(conn, book_uid: str, thesis_node_id: str | None) -> tuple[list[str], list[str]]:
    """Returns (argument_lines, tension_lines) reconstructing the book's
    argument from its intra-book links (CLAUDE.md §4b)."""
    claims = conn.execute(
        """
        SELECT n.node_id AS node_id, n.text AS text, MIN(p.chapter_idx) AS chapter_idx
        FROM claims cl
        JOIN nodes n ON n.node_id = cl.claim_id
        JOIN passages p ON p.claim_id = cl.claim_id
        WHERE p.book_uid = ?
        GROUP BY n.node_id
        ORDER BY chapter_idx
        """,
        (book_uid,),
    ).fetchall()
    node_ids = {c["node_id"] for c in claims}
    text_by_node = {c["node_id"]: c["text"] for c in claims}
    chapter_by_node = {c["node_id"]: c["chapter_idx"] for c in claims}

    links = []
    if node_ids:
        placeholders = ",".join("?" * len(node_ids))
        links = conn.execute(
            f"SELECT src_node_id, dst_node_id, predicate FROM links "
            f"WHERE scope = 'intra' AND status IN ('accepted', 'suggested') "
            f"AND src_node_id IN ({placeholders})",
            tuple(node_ids),
        ).fetchall()

    argument_lines: list[str] = []
    tension_lines: list[str] = []
    i = 0
    for c in claims:
        if c["node_id"] == thesis_node_id:
            continue
        i += 1
        argument_lines.append(f"{i}. [[{c['text']}]] — ch. {c['chapter_idx']}")
        for link in links:
            if link["src_node_id"] != c["node_id"] or link["dst_node_id"] not in text_by_node:
                continue
            dst_text = text_by_node[link["dst_node_id"]]
            if link["predicate"] == "reverses":
                dst_ch = chapter_by_node[link["dst_node_id"]]
                tension_lines.append(
                    f"[[{c['text']}]] (ch. {c['chapter_idx']})\n"
                    f"  ↔ #reverses [[{dst_text}]] (ch. {dst_ch}) — **needs reading**"
                )
            else:
                argument_lines.append(f"   └─ #{link['predicate']} → [[{dst_text}]]")

    return argument_lines, tension_lines


def materialize_source(conn, book_uid: str, *, config: Config | None = None) -> Path | None:
    config = config or load_config()
    book = conn.execute(
        "SELECT title, author, fidelity FROM books WHERE book_uid = ?", (book_uid,)
    ).fetchone()
    if book is None:
        return None

    n_claims = conn.execute(
        "SELECT COUNT(DISTINCT cl.claim_id) AS n FROM claims cl "
        "JOIN passages p ON p.claim_id = cl.claim_id WHERE p.book_uid = ?",
        (book_uid,),
    ).fetchone()["n"]
    if n_claims == 0:
        return None

    thesis = _book_thesis(conn, book_uid)
    argument_lines, tension_lines = _book_argument(
        conn, book_uid, thesis["node_id"] if thesis else None
    )
    fidelity = book["fidelity"]

    frontmatter = (
        "---\n"
        f'thesis: "{thesis["text"] if thesis else ""}"\n'
        f"recurrence: {thesis['recurrence'] if thesis else 0}\n"
        f"claims: {n_claims}\n"
        f"internal_tension: {len(tension_lines)}\n"
        f"distillation_fidelity: {fidelity if fidelity is not None else ''}\n"
        "---\n"
    )

    thesis_section = (
        f"## Thesis\n[[{thesis['text']}]] · ch. {thesis['chapter_idx']}\n\n"
        if thesis
        else "## Thesis\n(none detected)\n\n"
    )
    argument_section = "## Argument\n" + ("\n".join(argument_lines) if argument_lines else "(none)") + "\n"
    tension_section = (
        "\n## Internal tension\n" + "\n".join(tension_lines) + "\n" if tension_lines else ""
    )

    content = (
        f"{frontmatter}\n"
        f"# {book['author']} — {book['title']}\n\n"
        f"{thesis_section}"
        f"{argument_section}"
        f"{tension_section}"
    )

    filename = sanitize_filename(f"{book['author']} — {book['title']}", config.claim.strip_chars) + ".md"
    path = Path(config.paths.vault).expanduser() / "02-Sources" / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    log.info("materialize.source_written", book_uid=book_uid, path=str(path))
    return path
