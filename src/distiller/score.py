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
from pathlib import Path

import structlog

from distiller.chunk import Book, Chapter, NeedsOcrError, Paragraph, iter_paragraphs, parse
from distiller.config import Config
from distiller.config import load as load_config
from distiller.llm import PRICES, complete, collect_raw, submit
from distiller.profiles import detect_type, evidence_tier_for, load_profile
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
                        "builds_on": {
                            "type": "array",
                            "description": (
                                "Optional: earlier chapters (from <book_so_far> above) this "
                                "passage's claim depends on or pays off."
                            ),
                            "items": {
                                "type": "object",
                                "properties": {
                                    "chapter": {"type": "integer"},
                                    "predicate": {
                                        "type": "string",
                                        "enum": ["builds-on", "pays-off"],
                                    },
                                    "confidence": {"type": "number"},
                                },
                                "required": ["chapter", "predicate", "confidence"],
                            },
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
    location: int
    score: float
    prompt_version: str
    claim: str | None = None  # book/thesis/paper — None for fiction
    criterion: str | None = None  # book/thesis — None for paper/fiction
    why: str | None = None
    builds_on: list[dict] | None = None
    note: str | None = None  # fiction: what makes the passage worth keeping
    kind: str | None = None  # fiction: formulation|craft|image|turn
    design: str | None = None  # paper: rct|cohort|case-control|qualitative|simulation|review|meta-analysis
    n: int | None = None  # paper: sample size
    effect: str | None = None  # paper
    replication: str | None = None  # paper: original|replication|failed-replication
    doi: str | None = None  # paper


def _taste_md_text() -> str:
    path = Path("taste.md")
    return path.read_text() if path.exists() else ""


def prompt_version(config: Config) -> str:
    """A short hash of the fully rendered system prompt, including taste.md
    (CLAUDE.md §9b and §7): without this, precision metrics silently mix
    claims from before and after a prompt or taste change. Logs the
    version -> rendered-prompt mapping to state/prompts/ the first time
    each version is seen, so a quality regression can be traced back to
    exactly what changed."""
    rendered = _selection_rubric(config) + "\n\n" + CLAIM_RULES + "\n\n" + _taste_md_text()
    version = hashlib.sha256(rendered.encode()).hexdigest()[:16]

    log_path = Path(config.paths.state) / "prompts" / f"{version}.txt"
    if not log_path.exists():
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(rendered)

    return version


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


# ---------------------------------------------------------------------------
# Paper profile. CLAUDE.md §3b: papers state their own claim — EXTRACT it in
# the authors' framing, don't generate one. One call over the whole paper;
# papers don't need chapter checkpointing.
# ---------------------------------------------------------------------------

PAPER_TOOL = {
    "name": "extract_paper_claim",
    "description": "Extract the paper's own stated claim, in the authors' framing, plus study metadata.",
    "input_schema": {
        "type": "object",
        "properties": {
            "claim": {
                "type": "string",
                "description": (
                    "The paper's own stated finding, in the authors' framing — extracted "
                    "from the text, not generated or paraphrased. 5-14 words if possible, "
                    "but fidelity to the authors' framing matters more than word count here."
                ),
            },
            "location": {"type": "integer", "description": "Bracketed location of the paragraph the claim is drawn from."},
            "design": {
                "type": "string",
                "enum": ["rct", "cohort", "case-control", "qualitative", "simulation", "review", "meta-analysis"],
            },
            "n": {"type": "integer", "description": "Sample size, if stated."},
            "effect": {"type": "string", "description": "Effect size as reported, e.g. 'd = 0.42, 95% CI [0.19, 0.65]'."},
            "replication": {"type": "string", "enum": ["original", "replication", "failed-replication"]},
            "doi": {"type": "string"},
        },
        "required": ["claim", "location"],
    },
}

PAPER_RUBRIC = (
    "You are reading an academic paper. Extract the paper's OWN stated claim or finding, "
    "in the authors' framing — do not generate a new claim, paraphrase into your own "
    "words, or summarize the topic. Papers state their own claims; your job is to find "
    "and report it, along with the study metadata that makes it trustworthy: design, "
    "sample size, effect size, replication status, and DOI. Omit a field rather than "
    "guessing when the paper doesn't state it."
)


# ---------------------------------------------------------------------------
# Fiction profile. CLAUDE.md §3b: the claim model inverts here rather than
# degrading — the passage IS the artifact, not evidence for a proposition.
# Schema swaps claim -> note plus kind.
# ---------------------------------------------------------------------------

FICTION_CRITERIA = ("formulation", "craft", "image", "turn")

FICTION_TOOL = {
    "name": "record_fiction_passages",
    "description": "Record notable passages from this chapter of a novel — verbatim text plus what makes it worth keeping. These are NOT claims about the world.",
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
                            "description": "A verbatim substring of the chapter text. Copy it exactly.",
                        },
                        "note": {
                            "type": "string",
                            "description": (
                                "What makes this passage worth keeping. NOT a claim about the "
                                "world, NOT a theme label, NOT a plot summary."
                            ),
                        },
                        "kind": {"type": "string", "enum": list(FICTION_CRITERIA)},
                        "location": {"type": "integer"},
                        "score": {"type": "number", "description": "0.0-1.0 confidence this is genuinely worth re-reading."},
                    },
                    "required": ["text", "note", "kind", "location", "score"],
                },
            }
        },
        "required": ["passages"],
    },
}

