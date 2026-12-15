# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""An archived project takes no new photos and no new AI work (#657).

Each route that adds photos or starts AI work in a project answers ``409 PROJECT_ARCHIVED`` for an
archived one and works as before for an active one. A batch job queued before the archive ends at
the claim instead of being leased, and the nightly grouping fill-in skips archived projects.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.domain import batch_lease, embedding_lifecycle, project_archive, upload_intake
from app.domain.project_archive import MESSAGE, ProjectArchived
from app.jobs import dispatch, store
from app.services import locks, object_store
from tests.fake_postgrest import FakeDB

USER = SimpleNamespace(id="u1", email="t@wildlife.ai", email_confirmed_at="2026-01-01T00:00:00Z", app_metadata={}, user_metadata={})
ACTIVE, ARCHIVED = "p-active", "p-archived"
DEP_ACTIVE = "d0000000-0000-4000-8000-000000000001"
DEP_ARCHIVED = "d0000000-0000-4000-8000-000000000002"


def _db() -> FakeDB:
    return FakeDB(
        {
            "projects": [
                {"id": ACTIVE, "name": "Kiwi", "is_archived": False, "is_active": True},
                {"id": ARCHIVED, "name": "Old survey", "is_archived": True, "is_active": False},
            ],
            "deployments": [
                {
                    "id": DEP_ACTIVE,
                    "project_id": ACTIVE,
                    "deployment_start": "2026-11-01T00:00:00Z",
                    "location_name": "Ridge",
                    "created_at": "2026-11-01",
                },
                {
                    "id": DEP_ARCHIVED,
                    "project_id": ARCHIVED,
                    "deployment_start": "2026-10-01T00:00:00Z",
                    "location_name": "Creek",
                    "created_at": "2026-10-01",
                },
            ],
            "media": [{"id": "m-active", "deployment_id": DEP_ACTIVE}, {"id": "m-archived", "deployment_id": DEP_ARCHIVED}],
        }
    )


def _refused(resp) -> bool:
    return resp.status_code == 409 and resp.json() == {"error": {"code": "PROJECT_ARCHIVED", "message": MESSAGE, "retryable": False}}


# ── the lookup ───────────────────────────────────────────────────────


def test_the_lookups_find_the_archived_projects_deployments_and_photos():
    db = _db()
    assert project_archive.archived_project_ids(db, [ACTIVE, ARCHIVED, None, "nope"]) == {ARCHIVED}
    assert project_archive.archived_deployment_ids(db, [DEP_ACTIVE, DEP_ARCHIVED, DEP_ARCHIVED]) == {DEP_ARCHIVED}
    assert project_archive.archived_media_ids(db, ["m-active", "m-archived"]) == {"m-archived"}
    assert project_archive.archived_deployment_ids(db, []) == set()


async def test_refuse_if_archived_raises_only_for_an_archived_project(monkeypatch):
    db = _db()
    monkeypatch.setattr(project_archive, "create_service_client", db.client)
    await project_archive.refuse_if_archived(project_ids=[ACTIVE], deployment_ids=[DEP_ACTIVE], media_ids=["m-active"])
    for kwargs in ({"project_ids": [ARCHIVED]}, {"deployment_ids": [DEP_ACTIVE, DEP_ARCHIVED]}, {"media_ids": ["m-archived"]}):
        with pytest.raises(ProjectArchived):
            await project_archive.refuse_if_archived(**kwargs)
    before = len(db.requests)
    await project_archive.refuse_if_archived()  # nothing named, nothing read
    assert len(db.requests) == before


# ── the routes ───────────────────────────────────────────────────────


