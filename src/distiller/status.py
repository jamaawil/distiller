"""Render the human status surface. See CLAUDE.md §2b: a detached
process's stdout goes nowhere, so every long-running job's progress, and
any traceback, belongs here instead — this is the first thing to check
when something looks wrong, without reading any code.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import yaml

from distiller.config import Config
from distiller.config import load as load_config
from distiller.llm import cost_summary


def _status_path(config: Config) -> Path:
    return Path(config.paths.vault).expanduser() / config.logging.status_note


def _current_activity(conn, current: str | None) -> str:
    if current:
        return current
    row = conn.execute(
        "SELECT job, started_at FROM runs WHERE status = 'running' ORDER BY started_at DESC LIMIT 1"
    ).fetchone()
    if row:
        return f"{row['job']} · started {row['started_at']}"
    return "nothing"


def _last_error(conn) -> str:
    row = conn.execute(
        "SELECT job, status, ended_at, note FROM runs "
        "WHERE status IN ('failed', 'aborted_budget') "
        "ORDER BY started_at DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return "none"
    when = row["ended_at"] or "(unknown time)"
    detail = row["note"] or row["status"]
    return f"{when} — {row['job']}: {detail}"


def _unmatched_count(config: Config) -> int:
    path = Path(config.paths.state) / "unmatched.yaml"
    if not path.exists():
        return 0
    with open(path) as f:
        data = yaml.safe_load(f) or []
    return len(data)


def status_data(
    conn, config: Config, *, current: str | None = None, last_error: str | None = None
) -> dict:
    """Structured status — the single source of truth rendered as markdown
    for the vault note and as JSON for the QuickAdd sync scripts (CLAUDE.md
    §9: --json on anything Obsidian reads back)."""
    spend = cost_summary(config)

    runs = conn.execute(
        "SELECT job, status, started_at, ended_at, usd_spent FROM runs "
        "ORDER BY started_at DESC LIMIT 5"
    ).fetchall()

    n_unpushed = conn.execute("SELECT COUNT(*) AS n FROM passages WHERE pushed_at IS NULL").fetchone()["n"]
    n_unjudged = conn.execute(
        "SELECT COUNT(*) AS n FROM passages WHERE pushed_at IS NOT NULL AND verdict IS NULL"
    ).fetchone()["n"]

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "running": _current_activity(conn, current),
        "spend_today": spend["today"],
        "daily_cap": config.budget.daily_usd_cap,
        "spend_month": spend["month"],
        "monthly_cap": config.budget.monthly_usd_cap,
        "last_runs": [
            {
                "job": r["job"],
                "status": r["status"],
                "started_at": r["started_at"],
                "ended_at": r["ended_at"],
                "usd_spent": r["usd_spent"] or 0.0,
            }
            for r in runs
        ],
        "n_unpushed": n_unpushed,
        "n_unjudged": n_unjudged,
        "n_unmatched": _unmatched_count(config),
        "last_error": last_error if last_error is not None else _last_error(conn),
    }


def render_status(
    conn, config: Config, *, current: str | None = None, last_error: str | None = None
) -> str:
    data = status_data(conn, config, current=current, last_error=last_error)

    lines = [
        "# Distiller status",
        "",
        f"_generated {data['generated_at']}_",
        "",
        f"**Running:** {data['running']}",
        "",
        f"**Spend today:** ${data['spend_today']:.2f} / ${data['daily_cap']:.2f}",
        f"**Spend this month:** ${data['spend_month']:.2f} / ${data['monthly_cap']:.2f}",
        "",
        "## Last 5 runs",
    ]

    if data["last_runs"]:
        for r in data["last_runs"]:
            ended = r["ended_at"] or "(running)"
            lines.append(
                f"- **{r['job']}** — {r['status']} · {r['started_at']} → {ended} · ${r['usd_spent']:.4f}"
            )
    else:
        lines.append("- (none yet)")

    lines += [
        "",
        "## Pending",
        f"- unpushed passages: {data['n_unpushed']}",
        f"- unjudged (pushed, awaiting review): {data['n_unjudged']}",
        f"- unmatched books: {data['n_unmatched']}",
        "",
        "## Last error",
        f"- {data['last_error']}",
        "",
    ]

    return "\n".join(lines)


def write_status(
    conn,
    config: Config | None = None,
    *,
    current: str | None = None,
    last_error: str | None = None,
) -> str:
    config = config or load_config()
    text = render_status(conn, config, current=current, last_error=last_error)
    path = _status_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return text
