# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Thumbnails for an upload whose AI does not run, or waits for the next GPU run: they are the
pipeline's first step, so each upload job makes its own batch's thumbnails, newest first, with no
wait for other batches (#620). The deployment-wide backfill stays for the grid's Retry."""

import asyncio

import pytest

from app.config import settings
from app.domain import media_registry
from app.jobs import definitions
from app.jobs import upload as upload_job
from app.schemas.pipeline import PipelineStepType

DEP = "aaaaaaaa-0000-4000-8000-000000000001"
STEPS = [PipelineStepType.MEDIA_PREP, PipelineStepType.SPECIESNET]


@pytest.mark.parametrize(
    "deps, steps, run_ai, route, expected",
    [
        ([DEP], STEPS, True, "local", False),  # the AI job runs at once in this process, and makes them first
        ([DEP], STEPS, True, None, False),  # the AI ran in the upload job itself
        ([DEP], STEPS, True, "batch", True),  # the AI waits for the next GPU run (AWS): hours away
        ([DEP], STEPS, False, None, True),  # "Run AI" off on the upload
        ([DEP], [], True, None, True),  # no AI configured on this server
        ([], STEPS, False, None, False),  # no real deployment in the upload
    ],
)
def test_an_upload_makes_its_own_thumbnails_unless_the_ai_runs_soon(deps, steps, run_ai, route, expected):
    assert upload_job.upload_makes_thumbnails(deps, steps, run_ai, route) is expected


@pytest.fixture
def batch(monkeypatch):
    """Fakes for the rendition maker and the job's event log; returns (made, events)."""
    made: list[str] = []
    events: list[str] = []

    async def prepare(row, reports=None):
        if row["id"] == "broken":
            raise RuntimeError("Server disconnected")
        made.append(row["id"])
        return {"thumbnail_url": f"thumbnails/{row['id']}.jpg"}

    async def emit(_job_id, event):
        events.append(event.message)

    monkeypatch.setattr(media_registry, "prepare_media_assets_with_retry", prepare)
    monkeypatch.setattr(upload_job, "emit_event", emit)
    return made, events


def _row(media_id: str, timestamp: str | None = None) -> dict:
    row = {"id": media_id, "deployment_id": DEP, "file_path": f"s3://bucket/{media_id}.jpg"}
    return row | {"timestamp": timestamp} if timestamp else row


async def test_a_batch_makes_its_thumbnails_newest_first(batch):
    made, events = batch
    rows = [_row("old", "2026-12-01T08:00:00"), _row("undated"), _row("new", "2026-12-03T12:00:00")]
    assert await upload_job.make_batch_thumbnails("job-1", rows) == 3
    assert made == ["new", "old", "undated"]
    assert events == ["🖼️ Thumbnails made for 3 image(s)"]


async def test_a_thumbnail_that_fails_is_left_to_the_grid_retry(batch):
    made, events = batch
    assert await upload_job.make_batch_thumbnails("job-1", [_row("broken", "2026-12-03T12:00:00"), _row("fine")]) == 1
    assert made == ["fine"]
    assert events == ["🖼️ Thumbnails made for 1 image(s), 1 failed (Retry on the grid makes them)"]


async def test_retry_starts_the_deployment_backfill_in_process(monkeypatch):
    created: list[dict] = []
    started: list = []
    ran: list[tuple[str, str]] = []

    async def create_job(**kwargs):
        created.append(kwargs)
        return f"job-{len(created)}"

    async def backfill(job_id, deployment_id):
        ran.append((job_id, deployment_id))

    monkeypatch.setattr(settings, "WORKER_BACKEND", "local")
    monkeypatch.setattr(definitions, "create_job", create_job)
    monkeypatch.setattr(definitions, "backfill_thumbnails_job", backfill)
    monkeypatch.setattr("app.jobs.runner.enqueue_local_job", started.append)

    assert await definitions.start_thumbnail_backfill(DEP, "user-1") == "job-1"
    assert created == [{"user_id": "user-1", "kind": "media_prep", "label": f"Thumbnails for deployment {DEP[:8]}", "deployment_ids": [DEP]}]
    await asyncio.gather(*started)
    assert ran == [("job-1", DEP)]