@pytest.fixture
def api(monkeypatch):
    """The app with auth and the access checks passed, the archive lookup on ``_db()``, and the
    work each route would queue captured instead."""
    from app.authz import require_deployment_write, require_project_write
    from app.dependencies import get_current_user, get_verified_user
    from app.main import app
    from app.middleware.rate_limit import limiter
    from app.routers import media, pipeline, uploads

    monkeypatch.setattr(project_archive, "create_service_client", _db().client)
    monkeypatch.setattr(pipeline, "assert_write", AsyncMock())
    monkeypatch.setattr(pipeline, "start_pipeline_run", AsyncMock(return_value="job-1"))

    async def writable(_user_id, ids):
        return list(ids)

    monkeypatch.setattr(media, "writable_media_ids", writable)
    monkeypatch.setattr(media, "start_selected_run", AsyncMock(return_value=("job-1", [DEP_ACTIVE])))
    monkeypatch.setattr(uploads, "assert_access", AsyncMock())
    monkeypatch.setattr(object_store, "presign_post", lambda key, cap, ttl, content_type: {"url": "https://s3", "fields": {"key": key}})
    monkeypatch.setattr(store, "create_job", AsyncMock(return_value="job-1"))
    monkeypatch.setattr(dispatch, "enqueue_job", AsyncMock(return_value="local"))
    overrides = {
        get_current_user: lambda: USER,
        get_verified_user: lambda: USER,
        require_deployment_write: lambda: None,
        require_project_write: lambda: None,
    }
    app.dependency_overrides.update(overrides)
    limiter.reset()
    yield TestClient(app)
    for dep in overrides:
        app.dependency_overrides.pop(dep, None)


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/pipeline/run", lambda dep, media: {"deployment_id": dep}),
        ("/api/media/run-selected", lambda dep, media: {"media_ids": [media]}),
        ("/api/brain/embed/{dep}", lambda dep, media: {}),
        ("/api/brain/reprocess/deployment/{dep}", lambda dep, media: {}),
    ],
)
def test_an_ai_run_is_refused_in_an_archived_project_and_queued_in_an_active_one(api, path, body):
    archived = api.post(path.format(dep=DEP_ARCHIVED), json=body(DEP_ARCHIVED, "m-archived"))
    assert _refused(archived), archived.text
    active = api.post(path.format(dep=DEP_ACTIVE), json=body(DEP_ACTIVE, "m-active"))
    assert active.status_code == 200, active.text
    assert active.json()["data"]["job_id"] == "job-1"


def test_a_project_reprocess_is_refused_when_the_project_is_archived(api):
    assert _refused(api.post(f"/api/brain/reprocess/project/{ARCHIVED}", json={}))
    active = api.post(f"/api/brain/reprocess/project/{ACTIVE}", json={})
    assert active.status_code == 200 and active.json()["data"]["job_id"] == "job-1"


def test_run_ai_again_is_refused_when_any_photo_is_in_an_archived_project(api):
    assert _refused(api.post("/api/media/run-selected", json={"media_ids": ["m-active", "m-archived"]}))


def test_presign_refuses_photos_assigned_to_a_deployment_of_an_archived_project(api, monkeypatch):
    monkeypatch.setattr(settings, "OBJECT_STORE_BACKEND", "s3")
    files = [{"name": "a.jpg", "size": 10, "content_type": "image/jpeg"}]
    assert _refused(api.post("/api/uploads/presign", json={"purpose": "photos", "files": files, "deployment_id": DEP_ARCHIVED}))
    for extra in ({"deployment_id": DEP_ACTIVE}, {}):
        resp = api.post("/api/uploads/presign", json={"purpose": "photos", "files": files, **extra})
        assert resp.status_code == 200, resp.text
        assert len(resp.json()["files"]) == 1


