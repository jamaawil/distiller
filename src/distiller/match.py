"""Fuzzy matching between Drive filenames and Readwise registry titles.
See CLAUDE.md §1 — a silent mismatch poisons every cite key and claim
downstream, so this stays simple and its failures go to unmatched.yaml
rather than guessing.
"""

from __future__ import annotations

import re

from rapidfuzz import fuzz

_PUNCT_RE = re.compile(r"[^a-z0-9\s]")


def normalize(title: str) -> str:
    """lowercase, strip punctuation, drop subtitle after ':'."""
    main = title.split(":")[0].lower()
    return _PUNCT_RE.sub("", main).strip()


def match_score(a: str, b: str) -> float:
    """0-100 similarity between two normalized titles."""
    return fuzz.ratio(normalize(a), normalize(b))
