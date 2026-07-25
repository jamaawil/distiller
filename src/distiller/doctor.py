"""`distiller doctor` — the pre-flight and pre-scheduling health check. See
PROMPTS.md P26. Exit non-zero on any failure so a launchd job (or a human)
can tell "all green" from "something's wrong" without reading logs.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from distiller.config import Config
from distiller.config import load as load_config
from distiller.db import MIGRATIONS_DIR, connect, migrate

MIN_FREE_GB = 1.0
BACKUP_STALE_HOURS = 26  # a day plus slack, not a tight window


@dataclass
class Check:
    name: str
    ok: bool
    detail: str


def _check_readwise_token() -> Check:
    try:
        from distiller.readwise import Readwise

        ok = Readwise().auth()
        return Check("readwise_token", ok, "valid" if ok else "GET /auth/ did not return 204")
    except Exception as e:
        return Check("readwise_token", False, f"{type(e).__name__}: {e}")


def _check_anthropic_key() -> Check:
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    return Check("anthropic_key", bool(key), "set" if key else "ANTHROPIC_API_KEY is not set")


def _check_paths(config: Config) -> list[Check]:
    checks = []
    for name, raw in (("library", config.paths.library), ("state", config.paths.state)):
        path = Path(raw).expanduser()
        checks.append(Check(f"path_{name}", path.exists(), str(path)))
    return checks


def _check_vault_writable(config: Config) -> Check:
    vault = Path(config.paths.vault).expanduser()
    if not vault.exists():
        return Check("vault_writable", False, f"{vault} does not exist")
    probe = vault / ".distiller_doctor_probe"
    try:
        probe.write_text("ok")
        probe.unlink()
        return Check("vault_writable", True, str(vault))
    except OSError as e:
        return Check("vault_writable", False, f"{vault}: {e}")


def _latest_migration_version() -> int:
    files = sorted(MIGRATIONS_DIR.glob("*.sql"), key=lambda p: int(p.name.split("_", 1)[0]))
    return int(files[-1].name.split("_", 1)[0]) if files else 0


def _check_schema_version(conn) -> Check:
    current = migrate(conn)
    latest = _latest_migration_version()
    return Check("schema_version", current == latest, f"db at {current}, latest migration is {latest}")


def _check_disk_space(config: Config) -> Check:
    state = Path(config.paths.state).expanduser()
    state.mkdir(parents=True, exist_ok=True)
    free_gb = shutil.disk_usage(state).free / (1024**3)
    return Check("disk_space", free_gb >= MIN_FREE_GB, f"{free_gb:.1f} GB free at {state}")


def _check_last_runs(conn) -> list[Check]:
    jobs = [r["job"] for r in conn.execute("SELECT DISTINCT job FROM runs")]
    checks = []
    for job in jobs:
        row = conn.execute(
            "SELECT started_at FROM runs WHERE job = ? AND status = 'ok' "
            "ORDER BY started_at DESC LIMIT 1",
            (job,),
        ).fetchone()
        if row is None:
            checks.append(Check(f"last_run_{job}", False, "no successful run recorded"))
        else:
            checks.append(Check(f"last_run_{job}", True, f"last ok at {row['started_at']}"))
    return checks


def _check_backup_freshness(config: Config, *, now: datetime | None = None) -> Check:
    now = now or datetime.now(timezone.utc)
    backups_dir = Path(config.paths.state).expanduser() / "backups"
    if not backups_dir.exists() or not any(backups_dir.glob("*.db")):
        return Check("backup_freshness", True, "no backups yet (informational — nothing to check)")

    newest = max(backups_dir.glob("*.db"), key=lambda p: p.stat().st_mtime)
    age_hours = (now.timestamp() - newest.stat().st_mtime) / 3600
    ok = age_hours <= BACKUP_STALE_HOURS
    return Check("backup_freshness", ok, f"newest backup {age_hours:.1f}h old ({newest.name})")


def run_doctor(config: Config | None = None) -> list[Check]:
    config = config or load_config()

    checks = [_check_readwise_token(), _check_anthropic_key()]
    checks += _check_paths(config)
    checks.append(_check_vault_writable(config))

    conn = connect(Path(config.paths.state) / "queue.db")
    checks.append(_check_schema_version(conn))
    checks += _check_last_runs(conn)

    checks.append(_check_disk_space(config))
    checks.append(_check_backup_freshness(config))

    return checks
