"""Load config.yaml into a frozen, attribute-accessible Config.

Every tunable lives in config.yaml; nothing here hardcodes a constant that
belongs there. A required key that's missing fails loudly, naming the exact
dotted key, at load time rather than three modules downstream.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import yaml

DEFAULT_CONFIG_PATH = "config.yaml"


class ConfigError(Exception):
    """Raised when config.yaml is missing a required key."""


def _get(raw: dict, dotted_key: str):
    """Fetch a nested key by dotted path, failing loudly with that exact path."""
    node = raw
    parts = dotted_key.split(".")
    for i, part in enumerate(parts):
        if not isinstance(node, dict) or part not in node:
            raise ConfigError(f"config.yaml is missing required key: {dotted_key!r}")
        node = node[part]
    return node


def _expand(path: str) -> str:
    return os.path.expanduser(path)


@dataclass(frozen=True)
class PathsConfig:
    library: str
    vault: str
    index_paths: tuple[str, ...]
    state: str
    fixtures: str


@dataclass(frozen=True)
class ModelsConfig:
    prefilter: str
    selector: str
    linker: str
    deep: str
    max_tokens: int


@dataclass(frozen=True)
class BatchConfig:
    enabled: bool
    chunk_size: int
    poll_interval_sec: int
    expiry_hours: int


@dataclass(frozen=True)
class PrefilterConfig:
    enabled: bool
    target_kill_rate: float


@dataclass(frozen=True)
class SelectionConfig:
    max_per_chapter: int
    score_floor: float
    criteria_weights: dict[str, float]
    prefilter: PrefilterConfig


@dataclass(frozen=True)
class ClaimConfig:
    min_words: int
    max_words: int
    forbidden_substrings: tuple[str, ...]
    strip_chars: str


@dataclass(frozen=True)
class ReviewConfig:
    daily_highlight_cap: int
    link_suggestions_per_claim: int
    link_review_session_cap: int
    link_queue_drip: int


@dataclass(frozen=True)
class ThresholdsConfig:
    claim_dedup: float
    link_candidate_low: float
    link_candidate_high: float
    intra_book_autoaccept: float
    bears_on: float
    complicates: float
    contradiction: float
    fuzzy_match: int


@dataclass(frozen=True)
class NoteIndexConfig:
    chunk_max_words: int
    split_on: tuple[str, ...]
    include_heading_in_embedding: bool


@dataclass(frozen=True)
class EmbeddingsConfig:
    model: str
    device: str
    batch_size: int


@dataclass(frozen=True)
class EvidenceTiersConfig:
    meta_analysis: float
    primary_study: float
    scholarship: float
    trade: float
    fiction: float
    web: float


@dataclass(frozen=True)
class BudgetConfig:
    daily_usd_cap: float
    monthly_usd_cap: float
    max_books_per_run: int
    max_chapters_per_book: int


@dataclass(frozen=True)
class ReadwiseConfig:
    base_rate_per_min: int
    list_rate_per_min: int
    source_type: str
    ai_tag: str
    approved_tag: str
    max_text_chars: int


@dataclass(frozen=True)
class CiteConfig:
    title_max_chars: int
    format: str


@dataclass(frozen=True)
class LoggingConfig:
    level: str
    format: str
    status_note: str


@dataclass(frozen=True)
class Config:
    paths: PathsConfig
    models: ModelsConfig
    batch: BatchConfig
    selection: SelectionConfig
    claim: ClaimConfig
    review: ReviewConfig
    thresholds: ThresholdsConfig
    note_index: NoteIndexConfig
    embeddings: EmbeddingsConfig
    evidence_tiers: EvidenceTiersConfig
    budget: BudgetConfig
    readwise: ReadwiseConfig
    cite: CiteConfig
    logging: LoggingConfig


def load(path: str | Path | None = None) -> Config:
    """Load and validate config.yaml, returning a frozen Config.

    Raises ConfigError naming the exact missing dotted key if required
    configuration is absent. All path-like values have `~` expanded.
    """
    config_path = Path(path or os.environ.get("DISTILLER_CONFIG", DEFAULT_CONFIG_PATH))
    if not config_path.exists():
        raise ConfigError(f"config file not found: {config_path}")

    with open(config_path) as f:
        raw = yaml.safe_load(f) or {}

    paths = PathsConfig(
        library=_expand(_get(raw, "paths.library")),
        vault=_expand(_get(raw, "paths.vault")),
        index_paths=tuple(_expand(p) for p in _get(raw, "paths.index_paths")),
        state=_expand(_get(raw, "paths.state")),
        fixtures=_expand(_get(raw, "paths.fixtures")),
    )

    models = ModelsConfig(
        prefilter=_get(raw, "models.prefilter"),
        selector=_get(raw, "models.selector"),
        linker=_get(raw, "models.linker"),
        deep=_get(raw, "models.deep"),
        max_tokens=_get(raw, "models.max_tokens"),
    )

    batch = BatchConfig(
        enabled=_get(raw, "batch.enabled"),
        chunk_size=_get(raw, "batch.chunk_size"),
        poll_interval_sec=_get(raw, "batch.poll_interval_sec"),
        expiry_hours=_get(raw, "batch.expiry_hours"),
    )

    selection = SelectionConfig(
        max_per_chapter=_get(raw, "selection.max_per_chapter"),
        score_floor=_get(raw, "selection.score_floor"),
        criteria_weights=dict(_get(raw, "selection.criteria_weights")),
        prefilter=PrefilterConfig(
            enabled=_get(raw, "selection.prefilter.enabled"),
            target_kill_rate=_get(raw, "selection.prefilter.target_kill_rate"),
        ),
    )

    claim = ClaimConfig(
        min_words=_get(raw, "claim.min_words"),
        max_words=_get(raw, "claim.max_words"),
        forbidden_substrings=tuple(_get(raw, "claim.forbidden_substrings")),
        strip_chars=_get(raw, "claim.strip_chars"),
    )

    review = ReviewConfig(
        daily_highlight_cap=_get(raw, "review.daily_highlight_cap"),
        link_suggestions_per_claim=_get(raw, "review.link_suggestions_per_claim"),
        link_review_session_cap=_get(raw, "review.link_review_session_cap"),
        link_queue_drip=_get(raw, "review.link_queue_drip"),
    )

    thresholds = ThresholdsConfig(
        claim_dedup=_get(raw, "thresholds.claim_dedup"),
        link_candidate_low=_get(raw, "thresholds.link_candidate_low"),
        link_candidate_high=_get(raw, "thresholds.link_candidate_high"),
        intra_book_autoaccept=_get(raw, "thresholds.intra_book_autoaccept"),
        bears_on=_get(raw, "thresholds.bears_on"),
        complicates=_get(raw, "thresholds.complicates"),
        contradiction=_get(raw, "thresholds.contradiction"),
        fuzzy_match=_get(raw, "thresholds.fuzzy_match"),
    )

    note_index = NoteIndexConfig(
        chunk_max_words=_get(raw, "note_index.chunk_max_words"),
        split_on=tuple(_get(raw, "note_index.split_on")),
        include_heading_in_embedding=_get(raw, "note_index.include_heading_in_embedding"),
    )

    embeddings = EmbeddingsConfig(
        model=_get(raw, "embeddings.model"),
        device=_get(raw, "embeddings.device"),
        batch_size=_get(raw, "embeddings.batch_size"),
    )

    evidence_tiers = EvidenceTiersConfig(
        meta_analysis=_get(raw, "evidence_tiers.meta_analysis"),
        primary_study=_get(raw, "evidence_tiers.primary_study"),
        scholarship=_get(raw, "evidence_tiers.scholarship"),
        trade=_get(raw, "evidence_tiers.trade"),
        fiction=_get(raw, "evidence_tiers.fiction"),
        web=_get(raw, "evidence_tiers.web"),
    )

    budget = BudgetConfig(
        daily_usd_cap=_get(raw, "budget.daily_usd_cap"),
        monthly_usd_cap=_get(raw, "budget.monthly_usd_cap"),
        max_books_per_run=_get(raw, "budget.max_books_per_run"),
        max_chapters_per_book=_get(raw, "budget.max_chapters_per_book"),
    )

    readwise = ReadwiseConfig(
        base_rate_per_min=_get(raw, "readwise.base_rate_per_min"),
        list_rate_per_min=_get(raw, "readwise.list_rate_per_min"),
        source_type=_get(raw, "readwise.source_type"),
        ai_tag=_get(raw, "readwise.ai_tag"),
        approved_tag=_get(raw, "readwise.approved_tag"),
        max_text_chars=_get(raw, "readwise.max_text_chars"),
    )

    cite = CiteConfig(
        title_max_chars=_get(raw, "cite.title_max_chars"),
        format=_get(raw, "cite.format"),
    )

    logging_cfg = LoggingConfig(
        level=_get(raw, "logging.level"),
        format=_get(raw, "logging.format"),
        status_note=_get(raw, "logging.status_note"),
    )

    return Config(
        paths=paths,
        models=models,
        batch=batch,
        selection=selection,
        claim=claim,
        review=review,
        thresholds=thresholds,
        note_index=note_index,
        embeddings=embeddings,
        evidence_tiers=evidence_tiers,
        budget=budget,
        readwise=readwise,
        cite=cite,
        logging=logging_cfg,
    )
