"""EPUB chunker. See CLAUDE.md §1 and PROMPTS.md P5.

Parses chapters and paragraphs out of an EPUB, stripping nav/ToC documents,
footnote markers, and page furniture (anything under 40 chars). Everything
downstream inherits whatever comes out of here, so this is worth getting
right before a model ever sees the text.

`location` is the running paragraph index across the whole book — EPUBs
have no page numbers, and inventing one would be dishonest about what the
number means.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import ebooklib
import fitz
from ebooklib import epub
from lxml import html as lhtml

MIN_PARAGRAPH_CHARS = 40
MIN_PDF_TEXT_CHARS = 500  # below this a PDF is almost certainly scanned images, not text

_FOOTNOTE_MARKER_RE = re.compile(r"\[\d+\]")
_WHITESPACE_RE = re.compile(r"\s+")
_NAV_HINTS = ("nav", "toc", "contents")

_FRONT_KEYWORDS = (
    "title page",
    "half title",
    "copyright",
    "dedication",
    "epigraph",
    "table of contents",
    "preface",
    "foreword",
    "acknowledgments",
    "acknowledgements",
)
_BACK_KEYWORDS = (
    "appendix",
    "notes",
    "bibliography",
    "index",
    "about the author",
    "afterword",
    "glossary",
    "endnotes",
    "references",
    "colophon",
)
_LIT_REVIEW_KEYWORDS = ("literature review", "related work")
_CHAPTER_HEADING_RE = re.compile(r"^\s*chapter\s+\d+\b.*$", re.I | re.M)


class NeedsOcrError(Exception):
    """A PDF whose extracted text is too short to be a real text layer —
    almost certainly scanned page images. CLAUDE.md §9b: don't silently
    produce nothing, flag it so the book can be routed to OCR instead."""


@dataclass
class Paragraph:
    para_idx: int
    char_offset: int
    text: str


@dataclass
class Chapter:
    idx: int
    title: str | None
    paragraphs: list[Paragraph] = field(default_factory=list)
    section_kind: str = "body"


@dataclass
class Book:
    title: str
    author: str
    chapters: list[Chapter] = field(default_factory=list)


def _clean_text(raw: str) -> str:
    text = _FOOTNOTE_MARKER_RE.sub("", raw)
    return _WHITESPACE_RE.sub(" ", text).strip()


def _looks_like_nav(item) -> bool:
    if item.get_type() == ebooklib.ITEM_NAVIGATION:
        return True
    name = (item.get_name() or "").lower()
    return any(hint in name for hint in _NAV_HINTS)


def _extract_title(tree) -> str | None:
    for tag in ("h1", "h2", "h3", "h4"):
        el = tree.find(f".//{tag}")
        if el is not None:
            text = _clean_text(el.text_content())
            if text:
                return text
    return None


def _extract_paragraph_texts(tree) -> list[str]:
    elements = tree.findall(".//p")
    if not elements:
        elements = tree.findall(".//div") + tree.findall(".//li")
    return [_clean_text(el.text_content()) for el in elements]


def _classify_section_kind(title: str | None, position_ratio: float) -> str:
    t = (title or "").strip().lower()
    for kw in _LIT_REVIEW_KEYWORDS:
        if kw in t:
            return "lit_review"
    for kw in _FRONT_KEYWORDS:
        if kw in t:
            return "front"
    for kw in _BACK_KEYWORDS:
        if kw in t:
            return "back"
    if not t and position_ratio < 0.05:
        return "front"
    if not t and position_ratio > 0.95:
        return "back"
    return "body"


def _meta(raw_book: epub.EpubBook, name: str) -> str | None:
    values = raw_book.get_metadata("DC", name)
    return values[0][0] if values else None


def _pdf_blocks(pdf_path: Path) -> list[str]:
    """Text blocks in reading order across the whole document. "blocks"
    mode groups by PyMuPDF's own layout detection — genuine visual
    paragraph boundaries — rather than the flat "text" mode, which returns
    one continuous run per page with no reliable paragraph breaks. Real
    section headings (Abstract, Chapter N) are visually distinct blocks in
    almost every PDF, which is exactly the structure detect_type's
    heuristics need to see."""
    doc = fitz.open(str(pdf_path))
    blocks = []
    for page in doc:
        for b in page.get_text("blocks"):
            text = _clean_text(b[4])
            if text:
                blocks.append(text)
    doc.close()
    return blocks


def _split_pdf_chapters(blocks: list[str]) -> list[tuple[str | None, list[str]]]:
    """Split on standalone 'Chapter N' heading blocks if any exist;
    otherwise the whole document is one chapter — CLAUDE.md §3b: papers
    are short enough to score in one call and don't need chapter
    checkpointing."""
    heading_idxs = [
        i for i, b in enumerate(blocks) if len(b) < 80 and _CHAPTER_HEADING_RE.match(b)
    ]
    if not heading_idxs:
        return [(None, blocks)]

    chapters = []
    if heading_idxs[0] > 0:
        chapters.append((None, blocks[: heading_idxs[0]]))
    for i, start in enumerate(heading_idxs):
        end = heading_idxs[i + 1] if i + 1 < len(heading_idxs) else len(blocks)
        chapters.append((blocks[start], blocks[start + 1 : end]))
    return chapters


def _parse_pdf(pdf_path: Path) -> Book:
    doc = fitz.open(str(pdf_path))
    title = (doc.metadata.get("title") or "").strip() or pdf_path.stem
    author = (doc.metadata.get("author") or "").strip() or "Unknown"
    doc.close()

    blocks = _pdf_blocks(pdf_path)
    total_chars = sum(len(b) for b in blocks)
    if total_chars < MIN_PDF_TEXT_CHARS:
        raise NeedsOcrError(
            f"{pdf_path}: only {total_chars} chars extracted — likely scanned images"
        )

    chapters: list[Chapter] = []
    for chapter_title, body_blocks in _split_pdf_chapters(blocks):
        paragraphs = [
            Paragraph(para_idx=i, char_offset=0, text=b)
            for i, b in enumerate(body_blocks)
            if len(b) >= MIN_PARAGRAPH_CHARS
        ]
        if not paragraphs:
            continue
        chapters.append(Chapter(idx=len(chapters), title=chapter_title, paragraphs=paragraphs))

    total = len(chapters)
    for i, chapter in enumerate(chapters):
        position_ratio = i / total if total else 0.0
        chapter.section_kind = _classify_section_kind(chapter.title, position_ratio)

    return Book(title=title, author=author, chapters=chapters)


def raw_text_sample(path: str | Path, max_chars: int = 20000) -> str:
    """Unfiltered text for detect_type, preserving real line/paragraph
    structure — the heading heuristics ("^abstract", "^chapter 3") anchor
    on line starts, and MIN_PARAGRAPH_CHARS in parse() drops exactly the
    short heading-only lines ("Abstract", "Methods") those heuristics look
    for. PDF blocks are unfiltered; EPUB reuses parse() since chapter
    titles are already extracted as their own field there."""
    p = Path(path).expanduser()
    if p.suffix.lower() == ".pdf":
        text = "\n\n".join(_pdf_blocks(p))
        return text[:max_chars]

    book = parse(p)
    paragraphs = []
    n_chars = 0
    for chapter in book.chapters:
        if chapter.title:
            paragraphs.append(chapter.title)
        for para in chapter.paragraphs:
            paragraphs.append(para.text)
            n_chars += len(para.text)
            if n_chars >= max_chars:
                return "\n\n".join(paragraphs)
    return "\n\n".join(paragraphs)


def parse(path: str | Path) -> Book:
    epub_path = Path(path).expanduser()
    if epub_path.suffix.lower() == ".pdf":
        return _parse_pdf(epub_path)

    raw_book = epub.read_epub(str(epub_path))

    title = _meta(raw_book, "title") or epub_path.stem
    author = _meta(raw_book, "creator") or "Unknown"

    chapters: list[Chapter] = []
    for idref, _linear in raw_book.spine:
        item = raw_book.get_item_with_id(idref)
        if item is None or item.get_type() != ebooklib.ITEM_DOCUMENT:
            continue
        if _looks_like_nav(item):
            continue

        tree = lhtml.fromstring(item.get_content())
        chapter_title = _extract_title(tree)

        paragraphs: list[Paragraph] = []
        offset = 0
        para_idx = 0
        for raw_text in _extract_paragraph_texts(tree):
            if len(raw_text) < MIN_PARAGRAPH_CHARS:
                continue
            paragraphs.append(Paragraph(para_idx=para_idx, char_offset=offset, text=raw_text))
            offset += len(raw_text) + 1
            para_idx += 1

        if not paragraphs:
            continue  # nothing survived filtering — a title page, blank leaf, etc.

        chapters.append(Chapter(idx=len(chapters), title=chapter_title, paragraphs=paragraphs))

    total = len(chapters)
    for i, chapter in enumerate(chapters):
        position_ratio = i / total if total else 0.0
        chapter.section_kind = _classify_section_kind(chapter.title, position_ratio)

    return Book(title=title, author=author, chapters=chapters)


def iter_paragraphs(book: Book):
    """Yield (chapter, paragraph, location) in book order, where location is
    the running paragraph index across the whole book."""
    location = 0
    for chapter in book.chapters:
        for paragraph in chapter.paragraphs:
            yield chapter, paragraph, location
            location += 1
