"""Rebuild taste.md and recompute metrics. See CLAUDE.md §7.

Everything above the AUTO-GENERATED marker is hand-written; the pipeline
never touches it. Everything below is rebuilt from scratch each run.
Discards sample toward near-misses (the highest-scoring ones that still
got discarded) rather than randomly — that's where the model's map of you
is most wrong, and where it teaches the most.
"""

from __future__ import annotations

import json
import random
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import structlog

from distiller.config import Config
from distiller.config import load as load_config

log = structlog.get_logger()

AUTO_MARKER = "<!-- AUTO-GENERATED BELOW — rebuilt nightly by `learn`. Do not hand-edit. -->"

DEFAULT_HAND_WRITTEN = (
    "# Standing directives\n"
    "<!-- HAND-WRITTEN. The pipeline never edits above this line. -->\n\n"
    "## What I'm reading for\n\n"
    "## What makes a good claim\n\n"
    "## Never surface\n"
)

TASTE_PATH = Path("taste.md")


def _hand_written_section(existing_content: str | None) -> str:
    if existing_content is None:
        return DEFAULT_HAND_WRITTEN
    idx = existing_content.find(AUTO_MARKER)
    if idx == -1:
        return existing_content.rstrip("\n") + "\n"
    return existing_content[:idx]


def _stratified_sample(rows: list[dict], n: int, key: str) -> list[dict]:
    """Up to n items spread across distinct `key` values (a proxy for
    domain — the book each passage came from) rather than clustering on
    whichever book has the most rows."""
    if len(rows) <= n:
        return rows
    buckets: dict[object, list[dict]] = {}
    for r in rows:
        buckets.setdefault(r.get(key), []).append(r)
    for bucket in buckets.values():
        random.shuffle(bucket)
    keys = list(buckets.keys())
    random.shuffle(keys)

    sample: list[dict] = []
    i = 0
    while len(sample) < n and any(buckets.values()):
        k = keys[i % len(keys)]
        if buckets[k]:
            sample.append(buckets[k].pop())
        i += 1
    return sample


def _render_taste(conn, hand_written: str) -> str:
    corrected = [
        dict(r)
        for r in conn.execute(
            "SELECT p.claim AS original_claim, p.corrected_claim AS corrected_claim, b.title AS title "
            "FROM passages p JOIN books b ON b.book_uid = p.book_uid "
            "WHERE p.verdict = 'corrected' AND p.corrected_claim IS NOT NULL"
        )
    ]
    kept = [
        dict(r)
        for r in conn.execute(
            "SELECT p.claim AS claim, p.book_uid AS book_uid FROM passages p WHERE p.verdict = 'kept'"
        )
    ]
    discarded = [
        dict(r)
        for r in conn.execute(
            "SELECT p.claim AS claim, p.score AS score, p.book_uid AS book_uid FROM passages p "
            "WHERE p.verdict = 'discarded' ORDER BY p.score DESC"
        )
    ]
    accepted_links = [
        dict(r)
        for r in conn.execute(
            "SELECT src.text AS src, dst.text AS dst, l.predicate AS predicate FROM links l "
            "JOIN nodes src ON src.node_id = l.src_node_id JOIN nodes dst ON dst.node_id = l.dst_node_id "
            "WHERE l.status = 'accepted' LIMIT 20"
        )
    ]
    rejected_links = [
        dict(r)
        for r in conn.execute(
            "SELECT src.text AS src, dst.text AS dst, l.predicate AS predicate FROM links l "
            "JOIN nodes src ON src.node_id = l.src_node_id JOIN nodes dst ON dst.node_id = l.dst_node_id "
            "WHERE l.status = 'rejected' LIMIT 20"
        )
    ]

    kept_sample = _stratified_sample(kept, 20, "book_uid")
    discarded_sample = discarded[:20]  # already ordered by score DESC — weighted toward near-misses

    lines = [hand_written.rstrip("\n"), "", AUTO_MARKER, "", "# Learned examples", ""]

    lines.append(f"## Corrected claims (n={len(corrected)})")
    for r in corrected:
        lines.append(f'- was: "{r["original_claim"]}" -> now: "{r["corrected_claim"]}" ({r["title"]})')
    lines.append("")

    lines.append(f"## Kept (n={len(kept)})")
    for r in kept_sample:
        lines.append(f"- {r['claim']}")
    lines.append("")

    lines.append(f"## Discarded (n={len(discarded)})")
    for r in discarded_sample:
        lines.append(f"- [{r['score']:.2f}] {r['claim']}")
    lines.append("")

    lines.append(f"## Accepted links (n={len(accepted_links)})")
    for r in accepted_links:
        lines.append(f"- {r['src']} #{r['predicate']} {r['dst']}")
    lines.append("")

    lines.append(f"## Rejected links (n={len(rejected_links)})")
    for r in rejected_links:
        lines.append(f"- {r['src']} #{r['predicate']} {r['dst']}")
    lines.append("")

    return "\n".join(lines)


