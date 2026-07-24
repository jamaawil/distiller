"""Passage and claim verification. See CLAUDE.md §3, §9b (failure modes),
and PROMPTS.md P7.

verify_passage is absolute: a literal substring after whitespace
normalization ONLY, never fuzzy. A paraphrase that reaches the vault is a
corrupted quote you'll cite as exact for years. verify_claim enforces the
claim rules from CLAUDE.md §3 — a declarative proposition, not a topic or a
description of the passage.
"""

from __future__ import annotations

import re

from distiller.config import Config
from distiller.config import load as load_config

_WS_RE = re.compile(r"\s+")


def _normalize_whitespace(s: str) -> str:
    return _WS_RE.sub(" ", s).strip()


def verify_passage(text: str, chapter_text: str) -> bool:
    """text must be a literal substring of chapter_text after normalizing
    whitespace only — no fuzzy matching, ever."""
    return _normalize_whitespace(text) in _normalize_whitespace(chapter_text)


_AUX_VERBS = {
    "is", "are", "was", "were", "be", "been", "being",
    "has", "have", "had",
    "does", "do", "did",
    "can", "could", "will", "would", "shall", "should", "may", "might", "must",
}  # fmt: skip

_IRREGULAR_VERBS = {
    "led", "rose", "fell", "grew", "drove", "wrote", "spoke", "broke", "chose",
    "froze", "gave", "took", "made", "held", "ran", "ate", "saw", "went",
    "came", "sang", "began", "drank", "swam", "threw", "blew", "drew", "flew",
    "forgot", "forgave", "hid", "knew", "laid", "lay", "lit", "lost", "meant",
    "met", "paid", "read", "rode", "rang", "sat", "shone", "shook", "shot",
    "sold", "sought", "spent", "stood", "stole", "stuck", "struck", "swore",
    "taught", "tore", "told", "understood", "woke", "wore", "won",
}  # fmt: skip

# Common claim-writing verb lemmas (base and 3rd-person forms). Deliberately
# a whitelist rather than a generic -s/-ing suffix rule: those catch far too
# many plural nouns and gerund-nouns to be a useful signal on their own.
_VERB_LEMMAS = {
    "cause", "causes", "drive", "drives", "require", "requires", "need",
    "needs", "produce", "produces", "increase", "increases", "decrease",
    "decreases", "reduce", "reduces", "prevent", "prevents", "enable",
    "enables", "depend", "depends", "lead", "leads", "result", "results",
    "show", "shows", "reveal", "reveals", "demonstrate", "demonstrates",
    "suggest", "suggests", "indicate", "indicates", "correlate",
    "correlates", "predict", "predicts", "change", "changes", "rewire",
    "rewires", "close", "closes", "support", "supports", "contradict",
    "contradicts", "explain", "explains", "determine", "determines", "make",
    "makes", "give", "gives", "take", "takes", "form", "forms", "become",
    "becomes", "remain", "remains", "stay", "stays", "rise", "rises",
    "fall", "falls", "grow", "grows", "shrink", "shrinks", "triple",
    "triples", "double", "doubles", "affect", "affects", "influence",
    "influences", "shape", "shapes", "trigger", "triggers", "generate",
    "generates", "create", "creates", "erode", "erodes", "strengthen",
    "strengthens", "weaken", "weakens", "improve", "improves", "worsen",
    "worsens", "block", "blocks", "allow", "allows", "restrict", "restricts",
    "expand", "expands", "shift", "shifts", "transform", "transforms",
    "sustain", "sustains", "protect", "protects", "harm", "harms",
    "benefit", "benefits", "achieve", "achieves", "fail", "fails",
    "succeed", "succeeds", "continue", "continues", "persist", "persists",
    "vary", "varies", "differ", "differs", "exceed", "exceeds", "outweigh",
    "outweighs", "confirm", "confirms", "refute", "refutes", "prove",
    "proves", "establish", "establishes", "link", "links", "connect",
    "connects", "relate", "relates", "distinguish", "distinguishes",
    "emerge", "emerges", "arise", "arises", "stem", "stems", "evolve",
    "evolves", "adapt", "adapts", "respond", "responds", "resist",
    "resists", "comply", "complies", "violate", "violates", "injure",
    "injures", "insist", "insists", "deny", "denies", "soar", "soars",
    "skyrocket", "skyrockets", "occur", "occurs", "coincide", "coincides",
    "frame", "frames", "hold", "holds", "argue", "argues", "claim",
    "claims", "mean", "means", "imply", "implies", "illustrate",
    "illustrates", "capture", "captures", "reflect", "reflects",
    "undermine", "undermines", "threaten", "threatens", "complicate",
    "complicates", "qualify", "qualifies", "exemplify", "exemplifies",
    "instantiate", "instantiates", "conflate", "conflates", "obscure",
    "obscures", "mask", "masks", "conceal", "conceals", "expose", "exposes",
    "attribute", "attributes", "misrepresent", "misrepresents", "reinforce",
    "reinforces", "perpetuate", "perpetuates", "normalize", "normalizes",
    "rationalize", "rationalizes", "justify", "justifies", "downplay",
    "downplays", "overstate", "overstates", "understate", "understates",
    "exaggerate", "exaggerates", "minimize", "minimizes", "compound",
    "compounds", "amplify", "amplifies", "exacerbate", "exacerbates",
    "mitigate", "mitigates", "counteract", "counteracts", "offset",
    "offsets", "outpace", "outpaces",
}  # fmt: skip

_PAST_TENSE_RE = re.compile(r"^[a-z]{3,}ed$")  # -ed is a reasonably safe verb signal


def _has_finite_verb(claim: str) -> bool:
    words = re.findall(r"[a-zA-Z']+", claim.lower())
    return any(
        w in _AUX_VERBS or w in _IRREGULAR_VERBS or w in _VERB_LEMMAS or _PAST_TENSE_RE.match(w)
        for w in words
    )


def verify_claim(claim: str, config: Config | None = None) -> tuple[bool, str | None]:
    """Returns (ok, reason). reason is None when ok is True."""
    config = config or load_config()

    word_count = len(claim.split())
    if word_count < config.claim.min_words:
        return False, f"too short: {word_count} words (min {config.claim.min_words})"
    if word_count > config.claim.max_words:
        return False, f"too long: {word_count} words (max {config.claim.max_words})"

    if not _has_finite_verb(claim):
        return False, "no finite verb — reads as a noun phrase or topic label"

    lowered = claim.lower()
    for forbidden in config.claim.forbidden_substrings:
        if forbidden in lowered:
            return False, f"contains forbidden substring: {forbidden!r}"

    for ch in config.claim.strip_chars:
        if ch in claim:
            return False, f"contains filesystem-unsafe character: {ch!r}"

    return True, None