FICTION_RUBRIC = (
    "You are selecting passages from a chapter of a novel worth keeping in a commonplace "
    "book. The passage IS the artifact here — it is not evidence for a claim about the "
    "world, and forcing it through that model produces one of two failures: a generic "
    "theme label ('Obsession destroys the obsessed') or a plot summary dressed as a "
    "proposition ('Ahab pursues the whale'). Do neither.\n\n"
    "For each, write a note on what makes it worth keeping — how a sentence does its "
    "work is usually the most valuable kind of note here (kind=craft) — and classify it:\n"
    "- formulation: an idea or feeling expressed more precisely or memorably than you'd find it elsewhere\n"
    "- craft: a technical choice worth studying — sentence rhythm, structure, a scene's mechanics\n"
    "- image: a striking piece of imagery or sensory detail\n"
    "- turn: a swerve — in plot, voice, or meaning — worth noticing\n\n"
    "An empty array is correct for a chapter with nothing worth keeping."
)


def _fiction_rubric(config: Config) -> str:
    profile = load_profile("fiction")
    body = profile.get("prompt") or FICTION_RUBRIC
    return (
        f"{body}\n\n"
        f"Select at most {config.selection.max_per_chapter} passages, scoring at or above "
        f"{config.selection.score_floor}."
    )


def _chapter_locations(book: Book, chapter: Chapter) -> dict[int, int]:
    """para_idx -> whole-book running location (CLAUDE.md §1: no page numbers, so
    this is what location means)."""
    return {
        para.para_idx: location
        for ch, para, location in iter_paragraphs(book)
        if ch.idx == chapter.idx
    }


def _render_chapter_text(book: Book, chapter: Chapter, paragraphs: list[Paragraph] | None = None) -> str:
    locations = _chapter_locations(book, chapter)
    paragraphs = chapter.paragraphs if paragraphs is None else paragraphs
    lines = [f"[{locations[p.para_idx]}] {p.text}" for p in paragraphs]
    return "\n\n".join(lines)


def _chapter_prompt(book: Book, chapter: Chapter, paragraphs: list[Paragraph] | None = None) -> str:
    return (
        f"Book: {book.title} by {book.author}\n"
        f"Chapter: {chapter.title or f'#{chapter.idx}'}\n\n"
        "Each paragraph below is prefixed with its location number in brackets.\n\n"
        f"{_render_chapter_text(book, chapter, paragraphs)}\n\n"
        "Select passages per the rubric and claim rules above. Report each passage's "
        "location as the bracket number of the paragraph it's drawn from."
    )


def _book_so_far_block(prior_claims: list[tuple[int, str]]) -> str:
    lines = "\n".join(f"  ch{idx}: {text}" for idx, text in prior_claims)
    return (
        "<book_so_far>\n"
        f"{lines}\n"
        "</book_so_far>\n\n"
        "The claims above were already extracted from earlier chapters of this same book. "
        "Don't re-pick a passage that merely restates one of them. If a passage in THIS "
        "chapter builds on or pays off one of them, report that in builds_on."
    )


def _build_request(
    book: Book,
    chapter: Chapter,
    config: Config,
    paragraphs: list[Paragraph] | None = None,
    prior_claims: list[tuple[int, str]] | None = None,
) -> dict:
    """The full set of kwargs for a selection call — shared by the sync
    path (score_chapter) and the batch path (submit_pending), so a prompt
    change can't accidentally diverge between the two. `paragraphs`, when
    given, is the prefiltered subset actually sent to the model.
    `prior_claims`, when given, is streaming context — CLAUDE.md §4b: claims
    already extracted from chapters 1..n-1 of this same book, as a cached
    block, so the selector doesn't re-pick restated content and can
    recognize a payoff for something set up earlier."""
    system = [
        {
            "type": "text",
            "text": _selection_rubric(config),
            "cache_control": {"type": "ephemeral"},
        },
        {"type": "text", "text": CLAIM_RULES, "cache_control": {"type": "ephemeral"}},
    ]
    taste = _taste_md_text()
    if taste:
        system.append(
            {
                "type": "text",
                "text": "Your recorded taste, learned from past review decisions:\n\n" + taste,
                "cache_control": {"type": "ephemeral"},
            }
        )
    if prior_claims:
        system.append(
            {
                "type": "text",
                "text": _book_so_far_block(prior_claims),
                "cache_control": {"type": "ephemeral"},
            }
        )

    return {
        "model": config.models.selector,
        "max_tokens": config.models.max_tokens,
        "system": system,
        "messages": [{"role": "user", "content": _chapter_prompt(book, chapter, paragraphs)}],
        "tools": [RECORD_PASSAGES_TOOL],
        "tool_choice": {"type": "tool", "name": "record_passages"},
    }


# ---------------------------------------------------------------------------
# Prefilter. See CLAUDE.md §5 and §12: a Haiku pass that drops front matter,
# transitions, and recaps before the expensive Sonnet selection pass. Should
# kill ~70% of paragraphs; monitored because underperforming here silently
# doubles cost.
# ---------------------------------------------------------------------------

