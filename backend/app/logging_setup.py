# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""structlog's configuration, made once at startup by each entry point: the API (``main.py``),
the ARQ worker (``jobs/worker.py``) and the REANNZ GPU job (``jobs/batch_infer.py``).

Events below ``LOG_LEVEL`` are dropped before any processor runs. On Lambda (``WW_LAMBDA_ROLE``
set) each event is one JSON object on one line, its traceback included, which CloudWatch Logs
reads as fields. Everywhere else (a terminal, the Slurm log people ``tail``, Docker, pytest) it
is a readable ``key=value`` line, coloured only on a terminal. Every event has an ISO 8601 UTC
``timestamp``.

Only structlog events pass through here. The tick's Embedded Metric Format line is printed
(``lambda_events.run_tick``), so it stays the bare JSON object CloudWatch reads as a metric, and
the standard library's loggers (uvicorn, httpx, botocore) keep their own format.
"""

from __future__ import annotations

import logging
import sys

import structlog
from structlog.typing import Processor

from app.config import settings


def level_number(name: str) -> int:
    """``LOG_LEVEL`` as a ``logging`` number, in any case; a name that is not a level stops startup."""
    number = logging.getLevelNamesMapping().get(name.strip().upper())
    if number is None:
        raise ValueError(f"LOG_LEVEL={name!r} is not a level: use debug, info, warning, error or critical")
    return number


def configure_logging() -> None:
    """Configure structlog from ``LOG_LEVEL`` and ``WW_LAMBDA_ROLE``."""
    processors: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.StackInfoRenderer(),
        structlog.dev.set_exc_info,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
    ]
    if settings.WW_LAMBDA_ROLE:
        processors += [structlog.processors.format_exc_info, structlog.processors.JSONRenderer()]
    else:
        processors.append(structlog.dev.ConsoleRenderer(colors=sys.stdout.isatty()))
    structlog.configure(
        processors=processors,
        wrapper_class=structlog.make_filtering_bound_logger(level_number(settings.LOG_LEVEL)),
        # Not stdout itself: PrintLogger finds sys.stdout per event, so pytest's capsys sees the lines.
        logger_factory=structlog.PrintLoggerFactory(),
        # Off, so structlog.testing.capture_logs reaches loggers that have already logged.
        cache_logger_on_first_use=False,
    )
