"""SQLite connection, migrations, and the advisory run lock.

See CLAUDE.md §1 (run safety) and §9b (schema migrations). Migrations are
plain numbered .sql files in migrations/, applied once each, tracked in
schema_version. The advisory lock lives in the runs table: only one job may
hold status='running' at a time, because an overlapping run corrupts
checkpoints.
"""

from __future__ import annotations

import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import click

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"


def connect(path: str | Path) -> sqlite3.Connection:
    """Open (creating if needed) the queue database with the settings every
    caller needs: row access by column name, FK enforcement, and WAL so a
    long-running writer doesn't lock out readers."""
    db_path = Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def _migration_files() -> list[Path]:
    return sorted(MIGRATIONS_DIR.glob("*.sql"), key=lambda p: int(p.name.split("_", 1)[0]))


def migrate(conn: sqlite3.Connection) -> int:
    """Apply migrations/*.sql in numeric order, skipping any version already
    recorded in schema_version. Never re-runs an applied migration. Returns
    the resulting schema version."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version "
        "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    conn.commit()

    applied = {row["version"] for row in conn.execute("SELECT version FROM schema_version")}

    for path in _migration_files():
        version = int(path.name.split("_", 1)[0])
        if version in applied:
            continue
        try:
            conn.executescript(path.read_text())
            conn.execute(
                "INSERT OR IGNORE INTO schema_version (version, applied_at) "
                "VALUES (?, datetime('now'))",
                (version,),
            )
            conn.commit()
        except sqlite3.Error:
            conn.rollback()
            raise

    row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
    return row["v"] or 0


def acquire_lock(conn: sqlite3.Connection, job: str) -> str:
    """Insert a runs row with status='running'. If any job is already
    running, report which one and since when, then exit 2 — overlapping
    runs corrupt checkpoints, so this refuses rather than proceeding."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = conn.execute(
            "SELECT job, started_at FROM runs WHERE status = 'running' LIMIT 1"
        ).fetchone()
        if existing is not None:
            conn.rollback()
            click.echo(
                f"another job is already running: {existing['job']} "
                f"(since {existing['started_at']})",
                err=True,
            )
            sys.exit(2)

        run_id = str(uuid.uuid4())
        started_at = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO runs (run_id, job, started_at, status) VALUES (?, ?, ?, 'running')",
            (run_id, job, started_at),
        )
        conn.commit()
        return run_id
    except sqlite3.Error:
        conn.rollback()
        raise


def release_lock(
    conn: sqlite3.Connection,
    run_id: str,
    status: str,
    usd_spent: float = 0.0,
    note: str | None = None,
) -> None:
    conn.execute("BEGIN")
    try:
        conn.execute(
            "UPDATE runs SET status = ?, ended_at = ?, usd_spent = ?, note = ? WHERE run_id = ?",
            (status, datetime.now(timezone.utc).isoformat(), usd_spent, note, run_id),
        )
        conn.commit()
    except sqlite3.Error:
        conn.rollback()
        raise