def _read_metrics_jsonl(config: Config) -> list[dict]:
    path = Path(config.paths.state) / "metrics.jsonl"
    if not path.exists():
        return []
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


def _append_metrics_jsonl(config: Config, entry: dict) -> None:
    path = Path(config.paths.state) / "metrics.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(entry) + "\n")


def _compute_metrics(conn, config: Config) -> list[dict]:
    """One entry per prompt_version seen in judged passages, per
    CLAUDE.md §9b: mixing populations from before/after a prompt change
    silently corrupts precision@100."""
    versions = [
        r["prompt_version"]
        for r in conn.execute("SELECT DISTINCT prompt_version FROM passages WHERE prompt_version IS NOT NULL")
    ]

    prefilter_entries = [e for e in _read_metrics_jsonl(config) if e.get("metric") == "prefilter_kill_rate"]
    kill_rates = [e["kill_rate"] for e in prefilter_entries]
    prefilter_kill_rate = sum(kill_rates) / len(kill_rates) if kill_rates else None

    accepted_links = conn.execute("SELECT COUNT(*) AS n FROM links WHERE status = 'accepted'").fetchone()["n"]
    rejected_links = conn.execute("SELECT COUNT(*) AS n FROM links WHERE status = 'rejected'").fetchone()["n"]
    judged_links = accepted_links + rejected_links
    link_acceptance_rate = accepted_links / judged_links if judged_links else None

    entries = []
    for version in versions:
        recent = conn.execute(
            "SELECT verdict FROM passages WHERE prompt_version = ? AND verdict IS NOT NULL "
            "ORDER BY judged_at DESC LIMIT 100",
            (version,),
        ).fetchall()
        precision_at_100 = (
            sum(1 for r in recent if r["verdict"] in ("kept", "corrected")) / len(recent) if recent else None
        )

        kept_n = sum(1 for r in recent if r["verdict"] == "kept")
        corrected_n = sum(1 for r in recent if r["verdict"] == "corrected")
        claim_correction_rate = corrected_n / (kept_n + corrected_n) if (kept_n + corrected_n) else None

        entries.append(
            {
                "ts": datetime.now(timezone.utc).isoformat(),
                "prompt_version": version,
                "precision_at_100": precision_at_100,
                "claim_correction_rate": claim_correction_rate,
                "link_acceptance_rate": link_acceptance_rate,
                "prefilter_kill_rate": prefilter_kill_rate,
            }
        )
    return entries


def _git_commit(repo_dir: Path, paths: list[str]) -> None:
    existing = [p for p in paths if (repo_dir / p).exists()]
    if not existing:
        log.info("learn.git_nothing_to_commit")
        return
    try:
        subprocess.run(["git", "add", *existing], cwd=repo_dir, check=True, capture_output=True)
        result = subprocess.run(
            ["git", "diff", "--cached", "--quiet"], cwd=repo_dir, capture_output=True
        )
        if result.returncode == 0:
            log.info("learn.git_nothing_to_commit")
            return
        subprocess.run(
            ["git", "commit", "-m", "learn: rebuild taste.md and metrics"],
            cwd=repo_dir,
            check=True,
            capture_output=True,
        )
        log.info("learn.git_committed")
    except subprocess.CalledProcessError as e:
        log.warning("learn.git_failed", error=e.stderr.decode() if e.stderr else str(e))


def learn(conn, *, config: Config | None = None, repo_dir: Path | None = None) -> Path:
    config = config or load_config()
    repo_dir = repo_dir or Path.cwd()

    existing = TASTE_PATH.read_text() if TASTE_PATH.exists() else None
    hand_written = _hand_written_section(existing)

    taste_text = _render_taste(conn, hand_written)
    TASTE_PATH.write_text(taste_text)

    for entry in _compute_metrics(conn, config):
        _append_metrics_jsonl(config, entry)

    _git_commit(repo_dir, ["taste.md", "config.yaml", "state/prompts/"])

    from distiller.backup import run_backup
    from distiller.link import promote_queued
    from distiller.materialize import materialize_all

    run_backup(config)

    # CLAUDE.md §4c: "a nightly job promotes at most review.link_queue_drip
    # per day into the review queue, highest strength first." Re-materialize
    # afterward so the promoted links are visible in the vault by morning,
    # not just in the database.
    n_promoted = promote_queued(conn, config=config)
    if n_promoted:
        materialize_all(conn, config=config)
        log.info("learn.links_promoted", n=n_promoted)

    log.info("learn.done", path=str(TASTE_PATH))
    return TASTE_PATH