PREFILTER_TOOL = {
    "name": "classify_paragraphs",
    "description": "Classify each paragraph as worth sending to the expensive selection pass.",
    "input_schema": {
        "type": "object",
        "properties": {
            "paragraphs": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "location": {"type": "integer"},
                        "keep": {
                            "type": "boolean",
                            "description": "true only if this paragraph is a plausible candidate for the final 3-5 selected passages; false for ordinary connective/expository prose",
                        },
                    },
                    "required": ["location", "keep"],
                },
            }
        },
        "required": ["paragraphs"],
    },
}

PREFILTER_RUBRIC = (
    "You are triaging paragraphs from a nonfiction book chapter before an expensive "
    "selection pass that will pick the best 3-5 passages from the WHOLE chapter. Most "
    "paragraphs in any book chapter are connective or expository scaffolding — setting "
    "up an idea, elaborating a point already made, narrating between beats, or restating "
    "something covered earlier — and those should be dropped (keep=false). That is the "
    "default; ordinary prose does not survive.\n\n"
    "Keep (keep=true) only paragraphs that are plausible candidates for the final "
    "selection:\n"
    "- a load-bearing step in the author's argument\n"
    "- a concrete fact, data point, or case that grounds a claim\n"
    "- an idea expressed unusually precisely or memorably\n"
    "- something that overturns or complicates a common assumption\n\n"
    "Aim to drop roughly two out of every three paragraphs. If you are keeping most of "
    "the chapter, you are being too lenient — pure front matter and transitions are the "
    "easy cases, but most ordinary expository prose should also be dropped even though "
    "it isn't literally front matter. When a specific paragraph is genuinely striking, "
    "keep it; when in doubt about an ordinary one, drop it."
)


def _log_metric(config: Config, entry: dict) -> None:
    from datetime import datetime, timezone
    import json as _json
    from pathlib import Path

    path = Path(config.paths.state) / "metrics.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {"ts": datetime.now(timezone.utc).isoformat(), **entry}
    with open(path, "a") as f:
        f.write(_json.dumps(entry) + "\n")


def prefilter_chapter(
    book: Book, chapter: Chapter, *, config: Config | None = None, run_id: str | None = None
) -> list[Paragraph]:
    """One Haiku call classifying every paragraph in the chapter. Returns
    the surviving subset. Disabled entirely by config.selection.prefilter.enabled."""
    config = config or load_config()
    if not config.selection.prefilter.enabled or not chapter.paragraphs:
        return chapter.paragraphs

    # Output scales with paragraph count (~one {location, keep} object each),
    # not with config.models.max_tokens — a long back-matter chapter (e.g.
    # hundreds of endnotes) can otherwise truncate mid-response.
    prefilter_max_tokens = min(8192, max(1024, len(chapter.paragraphs) * 20 + 200))

    result = complete(
        model=config.models.prefilter,
        max_tokens=prefilter_max_tokens,
        system=[{"type": "text", "text": PREFILTER_RUBRIC}],
        messages=[{"role": "user", "content": _chapter_prompt_for_prefilter(book, chapter)}],
        tools=[PREFILTER_TOOL],
        tool_choice={"type": "tool", "name": "classify_paragraphs"},
        run_id=run_id,
        job="prefilter",
        config=config,
    )

    locations = _chapter_locations(book, chapter)
    keep_locations = {
        item["location"] for item in result.get("paragraphs", []) if item.get("keep", True)
    }
    kept = [p for p in chapter.paragraphs if locations[p.para_idx] in keep_locations]

    n_total = len(chapter.paragraphs)
    kill_rate = 1 - (len(kept) / n_total) if n_total else 0.0
    _log_metric(
        config,
        {
            "metric": "prefilter_kill_rate",
            "book_uid": None,
            "chapter": chapter.idx,
            "n_total": n_total,
            "n_kept": len(kept),
            "kill_rate": kill_rate,
        },
    )

    target = config.selection.prefilter.target_kill_rate
    if kill_rate < target - 0.15:
        log.warning(
            "prefilter.kill_rate_low", chapter=chapter.idx, kill_rate=kill_rate, target=target
        )

    return kept


def _chapter_prompt_for_prefilter(book: Book, chapter: Chapter) -> str:
    return (
        f"Book: {book.title} by {book.author}\n"
        f"Chapter: {chapter.title or f'#{chapter.idx}'}\n\n"
        "Each paragraph below is prefixed with its location number in brackets.\n\n"
        f"{_render_chapter_text(book, chapter)}\n\n"
        "Classify every paragraph listed above."
    )


