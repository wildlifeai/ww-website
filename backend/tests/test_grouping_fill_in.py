# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The Wildlife Brain's groups come without asking (#652): the Clusters page's counts for a
deployment with no groups, and the nightly fill-in that groups the deployments an AI run left
without them, a lease's worth of crops a night."""

from datetime import datetime, timezone
from types import SimpleNamespace

from app.config import settings
from app.domain import embedding_lifecycle
from app.jobs import definitions, dispatch, grouping_fill_in
from tests.fake_postgrest import FakeDB


def _deployment(dep: str, created: str, deleted: bool = False) -> dict:
    return {"id": dep, "created_at": f"2026-1{created}T00:00:00+00:00", "deleted_at": "2026-12-01T00:00:00+00:00" if deleted else None}


def _photos(dep: str, crops: int, plain: int = 0) -> tuple[list[dict], list[dict]]:
    media = [{"id": f"{dep}-m{i}", "deployment_id": dep, "deleted_at": None} for i in range(crops + plain)]
    assets = [{"media_id": f"{dep}-m{i}", "animal_crop_url": f"crops/{dep}-{i}.jpg" if i < crops else None} for i in range(crops + plain)]
    return media, assets


def _db() -> FakeDB:
    """d1 grouped, d2 three crops, d3 photos and no animals, d4 two crops and an AI job waiting,
    d5 deleted, d6 five crops and only a failed run, d7 one crop; oldest first in that order."""
    deployments = [
        _deployment("d1", "1-01"),
        _deployment("d2", "1-02"),
        _deployment("d3", "1-03"),
        _deployment("d4", "1-04"),
        _deployment("d5", "1-05", deleted=True),
        _deployment("d6", "1-06"),
        _deployment("d7", "1-07"),
    ]
    media, assets = [], []
    for dep, crops, plain in [("d1", 4, 0), ("d2", 3, 2), ("d3", 0, 6), ("d4", 2, 0), ("d5", 3, 0), ("d6", 5, 0), ("d7", 1, 0)]:
        m, a = _photos(dep, crops, plain)
        media += m
        assets += a
    media.append({"id": "d2-gone", "deployment_id": "d2", "deleted_at": "2026-12-01T00:00:00+00:00"})
    assets.append({"media_id": "d2-gone", "animal_crop_url": "crops/gone.jpg"})
    return FakeDB(
        {
            "deployments": deployments,
            "media": media,
            "media_assets": assets,
            "embedding_runs": [
                {"id": "r1", "deployment_id": "d1", "status": "complete"},
                {"id": "r6", "deployment_id": "d6", "status": "failed"},
            ],
            "api_jobs": [
                {"id": "j1", "status": "queued", "job_data": {"kind": "ai_pipeline", "deployment_ids": ["d4"]}},
                {"id": "j2", "status": "completed", "job_data": {"kind": "ai_pipeline", "deployment_ids": ["d2"]}},
            ],
        }
    )


# ── The Clusters page's counts ───────────────────────────────────────


def test_a_deployment_counts_its_live_photos_and_their_animal_crops():
    db = _db()
    assert embedding_lifecycle.photos_and_crops(db, "d2") == (5, 3)
    assert embedding_lifecycle.photos_and_crops(db, "d3") == (6, 0)
    assert embedding_lifecycle.photos_and_crops(db, "nope") == (0, 0)


def test_the_clusters_answer_counts_only_before_a_run(monkeypatch):
    from fastapi.testclient import TestClient

    from app.authz import require_deployment_access
    from app.dependencies import get_current_user
    from app.main import app
    from app.routers import brain

    db = _db()
    monkeypatch.setattr(brain, "create_service_client", db.client)
    overrides = {get_current_user: lambda: SimpleNamespace(id="u1"), require_deployment_access: lambda: None}
    app.dependency_overrides.update(overrides)
    try:
        client = TestClient(app)
        assert client.get("/api/brain/clusters/d2").json()["data"] == {"embedding_run_id": None, "clusters": [], "photos": 5, "crops": 3}
        grouped = client.get("/api/brain/clusters/d1").json()["data"]
        assert (grouped["embedding_run_id"], grouped["photos"], grouped["crops"]) == ("r1", None, None)
    finally:
        for dep in overrides:
            app.dependency_overrides.pop(dep, None)


# ── Which deployments ────────────────────────────────────────────────


