"""Anthropic client: forced structured output via tool use, plus the spend
ledger and budget guard. See CLAUDE.md §5 and §9b.

Sync only for now — batching arrives in P11. The one rule that matters more
than any other here: never parse free-text JSON. `tool_choice` forces the
model to call a specific tool, so the response is always the tool_use
block's `input` dict, never prose to regex-repair.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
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

    for block in resp.content:
        if block.type == "tool_use":
            return block.input

    raise RuntimeError("model did not return a tool_use block despite forced tool_choice")
