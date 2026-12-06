# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The iNaturalist sync as a job (#455): the route answers with a job id, and the job runs on the
cpu function on AWS and in the API process locally, carrying the user's id and no token."""

from __future__ import annotations

import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError
from structlog.testing import capture_logs

from app.config import settings
from app.domain import inaturalist_sync
from app.domain.inaturalist import INatDomainError
from app.jobs import dispatch, inat_sync, store
from app.schemas.job import JobStatus
from app.services import lambda_invoke
from tests.fake_postgrest import FakeDB

JOB = "a0000000-0000-4000-8000-000000000455"


@pytest.fixture
def api(monkeypatch):
    from app.dependencies import get_current_user
    from app.main import app

    monkeypatch.setattr(settings, "FF_INAT_ENABLED", True)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="u1")
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_sync_route_answers_with_a_job_and_does_no_sync_itself(api, monkeypatch):
    create_job = AsyncMock(return_value=JOB)
    enqueue_job = AsyncMock(return_value="local")
    monkeypatch.setattr("app.routers.inaturalist.create_job", create_job)
    monkeypatch.setattr("app.routers.inaturalist.enqueue_job", enqueue_job)
    monkeypatch.setattr(inaturalist_sync, "sync_inat_identifications", AsyncMock(side_effect=AssertionError("ran in the request")))

    resp = api.post("/api/inat/sync")

    assert resp.status_code == 200
    assert resp.json()["data"] == {"job_id": JOB, "status": "queued"}
    assert create_job.await_args.kwargs == {"user_id": "u1", "kind": "inat_sync", "label": "iNaturalist sync"}
    # Left out of Processing history and the other job lists; Settings follows it by id.
    assert "inat_sync" in store.UNLISTED_KINDS
    enqueue_job.assert_awaited_once_with("sync_inat_job", JOB, "u1")


def test_sync_route_is_off_with_the_flag(api, monkeypatch):
    monkeypatch.setattr(settings, "FF_INAT_ENABLED", False)
    resp = api.post("/api/inat/sync")
    assert resp.status_code == 200 and resp.json()["error"]["code"] == "FEATURE_DISABLED"


async def test_on_lambda_the_sync_job_goes_to_the_cpu_function_with_no_token(monkeypatch):
    """A task left in the api function stops when it answers, so the job is invoked instead."""
    monkeypatch.setattr(settings, "WORKER_BACKEND", "lambda")
    monkeypatch.setattr(settings, "CPU_FUNCTION_NAME", "ww-dev-cpu")
    invoke = AsyncMock()
    monkeypatch.setattr(lambda_invoke, "invoke_job", invoke)
    local = []
    monkeypatch.setattr("app.jobs.runner.enqueue_local_job", lambda coro: local.append(coro.close()))

    assert await dispatch.enqueue_job("sync_inat_job", JOB, "u1") == "lambda"

    invoke.assert_awaited_once_with("sync_inat_job", (JOB, "u1"), {})
    assert local == []


async def test_locally_the_sync_job_runs_in_the_api_process(monkeypatch):
    monkeypatch.setattr(settings, "WORKER_BACKEND", "local")
    ran = []
    monkeypatch.setattr("app.jobs.runner.enqueue_local_job", lambda coro: ran.append(coro.close()))
    assert await dispatch.enqueue_job("sync_inat_job", JOB, "u1") == "local"
    assert len(ran) == 1


def test_the_lambda_event_handler_accepts_the_sync_job():
    from app.jobs import definitions

    assert definitions.sync_inat_job in definitions.JOBS


def _updates(monkeypatch) -> list[dict]:
    writes: list[dict] = []

    async def update_job(job_id, **fields):
        writes.append({"job_id": job_id, **fields})

    monkeypatch.setattr(inat_sync, "update_job", update_job)
    return writes


async def test_sync_job_reports_progress_and_ends_with_the_counts(monkeypatch):
    writes = _updates(monkeypatch)
    counts = {"checked": 3, "updated": 2, "research": 1, "disagreement": 0, "community_ids": 0}

    async def sync(user_id, progress):
        assert user_id == "u1"
        await progress(0, 3)
        return counts

    monkeypatch.setattr(inaturalist_sync, "sync_inat_identifications", sync)
    await inat_sync.sync_inat_job(JOB, "u1")

    assert writes[0]["status"] == JobStatus.PROCESSING
    assert writes[1]["message"] == "Checked 0 of 3 observations…"
    assert writes[-1]["status"] == JobStatus.COMPLETED
    assert writes[-1]["message"] == "Synced 2 of 3: 1 research grade, 0 disagreement, 0 with a community ID."


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (INatDomainError("Failed to batch fetch observations"), "Failed to batch fetch observations"),
        (RuntimeError("Server disconnected"), "The sync failed. Try again later."),
    ],
)
async def test_a_failed_sync_fails_the_job(monkeypatch, error, expected):
    writes = _updates(monkeypatch)
    monkeypatch.setattr(inaturalist_sync, "sync_inat_identifications", AsyncMock(side_effect=error))
    await inat_sync.sync_inat_job(JOB, "u1")
    assert writes[-1]["status"] == JobStatus.FAILED
    assert writes[-1]["error"] == expected


