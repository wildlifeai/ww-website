# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The GPS rewrite of a corrected deployment's archived originals (#582): domain/gps_rewrite.py and
jobs/gps_rewrite.py. S3 is a dict behind the boto3 calls the object store makes, the database
:class:`FakeDB`, and the originals a real WW500 frame."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock

import pytest
from botocore.exceptions import ClientError

from app.config import settings
from app.domain import gps_rewrite, media_resolver
from app.domain.exif import parse_exif_from_bytes
from app.domain.exif_gps import write_gps
from app.jobs import gps_rewrite as job
from app.schemas.job import JobStatus
from app.services import object_store
from tests.fake_postgrest import FakeDB

ROOT = Path(__file__).resolve().parents[2]
WW500 = (ROOT / "test-fixtures/camera-trap/sdcard/dev-sdcard/MEDIA/32f55229/IMAGES.000/A273D740.JPG").read_bytes()
BUCKET = "ww-test-media"
PROJECT, OFF = "p0000000-0000-0000-0000-000000000001", "p0000000-0000-0000-0000-000000000002"
DEP, DEP_OFF, OTHER = "d0000000-0000-0000-0000-00000000000a", "d0000000-0000-0000-0000-00000000000b", "d0000000-0000-0000-0000-00000000000c"
POINT = (-41.2865, 174.7762, 23.5)
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _key(dep: str, name: str, project: str = PROJECT) -> str:
    return f"originals/{project}/{dep}/{name}.jpg"


class FakeS3:
    """GetObject and PutObject over a dict; a PUT checks its Content-MD5 as S3 does."""

    def __init__(self, objects: dict[str, bytes]) -> None:
        self.objects = dict(objects)
        self.puts: list[str] = []

    def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803 - boto3's keyword names
        assert Bucket == BUCKET
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": SimpleNamespace(read=lambda k=Key: self.objects[k]), "ContentType": "image/jpeg"}

    def put_object(self, Bucket: str, Key: str, Body: bytes, ContentType: str = "", ContentMD5: Optional[str] = None, Metadata=None, **extra) -> dict:  # noqa: N803
        assert Bucket == BUCKET and ContentType == "image/jpeg"
        assert ContentMD5 == base64.b64encode(hashlib.md5(Body, usedforsecurity=False).digest()).decode()
        self.objects[Key] = Body
        self.puts.append(Key)
        return {}


@pytest.fixture
def world(monkeypatch):
    """A corrected deployment of a project that records GPS, and its photos: two in S3 (one at 0,0, one
    already at the point), one with an old Google Drive path, one whose object is gone, one in another deployment's
    folder, one that is not a JPEG, one deleted."""
    s3 = FakeS3(
        {
            _key(DEP, "m1"): WW500,
            _key(DEP, "m2"): write_gps(WW500, *POINT),
            _key(DEP, "m6"): b"not a jpeg",
            _key(OTHER, "m5"): WW500,
            _key(DEP, "m7"): WW500,
        }
    )
    monkeypatch.setattr(settings, "S3_BUCKET", BUCKET)
    object_store.set_s3_client(s3)
    media_resolver._folders_cache.clear()
    s3_path = lambda key: f"s3://{BUCKET}/{key}"  # noqa: E731
    db = FakeDB(
        {
            "projects": [{"id": PROJECT, "record_gps_in_images": True}, {"id": OFF, "record_gps_in_images": False}],
            "deployments": [
                {
                    "id": DEP,
                    "project_id": PROJECT,
                    "latitude": POINT[0],
                    "longitude": POINT[1],
                    "altitude": POINT[2],
                    "location_changed_at": _iso(NOW),
                },
                {"id": DEP_OFF, "project_id": OFF, "latitude": 1.0, "longitude": 2.0, "location_changed_at": _iso(NOW)},
                {"id": OTHER, "project_id": PROJECT, "latitude": 1.0, "longitude": 2.0},
            ],
            "media": [
                {"id": "m1", "deployment_id": DEP, "file_path": s3_path(_key(DEP, "m1"))},
                {"id": "m2", "deployment_id": DEP, "file_path": s3_path(_key(DEP, "m2"))},
                {"id": "m3", "deployment_id": DEP, "file_path": "gdrive://1AbCdEf"},
                {"id": "m4", "deployment_id": DEP, "file_path": s3_path(_key(DEP, "m4"))},
                {"id": "m5", "deployment_id": DEP, "file_path": s3_path(_key(OTHER, "m5"))},
                {"id": "m6", "deployment_id": DEP, "file_path": s3_path(_key(DEP, "m6"))},
                {"id": "m7", "deployment_id": DEP, "file_path": s3_path(_key(DEP, "m7")), "deleted_at": _iso(NOW)},
            ],
            "deployment_moves": [],
            "api_jobs": [],
        }
    )
    monkeypatch.setattr("app.services.supabase_client.create_service_client", db.client)
    yield SimpleNamespace(s3=s3, db=db)
    object_store.set_s3_client(None)
    media_resolver._folders_cache.clear()


