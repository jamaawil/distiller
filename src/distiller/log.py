"""structlog setup: JSON output, level from config.

Every long-running job binds run_id/job/(book_uid) once via bind_context();
structlog's contextvars processor then attaches them to every subsequent log
line automatically, including ones logged from deep inside other modules.
"""

from __future__ import annotations

import logging

import structlog

from distiller.config import Config


def setup_logging(config: Config) -> None:
    level = getattr(logging, config.logging.level.upper(), logging.INFO)
    logging.basicConfig(format="%(message)s", level=level)

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )


def bind_context(*, run_id: str | None = None, job: str | None = None, book_uid: str | None = None) -> None:
    """Bind run_id/job/book_uid onto every log line for the rest of this process
    (or until clear_context() / a narrower bind_context() call)."""
    ctx = {}
    if run_id is not None:
        ctx["run_id"] = run_id
    if job is not None:
        ctx["job"] = job
    if book_uid is not None:
        ctx["book_uid"] = book_uid
    structlog.contextvars.bind_contextvars(**ctx)


def clear_context() -> None:
    structlog.contextvars.clear_contextvars()


def get_logger(**bind):
    return structlog.get_logger().bind(**bind)