class _Rows:
    """Just enough of a supabase query for sync_inat_identifications' read and updates."""

    def __init__(self, rows: list[dict], updates: list[dict]):
        self.rows, self.updates, self.patch = rows, updates, None

    @property
    def not_(self):
        return self

    def select(self, *_args):
        return self

    def is_(self, *_args):
        return self

    def in_(self, *_args):
        return self

    def eq(self, *_args):
        return self

    def limit(self, *_args):
        return self

    def update(self, patch):
        self.patch = patch
        return self

    def execute(self):
        if self.patch is not None:
            self.updates.append(self.patch)
            return SimpleNamespace(data=[])
        return SimpleNamespace(data=self.rows)


async def test_sync_reports_each_observation_before_it(monkeypatch):
    rows = [{"id": f"r{i}", "deployment_id": "d1", "user_id": "u1", "inat_observation_id": i, "species_guess": None} for i in (1, 2)]
    updates: list[dict] = []
    monkeypatch.setattr(inaturalist_sync, "create_service_client", lambda: SimpleNamespace(table=lambda _name: _Rows(rows, updates)))

    async def poll(ids):
        return [{"id": i, "quality_grade": "needs_id", "community_taxon": None} for i in ids]

    monkeypatch.setattr(inaturalist_sync, "batch_poll_observations", poll)
    seen: list[tuple[int, int]] = []

    async def progress(done, total):
        seen.append((done, total))

    result = await inaturalist_sync.sync_inat_identifications(user_id="u1", progress=progress)

    assert seen == [(0, 2), (1, 2)]
    assert (result["checked"], result["updated"]) == (2, 2)
    assert [u["sync_status"] for u in updates] == ["needs_id", "needs_id"]


U1, D1 = "u1", "d1"

# The poll of the three observations in _sync_db: two research grade, one that fell back to needs_id.
POLL = [
    {"id": 1, "quality_grade": "research", "community_taxon_id": 43, "community_taxon": "Rattus norvegicus"},
    {"id": 2, "quality_grade": "research", "community_taxon_id": 50, "community_taxon": "Mus musculus"},
    {"id": 3, "quality_grade": "needs_id", "community_taxon_id": None, "community_taxon": None},
]


def _inat_row(row_id: str, media_id: str, name: str, deleted_at: str | None = None) -> dict:
    return {"id": row_id, "media_id": media_id, "deployment_id": D1, "source_type": "inaturalist", "scientific_name": name, "deleted_at": deleted_at}


def _sync_db(observations: list[dict]) -> FakeDB:
    """Three published observations: r1 of photos m1 and m2, r2 of m3, r3 of m4."""
    return FakeDB(
        {
            "inat_observations": [
                {
                    "id": "r1",
                    "deployment_id": D1,
                    "user_id": U1,
                    "inat_observation_id": 1,
                    "species_guess": "Rattus rattus",
                    "sync_status": "uploaded",
                },
                {"id": "r2", "deployment_id": D1, "user_id": U1, "inat_observation_id": 2, "species_guess": None, "sync_status": "uploaded"},
                {
                    "id": "r3",
                    "deployment_id": D1,
                    "user_id": U1,
                    "inat_observation_id": 3,
                    "species_guess": "Rattus rattus",
                    "sync_status": "research",
                },
            ],
            "inat_observation_media": [
                {"id": "l1", "inat_observation_id": "r1", "media_id": "m1"},
                {"id": "l2", "inat_observation_id": "r1", "media_id": "m2"},
                {"id": "l3", "inat_observation_id": "r2", "media_id": "m3"},
                {"id": "l4", "inat_observation_id": "r3", "media_id": "m4"},
            ],
            "taxa": [{"id": "taxon-uuid-1", "scientific_name": "Rattus norvegicus"}],
            "observations": observations,
        }
    )


async def _sync(monkeypatch, client) -> dict:
    monkeypatch.setattr(inaturalist_sync, "create_service_client", lambda: client)

    async def poll(ids):
        assert sorted(ids) == [1, 2, 3]
        return POLL

    monkeypatch.setattr(inaturalist_sync, "batch_poll_observations", poll)
    return await inaturalist_sync.sync_inat_identifications(user_id=U1)


def _inat_rows(db: FakeDB) -> dict[str, dict]:
    return {o["media_id"]: o for o in db.rows("observations") if o.get("source_type") == "inaturalist"}


