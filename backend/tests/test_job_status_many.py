# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Several jobs in one read: ``store.get_jobs`` and ``POST /api/jobs/status``.

The upload dock polls every job an upload made, one per batch of 10 photos. A request per job
ran the API out of its 10 concurrent executions on a 1,439-photo upload (1 Dec 2026), and the
browser read the throttled answers as "Could not reach the server". One request now answers
them all, from one Supabase read, each job as ``GET /api/jobs/{id}`` gives it.
"""

import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

from app.dependencies import get_current_user
from app.jobs import store
from app.routers import jobs
from app.schemas.job import JobStatus
from tests.fake_postgrest import FakeDB

A = "a0000000-0000-4000-8000-000000000001"
B = "a0000000-0000-4000-8000-000000000002"
OTHER = "a0000000-0000-4000-8000-000000000003"
MISSING = "a0000000-0000-4000-8000-000000000009"
T1 = "2026-12-01T06:00:00+00:00"
T2 = "2026-12-01T06:05:00+00:00"


@pytest.fixture(autouse=True)
def _clean_memory():
    store._memory_store.clear()
    store._memory_events.clear()
    yield
    store._memory_store.clear()
    store._memory_events.clear()


def _row(job_id: str, status: str, updated_at: str, user: str = "u1", **extra) -> dict:
    jd = {
        "job_id": job_id,
        "status": status,
        "progress": 0.5,
        "created_at": T1,
        "updated_at": updated_at,
        "user_id": user,
        "kind": "upload",
        "message": f"{job_id[-1]} {status}",
        "events": [{"seq": 0, "type": "progress", "phase": "upload", "message": "Uploading", "timestamp": T1}],
        **extra,
    }
    return {"id": job_id, "status": status, "created_at": T1, "updated_at": updated_at, "job_data": jd}


@pytest.fixture
def db(monkeypatch):
    fake = FakeDB({"api_jobs": [_row(A, "processing", T1), _row(B, "completed", T2), _row(OTHER, "queued", T1, user="u2")]})
    calls = []

    def client():
        calls.append(1)
        return fake.client()

    monkeypatch.setattr(store, "create_service_client", client)
    fake.calls = calls
    return fake


async def test_one_read_answers_every_job_in_the_order_asked(db):
    got = await store.get_jobs([B, A, MISSING, A])
    assert [j.job_id for j in got] == [B, A]
    assert [j.status for j in got] == [JobStatus.COMPLETED, JobStatus.PROCESSING]
    assert got[1].events[0].message == "Uploading" and got[1].event_count == 1
    assert len(db.calls) == 1, "one Supabase read for all the jobs"


async def test_a_newer_memory_copy_wins_as_get_job_keeps_it(db):
    """A job running in this process has written memory first: the older database copy must not undo it."""
    newer = {**_row(A, "processing", "2026-12-01T07:00:00+00:00")["job_data"], "progress": 0.9}
    newer.pop("events")
    store._memory_store[f"job:{A}"] = json.dumps(newer)
    (got,) = await store.get_jobs([A])
    assert got.progress == 0.9


async def test_a_newer_database_copy_replaces_memory(db):
    """The worker finished it: the dock must see it, not this process's stale copy."""
    store._memory_store[f"job:{B}"] = json.dumps({"job_id": B, "status": "queued", "progress": 0.0, "updated_at": T1, "user_id": "u1"})
    (got,) = await store.get_jobs([B])
    assert got.status == JobStatus.COMPLETED


async def test_a_failed_read_still_answers_from_memory(monkeypatch):
    def broken():
        raise RuntimeError("supabase down")

    monkeypatch.setattr(store, "create_service_client", broken)
    store._memory_store[f"job:{A}"] = json.dumps({"job_id": A, "status": "processing", "progress": 0.3, "updated_at": T1, "user_id": "u1"})
    assert [j.job_id for j in await store.get_jobs([A, B])] == [A]


async def test_no_ids_reads_nothing(db):
    assert await store.get_jobs([]) == []
    assert db.calls == []


async def test_a_row_that_no_longer_reads_is_left_out_and_the_rest_still_answer(monkeypatch):
    """A job stored before #564's C5 says "drive_upload" and may hold a "folder_created" event.

    Neither reads any more: that one job answers as not found, and a read of many still answers
    for the others instead of failing as a whole.
    """
    old_events = [
        {"seq": 0, "type": "folder_created", "phase": "drive_upload", "message": "Folder", "timestamp": T1},
        {"seq": 1, "type": "file_success", "phase": "drive_upload", "message": "Uploaded", "timestamp": T1},
    ]
    fake = FakeDB(
        {
            "api_jobs": [
                _row(A, "failed", T2, current_phase="drive_upload", events=old_events),
                _row(B, "completed", T2, current_phase="archive"),
            ]
        }
    )
    monkeypatch.setattr(store, "create_service_client", lambda: fake.client())
    with capture_logs() as logs:
        assert [j.job_id for j in await store.get_jobs([A, B])] == [B]
        assert await store.get_job(A) is None
    assert any(e["event"] == "job_unreadable" and e["job_id"] == A for e in logs)


def _api(user: str = "u1") -> TestClient:
    app = FastAPI()
    app.include_router(jobs.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=user, email="u@ww.ai")
    return TestClient(app)


def test_the_route_answers_the_callers_jobs_and_hides_the_rest(db):
    res = _api().post("/api/jobs/status", json={"job_ids": [A, B, OTHER, MISSING]})
    assert res.status_code == 200, res.text
    listed = res.json()["data"]["jobs"]
    assert [j["job_id"] for j in listed] == [A, B]
    assert listed[0]["message"] == "1 processing" and listed[0]["events"][0]["seq"] == 0
    assert set(listed[0]) >= {"status", "progress", "message", "summary", "result", "events", "event_count", "batch_wait", "gpu_batch"}


@pytest.mark.parametrize("body", [{"job_ids": []}, {"job_ids": ["not-a-uuid"]}, {"job_ids": [A] * (store.MAX_JOBS_PER_READ + 1)}, {}])
def test_the_route_refuses_a_bad_list(db, body):
    assert _api().post("/api/jobs/status", json=body).status_code == 422


async def test_a_long_list_reads_in_parts_of_a_hundred(monkeypatch):
    many = [f"a0000000-0000-4000-8000-{i:012d}" for i in range(150)]
    fake = FakeDB({"api_jobs": [_row(job_id, "queued", T1) for job_id in many]})
    calls = []

    def client():
        calls.append(1)
        return fake.client()

    monkeypatch.setattr(store, "create_service_client", client)
    got = await store.get_jobs(many)
    assert [j.job_id for j in got] == many
    assert len(calls) == 2