@pytest.fixture
def intake(monkeypatch):
    """``POST /api/exif/parse`` with an archive, a confirmed user, the deployments in ``_db()``,
    and the photos' bytes and the queued job captured."""
    from app.routers import exif

    db = _db()
    stored: list[bytes] = []
    queued: list[str] = []

    async def user(_request, _authorization):
        return USER

    async def classify(_user_id, ids):
        return {i: "valid" for i in ids}

    async def store_blob(_blob_id, content, metadata):
        stored.append(content)

    async def enqueue(name, job_id, payload):
        queued.append(name)

    monkeypatch.setattr(settings, "S3_BUCKET", "bucket")
    monkeypatch.setattr(exif, "get_optional_user", user)
    monkeypatch.setattr(exif, "classify_deployment_access", classify)
    monkeypatch.setattr(upload_intake, "create_service_client", db.client)
    monkeypatch.setattr(upload_intake, "store_blob", store_blob)
    monkeypatch.setattr(upload_intake, "create_job", AsyncMock(return_value="job-1"))
    monkeypatch.setattr(upload_intake, "enqueue_job", enqueue)
    return SimpleNamespace(stored=stored, queued=queued)


def _parse(client, deployment_id: str):
    """One photo with no deployment in its EXIF, assigned to ``deployment_id``."""
    return client.post(
        "/api/exif/parse",
        files=[("files", ("A0000040.JPG", b"\xff\xd8\xff\xd9", "image/jpeg"))],
        data={"archive": "true", "assigned_deployment_id": deployment_id},
    )


def test_an_upload_into_an_archived_project_is_refused_and_stores_nothing(client, intake):
    assert _refused(_parse(client, DEP_ARCHIVED))
    assert intake.stored == [] and intake.queued == []


def test_an_upload_into_an_active_project_is_stored(client, intake):
    resp = _parse(client, DEP_ACTIVE)
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["upload_job"]["job_id"] == "job-1"
    assert intake.stored == [b"\xff\xd8\xff\xd9"] and intake.queued == ["upload_images_job"]


# ── queued work ──────────────────────────────────────────────────────


def _queued_row(job_id: str, deployments: list[str]) -> dict:
    at = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    dispatch_record = {"backend": "batch", "name": "annotate_deployments_job", "kind": "annotate", "args": [deployments, "u1"], "kwargs": {}}
    return {"id": job_id, "status": "queued", "created_at": at, "job_data": {"dispatch": {**dispatch_record, "queued_at": at, "not_before": at}}}


@pytest.fixture
def claiming(monkeypatch):
    """``batch_lease.claim`` over the given queued rows, the deployments in ``_db()``, one photo a
    deployment, and the job writes captured."""
    from app.schemas.pipeline import PipelineStepType

    rows: list[dict] = []
    patches: list[tuple] = []

    async def patch_job_data(job_id, patch, status=None):
        patches.append((job_id, patch, status))
        return patch

    monkeypatch.setattr(batch_lease, "_batch_rows", lambda status: rows)
    monkeypatch.setattr(batch_lease, "create_service_client", _db().client)
    monkeypatch.setattr(batch_lease, "patch_job_data", patch_job_data)
    monkeypatch.setattr(batch_lease, "_run_has_leased", lambda sid: False)
    monkeypatch.setattr("app.jobs.definitions.build_pipeline_steps", lambda: [PipelineStepType.SPECIESNET])
    monkeypatch.setattr(
        "app.domain.pipeline.fetch_pipeline_media",
        lambda svc, dep, steps, **kw: [{"id": f"m-{dep[-1]}", "deployment_id": dep, "file_path": "s3://ww-test-media/x"}],
    )
    monkeypatch.setattr(locks, "acquire_lease", lambda name, holder, ttl: True)
    monkeypatch.setattr(locks, "release_lease", lambda name, holder: None)
    return SimpleNamespace(rows=rows, patches=patches)


async def test_the_claim_ends_a_job_queued_before_its_project_was_archived(claiming):
    claiming.rows.append(_queued_row("job-archived", [DEP_ARCHIVED]))
    assert await batch_lease.claim() is None
    assert claiming.patches == [("job-archived", {"progress": 1.0, "message": MESSAGE}, store.JobStatus.COMPLETED)]


