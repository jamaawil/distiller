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
from ebooklib import epub
from lxml import html as lhtml

MIN_PARAGRAPH_CHARS = 40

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


def parse(path: str | Path) -> Book:
    epub_path = Path(path).expanduser()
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
