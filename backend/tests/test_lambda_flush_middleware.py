# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The Lambda flush middleware (#467).

On Lambda the environment freezes once a response returns, so ``app/main.py`` adds, only when
``WW_LAMBDA_ROLE`` is set at import, a middleware that drains every detached job-status write
(``store.flush_pending_syncs``) before the response goes out. Here the app is imported as Lambda
imports it and a request starts a job, whose status write is detached. The write waits until
something drains the detached writes, as a write slower than the response would, so it can only
reach ``api_jobs`` before the response if the middleware drains them. Off Lambda the same request
answers with the write still waiting, which shows the test notices a missing middleware.
"""

from __future__ import annotations

import importlib
import sys
import threading
from types import SimpleNamespace

import httpx
import pytest

import app as app_package
import app.main  # noqa: F401 (the module the fixture swaps out and back)
from app.config import settings
from app.jobs import store
from app.logging_setup import configure_logging


class _GatedJobsTable:
    """``api_jobs`` whose writes wait for ``release``, which only a drain of the detached writes sets."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.rows: list[dict] = []

    def table(self, name: str) -> "_GatedJobsTable":
        assert name == "api_jobs"
        return self

    def upsert(self, row: dict) -> SimpleNamespace:
        def execute() -> SimpleNamespace:
            self.release.wait()
            self.rows.append(row)
            return SimpleNamespace(data=[row])

        return SimpleNamespace(execute=execute)


@pytest.fixture
async def jobs_table(monkeypatch):
    table = _GatedJobsTable()
    monkeypatch.setattr(store, "create_service_client", lambda: table)
    drain = store.flush_pending_syncs

    async def release_then_drain(job_id=None):
        table.release.set()
        await drain(job_id)

    # The middleware imports flush_pending_syncs from the store when it runs, so this is what it calls.
    monkeypatch.setattr(store, "flush_pending_syncs", release_then_drain)
    yield table
    # A write still waiting (a test that failed) lands here, inside the test's event loop, so its
    # thread ends before the loop closes.
    await release_then_drain()
    for row in table.rows:
        store._memory_store.pop(f"job:{row['id']}", None)


@pytest.fixture
def import_app(monkeypatch):
    """``app.main`` imported afresh with ``WW_LAMBDA_ROLE`` as given, plus a route that starts a job.

    The app every other test uses, the settings and the logging set-up are put back afterwards.
    """
    role = settings.WW_LAMBDA_ROLE
    monkeypatch.setattr(app_package, "main", sys.modules["app.main"])
    monkeypatch.delitem(sys.modules, "app.main")

    def _import(lambda_role: str):
        monkeypatch.setattr(settings, "WW_LAMBDA_ROLE", lambda_role)
        fresh = importlib.import_module("app.main").app

        @fresh.post("/test/start-job")
        async def start_job():
            return {"job_id": await store.create_job(kind="test")}

        return fresh

    yield _import
    monkeypatch.setattr(settings, "WW_LAMBDA_ROLE", role)
    configure_logging()  # the import configured it for the role it saw


async def _start_job(app) -> str:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/test/start-job")
    assert response.status_code == 200
    return response.json()["job_id"]


async def test_on_lambda_a_jobs_status_reaches_api_jobs_before_the_response(import_app, jobs_table):
    job_id = await _start_job(import_app("api"))

    assert [(row["id"], row["status"]) for row in jobs_table.rows] == [(job_id, "queued")]


async def test_off_lambda_the_response_does_not_wait_for_the_write(import_app, jobs_table):
    job_id = await _start_job(import_app(""))

    assert jobs_table.rows == []  # still waiting: nothing drained it
    await store.flush_pending_syncs()
    assert [row["id"] for row in jobs_table.rows] == [job_id]
