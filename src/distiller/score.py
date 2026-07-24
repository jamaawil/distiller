"""The selector: one chapter in, a handful of (passage, claim) pairs out.

See CLAUDE.md §6 (the claim) and §9b (forced tool use). Sync only, no
prefilter, no taste.md, no database — those arrive in later prompts. This
module is "the gate": PROMPTS.md P6 says to iterate on the prompt here
until the claims are ones you'd actually want as note titles, before
building anything downstream of it.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

import structlog

from distiller.chunk import Book, Chapter, iter_paragraphs
from distiller.config import Config
from distiller.config import load as load_config
from distiller.llm import complete
from distiller.verify import verify_claim, verify_passage

log = structlog.get_logger()

CRITERIA = ("argument", "evidence", "formulation", "reversal")

RECORD_PASSAGES_TOOL = {
    "name": "record_passages",
    "description": "Record the selected passages from this chapter, each paired with the claim it evidences.",
    "input_schema": {
        "type": "object",
        "properties": {
            "passages": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "text": {
                            "type": "string",
                            "description": (
                                "A verbatim substring of the chapter text. Copy it exactly — "
                                "do not paraphrase, summarize, fix typos, or normalize "
                                "punctuation. Any alteration means it can never be verified "
                                "against the source."
                            ),
                        },
                        "claim": {
                            "type": "string",
                            "description": (
                                "A declarative proposition about the world that this passage "
                                "is evidence for — not a topic, not a summary of the passage, "
                                "not a description of the passage or its author."
                            ),
                        },
                        "location": {
                            "type": "integer",
                            "description": "The bracketed location number of the paragraph this passage is drawn from.",
                        },
                        "score": {
                            "type": "number",
                            "description": "0.0-1.0: confidence this passage is genuinely worth re-reading months from now.",
                        },
                        "criterion": {"type": "string", "enum": list(CRITERIA)},
                        "why": {
                            "type": "string",
                            "description": "Optional: one sentence on why this passage earns its place.",
                        },
                    },
                    "required": ["text", "claim", "location", "score", "criterion"],
                },
            }
        },
        "required": ["passages"],
    },
}


@dataclass
class Passage:
    text: str
    claim: str
    location: int
    score: float
    criterion: str
    prompt_version: str
    why: str | None = None


def prompt_version(config: Config) -> str:
    """A short hash of the fully rendered system prompt. See CLAUDE.md §9b:
    without this, precision metrics silently mix claims from before and
    after a prompt change. taste.md joins this hash in P24; for now it's
    just the rubric and claim rules."""
    rendered = _selection_rubric(config) + "\n\n" + CLAIM_RULES
    return hashlib.sha256(rendered.encode()).hexdigest()[:16]


def _selection_rubric(config: Config) -> str:
    weights = ", ".join(f"{k} (weight {v})" for k, v in config.selection.criteria_weights.items())
    return (
        "You are selecting passages from a chapter of a nonfiction book worth keeping "
        "permanently — passages you would want resurfacing in a personal knowledge base "
        "years from now.\n\n"
        f"Score each candidate against four criteria: {weights}.\n"
        "- argument: a load-bearing step in the author's reasoning\n"
        "- evidence: a concrete fact, data point, or case that grounds a claim\n"
        "- formulation: an idea expressed more precisely or memorably than you'd find it elsewhere\n"
        "- reversal: something that overturns or complicates a common assumption\n\n"
        f"Select at most {config.selection.max_per_chapter} passages. Only return passages "
        f"scoring at or above {config.selection.score_floor}. If fewer clear the floor, "
        "return fewer — including zero. An empty array is the correct answer for a chapter "
        "with nothing worth keeping. Never pad the result with a passage that is merely "
        "adequate to reach a round number."
    )


CLAIM_RULES = (
    "Every passage must be paired with a claim: a declarative proposition about the world "
    "that the passage is evidence for. The passage is the warrant; the claim is what it "
    "warrants.\n\n"
    "Rules for the claim:\n"
    "- 5 to 14 words.\n"
    "- Contains a finite verb — a real sentence, not a noun phrase or topic label.\n"
    "- States something about the world the passage evidences, not a description of the "
    'passage or its author. Never write "this passage discusses...", "the author '
    'argues...", or similar meta-commentary.\n'
    "- Prefer present tense, active voice.\n"
    "- Filesystem-safe: avoid : / \\ | # ^ [ ] \"\n\n"
    'Bad: "Neuroplasticity in adults" (noun phrase, no proposition)\n'
    'Bad: "Doidge on brain change" (about the source, not the world)\n'
    'Bad: "This passage discusses how attention affects the brain" (meta-commentary)\n'
    'Good: "Adult brains rewire in response to focused attention"'
)


def _chapter_locations(book: Book, chapter: Chapter) -> dict[int, int]:
    """para_idx -> whole-book running location (CLAUDE.md §1: no page numbers, so
    this is what location means)."""
    return {
        para.para_idx: location
        for ch, para, location in iter_paragraphs(book)
        if ch.idx == chapter.idx
    }


def _render_chapter_text(book: Book, chapter: Chapter) -> str:
    locations = _chapter_locations(book, chapter)
    lines = [f"[{locations[p.para_idx]}] {p.text}" for p in chapter.paragraphs]
    return "\n\n".join(lines)


def _chapter_prompt(book: Book, chapter: Chapter) -> str:
    return (
        f"Book: {book.title} by {book.author}\n"
        f"Chapter: {chapter.title or f'#{chapter.idx}'}\n\n"
        "Each paragraph below is prefixed with its location number in brackets.\n\n"
        f"{_render_chapter_text(book, chapter)}\n\n"
        "Select passages per the rubric and claim rules above. Report each passage's "
        "location as the bracket number of the paragraph it's drawn from."
    )


def score_chapter(
    book: Book,
    chapter: Chapter,
    *,
    config: Config | None = None,
    run_id: str | None = None,
) -> list[Passage]:
    config = config or load_config()

    system = [
        {
            "type": "text",
            "text": _selection_rubric(config),
            "cache_control": {"type": "ephemeral"},
        },
        {"type": "text", "text": CLAIM_RULES, "cache_control": {"type": "ephemeral"}},
    ]
    messages = [{"role": "user", "content": _chapter_prompt(book, chapter)}]

    result = complete(
        model=config.models.selector,
        system=system,
        messages=messages,
        tools=[RECORD_PASSAGES_TOOL],
        tool_choice={"type": "tool", "name": "record_passages"},
        run_id=run_id,
        job="distill",
        config=config,
    )

    plain_chapter_text = "\n\n".join(p.text for p in chapter.paragraphs)
    version = prompt_version(config)

    passages = []
    rejected = 0
    for item in result.get("passages", []):
        score = float(item["score"])
        if score < config.selection.score_floor:
            continue

        text = item["text"]
        claim = item["claim"]

        if not verify_passage(text, plain_chapter_text):
            rejected += 1
            log.warning(
                "verify.rejected_passage",
                reason="not a verbatim substring of the chapter",
                chapter=chapter.idx,
                text=text[:120],
            )
            continue

        ok, reason = verify_claim(claim, config)
        if not ok:
            rejected += 1
            log.warning(
                "verify.rejected_claim", reason=reason, chapter=chapter.idx, claim=claim
            )
            continue

        passages.append(
            Passage(
                text=text,
                claim=claim,
                location=int(item["location"]),
                score=score,
                criterion=item["criterion"],
                prompt_version=version,
                why=item.get("why"),
            )
        )

    if rejected:
        log.info("verify.rejected_count", n=rejected, chapter=chapter.idx)

    passages.sort(key=lambda p: p.score, reverse=True)
    return passages[: config.selection.max_per_chapter]