def test_the_fill_in_takes_ungrouped_deployments_with_crops_oldest_first():
    # d1 is grouped, d3 has no animals, d4 has a job waiting, d5 is deleted; a failed run is no grouping.
    assert embedding_lifecycle.ungrouped_deployments(_db(), max_crops=100) == [("d2", 3), ("d6", 5), ("d7", 1)]


def test_the_fill_in_stops_at_a_lease_of_crops_but_always_takes_one():
    assert embedding_lifecycle.ungrouped_deployments(_db(), max_crops=8) == [("d2", 3), ("d6", 5)]
    assert embedding_lifecycle.ungrouped_deployments(_db(), max_crops=7) == [("d2", 3)]
    assert embedding_lifecycle.ungrouped_deployments(_db(), max_crops=1) == [("d2", 3)]


async def test_each_deployment_gets_its_own_grouping_job(monkeypatch):
    db = _db()
    made, queued = [], []

    async def _create_job(**kw):
        made.append(kw)
        return f"job{len(made)}"

    async def _enqueue(name, *args, **kw):
        queued.append((name, args))
        return "batch"

    monkeypatch.setattr("app.services.supabase_client.create_service_client", db.client)
    monkeypatch.setattr("app.jobs.store.create_job", _create_job)
    monkeypatch.setattr("app.jobs.dispatch.enqueue_job", _enqueue)
    monkeypatch.setattr(settings, "BATCH_LEASE_MAX_PHOTOS", 8)
    assert await grouping_fill_in.queue_groupings() == [("d2", 3), ("d6", 5)]
    assert [(m["kind"], m["deployment_ids"]) for m in made] == [("embedding", ["d2"]), ("embedding", ["d6"])]
    assert queued == [("embed_deployment_job", ("job1", "d2")), ("embed_deployment_job", ("job2", "d6"))]


# ── When ─────────────────────────────────────────────────────────────


def test_the_fill_in_runs_in_its_hour_once_a_day():
    at = datetime(2026, 12, 4, grouping_fill_in.HOUR_UTC, 5, tzinfo=timezone.utc)
    assert grouping_fill_in.due(at, None)
    assert grouping_fill_in.due(at, "2026-12-03T13:00:00+00:00")
    assert not grouping_fill_in.due(at, "2026-12-04T13:00:00+00:00")
    assert not grouping_fill_in.due(at.replace(hour=grouping_fill_in.HOUR_UTC + 1), None)


async def test_the_tick_queues_the_fill_in_once(monkeypatch):
    made, queued = [], []
    last: list = [None]

    async def _create_job(**kw):
        made.append(kw)
        last[0] = "2026-12-04T13:00:00+00:00"
        return "fill1"

    async def _enqueue(name, *args, **kw):
        queued.append((name, args))
        return "lambda"

    monkeypatch.setattr(grouping_fill_in, "_last_run", lambda: last[0])
    monkeypatch.setattr("app.jobs.store.create_job", _create_job)
    monkeypatch.setattr("app.jobs.dispatch.enqueue_job", _enqueue)
    at = datetime(2026, 12, 4, grouping_fill_in.HOUR_UTC, 5, tzinfo=timezone.utc)
    assert await grouping_fill_in.maybe_queue_nightly(at.replace(hour=grouping_fill_in.HOUR_UTC - 1)) is None
    assert await grouping_fill_in.maybe_queue_nightly(at) == "fill1"
    assert await grouping_fill_in.maybe_queue_nightly(at.replace(minute=20)) is None
    assert [m["kind"] for m in made] == [grouping_fill_in.JOB_KIND]
    assert queued == [("grouping_fill_in_job", ("fill1",))]


async def test_the_fill_in_job_runs_on_the_cpu_function_and_says_what_it_queued(monkeypatch):
    assert definitions.grouping_fill_in_job in definitions.JOBS
    assert "grouping_fill_in_job" in dispatch.IN_PROCESS_JOBS and "grouping_fill_in_job" not in dispatch.BATCH_JOBS
    updates = []

    async def _queue():
        return [("d2", 3), ("d6", 5)]

    async def _update(job_id, **kw):
        updates.append(kw)

    monkeypatch.setattr(grouping_fill_in, "queue_groupings", _queue)
    monkeypatch.setattr(definitions, "update_job", _update)
    await definitions.grouping_fill_in_job("fill1")
    assert updates[-1]["status"] == definitions.JobStatus.COMPLETED
    assert updates[-1]["message"] == "Grouping queued for 2 deployment(s), 8 crops"