def _passages_from_result(result: dict, chapter: Chapter, config: Config) -> list[Passage]:
    """Verify and build Passages from a raw record_passages tool result.
    Shared by the sync and batch paths — nothing unverified is ever
    returned, regardless of which path produced the raw result."""
    plain_chapter_text = "\n\n".join(p.text for p in chapter.paragraphs)
    version = prompt_version(config)

    raw_items = result.get("passages", []) if isinstance(result, dict) else []
    if not isinstance(raw_items, list):
        log.warning(
            "verify.malformed_result", chapter=chapter.idx, got_type=type(raw_items).__name__
        )
        raw_items = []

    passages = []
    rejected = 0
    for item in raw_items:
        if not isinstance(item, dict):
            log.warning(
                "verify.malformed_item", chapter=chapter.idx, got_type=type(item).__name__
            )
            rejected += 1
            continue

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

        builds_on = item.get("builds_on")
        passages.append(
            Passage(
                text=text,
                claim=claim,
                location=int(item["location"]),
                score=score,
                criterion=item["criterion"],
                prompt_version=version,
                why=item.get("why"),
                builds_on=builds_on if isinstance(builds_on, list) else None,
            )
        )

    if rejected:
        log.info("verify.rejected_count", n=rejected, chapter=chapter.idx)

    passages.sort(key=lambda p: p.score, reverse=True)
    return passages[: config.selection.max_per_chapter]


def _paper_from_result(result: dict, chapter: Chapter, config: Config) -> list[Passage]:
    """A paper yields at most one extracted claim — CLAUDE.md §3b: extract
    the authors' own framing, don't generate one. Still list-shaped (one
    item) so callers don't need a separate paper code path downstream."""
    plain_chapter_text = "\n\n".join(p.text for p in chapter.paragraphs)
    version = prompt_version(config)

    if not isinstance(result, dict) or not result.get("claim"):
        return []

    claim = result["claim"]
    ok, reason = verify_claim(claim, config)
    if not ok:
        log.warning("verify.rejected_paper_claim", reason=reason, claim=claim)
        return []

    location = int(result.get("location", 0))
    passage_text = _paragraph_text_at_location(chapter, location)
    if passage_text is None or not verify_passage(passage_text, plain_chapter_text):
        log.warning("verify.rejected_paper_passage", chapter=chapter.idx, location=location)
        return []

    return [
        Passage(
            text=passage_text,
            location=location,
            score=1.0,
            prompt_version=version,
            claim=claim,
            design=result.get("design"),
            n=result.get("n"),
            effect=result.get("effect"),
            replication=result.get("replication"),
            doi=result.get("doi"),
        )
    ]


def _paragraph_text_at_location(chapter: Chapter, location: int) -> str | None:
    for p in chapter.paragraphs:
        if p.para_idx == location:
            return p.text
    return None


def score_paper_chapter(
    book: Book, chapter: Chapter, *, config: Config | None = None, run_id: str | None = None
) -> list[Passage]:
    config = config or load_config()
    if not chapter.paragraphs:
        return []
    profile = load_profile("paper")
    result = complete(
        model=config.models.selector,
        max_tokens=config.models.max_tokens,
        system=[{"type": "text", "text": profile.get("prompt") or PAPER_RUBRIC}],
        messages=[{"role": "user", "content": _chapter_prompt_for_prefilter(book, chapter)}],
        tools=[PAPER_TOOL],
        tool_choice={"type": "tool", "name": "extract_paper_claim"},
        run_id=run_id,
        job="distill_paper",
        config=config,
    )
    return _paper_from_result(result, chapter, config)


def _fiction_passages_from_result(result: dict, chapter: Chapter, config: Config) -> list[Passage]:
    plain_chapter_text = "\n\n".join(p.text for p in chapter.paragraphs)
    version = prompt_version(config)

    raw_items = result.get("passages", []) if isinstance(result, dict) else []
    if not isinstance(raw_items, list):
        raw_items = []

    passages = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        score = float(item.get("score", 0))
        if score < config.selection.score_floor:
            continue
        text = item.get("text", "")
        if not verify_passage(text, plain_chapter_text):
            log.warning(
                "verify.rejected_passage",
                reason="not a verbatim substring of the chapter",
                chapter=chapter.idx,
                text=text[:120],
            )
            continue
        kind = item.get("kind")
        if kind not in FICTION_CRITERIA:
            continue
        passages.append(
            Passage(
                text=text,
                location=int(item.get("location", 0)),
                score=score,
                prompt_version=version,
                note=item.get("note"),
                kind=kind,
            )
        )

    passages.sort(key=lambda p: p.score, reverse=True)
    return passages[: config.selection.max_per_chapter]


def score_fiction_chapter(
    book: Book, chapter: Chapter, *, config: Config | None = None, run_id: str | None = None
) -> list[Passage]:
    config = config or load_config()
    if not chapter.paragraphs:
        return []
    result = complete(
        model=config.models.selector,
        max_tokens=config.models.max_tokens,
        system=[{"type": "text", "text": _fiction_rubric(config)}],
        messages=[{"role": "user", "content": _chapter_prompt_for_prefilter(book, chapter)}],
        tools=[FICTION_TOOL],
        tool_choice={"type": "tool", "name": "record_fiction_passages"},
        run_id=run_id,
        job="distill_fiction",
        config=config,
    )
    return _fiction_passages_from_result(result, chapter, config)


