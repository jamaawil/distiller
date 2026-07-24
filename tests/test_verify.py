"""Deliberate failures for verify.py. See PROMPTS.md P7.

Each rejection case is chosen to isolate exactly one failure reason — e.g.
the noun-phrase claim is sized within the word-count bounds so the verb
check, not the length check, is what actually fires.
"""

from distiller.config import load as load_config
from distiller.verify import verify_claim, verify_passage

CONFIG = load_config()


def test_verify_passage_accepts_exact_substring():
    chapter = "The quick brown fox jumps over the lazy dog."
    assert verify_passage("brown fox jumps over the lazy dog", chapter)


def test_verify_passage_normalizes_whitespace_only():
    chapter = "Line one.\nLine   two   continues here."
    assert verify_passage("Line one. Line two continues here.", chapter)


def test_verify_passage_rejects_paraphrase():
    chapter = "Adult brains rewire themselves in response to sustained, focused attention."
    paraphrase = "Adult brains change themselves due to sustained attention."
    assert not verify_passage(paraphrase, chapter)


def test_verify_claim_accepts_good_claim():
    ok, reason = verify_claim("Adult brains rewire in response to focused attention", CONFIG)
    assert ok
    assert reason is None


def test_verify_claim_rejects_noun_phrase():
    # 8 words — within bounds, so this isolates the missing-verb check.
    claim = "A comprehensive history of jazz in New Orleans"
    ok, reason = verify_claim(claim, CONFIG)
    assert not ok
    assert "verb" in reason


def test_verify_claim_rejects_18_words():
    claim = " ".join(["repetition"] * 18)
    ok, reason = verify_claim(claim, CONFIG)
    assert not ok
    assert "too long" in reason


def test_verify_claim_rejects_the_author():
    claim = "The author argues that attention drives lasting brain change"
    ok, reason = verify_claim(claim, CONFIG)
    assert not ok
    assert "forbidden substring" in reason


def test_verify_claim_rejects_colon():
    claim = "Attention drives brain change: a new theory of learning"
    ok, reason = verify_claim(claim, CONFIG)
    assert not ok
    assert "unsafe character" in reason
