"""Anthropic client: forced structured output via tool use, plus the spend
ledger, budget guard, and the Batch API. See CLAUDE.md §5 and §9b.

The one rule that matters more than any other here: never parse free-text
JSON. `tool_choice` forces the model to call a specific tool, so the
response is always the tool_use block's `input` dict, never prose to
regex-repair.

This module knows nothing about books, chapters, or passages — submit()
takes plain (custom_id, params) pairs and collect_raw() hands back plain
results. Turning a "ready chapter" into a request, and a "succeeded result"
into a verified Passage, is score.py's job.
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import anthropic
import structlog
from dotenv import load_dotenv

from distiller.config import Config
from distiller.config import load as load_config

load_dotenv()
log = structlog.get_logger()

# $ per 1,000,000 tokens. See CLAUDE.md §5 — keep in sync with that table.
PRICES = {
    "claude-sonnet-5": {"input": 2.0, "output": 10.0, "batch_input": 1.0, "batch_output": 5.0},
    "claude-haiku-4-5-20251001": {
        "input": 1.0,
        "output": 5.0,
        "batch_input": 0.5,
        "batch_output": 2.5,
    },
    "claude-opus-4-8": {"input": 5.0, "output": 25.0, "batch_input": 2.5, "batch_output": 12.5},
}
CACHE_READ_MULTIPLIER = 0.1  # cache reads bill at 0.1x the input rate


class BudgetExceeded(Exception):
    pass


_client: anthropic.Anthropic | None = None


def _get_client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is not set")
        _client = anthropic.Anthropic(api_key=api_key)
    return _client


def _price_call(model: str, usage, *, batch: bool = False) -> float:
    if model not in PRICES:
        raise ValueError(f"no price entry for model {model!r} — add it to llm.PRICES")
    p = PRICES[model]
    input_rate = p["batch_input"] if batch else p["input"]
    output_rate = p["batch_output"] if batch else p["output"]

    input_tokens = getattr(usage, "input_tokens", 0) or 0
    output_tokens = getattr(usage, "output_tokens", 0) or 0
    cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
    cache_write = getattr(usage, "cache_creation_input_tokens", 0) or 0

    return (
        input_tokens * input_rate
        + output_tokens * output_rate
        + cache_read * input_rate * CACHE_READ_MULTIPLIER
        + cache_write * input_rate
    ) / 1_000_000


def _spend_path(config: Config) -> Path:
    return Path(config.paths.state) / "spend.jsonl"


def log_spend(
    config: Config,
    *,
    run_id: str | None,
    job: str,
    model: str,
    usage,
    batch: bool = False,
) -> float:
    usd = _price_call(model, usage, batch=batch)
    path = _spend_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "run_id": run_id,
        "job": job,
        "model": model,
        "input_tokens": getattr(usage, "input_tokens", 0) or 0,
        "output_tokens": getattr(usage, "output_tokens", 0) or 0,
        "cache_read": getattr(usage, "cache_read_input_tokens", 0) or 0,
        "cache_write": getattr(usage, "cache_creation_input_tokens", 0) or 0,
        "usd": usd,
    }
    with open(path, "a") as f:
        f.write(json.dumps(line) + "\n")
    log.info("llm.spend", **line)
    return usd


def _read_ledger(config: Config) -> list[dict]:
    path = _spend_path(config)
    if not path.exists():
        return []
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


def cost_summary(config: Config) -> dict:
    entries = _read_ledger(config)
    now = datetime.now(timezone.utc)
    today = now.date().isoformat()
    month = now.strftime("%Y-%m")
    return {
        "today": sum(e["usd"] for e in entries if e["ts"].startswith(today)),
        "month": sum(e["usd"] for e in entries if e["ts"].startswith(month)),
    }


def check_budget(config: Config) -> None:
    """Raise BudgetExceeded if today's or this month's ledger spend is at or
    over the configured cap. Call BEFORE every request — a breach aborts the
    run; it never triggers a silent fallback to a cheaper model."""
    summary = cost_summary(config)
    if summary["today"] >= config.budget.daily_usd_cap:
        raise BudgetExceeded(
            f"today's spend ${summary['today']:.4f} >= daily cap "
            f"${config.budget.daily_usd_cap:.2f}"
        )
    if summary["month"] >= config.budget.monthly_usd_cap:
        raise BudgetExceeded(
            f"month's spend ${summary['month']:.4f} >= monthly cap "
            f"${config.budget.monthly_usd_cap:.2f}"
        )


def extract_tool_input(message) -> dict:
    for block in message.content:
        if block.type == "tool_use":
            return block.input
    raise RuntimeError("message has no tool_use block despite forced tool_choice")


def complete(
    *,
    model: str,
    system: list[dict],
    messages: list[dict],
    tools: list[dict],
    tool_choice: dict,
    max_tokens: int | None = None,
    run_id: str | None = None,
    job: str = "adhoc",
    config: Config | None = None,
) -> dict:
    """Force structured output via tool use and return the tool_use block's
    `input` dict directly. Never parses text output, never regex-repairs
    JSON — tool_choice makes the model incapable of returning anything else.
    """
    config = config or load_config()
    check_budget(config)

    client = _get_client()
    resp = client.messages.create(
        model=model,
        max_tokens=max_tokens or config.models.max_tokens,
        system=system,
        messages=messages,
        tools=tools,
        tool_choice=tool_choice,
    )

    log_spend(config, run_id=run_id, job=job, model=model, usage=resp.usage)
    return extract_tool_input(resp)


# ---------------------------------------------------------------------------
# Batch API. See CLAUDE.md §9b "Batch API mechanics" — the five things that
# will bite you: results aren't in request order (match by custom_id),
# per-request failures are inline (walk every line), batches expire after
# 24h (re-queue expired, don't lose them), persist batch_id before anything
# else can fail, and collect must be safe to call at any time.
# ---------------------------------------------------------------------------


@dataclass
class BatchResult:
    custom_id: str
    result_type: str  # succeeded | errored | canceled | expired
    tool_input: dict | None = None


def submit(
    conn: sqlite3.Connection,
    kind: str,
    items: list[tuple[str, dict]],
    *,
    config: Config | None = None,
) -> str:
    """items: (custom_id, request_params) pairs. Persists the batches row
    INSIDE this call, before returning — a crash after the API call but
    before persisting means paying for work that can never be collected.
    """
    config = config or load_config()
    check_budget(config)
    client = _get_client()

    requests = [{"custom_id": custom_id, "params": params} for custom_id, params in items]
    batch = client.messages.batches.create(requests=requests)

    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(hours=config.batch.expiry_hours)

    conn.execute("BEGIN")
    try:
        conn.execute(
            "INSERT INTO batches (batch_id, kind, submitted_at, expires_at, status, n_requests) "
            "VALUES (?, ?, ?, ?, 'submitted', ?)",
            (batch.id, kind, now.isoformat(), expires_at.isoformat(), len(items)),
        )
        conn.commit()
    except sqlite3.Error:
        conn.rollback()
        raise

    log.info("llm.batch_submitted", batch_id=batch.id, kind=kind, n=len(items))
    return batch.id


def collect_raw(batch_id: str, *, config: Config | None = None, job: str = "distill") -> dict:
    """Poll retrieve() once; if the batch has ended, stream results() and
    return them. Does not touch the database — the caller decides what
    "collected" means for its own rows, and is responsible for making that
    idempotent (this can be called again before that happens, e.g. after a
    crash, and will simply re-fetch the same results).

    Returns {"status": <processing_status>, "results": [BatchResult, ...]}.
    """
    config = config or load_config()
    client = _get_client()

    batch = client.messages.batches.retrieve(batch_id)
    if batch.processing_status != "ended":
        return {"status": batch.processing_status, "results": []}

    results: list[BatchResult] = []
    for entry in client.messages.batches.results(batch_id):
        rtype = entry.result.type
        tool_input = None
        if rtype == "succeeded":
            message = entry.result.message
            tool_input = extract_tool_input(message)
            log_spend(config, run_id=None, job=job, model=message.model, usage=message.usage, batch=True)
        results.append(BatchResult(custom_id=entry.custom_id, result_type=rtype, tool_input=tool_input))

    return {"status": "ended", "results": results}