def score_chapter(
    book: Book,
    chapter: Chapter,
    *,
    config: Config | None = None,
    run_id: str | None = None,
    prior_claims: list[tuple[int, str]] | None = None,
    doc_type: str = "book",
) -> list[Passage]:
    config = config or load_config()

    if chapter.section_kind == "lit_review":
        # CLAUDE.md §3b: the literature review is other people's work —
        # extracting claims from it produces secondhand assertions
        # attributed to the thesis author. Skip it entirely, for every
        # profile, not just thesis.
        return []

    if doc_type == "fiction":
        return score_fiction_chapter(book, chapter, config=config, run_id=run_id)
    if doc_type == "paper":
        return score_paper_chapter(book, chapter, config=config, run_id=run_id)

    paragraphs = prefilter_chapter(book, chapter, config=config, run_id=run_id)
    if not paragraphs:
        # Nothing survived the prefilter — an empty chapter prompt produces
        # a degenerate (non-schema) response rather than a clean empty
        # array, and there's nothing to select from anyway.
        return []
    result = complete(
        **_build_request(book, chapter, config, paragraphs, prior_claims),
        run_id=run_id,
        job="distill",
        config=config,
    )
    return _passages_from_result(result, chapter, config)


# ---------------------------------------------------------------------------
# Batch orchestration. See CLAUDE.md §9b and PROMPTS.md P11: `submit` and
# `collect` are separate jobs precisely so a crash between them is
# recoverable, and collect must be safe to run at any time.
# ---------------------------------------------------------------------------


# The Batch API caps custom_id at 64 chars; a full sha256 book_uid is
# already 64 on its own, leaving no room for ":{chapter_idx}". Truncate to
# 16 hex chars (64 bits) for the wire id only — negligible collision risk
# at personal-library scale, same truncation already used for
# highlight_url. The full book_uid remains the real identity everywhere
# else; this is recovered via a prefix lookup at collect time.
_CUSTOM_ID_UID_LEN = 16


def _custom_id(book_uid: str, chapter_idx: int) -> str:
    # Batch API custom_id must match ^[a-zA-Z0-9_-]{1,64}$ — no colons.
    return f"{book_uid[:_CUSTOM_ID_UID_LEN]}_{chapter_idx}"


def _resolve_book_uid(conn, uid_prefix: str) -> str:
    row = conn.execute(
        "SELECT book_uid FROM books WHERE book_uid LIKE ? LIMIT 1", (uid_prefix + "%",)
    ).fetchone()
    if row is None:
        raise ValueError(f"no book found for uid prefix {uid_prefix!r}")
    return row["book_uid"]