async def test_the_claim_leases_the_active_deployments_of_a_job_that_spans_both(claiming):
    claiming.rows.extend([_queued_row("job-archived", [DEP_ARCHIVED]), _queued_row("job-mixed", [DEP_ARCHIVED, DEP_ACTIVE])])
    manifest = await batch_lease.claim()
    assert manifest is not None
    assert [job["job_id"] for job in manifest["jobs"]] == ["job-mixed"]
    assert [item["deployment_id"] for item in manifest["jobs"][0]["items"]] == [DEP_ACTIVE]
    ended = [(job_id, patch.get("message"), status) for job_id, patch, status in claiming.patches if job_id == "job-archived"]
    assert ended == [("job-archived", MESSAGE, store.JobStatus.COMPLETED)]


@pytest.fixture
def pending(monkeypatch):
    """``batch_lease.pending_summary`` over the given queued rows, the deployments in ``_db()``, one
    photo a deployment, one photo enough to start a GPU run, and the job writes captured."""
    rows: list[dict] = []
    patches: list[tuple] = []

    async def patch_job_data(job_id, patch, status=None):
        patches.append((job_id, patch, status))
        return patch

    monkeypatch.setattr(batch_lease, "_batch_rows", lambda status: rows)
    monkeypatch.setattr(batch_lease, "create_service_client", _db().client)
    monkeypatch.setattr(batch_lease, "patch_job_data", patch_job_data)
    monkeypatch.setattr(batch_lease, "_count_media", lambda deployment_ids: len(deployment_ids))
    monkeypatch.setattr(settings, "BATCH_MIN_PHOTOS", 1)
    return SimpleNamespace(rows=rows, patches=patches)


async def test_a_queue_of_only_archived_projects_jobs_starts_no_gpu_run_and_ends_them(pending):
    pending.rows.append(_queued_row("job-archived", [DEP_ARCHIVED]))
    summary = await batch_lease.pending_summary()
    assert (summary["submit"], summary["jobs"], summary["photos"]) == (False, 0, 0)
    assert pending.patches == [("job-archived", {"progress": 1.0, "message": MESSAGE}, store.JobStatus.COMPLETED)]


async def test_a_job_with_active_deployments_too_is_counted_as_before(pending):
    pending.rows.extend([_queued_row("job-archived", [DEP_ARCHIVED]), _queued_row("job-mixed", [DEP_ARCHIVED, DEP_ACTIVE])])
    summary = await batch_lease.pending_summary()
    # Every photo of the mixed job's deployments, as _job_cost counts it; the claim sends the active ones.
    assert (summary["submit"], summary["jobs"], summary["photos"]) == (True, 1, 2)
    assert [job_id for job_id, _patch, _status in pending.patches] == ["job-archived"]


async def test_a_claim_holding_the_queue_ends_the_archived_jobs_itself(pending):
    pending.rows.append(_queued_row("job-archived", [DEP_ARCHIVED]))
    async with locks.exclusive("batch-claim"):
        summary = await batch_lease.pending_summary()
    assert summary["jobs"] == 0 and pending.patches == []


async def test_a_project_unarchived_before_the_lock_leaves_its_job_queued(pending, monkeypatch):
    pending.rows.append(_queued_row("job-archived", [DEP_ARCHIVED]))
    answers = iter([{DEP_ARCHIVED}, set()])
    monkeypatch.setattr(batch_lease, "_archived_deployments", lambda deployment_ids: next(answers))
    summary = await batch_lease.pending_summary()
    assert summary["jobs"] == 0 and pending.patches == []


def test_the_nightly_fill_in_skips_archived_projects():
    db = _db()
    db.rows("media").clear()
    for dep in (DEP_ACTIVE, DEP_ARCHIVED):
        db.rows("media").append({"id": f"{dep}-m", "deployment_id": dep, "deleted_at": None})
        db.rows("media_assets").append({"media_id": f"{dep}-m", "animal_crop_url": f"crops/{dep}.jpg"})
    assert embedding_lifecycle.ungrouped_deployments(db, max_crops=100) == [(DEP_ACTIVE, 1)]
