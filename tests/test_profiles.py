"""detect_type heuristics for PROMPTS.md P25. See CLAUDE.md §3b.

Each sample is built to isolate the structural signal that should decide
it — a real DOI, a real Abstract/Methods/Results trio, a real chapter count
plus literature-review heading, real dialogue density — so a failing test
points at exactly which heuristic broke, not "detection is wrong somehow."
"""

from distiller.profiles import _heuristic_scores, detect_type, evidence_tier_for, load_profile

PAPER_TEXT = """
Attention and Cortical Remapping in Adult Mammals

Abstract
We report that focused attention, not passive exposure, drives measurable
cortical remapping in adult rats. Forty-eight subjects were assigned to
attention or passive-exposure conditions.

Methods
Subjects (n=48) underwent six weeks of training. Cortical maps were
recorded via microelectrode arrays before and after training.

Results
The attention group showed significantly greater remapping (d = 0.61,
95% CI [0.32, 0.90]) than the passive-exposure group.

Discussion
These results support the hypothesis that attention gates plasticity.

doi: 10.1234/neuro.2024.0091

References
Merzenich, M. et al. (1996). Cortical plasticity.
""".strip()


def _repeat_paragraph(n: int, text: str) -> str:
    return "\n\n".join(f"{text} Restated variant number {i} of this same idea for length." for i in range(n))


THESIS_TEXT = (
    "Chapter 1: Introduction\n\n"
    + _repeat_paragraph(100, "This dissertation argues that distributed cognition reshapes memory research.")
    + "\n\nChapter 2: Literature Review\n\n"
    + _repeat_paragraph(1100, "Prior work on distributed cognition has examined many related questions.")
    + "\n\nChapter 3: Method\n\n"
    + _repeat_paragraph(500, "This study employed a mixed-methods design across three field sites.")
    + "\n\nChapter 4: Findings\n\n"
    + _repeat_paragraph(500, "Field observations reveal that memory work is distributed across artifacts.")
)
assert len(THESIS_TEXT.split()) >= 40000, "fixture must clear the 40k-word thesis heuristic threshold"

FICTION_TEXT = """
The rain hadn't stopped in three days, and Marisol was tired of it.

"You said it would clear by Tuesday," she said, not looking up.

"I said it might," Devon answered. "There's a difference."

"There's a difference between a lot of things and none of them matter
right now." She pulled her coat tighter and stepped into the street,
where the gutters ran brown with runoff and a dog barked twice, then
stopped.

"Where are you going?" he called after her.

"Anywhere that isn't here," she said, and didn't turn around.
""".strip()

BOOK_TEXT = """
Consider what happened in 1924, when the United States closed a
fifteen-point IQ gap with a single, cheap intervention: adding iodine to
salt. The government didn't set out to raise national intelligence — that
was a side effect of a program aimed at goiter, a nutritional deficiency
disease. Nearly a hundred years later, we have learned the same lesson
about lead, and we are still failing to act on it at scale.
""".strip()


def test_detect_paper_from_doi_and_structure():
    result = detect_type("paper.pdf", PAPER_TEXT)
    assert result.doc_type == "paper"
    assert result.method == "heuristic"
    assert "doi" in result.signals


def test_detect_thesis_from_chapters_and_lit_review():
    result = detect_type("thesis.pdf", THESIS_TEXT)
    assert result.doc_type == "thesis"
    assert result.method == "heuristic"
    assert "literature-review-heading" in result.signals


def test_detect_fiction_from_dialogue_density():
    result = detect_type("novel.epub", FICTION_TEXT)
    assert result.doc_type == "fiction"
    assert result.method == "heuristic"


def test_detect_book_is_the_default_prior():
    result = detect_type("book.epub", BOOK_TEXT)
    assert result.doc_type == "book"


def test_heuristic_scores_paper_beats_book_decisively():
    scores, _signals = _heuristic_scores(PAPER_TEXT)
    assert scores["paper"] - scores["book"] >= 2


def test_evidence_tier_mapping_matches_config_attribute_names():
    # These must match EvidenceTiersConfig's field names exactly — link.py's
    # corroboration_weight does getattr(config.evidence_tiers, tier).
    assert evidence_tier_for("book") == "trade"
    assert evidence_tier_for("paper") == "primary_study"
    assert evidence_tier_for("thesis") == "scholarship"
    assert evidence_tier_for("fiction") == "fiction"


def test_load_profile_returns_expected_target_folders():
    assert load_profile("book")["target_folder"] == "01-Claims"
    assert load_profile("paper")["target_folder"] == "01-Claims"
    assert load_profile("thesis")["target_folder"] == "01-Claims"
    assert load_profile("fiction")["target_folder"] == "04-Passages"


def test_load_profile_falls_back_to_book_for_unknown_type():
    assert load_profile("nonsense")["doc_type"] == "book"