def ensure_chapters_registered(conn, book_row) -> None:
    """Parse a ready book and insert one pending chapters row per chapter,
    if it hasn't been chunked before. Idempotent — a book is only ever
    chunked once."""
    existing = conn.execute(
        "SELECT COUNT(*) AS n FROM chapters WHERE book_uid = ?", (book_row["book_uid"],)
    ).fetchone()["n"]
    if existing:
        return

    book = parse(book_row["path"])

    doc_type = book_row["doc_type"]
    if not doc_type:
        from distiller.chunk import raw_text_sample

        detection = detect_type(book_row["path"], raw_text_sample(book_row["path"]))
        doc_type = detection.doc_type

    conn.execute("BEGIN")
    try:
        for chapter in book.chapters:
            # lit_review is skipped entirely, at chunk time, for every
            # profile — CLAUDE.md §3b: extracting from it produces
            # secondhand assertions attributed to the wrong author.
            state = "skipped" if chapter.section_kind == "lit_review" else "pending"
            conn.execute(
                "INSERT INTO chapters (book_uid, idx, title, section_kind, n_paragraphs, state) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    book_row["book_uid"],
                    chapter.idx,
                    chapter.title,
                    chapter.section_kind,
                    len(chapter.paragraphs),
                    state,
                ),
            )
        conn.execute(
            "UPDATE books SET n_chapters = ?, doc_type = ?, evidence_tier = ? WHERE book_uid = ?",
            (len(book.chapters), doc_type, evidence_tier_for(doc_type), book_row["book_uid"]),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _chunked(seq: list, size: int) -> list[list]:
    return [seq[i : i + size] for i in range(0, len(seq), size)]


def _build_request_for_doc_type(
    book: Book, chapter: Chapter, config: Config, paragraphs: list[Paragraph] | None, doc_type: str
) -> dict:
    """Batch-path counterpart to score_chapter's sync dispatch — same three
    tools, same rubrics, so a prompt change can't diverge between the sync
    and batch paths for any profile."""
    if doc_type == "fiction":
        return {
            "model": config.models.selector,
            "max_tokens": config.models.max_tokens,
            "system": [{"type": "text", "text": _fiction_rubric(config)}],
            "messages": [{"role": "user", "content": _chapter_prompt_for_prefilter(book, chapter)}],
            "tools": [FICTION_TOOL],
            "tool_choice": {"type": "tool", "name": "record_fiction_passages"},
        }
    if doc_type == "paper":
        profile = load_profile("paper")
        return {
            "model": config.models.selector,
            "max_tokens": config.models.max_tokens,
            "system": [{"type": "text", "text": profile.get("prompt") or PAPER_RUBRIC}],
            "messages": [{"role": "user", "content": _chapter_prompt_for_prefilter(book, chapter)}],
            "tools": [PAPER_TOOL],
            "tool_choice": {"type": "tool", "name": "extract_paper_claim"},
        }
    return _build_request(book, chapter, config, paragraphs)


def submit_pending(
    conn, *, config: Config | None = None, limit: int | None = None
) -> list[str]:
    """Register chapters for every ready book, then submit up to `limit`
    pending chapters, chunked at config.batch.chunk_size requests per
    batch (CLAUDE.md §9b: smaller batches complete faster, fail smaller).
    Enforces budget.max_books_per_run and budget.max_chapters_per_book — a
    200-book dump doesn't become one enormous run, and a malformed EPUB
    parsed as 4,000 chapters can't consume the whole budget alone. Returns
    the list of batch_ids submitted — empty if nothing was pending.
    """
    config = config or load_config()

    ready_books = conn.execute(
        "SELECT * FROM books WHERE state = 'ready' AND path IS NOT NULL "
        "ORDER BY discovered_at LIMIT ?",
        (config.budget.max_books_per_run,),
    ).fetchall()

    def _mark_parse_failed(book_uid: str, error: Exception) -> None:
        # One book's file going missing/moved/corrupt must never take down
        # submission for every OTHER ready book — same discipline as
        # collect_pending's per-book isolation. CLAUDE.md §9b: state =
        # parse_failed, report, never silently swallow it.
        conn.execute(
            "UPDATE books SET state = 'parse_failed', error = ? WHERE book_uid = ?",
            (str(error), book_uid),
        )
        conn.commit()
        log.warning("distill.submit_parse_failed", book_uid=book_uid, error=str(error))

    still_ready = []
    for b in ready_books:
        try:
            ensure_chapters_registered(conn, b)
            still_ready.append(b)
        except (OSError, NeedsOcrError) as e:
            _mark_parse_failed(b["book_uid"], e)

    book_cache: dict[str, Book] = {}
    chapter_rows = []  # (uid, idx, params)
    for b in still_ready:
        uid = b["book_uid"]
        try:
            book_cache[uid] = parse(b["path"])
        except (OSError, NeedsOcrError) as e:
            _mark_parse_failed(uid, e)
            continue
        book = book_cache[uid]
        pending = conn.execute(
            "SELECT * FROM chapters WHERE book_uid = ? AND state = 'pending' "
            "ORDER BY idx LIMIT ?",
            (uid, config.budget.max_chapters_per_book),
        ).fetchall()
        doc_type = b["doc_type"] or "book"
        for row in pending:
            chapter = book.chapters[row["idx"]]

            if doc_type in ("fiction", "paper"):
                # Papers and fiction score the whole chapter in one call —
                # no nonfiction-tuned prefilter (its argument/evidence
                # criteria don't apply to either profile).
                paragraphs = chapter.paragraphs
            else:
                paragraphs = prefilter_chapter(book, chapter, config=config)

            if not paragraphs:
                # Nothing survived the prefilter — skip the selector call
                # entirely (an empty prompt produces a degenerate response)
                # and record it as scored-with-nothing directly.
                conn.execute(
                    "UPDATE chapters SET state = 'scored', scored_at = datetime('now') "
                    "WHERE book_uid = ? AND idx = ?",
                    (uid, row["idx"]),
                )
                conn.commit()
                continue
            chapter_rows.append(
                (uid, row["idx"], _build_request_for_doc_type(book, chapter, config, paragraphs, doc_type))
            )
            if limit is not None and len(chapter_rows) >= limit:
                break
        if limit is not None and len(chapter_rows) >= limit:
            break

    if not chapter_rows:
        return []

    batch_ids = []
    for chunk in _chunked(chapter_rows, config.batch.chunk_size):
        items = [(_custom_id(uid, idx), params) for uid, idx, params in chunk]
        batch_id = submit(conn, "select", items, config=config)

        conn.execute("BEGIN")
        try:
            for uid, idx, _params in chunk:
                conn.execute(
                    "UPDATE chapters SET batch_id = ?, state = 'submitted' WHERE book_uid = ? AND idx = ?",
                    (batch_id, uid, idx),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

        batch_ids.append(batch_id)

    return batch_ids


def _book_doc_type_and_tier(conn, book_uid: str) -> tuple[str | None, str | None]:
    row = conn.execute(
        "SELECT doc_type, evidence_tier FROM books WHERE book_uid = ?", (book_uid,)
    ).fetchone()
    return (row["doc_type"], row["evidence_tier"]) if row else (None, None)


def _persist_paper_metadata(conn, claim_id: str, passage: Passage) -> None:
    if all(v is None for v in (passage.design, passage.n, passage.effect, passage.replication, passage.doi)):
        return
    conn.execute("BEGIN")
    try:
        conn.execute(
            """
            INSERT INTO papers (claim_id, design, n, effect, replication, doi)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(claim_id) DO UPDATE SET
                design = excluded.design, n = excluded.n, effect = excluded.effect,
                replication = excluded.replication, doi = excluded.doi
            """,
            (claim_id, passage.design, passage.n, passage.effect, passage.replication, passage.doi),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _persist_fiction_passage(conn, book_uid: str, chapter_idx: int, passage: Passage, config: Config) -> str:
    """Fiction passages are `kind='passage'` nodes, not claims — CLAUDE.md
    §3b: they never enter the evidence graph, so this deliberately never
    calls upsert_claim. Fields specific to fiction (note, kind) live in
    fiction_passages, mirroring how `papers` extends `claims`."""
    from distiller.nodes import register_node

    node_id = register_node(
        conn,
        passage.text,
        kind="passage",
        origin="distiller",
        source_ref=f"{book_uid}:{chapter_idx}:{passage.location}",
        doc_type="fiction",
        evidence_tier="fiction",
        config=config,
    )
    already = conn.execute(
        "SELECT 1 FROM fiction_passages WHERE node_id = ?", (node_id,)
    ).fetchone()
    if already is None:
        conn.execute("BEGIN")
        try:
            conn.execute(
                "INSERT INTO fiction_passages (node_id, book_uid, chapter_idx, location, note, kind, score, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))",
                (node_id, book_uid, chapter_idx, passage.location, passage.note, passage.kind, passage.score),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return node_id


def _persist_batch_passage(
    conn, book_uid: str, chapter_idx: int, passage: Passage, config: Config
) -> None:
    if passage.claim is None:
        # No claim means this is a fiction passage (note+kind instead) —
        # every other profile always sets claim, even papers (extracted
        # rather than generated, but still a claim).
        _persist_fiction_passage(conn, book_uid, chapter_idx, passage, config)
        return

    from distiller.claims import upsert_claim

    highlight_url = f"distiller://{book_uid}/{hashlib.sha256(passage.text.encode()).hexdigest()[:16]}"

    doc_type, evidence_tier = _book_doc_type_and_tier(conn, book_uid)

    # Register the claim as a node before persisting the passage row, so a
    # near-duplicate claim merges as additional evidence rather than
    # becoming a second note (CLAUDE.md §3).
    claim_id = upsert_claim(
        conn,
        passage.claim,
        origin="distiller",
        source_ref=f"{book_uid}:{chapter_idx}:{passage.location}",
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
                highlight_url,
                book_uid,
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


def collect_pending(conn, *, config: Config | None = None) -> list[dict]:
    """Collect every submitted batch that's ready. Safe to call at any
    time, including when nothing is pending, and safe to call twice: a
    batch already marked 'collected' is skipped, and passage persistence
    is an upsert keyed on highlight_url either way."""
    config = config or load_config()
    submitted = conn.execute(
        "SELECT batch_id FROM batches WHERE status = 'submitted'"
    ).fetchall()

    reports = []
    book_cache: dict[str, Book] = {}
    doc_type_cache: dict[str, str] = {}

    for row in submitted:
        batch_id = row["batch_id"]
        raw = collect_raw(batch_id, config=config)
        if raw["status"] != "ended":
            reports.append({"batch_id": batch_id, "status": raw["status"]})
            continue

        counts = {"succeeded": 0, "errored": 0, "canceled": 0, "expired": 0}
        for result in raw["results"]:
            uid_prefix, idx_str = result.custom_id.rsplit("_", 1)
            uid = _resolve_book_uid(conn, uid_prefix)
            chapter_idx = int(idx_str)
            counts[result.result_type] = counts.get(result.result_type, 0) + 1

            if result.result_type == "succeeded":
                if uid not in book_cache:
                    book_row = conn.execute(
                        "SELECT * FROM books WHERE book_uid = ?", (uid,)
                    ).fetchone()
                    try:
                        book_cache[uid] = parse(book_row["path"])
                        doc_type_cache[uid] = book_row["doc_type"] or "book"
                    except (OSError, NeedsOcrError) as e:
                        # One book's file going missing/corrupt (moved,
                        # deleted from a staging dir, drive unmounted) must
                        # never take down collection for every OTHER book
                        # in the same batch — CLAUDE.md §9b: state =
                        # parse_failed, report, never silently swallow it.
                        book_cache[uid] = None
                        conn.execute(
                            "UPDATE books SET state = 'parse_failed', error = ? WHERE book_uid = ?",
                            (str(e), uid),
                        )
                        conn.commit()
                        log.warning("distill.collect_parse_failed", book_uid=uid, error=str(e))

                book = book_cache[uid]
                if book is None:
                    # Anthropic's call succeeded; our local parse of the
                    # source file didn't. Reclassify so counts stay
                    # accurate rather than double-counting this result.
                    counts["succeeded"] -= 1
                    counts["errored"] = counts.get("errored", 0) + 1
                    conn.execute(
                        "UPDATE chapters SET state = 'failed' WHERE book_uid = ? AND idx = ?",
                        (uid, chapter_idx),
                    )
                    conn.commit()
                    continue

                doc_type = doc_type_cache[uid]
                chapter = book.chapters[chapter_idx]
                if doc_type == "fiction":
                    passages = _fiction_passages_from_result(result.tool_input, chapter, config)
                elif doc_type == "paper":
                    passages = _paper_from_result(result.tool_input, chapter, config)
                else:
                    passages = _passages_from_result(result.tool_input, chapter, config)

                # Each call below manages its own transaction (upsert_claim
                # and the passages insert both do), so this loop can't wrap
                # them in one outer BEGIN — SQLite has no nested transactions.
                for p in passages:
                    _persist_batch_passage(conn, uid, chapter_idx, p, config)

                conn.execute("BEGIN")
                try:
                    conn.execute(
                        "UPDATE chapters SET state = 'scored', scored_at = datetime('now') "
                        "WHERE book_uid = ? AND idx = ?",
                        (uid, chapter_idx),
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise

            elif result.result_type == "expired":
                # Re-queued, not lost — CLAUDE.md §9b.
                conn.execute(
                    "UPDATE chapters SET state = 'pending', batch_id = NULL "
                    "WHERE book_uid = ? AND idx = ?",
                    (uid, chapter_idx),
                )
                conn.commit()
            else:  # errored | canceled
                conn.execute(
                    "UPDATE chapters SET state = 'failed' WHERE book_uid = ? AND idx = ?",
                    (uid, chapter_idx),
                )
                conn.commit()

        conn.execute(
            "UPDATE batches SET status = 'collected', collected_at = datetime('now'), "
            "n_succeeded = ?, n_errored = ?, n_expired = ? WHERE batch_id = ?",
            (counts["succeeded"], counts["errored"] + counts["canceled"], counts["expired"], batch_id),
        )
        conn.commit()

        reports.append({"batch_id": batch_id, "status": "collected", **counts})
        log.info("distill.batch_collected", batch_id=batch_id, **counts)

    return reports


# ---------------------------------------------------------------------------
# Dry-run estimate. See CLAUDE.md §12: zero API calls, local tokenizer over
# already-chunked text — "I'm afraid of waste" becomes a number to look at
# before committing, not a guess from the console dashboard a month later.
# ---------------------------------------------------------------------------

_CHARS_PER_TOKEN = 4  # standard rough approximation; the estimate only needs to land within ~25%
_SELECTOR_SYSTEM_OVERHEAD_TOKENS = 600  # rubric + claim rules, roughly fixed per call
_PREFILTER_SYSTEM_OVERHEAD_TOKENS = 150


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // _CHARS_PER_TOKEN)


def dry_run_estimate(conn, *, config: Config | None = None, limit: int | None = None) -> dict:
    """Walk ready books' pending chapters and estimate cost without calling
    any model — same budget.max_books_per_run / max_chapters_per_book caps
    submit_pending will actually apply, so the estimate matches the run.
    `limit`, when given, mirrors submit_pending's --limit for an
    apples-to-apples estimate-vs-actual comparison."""
    config = config or load_config()

    ready_books = conn.execute(
        "SELECT * FROM books WHERE state = 'ready' AND path IS NOT NULL "
        "ORDER BY discovered_at LIMIT ?",
        (config.budget.max_books_per_run,),
    ).fetchall()

    n_books = 0
    n_chapters = 0
    prefilter_tokens = 0
    selection_input_tokens = 0
    selection_output_tokens = 0

    prefilter_on = config.selection.prefilter.enabled
    survive_frac = 1 - config.selection.prefilter.target_kill_rate

    for b in ready_books:
        if limit is not None and n_chapters >= limit:
            break
        uid = b["book_uid"]
        ensure_chapters_registered(conn, b)
        pending = conn.execute(
            "SELECT * FROM chapters WHERE book_uid = ? AND state = 'pending' "
            "ORDER BY idx LIMIT ?",
            (uid, config.budget.max_chapters_per_book),
        ).fetchall()
        if not pending:
            continue

        n_books += 1
        book = parse(b["path"])
        for row in pending:
            if limit is not None and n_chapters >= limit:
                break
            n_chapters += 1
            chapter = book.chapters[row["idx"]]
            chapter_tok = estimate_tokens("\n\n".join(p.text for p in chapter.paragraphs))

            if prefilter_on:
                prefilter_tokens += chapter_tok + _PREFILTER_SYSTEM_OVERHEAD_TOKENS
                selection_input = int(chapter_tok * survive_frac)
            else:
                selection_input = chapter_tok

            selection_input_tokens += selection_input + _SELECTOR_SYSTEM_OVERHEAD_TOKENS
            # output is small and roughly proportional to how much survives selection
            selection_output_tokens += max(20, int(selection_input * 0.05))

    batch = config.batch.enabled
    prefilter_price = PRICES[config.models.prefilter]
    selector_price = PRICES[config.models.selector]
    pf_in = prefilter_price["batch_input" if batch else "input"]
    pf_out = prefilter_price["batch_output" if batch else "output"]
    sel_in = selector_price["batch_input" if batch else "input"]
    sel_out = selector_price["batch_output" if batch else "output"]

    prefilter_output_tokens = int(prefilter_tokens * 0.05)  # a few tokens per paragraph classified

    estimated_usd = (
        prefilter_tokens * pf_in
        + prefilter_output_tokens * pf_out
        + selection_input_tokens * sel_in
        + selection_output_tokens * sel_out
    ) / 1_000_000

    return {
        "n_books": n_books,
        "n_chapters": n_chapters,
        "prefilter_tokens": prefilter_tokens,
        "selection_tokens": selection_input_tokens + selection_output_tokens,
        "estimated_usd": estimated_usd,
        "daily_cap": config.budget.daily_usd_cap,
    }
