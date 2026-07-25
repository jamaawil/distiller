"""Document type detection and profiles. See CLAUDE.md §3b and PROMPTS.md P25.

Cheap structural heuristics first; one Haiku call only when they're
genuinely ambiguous. Most documents never need the model call — a DOI or
an Abstract/Methods/Results trio is decisive on its own.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import structlog
import yaml

from distiller.config import Config
from distiller.config import load as load_config
from distiller.llm import complete

log = structlog.get_logger()

DOC_TYPES = ("book", "paper", "thesis", "fiction")

# CLAUDE.md §3b's tier table, keyed to match EvidenceTiersConfig's attribute
# names so `getattr(config.evidence_tiers, tier)` in link.py just works.
_TIER_BY_TYPE = {
    "book": "trade",
    "paper": "primary_study",
    "thesis": "scholarship",
    "fiction": "fiction",
}

PROFILES_DIR = Path(__file__).resolve().parent.parent.parent / "profiles"

_DOI_RE = re.compile(r"\b10\.\d{4,9}/[^\s\"'<>]+")
_ABSTRACT_RE = re.compile(r"^\s*abstract\b", re.I | re.M)
_METHODS_RE = re.compile(r"^\s*(methods|methodology)\b", re.I | re.M)
_RESULTS_RE = re.compile(r"^\s*results\b", re.I | re.M)
_REFERENCES_RE = re.compile(r"^\s*(references|bibliography)\s*$", re.I | re.M)
_CHAPTER_HEADING_RE = re.compile(r"\bchapter\s+\d+\b", re.I)
_LIT_REVIEW_RE = re.compile(r"\bliterature review\b", re.I)
_DIALOGUE_RE = re.compile(r"[“‘\"][^”’\"]{2,}[”’\"]")


@dataclass
class Detection:
    doc_type: str
    confidence: float
    signals: tuple[str, ...]
    method: str  # heuristic | model


def _word_count(text: str) -> int:
    return len(text.split())


def _heuristic_scores(text: str) -> tuple[dict[str, int], tuple[str, ...]]:
    sample = text[:20000]
    signals = []

    has_doi = bool(_DOI_RE.search(sample))
    has_abstract_methods_results = bool(
        _ABSTRACT_RE.search(sample) and _METHODS_RE.search(sample) and _RESULTS_RE.search(sample)
    )
    has_references = bool(_REFERENCES_RE.search(text))
    has_lit_review = bool(_LIT_REVIEW_RE.search(text))
    n_chapter_headings = len(set(m.group(0).lower() for m in _CHAPTER_HEADING_RE.finditer(text)))
    word_count = _word_count(text)
    quote_chars = sum(len(m.group(0)) for m in _DIALOGUE_RE.finditer(sample))
    dialogue_density = quote_chars / max(1, len(sample))
    has_structural_headings = n_chapter_headings > 0 or has_abstract_methods_results

    if has_doi:
        signals.append("doi")
    if has_abstract_methods_results:
        signals.append("abstract+methods+results")
    if has_references and word_count < 15000:
        signals.append("references+short")
    if has_lit_review:
        signals.append("literature-review-heading")
    if n_chapter_headings >= 3:
        signals.append(f"{n_chapter_headings}-chapter-headings")
    if dialogue_density > 0.02:
        signals.append("high-dialogue-density")

    paper = (2 if has_doi else 0) + (2 if has_abstract_methods_results else 0) + (
        1 if (has_references and word_count < 15000) else 0
    )
    thesis = (2 if (word_count >= 40000 and n_chapter_headings >= 3) else 0) + (
        1 if has_lit_review else 0
    )
    fiction = 0
    if not has_structural_headings:
        if dialogue_density > 0.05:
            fiction = 3
        elif dialogue_density > 0.02:
            fiction = 2
    book = 1  # default prior — most of this corpus is trade nonfiction

    return {"paper": paper, "thesis": thesis, "fiction": fiction, "book": book}, tuple(signals)


DETECT_TOOL = {
    "name": "classify_document_type",
    "description": "Classify the type of this document from a text sample.",
    "input_schema": {
        "type": "object",
        "properties": {
            "doc_type": {"type": "string", "enum": list(DOC_TYPES)},
            "confidence": {"type": "number", "description": "0.0-1.0"},
        },
        "required": ["doc_type"],
    },
}

DETECT_RUBRIC = (
    "Classify this document sample as exactly one of:\n"
    "- book: argumentative or trade nonfiction — a single author's sustained case, aimed "
    "at general readers\n"
    "- paper: a short academic paper or article — a stated finding, a methods section, "
    "citations\n"
    "- thesis: a long single-argument academic work organized into chapters, often "
    "including a literature review chapter\n"
    "- fiction: narrative prose — dialogue, scenes, characters, no structural argument"
)


def _classify_with_model(text: str, config: Config) -> str:
    result = complete(
        model=config.models.prefilter,
        max_tokens=256,
        system=[{"type": "text", "text": DETECT_RUBRIC}],
        messages=[{"role": "user", "content": text[:4000]}],
        tools=[DETECT_TOOL],
        tool_choice={"type": "tool", "name": "classify_document_type"},
        job="detect_type",
        config=config,
    )
    doc_type = result.get("doc_type") if isinstance(result, dict) else None
    return doc_type if doc_type in DOC_TYPES else "book"


def detect_type(path: str | Path, text: str, *, config: Config | None = None) -> Detection:
    """Structural heuristics first; one Haiku call only when no type wins
    decisively. `path` is accepted for future filename/extension priors but
    the decision is driven by `text` — the heuristics need real content,
    not a guess from the name."""
    config = config or load_config()
    scores, signals = _heuristic_scores(text)
    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    top_type, top_score = ranked[0]
    runner_up_score = ranked[1][1]

    if top_score >= 2 and top_score - runner_up_score >= 2:
        log.info("profiles.detected", doc_type=top_type, method="heuristic", signals=signals)
        return Detection(doc_type=top_type, confidence=0.9, signals=signals, method="heuristic")

    doc_type = _classify_with_model(text, config)
    log.info("profiles.detected", doc_type=doc_type, method="model", signals=signals)
    return Detection(doc_type=doc_type, confidence=0.6, signals=signals, method="model")


def evidence_tier_for(doc_type: str) -> str:
    return _TIER_BY_TYPE.get(doc_type, "trade")


def load_profile(doc_type: str) -> dict:
    """profiles/{doc_type}.yaml — prompt, criteria weights, target folder.
    Config, not code, per CLAUDE.md §3b: these get tuned for months.
    Falls back to the book profile for an unrecognized type."""
    name = doc_type if doc_type in DOC_TYPES else "book"
    path = PROFILES_DIR / f"{name}.yaml"
    if not path.exists():
        return {"doc_type": "book", "evidence_tier": "trade", "target_folder": "01-Claims"}
    with open(path) as f:
        return yaml.safe_load(f) or {}