async def test_a_research_grade_community_id_is_one_row_on_each_photo(monkeypatch):
    """#123: one source_type='inaturalist' row per photo, changed in place, removed once the
    observation is no longer research grade; the photo's own rows stay as they were. A row
    soft-deleted with its deployment is changed in place too, so a restore finds one live row."""
    ai = {"id": "ai1", "media_id": "m1", "deployment_id": D1, "source_type": "ai", "scientific_name": "Rattus rattus", "deleted_at": None}
    deleted = "2026-12-01T00:00:00+00:00"
    db = _sync_db(
        [
            ai,
            _inat_row("old-m2", "m2", "Rattus rattus"),
            _inat_row("old-m3", "m3", "Rattus rattus", deleted),
            _inat_row("old-m4", "m4", "Rattus rattus"),
        ]
    )

    result = await _sync(monkeypatch, db)

    stored = {r["id"]: r for r in db.rows("inat_observations")}
    assert [(stored[r]["sync_status"], stored[r]["community_taxon"], stored[r]["community_taxon_id"]) for r in ("r1", "r2", "r3")] == [
        ("disagreement", "Rattus norvegicus", "taxon-uuid-1"),
        ("research", "Mus musculus", None),
        ("needs_id", None, None),
    ]
    rows = _inat_rows(db)
    assert sorted(rows) == ["m1", "m2", "m3"]
    assert rows["m2"]["id"] == "old-m2"  # the photo's row, updated
    assert (rows["m3"]["id"], rows["m3"]["deleted_at"]) == ("old-m3", deleted)
    assert [(rows[m]["scientific_name"], rows[m]["taxon_id"]) for m in ("m1", "m2", "m3")] == [
        ("Rattus norvegicus", "taxon-uuid-1"),
        ("Rattus norvegicus", "taxon-uuid-1"),
        ("Mus musculus", None),
    ]
    new = rows["m1"]
    assert {
        k: new[k] for k in ("deployment_id", "observation_level", "observation_type", "review_status", "classification_method", "classified_by")
    } == {
        "deployment_id": D1,
        "observation_level": "media",
        "observation_type": "animal",
        "review_status": "unreviewed",
        "classification_method": None,
        "classified_by": "iNaturalist community",
    }
    assert next(o for o in db.rows("observations") if o["id"] == "ai1") == ai
    assert result == {
        "checked": 3,
        "updated": 3,
        "research": 1,
        "disagreement": 1,
        "community_ids": 2,
        "photos_written": 3,
        "photos_removed": 1,
        "photos_refused": 0,
    }

    # A second sync with nothing new changes nothing.
    before = copy.deepcopy(rows)
    again = await _sync(monkeypatch, db)
    assert (again["photos_written"], again["photos_removed"]) == (0, 0)
    assert _inat_rows(db) == before


class _Refusing:
    """``db``, except that an insert into observations fails with ``code`` when ``refuses(rows)``."""

    def __init__(self, db: FakeDB, code: str, refuses):
        self.db, self.code, self.refuses, self.inserts = db, code, refuses, 0

    def table(self, name: str):
        query = self.db.table(name)
        if name != "observations":
            return query
        insert = query.insert

        def refusing(rows):
            self.inserts += 1
            if self.refuses(rows if isinstance(rows, list) else [rows]):
                return SimpleNamespace(execute=lambda: (_ for _ in ()).throw(APIError({"code": self.code, "message": "refused"})))
            return insert(rows)

        query.insert = refusing
        return query


async def test_a_database_without_the_value_refuses_the_rows_and_the_sync_goes_on(monkeypatch):
    """Staging until ww-backend promotes #435: the CHECK refuses 'inaturalist' (23514). The sync
    logs it once, writes no more rows, and the badges still update."""
    monkeypatch.setattr(inaturalist_sync, "_WRITE_CHUNK", 1)
    db = _sync_db([])
    client = _Refusing(db, "23514", lambda _rows: True)

    with capture_logs() as logs:
        result = await _sync(monkeypatch, client)

    assert client.inserts == 1
    assert [e["event"] for e in logs if e["event"] == "inat_photo_rows_refused"] == ["inat_photo_rows_refused"]
    assert (result["photos_written"], result["photos_refused"], result["updated"]) == (0, 3, 3)
    assert _inat_rows(db) == {}
    assert {r["id"]: r["sync_status"] for r in db.rows("inat_observations")} == {"r1": "disagreement", "r2": "research", "r3": "needs_id"}


async def test_a_photo_another_sync_wrote_first_is_left_to_it(monkeypatch):
    """Two syncs at once: the unique live row per photo refuses the second (23505), and the other
    photos of the insert still get theirs."""
    db = _sync_db([])
    client = _Refusing(db, "23505", lambda rows: any(r["media_id"] == "m2" for r in rows))

    result = await _sync(monkeypatch, client)

    assert sorted(_inat_rows(db)) == ["m1", "m3"]
    assert (result["photos_written"], result["photos_refused"]) == (2, 0)


async def test_any_other_insert_error_fails_the_sync(monkeypatch):
    client = _Refusing(_sync_db([]), "42501", lambda _rows: True)
    with pytest.raises(APIError):
        await _sync(monkeypatch, client)