def _gps(data: bytes) -> tuple[float, float]:
    parsed = parse_exif_from_bytes(data)
    return parsed["latitude"], parsed["longitude"]


# ── Which deployments are due ────────────────────────────────────────


def _job(created: datetime, status: str, dep: str = DEP) -> dict:
    return {"status": status, "created_at": _iso(created), "job_data": {"kind": gps_rewrite.JOB_KIND, "deployment_ids": [dep]}}


CHANGED = NOW - timedelta(hours=3)


@pytest.mark.parametrize(
    ("jobs", "due"),
    [
        ([], True),
        ([_job(CHANGED + timedelta(minutes=5), "completed")], False),
        ([_job(CHANGED + timedelta(minutes=5), "completed_with_errors")], False),
        ([_job(CHANGED - timedelta(minutes=5), "completed")], True),  # corrected again since
        ([_job(CHANGED - timedelta(minutes=5), "processing")], False),  # one at a time
        ([_job(CHANGED + timedelta(minutes=5), "queued")], False),
        ([_job(NOW - timedelta(minutes=10), "failed")], False),  # tried again after an hour
        ([_job(NOW - timedelta(minutes=70), "failed")], True),
        ([_job(CHANGED + timedelta(minutes=m), "failed") for m in (1, 2, 3)], False),  # three tries per correction
        ([_job(CHANGED - timedelta(minutes=m), "failed") for m in (1, 2, 3)], True),  # those were for an older one
        ([_job(CHANGED + timedelta(minutes=5), "completed", dep=OTHER)], True),  # another deployment's
    ],
)
def test_due_deployments(jobs, due):
    deployments = [{"id": DEP, "location_changed_at": _iso(CHANGED)}]
    assert gps_rewrite.due_deployments(deployments, jobs, NOW) == ([DEP] if due else [])


def test_the_oldest_corrections_go_first_and_a_tick_takes_ten():
    deployments = [{"id": f"d{i:02d}", "location_changed_at": _iso(NOW - timedelta(minutes=i))} for i in range(15)]
    deployments.append({"id": "never", "location_changed_at": None})
    due = gps_rewrite.due_deployments(deployments, [], NOW)
    assert due == [f"d{i:02d}" for i in range(14, 4, -1)]


def test_due_now_reads_recent_corrections_of_projects_that_record_gps(world):
    world.db.tables["deployments"] += [
        {"id": "old", "project_id": PROJECT, "latitude": 1.0, "longitude": 2.0, "location_changed_at": _iso(NOW - timedelta(days=40))},
        {"id": "gone", "project_id": PROJECT, "latitude": 1.0, "longitude": 2.0, "location_changed_at": _iso(NOW), "deleted_at": _iso(NOW)},
        {"id": "nowhere", "project_id": PROJECT, "latitude": None, "longitude": None, "location_changed_at": _iso(NOW)},
    ]
    assert gps_rewrite.due_now(world.db, NOW) == [DEP]
    world.db.tables["api_jobs"].append({"id": "j1", **_job(NOW + timedelta(seconds=1), "completed")})
    assert gps_rewrite.due_now(world.db, NOW) == []


# ── The rewrite ─────────────────────────────────────────────────────


async def test_a_run_writes_the_point_into_each_original_in_s3_at_its_key(world):
    batch = await gps_rewrite.run(DEP)

    assert batch.counts == {"rewritten": 1, "unchanged": 1, "not_in_s3": 2, "missing": 1, "failed": 1}
    assert world.s3.puts == [_key(DEP, "m1")]
    assert _gps(world.s3.objects[_key(DEP, "m1")]) == POINT[:2]
    assert world.s3.objects[_key(OTHER, "m5")] == WW500  # another deployment's folder is not written
    assert world.s3.objects[_key(DEP, "m7")] == WW500  # a deleted photo is left
    assert [(p["media_id"], p["outcome"]) for p in batch.problems] == [("m4", "missing"), ("m6", "failed")]
    assert batch.cursor is None and batch.location_changed_at == _iso(NOW)


async def test_a_second_run_writes_nothing(world):
    await gps_rewrite.run(DEP)
    world.s3.puts.clear()
    batch = await gps_rewrite.run(DEP)
    assert world.s3.puts == [] and batch.counts.get("rewritten", 0) == 0 and batch.counts["unchanged"] == 2


async def test_nothing_is_written_for_a_project_without_gps_or_a_gone_deployment(world):
    assert (await gps_rewrite.run(DEP_OFF)).skipped
    assert (await gps_rewrite.run("d-unknown")).skipped
    assert world.s3.puts == []


async def test_a_run_stops_on_its_budget_with_a_cursor(world):
    ticks = iter([0.0, 0.0, 1e6])
    batch = await gps_rewrite.run(DEP, clock=lambda: next(ticks, 1e6))
    assert batch.cursor == "m2" and sum(batch.counts.values()) == 2
    rest = await gps_rewrite.run(DEP, cursor=batch.cursor)
    assert sum(rest.counts.values()) == 4 and rest.cursor is None


