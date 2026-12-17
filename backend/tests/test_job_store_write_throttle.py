# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Job store: a running job's api_jobs row is written at most once per SYNC_MIN_INTERVAL_SECONDS.

Each write is the whole row with its event log, and one write per progress event used up the
production database's disk IO budget during a large upload (Dec 2026). The writes in between
coalesce into the next one, which reads the job when it runs; a terminal status and
flush_pending_syncs() write at once; the row keeps only the newest EVENTS_KEPT_IN_DB events.
"""

import asyncio
import json
from unittest.mock import MagicMock

import pytest

from app.jobs import store
from app.schemas.job import EventType, JobStatus, ProgressEvent, ProgressPhase


@pytest.fixture(autouse=True)
def _clean():
    for d in (store._memory_store, store._memory_events, store._pending_sync_tasks, store._last_sync_at, store._sync_wake):
        d.clear()
    store._sync_waiting.clear()
    yield
    for d in (store._memory_store, store._memory_events, store._pending_sync_tasks, store._last_sync_at, store._sync_wake):
        d.clear()
    store._sync_waiting.clear()


@pytest.fixture
def writes(monkeypatch) -> list[dict]:
    """Every upsert to api_jobs, as the row it wrote."""
    written: list[dict] = []
    client = MagicMock()

    def upsert(row):
        written.append(json.loads(json.dumps(row)))
        return MagicMock()

    client.table.return_value.upsert.side_effect = upsert
    monkeypatch.setattr(store, "create_service_client", lambda: client)
    return written


def _job(job_id: str = "j1") -> str:
    store._memory_store[f"job:{job_id}"] = json.dumps({"job_id": job_id, "status": JobStatus.PROCESSING.value, "_next_seq": 0})
    return job_id


def _event(n: int) -> ProgressEvent:
    return ProgressEvent(type=EventType.PROGRESS, phase=ProgressPhase.ARCHIVE, message=f"step {n}")


async def test_events_within_the_interval_make_one_write_that_carries_them_all(writes, monkeypatch):
    monkeypatch.setattr(store, "SYNC_MIN_INTERVAL_SECONDS", 0.2)
    job = _job()
    await store.emit_event(job, _event(0))
    await asyncio.sleep(0.05)
    assert len(writes) == 1  # the first goes at once
    for n in range(1, 20):
        await store.emit_event(job, _event(n))
        await asyncio.sleep(0.001)
    assert len(writes) == 1  # the rest wait out the interval
    await asyncio.sleep(0.3)
    await store.flush_pending_syncs(job)
    assert len(writes) == 2
    assert writes[-1]["job_data"]["message"] == "step 19"
    assert [e["seq"] for e in writes[-1]["job_data"]["events"]] == list(range(20))


async def test_flush_writes_a_waiting_change_at_once(writes, monkeypatch):
    monkeypatch.setattr(store, "SYNC_MIN_INTERVAL_SECONDS", 60)
    job = _job()
    await store.emit_event(job, _event(1))
    await asyncio.sleep(0.01)
    await store.emit_event(job, _event(2))
    await asyncio.wait_for(store.flush_pending_syncs(), timeout=2)
    assert writes[-1]["job_data"]["message"] == "step 2"


async def test_a_terminal_status_is_written_at_once_and_last(writes, monkeypatch):
    monkeypatch.setattr(store, "SYNC_MIN_INTERVAL_SECONDS", 60)
    job = _job()
    await store.emit_event(job, _event(1))
    await store.emit_event(job, _event(2))
    await asyncio.wait_for(store.update_job(job, status=JobStatus.COMPLETED, progress=1.0), timeout=2)
    assert writes[-1]["status"] == JobStatus.COMPLETED.value
    await asyncio.sleep(0.05)
    assert writes[-1]["status"] == JobStatus.COMPLETED.value
    assert job not in store._last_sync_at


async def test_a_change_after_a_write_has_read_the_job_gets_a_write_of_its_own(writes, monkeypatch):
    monkeypatch.setattr(store, "SYNC_MIN_INTERVAL_SECONDS", 0)
    job = _job()
    await store.emit_event(job, _event(1))
    await store.flush_pending_syncs(job)
    await store.emit_event(job, _event(2))
    await store.flush_pending_syncs(job)
    assert [w["job_data"]["message"] for w in writes] == ["step 1", "step 2"]


async def test_the_row_keeps_only_the_newest_events(writes):
    job = _job()
    for n in range(store.EVENTS_KEPT_IN_DB + 30):
        await store.emit_event(job, _event(n))
    await store.update_job(job, status=JobStatus.COMPLETED)
    events = writes[-1]["job_data"]["events"]
    assert len(events) == store.EVENTS_KEPT_IN_DB
    assert events[-1]["seq"] == store.EVENTS_KEPT_IN_DB + 29
    assert store.EVENTS_KEPT_IN_DB >= store.MAX_EVENTS_RETURNED
