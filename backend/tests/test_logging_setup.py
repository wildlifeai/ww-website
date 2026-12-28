# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""structlog's configuration (#560): LOG_LEVEL filters, Lambda gets JSON lines, every line has a
time, and the tick's Embedded Metric Format line stays a bare JSON object beside them."""

from __future__ import annotations

import json
import re
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
import structlog
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import lambda_events
from app.config import settings
from app.logging_setup import configure_logging, level_number


@pytest.fixture(autouse=True)
def _restore_structlog():
    saved = structlog.get_config()
    yield
    structlog.configure(**saved)


def _lines(capsys) -> list[str]:
    return capsys.readouterr().out.splitlines()


def test_info_drops_debug_and_lambda_lines_are_json(monkeypatch, capsys):
    monkeypatch.setattr(settings, "LOG_LEVEL", "info")
    monkeypatch.setattr(settings, "WW_LAMBDA_ROLE", "api")
    configure_logging()
    log = structlog.get_logger()
    log.debug("dropped")
    log.info("kept", photos=3)
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        log.exception("failed")

    lines = _lines(capsys)
    assert len(lines) == 2
    kept, failed = (json.loads(line) for line in lines)
    assert kept["event"] == "kept" and kept["level"] == "info" and kept["photos"] == 3
    assert datetime.fromisoformat(kept["timestamp"]).utcoffset() is not None
    assert failed["level"] == "error" and "RuntimeError: boom" in failed["exception"]


def test_off_lambda_lines_are_readable_with_a_time_and_no_colour(monkeypatch, capsys):
    monkeypatch.setattr(settings, "LOG_LEVEL", "DEBUG")
    monkeypatch.setattr(settings, "WW_LAMBDA_ROLE", "")
    configure_logging()
    structlog.get_logger().debug("batch_lease_taken", jobs=2)

    (line,) = _lines(capsys)
    assert re.match(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d+Z \[debug\s*\] batch_lease_taken\s+jobs=2$", line)


def test_a_name_that_is_not_a_level_stops_startup():
    assert level_number(" Warning ") == 30
    with pytest.raises(ValueError, match="LOG_LEVEL='verbose'"):
        level_number("verbose")


def test_the_tick_metric_line_stays_bare_json_beside_json_logs(monkeypatch, capsys):
    monkeypatch.setattr(settings, "LOG_LEVEL", "info")
    monkeypatch.setattr(settings, "WW_LAMBDA_ROLE", "api")
    monkeypatch.setattr(settings, "WORKER_BACKEND", "lambda")
    monkeypatch.setattr("app.jobs.store.reap_stale_jobs", AsyncMock(return_value=0))
    monkeypatch.setattr("app.jobs.label_checks.maybe_queue_nightly", AsyncMock())
    monkeypatch.setattr("app.jobs.grouping_fill_in.maybe_queue_nightly", AsyncMock())
    monkeypatch.setattr("app.jobs.gps_rewrite.maybe_queue", AsyncMock(return_value=[]))
    monkeypatch.setattr("app.domain.batch_lease.pending_summary", AsyncMock(return_value={"jobs": 3, "oldest_minutes": 42.5}))
    configure_logging()
    app = FastAPI()
    app.include_router(lambda_events.router)
    assert TestClient(app).post("/events", json={"ww-tick": True}, headers={"x-amzn-request-context": "null"}).status_code == 200

    records = [json.loads(line) for line in _lines(capsys)]
    metric = [r for r in records if "_aws" in r]
    assert len(metric) == 1 and set(metric[0]) == {"_aws", "Environment", "BatchOldestQueuedMinutes", "BatchQueuedJobs"}
    assert metric[0]["BatchOldestQueuedMinutes"] == 42.5 and metric[0]["BatchQueuedJobs"] == 3
    assert [r["event"] for r in records if "_aws" not in r] == ["batch_queue"]