def test_summary():
    assert gps_rewrite.summary({}) == "GPS rewritten in 0 photos"
    assert gps_rewrite.summary({"rewritten": 1, "not_in_s3": 1200, "failed": 2}) == "GPS rewritten in 1 photo, 1,200 not in S3, 2 failed"


# ── The job ─────────────────────────────────────────────────────────


@pytest.fixture
def jobs(monkeypatch):
    """The job store and the dispatch, in memory; a queued batch runs when the test says."""
    state: dict[str, dict[str, Any]] = {"J1": {"status": JobStatus.QUEUED}}
    queued: list[tuple[tuple, dict]] = []

    async def update_job(job_id, **kwargs):
        state[job_id].update({k: v for k, v in kwargs.items() if v is not None})

    async def get_job(job_id):
        return SimpleNamespace(status=state[job_id]["status"]) if job_id in state else None

    async def enqueue_job(name, *args, **kwargs):
        assert name == "rewrite_gps_job"
        assert state[args[0]].pop("next_call_queued", False)  # the write before it recorded it for the reaper (#730)
        queued.append((args, kwargs))
        return "lambda"

    monkeypatch.setattr(job, "update_job", update_job)
    monkeypatch.setattr(job, "get_job", get_job)
    monkeypatch.setattr("app.jobs.dispatch.enqueue_job", enqueue_job)
    return SimpleNamespace(state=state, queued=queued)


async def test_the_job_queues_itself_until_every_photo_is_done(world, jobs, monkeypatch):
    real_run = gps_rewrite.run

    async def two_photos_a_call(*args, **kwargs):
        ticks = iter([0.0, 0.0, 1e6])
        return await real_run(*args, **{**kwargs, "clock": lambda: next(ticks, 1e6)})

    monkeypatch.setattr(gps_rewrite, "run", two_photos_a_call)
    await job.rewrite_gps_job("J1", DEP)
    calls = 1
    while jobs.queued:
        args, kwargs = jobs.queued.pop()
        assert args == ("J1", DEP) and json.loads(json.dumps(kwargs)) == kwargs  # it travels in a Lambda event
        await job.rewrite_gps_job(*args, **kwargs)
        calls += 1

    final = jobs.state["J1"]
    assert calls == 4  # six photos, two a call, and a last call that finds none left
    assert final["status"] == JobStatus.COMPLETED_WITH_ERRORS and final["progress"] == 1.0
    assert final["message"] == "GPS rewritten in 1 photo, 1 already right, 2 not in S3, 1 missing from S3, 1 failed"
    assert final["result"]["location_changed_at"] == _iso(NOW)


async def test_a_job_for_a_project_without_gps_completes_with_its_reason(world, jobs):
    await job.rewrite_gps_job("J1", DEP_OFF)
    assert jobs.state["J1"]["status"] == JobStatus.COMPLETED and "records no GPS" in jobs.state["J1"]["message"]


async def test_a_finished_job_is_not_continued(world, jobs):
    jobs.state["J1"]["status"] = JobStatus.FAILED
    await job.rewrite_gps_job("J1", DEP, cursor="m2")
    assert world.s3.puts == [] and jobs.state["J1"]["status"] == JobStatus.FAILED


async def test_a_failed_read_fails_the_job(world, jobs, monkeypatch):
    monkeypatch.setattr(gps_rewrite, "run", AsyncMock(side_effect=RuntimeError("database down")))
    await job.rewrite_gps_job("J1", DEP)
    assert jobs.state["J1"]["status"] == JobStatus.FAILED and jobs.state["J1"]["error"] == "database down"


async def test_the_tick_queues_each_due_deployment_once(world, monkeypatch):
    made: list[dict] = []
    queued: list[tuple] = []

    async def create_job(**kwargs):
        made.append(kwargs)
        world.db.tables["api_jobs"].append({"id": "J9", "status": "queued", "created_at": _iso(NOW), "job_data": kwargs})
        return "J9"

    async def enqueue_job(name, *args, **kwargs):
        queued.append((name, args))
        return "lambda"

    monkeypatch.setattr(job, "create_job", create_job)
    monkeypatch.setattr("app.jobs.dispatch.enqueue_job", enqueue_job)
    assert await job.maybe_queue(NOW) == [DEP]
    assert await job.maybe_queue(NOW) == []
    assert made == [{"kind": "gps_rewrite", "label": "GPS rewrite, deployment d0000000", "deployment_ids": [DEP]}]
    assert queued == [("rewrite_gps_job", ("J9", DEP))]


async def test_the_tick_survives_a_failed_read(monkeypatch):
    monkeypatch.setattr(gps_rewrite, "due_now", lambda *_: (_ for _ in ()).throw(RuntimeError("down")))
    assert await job.maybe_queue(NOW) == []
