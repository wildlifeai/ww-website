# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""A project or platform reprocess on AWS queues one embed batch per deployment (#464).

The ``cpu`` function, where ``reprocess_project_job`` and ``reprocess_all_job`` run under
``WORKER_BACKEND=lambda``, cannot run DINOv3. Each deployment instead waits for the REANNZ batch
as a ``reprocess_deployment_job`` of its own, owned by the caller, and the parent job closes once
they are queued. Off AWS the jobs re-embed in their own process, as before.
"""

import pytest

from app.config import settings
from app.domain import embedding_lifecycle
from app.jobs import definitions, store
from app.schemas.job import JobStatus
from tests.fake_postgrest import FakeDB

PROJECT = "b0000000-0000-4000-8000-000000000001"
OTHER = "b0000000-0000-4000-8000-000000000002"
DEP_A = "d0000000-0000-4000-8000-00000000000a"
DEP_B = "d0000000-0000-4000-8000-00000000000b"
DEP_GONE = "d0000000-0000-4000-8000-00000000000c"
DEP_OTHER = "d0000000-0000-4000-8000-00000000000d"


@pytest.fixture(autouse=True)
def _clean_memory():
    store._memory_store.clear()
    store._memory_events.clear()
    yield
    store._memory_store.clear()
    store._memory_events.clear()


@pytest.fixture
def db(monkeypatch):
    fake = FakeDB(
        {
            "api_jobs": [],
            "deployments": [
                {"id": DEP_A, "project_id": PROJECT, "deleted_at": None},
                {"id": DEP_B, "project_id": PROJECT, "deleted_at": None},
                {"id": DEP_GONE, "project_id": PROJECT, "deleted_at": "2026-11-01T00:00:00+00:00"},
                {"id": DEP_OTHER, "project_id": OTHER, "deleted_at": None},
            ],
        }
    )
    monkeypatch.setattr(store, "create_service_client", fake.client)
    monkeypatch.setattr("app.services.supabase_client.create_service_client", fake.client)
    monkeypatch.setattr(settings, "BATCH_MAX_WAIT_MINUTES", 60)
    monkeypatch.setattr(settings, "BATCH_CRON_INTERVAL_MINUTES", 240)
    monkeypatch.setattr(settings, "BATCH_CRON_UTC_TIMES", "")
    return fake


@pytest.fixture
def on_aws(monkeypatch):
    monkeypatch.setattr(settings, "WORKER_BACKEND", "lambda")

    async def _embeds_here(*a, **k):
        pytest.fail("the cpu function tried to embed")

    monkeypatch.setattr(embedding_lifecycle, "reprocess_deployment", _embeds_here)


async def _queued_children(db) -> dict[str, dict]:
    """The batch jobs in ``api_jobs`` by deployment, as the cluster's lease reads them."""
    await store.flush_pending_syncs()
    rows = [r for r in db.rows("api_jobs") if (r["job_data"].get("dispatch") or {}).get("backend") == "batch"]
    return {r["job_data"]["dispatch"]["args"][0]: r for r in rows}


async def test_a_project_reprocess_on_aws_queues_one_embed_batch_per_deployment(db, on_aws):
    parent = await store.create_job(user_id="u1", kind="ai_reprocess", label="Reprocess project")
    await definitions.reprocess_project_job(parent, PROJECT, "dinov3-vits")

    children = await _queued_children(db)
    assert sorted(children) == [DEP_A, DEP_B]
    for dep, row in children.items():
        jd = row["job_data"]
        assert row["status"] == "queued"
        assert jd["dispatch"]["name"] == "reprocess_deployment_job" and jd["dispatch"]["kind"] == "embed"
        assert jd["dispatch"]["args"] == [dep, "dinov3-vits"]
        assert (jd["user_id"], jd["kind"], jd["deployment_ids"]) == ("u1", "ai_reprocess", [dep])

    job = await store.get_job(parent)
    assert job is not None and job.status == JobStatus.COMPLETED
    assert job.message == "Queued 2 deployment(s) for the next GPU run, usually within 5 hours"
    assert job.result is not None and sorted(job.result["job_ids"]) == sorted(r["id"] for r in children.values())


async def test_a_platform_reprocess_on_aws_covers_every_live_deployment(db, on_aws):
    parent = await store.create_job(user_id="admin", kind="ai_reprocess", label="Reprocess all deployments")
    await definitions.reprocess_all_job(parent, None)

    assert sorted(await _queued_children(db)) == [DEP_A, DEP_B, DEP_OTHER]
    job = await store.get_job(parent)
    assert job is not None and job.status == JobStatus.COMPLETED and job.result is not None and len(job.result["job_ids"]) == 3


async def test_a_project_without_deployments_queues_nothing(db, on_aws):
    parent = await store.create_job(user_id="u1", kind="ai_reprocess", label="Reprocess project")
    await definitions.reprocess_project_job(parent, "b0000000-0000-4000-8000-0000000000ff", None)

    assert await _queued_children(db) == {}
    job = await store.get_job(parent)
    assert job is not None and job.status == JobStatus.COMPLETED and job.message == "No deployments to reprocess"


async def test_off_aws_a_project_reprocess_still_embeds_each_deployment_here(db, monkeypatch):
    monkeypatch.setattr(settings, "WORKER_BACKEND", "local")
    embedded = []

    async def _reprocess(dep, model_name=None, created_by=None, progress=None):
        embedded.append((dep, model_name))
        return {"image_count": 0}

    monkeypatch.setattr(embedding_lifecycle, "reprocess_deployment", _reprocess)
    parent = await store.create_job(user_id="u1", kind="ai_reprocess", label="Reprocess project")
    await definitions.reprocess_project_job(parent, PROJECT, None)

    assert sorted(embedded) == [(DEP_A, None), (DEP_B, None)]
    assert await _queued_children(db) == {}
    job = await store.get_job(parent)
    assert job is not None and job.status == JobStatus.COMPLETED and job.message == "Reprocessed 2 deployments"
