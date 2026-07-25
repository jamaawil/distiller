"""Nightly backup of state/*.db. See CLAUDE.md §9b "Backup — the genuinely
irreplaceable part": the vault is covered by Obsidian Sync, but state/ is
not, and it holds every keep/discard/correction/link verdict ever made —
the one asset that can't be regenerated at any price.

Uses sqlite3's own online backup API, not a file copy — copying a live
WAL-mode database with `cp` yields a corrupt file often enough to matter.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import structlog

from distiller.config import Config
from distiller.config import load as load_config

log = structlog.get_logger()

RETENTION_DAYS = 30


def _backup_one(db_path: Path, backups_dir: Path, stamp: str) -> Path:
    target = backups_dir / f"{db_path.stem}-{stamp}.db"
    src = sqlite3.connect(str(db_path))
    try:
        dst = sqlite3.connect(str(target))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    return target


def _prune_old(backups_dir: Path, *, keep_days: int, now: datetime) -> list[Path]:
    cutoff = now - timedelta(days=keep_days)
    removed = []
    for f in backups_dir.glob("*.db"):
        mtime = datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc)
        if mtime < cutoff:
            f.unlink()
            removed.append(f)
    return removed


def run_backup(config: Config | None = None, *, now: datetime | None = None) -> dict:
    config = config or load_config()
    now = now or datetime.now(timezone.utc)

    state_dir = Path(config.paths.state)
    backups_dir = state_dir / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)

    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    written = [_backup_one(f, backups_dir, stamp) for f in sorted(state_dir.glob("*.db"))]
    removed = _prune_old(backups_dir, keep_days=RETENTION_DAYS, now=now)

    log.info("backup.done", n_written=len(written), n_pruned=len(removed))
    return {"written": [str(p) for p in written], "pruned": [str(p) for p in removed]}
