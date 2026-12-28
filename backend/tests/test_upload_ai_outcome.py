# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The upload job's final message says what its AI did (#432).

"AI analysis complete" only when the AI ran in the upload job; "AI analysis queued" when another
job runs it, with the wait for the next GPU run when that job is on the REANNZ batch, worded as
the upload dock words it; "AI not run" with the reason otherwise. The outcome is also the job's
``result``, which the dock reads, and an upload that did not run the AI says why in its log.
Errors keep their wording. An upload whose AI does not run soon makes the thumbnails of the rows
it registered itself (#620), counting a chunk that landed but lost its answer to a dropped
connection (#743).
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from postgrest.exceptions import APIError

from app.config import settings
from app.domain import pipeline
from app.jobs import definitions, dispatch, store
from app.jobs import upload as upload_job
from app.schemas.job import JobStatus
from app.schemas.pipeline import PipelineStepType
from app.services import object_store
from tests.fake_postgrest import FakeDB

DEP = "d0000000-0000-4000-8000-000000000432"
AI_JOB = "a1b2c3d4-0000-4000-8000-000000000432"
STEPS = [PipelineStepType.SPECIESNET]


@pytest.mark.parametrize(
    ("minutes", "words"),
    [(60, "an hour"), (300, "5 hours"), (120, "2 hours"), (90, "90 minutes"), (45, "45 minutes"), (1, "a minute")],
)
def test_a_wait_is_worded_as_the_website_words_it(minutes, words):
    assert store.wait_in_words(minutes) == words


@pytest.mark.parametrize(
    ("deps", "steps", "run_ai", "queued", "result", "words"),
    [
        ([DEP], STEPS, True, None, {"ai": "ran"}, "AI analysis complete"),
        ([DEP], STEPS, True, (AI_JOB, "local"), {"ai": "queued", "ai_job_id": AI_JOB}, "AI analysis queued (job a1b2c3d4)"),
        (
            [DEP],
            STEPS,
            True,
            (AI_JOB, "batch"),
            {"ai": "queued", "ai_job_id": AI_JOB, "usual_wait_minutes": 300},
            "AI analysis queued for the next GPU run, usually within 5 hours (job a1b2c3d4)",
        ),
        ([DEP], STEPS, False, None, {"ai": "not_run", "ai_reason": "turned off for this upload"}, "AI not run (turned off for this upload)"),
        ([], STEPS, True, None, {"ai": "not_run", "ai_reason": "no photo matched a deployment"}, "AI not run (no photo matched a deployment)"),
        ([DEP], [], True, None, {"ai": "not_run", "ai_reason": "no AI step enabled"}, "AI not run (no AI step enabled)"),
        # The uploader's own choice is the reason given when more than one applies.
        ([], [], False, None, {"ai": "not_run", "ai_reason": "turned off for this upload"}, "AI not run (turned off for this upload)"),
    ],
)
def test_the_outcome_says_what_the_ai_did(monkeypatch, deps, steps, run_ai, queued, result, words):
    monkeypatch.setattr(settings, "BATCH_MAX_WAIT_MINUTES", 60)
    monkeypatch.setattr(settings, "BATCH_CRON_INTERVAL_MINUTES", 240)
    monkeypatch.setattr(settings, "BATCH_CRON_UTC_TIMES", "")
    assert upload_job.upload_ai_outcome(deps, steps, run_ai, queued) == (result, words)


def test_a_batch_with_no_stated_wait_says_only_the_next_gpu_run(monkeypatch):
    monkeypatch.setattr(settings, "BATCH_MAX_WAIT_MINUTES", 0)
    monkeypatch.setattr(settings, "BATCH_CRON_INTERVAL_MINUTES", 0)
    monkeypatch.setattr(settings, "BATCH_CRON_UTC_TIMES", "")
    _, words = upload_job.upload_ai_outcome([DEP], STEPS, True, (AI_JOB, "batch"))
    assert words == "AI analysis queued for the next GPU run (job a1b2c3d4)"


def test_a_batch_with_a_schedule_counts_down_to_the_next_run(monkeypatch):
    monkeypatch.setattr(upload_job, "batch_wait_phrase", lambda: "in about 4 hours")
    _, words = upload_job.upload_ai_outcome([DEP], STEPS, True, (AI_JOB, "batch"))
    assert words == "AI analysis queued for the next GPU run, in about 4 hours (job a1b2c3d4)"


def test_an_ai_job_on_the_batch_puts_its_usual_wait_in_the_result(monkeypatch):
    # The dock reads it when it follows no AI job, as the AI job's batch_wait states it (#602).
    monkeypatch.setattr(settings, "BATCH_MAX_WAIT_MINUTES", 60)
    monkeypatch.setattr(settings, "BATCH_CRON_INTERVAL_MINUTES", 240)
    result, _ = upload_job.upload_ai_outcome([DEP], STEPS, True, (AI_JOB, "batch"))
    assert result["usual_wait_minutes"] == 300
    assert result["usual_wait_minutes"] == store.batch_wait_of("queued", {"dispatch": {"backend": "batch"}})["usual_wait_minutes"]


@pytest.mark.parametrize(
    ("deps", "run_ai", "queued"),
    [([DEP], True, None), ([DEP], True, (AI_JOB, "local")), ([DEP], False, None), ([], True, None)],
)
def test_no_wait_in_the_result_unless_the_ai_waits_for_the_batch(deps, run_ai, queued):
    result, _ = upload_job.upload_ai_outcome(deps, STEPS, run_ai, queued)
    assert "usual_wait_minutes" not in result


# ── The whole upload job, with the archive, the pipeline and the dispatch faked ──


class _Archive:
    """The archive's ``upload_analysis_images``: reports each file, optionally failing the first,
    and returns ``stored`` as the files it archived."""

    def __init__(self, fail_first: bool = False, stored: list[dict] | None = None):
        self.fail_first = fail_first
        self.stored = stored or []

    async def upload_analysis_images(self, files, file_callback):
        for i, f in enumerate(files, 1):
            action = "failed" if self.fail_first and i == 1 else "uploaded"
            await file_callback(action, filename=f["filename"], index=i, total=len(files), error="quota")
        return {"files": self.stored}


@pytest.fixture
def upload(monkeypatch):
    """Run ``upload_images_job`` on two photos of ``dep``; returns ``run(...) -> JobInfo``."""
    store._memory_store.clear()
    store._memory_events.clear()
    fake = FakeDB({"api_jobs": []})
    monkeypatch.setattr(store, "create_service_client", fake.client)
    monkeypatch.setattr("app.services.supabase_client.create_service_client", lambda: MagicMock())

    async def retrieve(blob_id):
        return b"jpeg", "image/jpeg"

    async def noop(*_a, **_k):
        return None

    monkeypatch.setattr(object_store, "retrieve_blob", retrieve)
    monkeypatch.setattr(object_store, "delete_blob", noop)
    monkeypatch.setattr(upload_job, "make_batch_thumbnails", noop)
    monkeypatch.setattr(upload_job, "emit_detection_notifications", noop)
    monkeypatch.setattr(upload_job, "build_pipeline_steps", lambda: STEPS)
    monkeypatch.setattr(upload_job, "auto_embed_deployment", noop)
    monkeypatch.setattr(settings, "WORKER_BACKEND", "local")
    monkeypatch.setattr(settings, "BATCH_MAX_WAIT_MINUTES", 60)
    monkeypatch.setattr(settings, "BATCH_CRON_INTERVAL_MINUTES", 240)
    monkeypatch.setattr(settings, "BATCH_CRON_UTC_TIMES", "")

    async def run(dep: str = DEP, run_ai: bool = True, fail_first: bool = False, stored: list[dict] | None = None):
        monkeypatch.setattr(object_store, "archive_service", lambda: _Archive(fail_first, stored))
        job_id = await store.create_job(user_id="u1", kind="upload", label="Upload")
        files = [{"blob_id": f"b{i}", "filename": f"{i}.jpg", "deployment": {"id": dep}, "project": None} for i in range(2)]
        await definitions.upload_images_job(job_id, {"files": files, "user_id": "u1", "run_ai": run_ai})
        job = await store.get_job(job_id)
        assert job is not None
        return job

    yield run
    store._memory_store.clear()
    store._memory_events.clear()


def _log(job) -> list[str]:
    return [e.message for e in job.events]


async def test_an_inline_run_says_the_analysis_is_complete(upload, monkeypatch):
    async def run_pipeline(**_k):
        return SimpleNamespace(total_observations=3)

    monkeypatch.setattr(pipeline, "run_pipeline", run_pipeline)
    job = await upload()
    assert job.status == JobStatus.COMPLETED
    assert job.message == "✅ Done: 2 images stored, AI analysis complete"
    assert job.result == {"ai": "ran"}


async def test_a_run_handed_on_says_queued_with_its_job(upload, monkeypatch):
    monkeypatch.setattr(settings, "WORKER_BACKEND", "lambda")

    async def reserve(dep_ids, user_id):
        return AI_JOB, dep_ids, {}, {}

    async def enqueue(name, *args, **kwargs):
        assert name == "annotate_deployments_job" and args[0] == AI_JOB
        return "batch"

    monkeypatch.setattr(upload_job, "reserve_ai_job", reserve)
    monkeypatch.setattr(dispatch, "enqueue_job", enqueue)
    job = await upload()
    assert job.status == JobStatus.COMPLETED
    assert job.message == "✅ Done: 2 images stored, AI analysis queued for the next GPU run, usually within 5 hours (job a1b2c3d4)"
    assert job.result == {"ai": "queued", "ai_job_id": AI_JOB, "usual_wait_minutes": 300}
    # The log no longer says the AI phase is complete when it was only handed on.
    assert "ai_pipeline complete" not in _log(job)


async def test_a_run_left_for_the_gpu_batch_states_the_wait(upload, monkeypatch):
    """WORKER_BACKEND=lambda, through the real enqueue_job: the AI job waits in api_jobs."""
    monkeypatch.setattr(settings, "WORKER_BACKEND", "lambda")
    made: list[str] = []

    async def reserve(dep_ids, user_id):
        made.append(await store.create_job(user_id=user_id, kind="ai_pipeline", label="AI", deployment_ids=dep_ids))
        return made[0], dep_ids, {}, {}

    monkeypatch.setattr(upload_job, "reserve_ai_job", reserve)
    job = await upload()
    ai = await store.get_job(made[0])
    assert ai is not None and ai.batch_wait is not None and ai.batch_wait.usual_wait_minutes == 300
    assert job.message == f"✅ Done: 2 images stored, AI analysis queued for the next GPU run, usually within 5 hours (job {made[0][:8]})"
    assert job.result == {"ai": "queued", "ai_job_id": made[0], "usual_wait_minutes": ai.batch_wait.usual_wait_minutes}


async def test_joining_a_queued_batch_job_names_that_job(upload, monkeypatch):
    monkeypatch.setattr(settings, "WORKER_BACKEND", "lambda")

    async def reserve(dep_ids, user_id):
        return None, [], {d: AI_JOB for d in dep_ids}, {}

    monkeypatch.setattr(upload_job, "reserve_ai_job", reserve)
    job = await upload()
    assert job.message == "✅ Done: 2 images stored, AI analysis queued for the next GPU run, usually within 5 hours (job a1b2c3d4)"
    assert job.result == {"ai": "queued", "ai_job_id": AI_JOB, "usual_wait_minutes": 300}


@pytest.mark.parametrize(
    ("kwargs", "steps", "reason"),
    [
        ({"run_ai": False}, STEPS, "turned off for this upload"),
        ({"dep": "00000000"}, STEPS, "no photo matched a deployment"),  # a card folder, not a deployment
        ({}, [], "no AI step enabled"),
    ],
)
async def test_an_upload_that_did_not_run_the_ai_says_why(upload, monkeypatch, kwargs, steps, reason):
    monkeypatch.setattr(upload_job, "build_pipeline_steps", lambda: steps)
    monkeypatch.setattr(settings, "WORKER_BACKEND", "lambda")  # offload configured, nothing queued

    async def must_not_run(*_a, **_k):
        raise AssertionError("the AI must not be dispatched")

    monkeypatch.setattr(upload_job, "reserve_ai_job", must_not_run)
    job = await upload(**kwargs)
    assert job.status == JobStatus.COMPLETED
    assert job.message == f"✅ Done: 2 images stored, AI not run ({reason})"
    assert job.result == {"ai": "not_run", "ai_reason": reason}
    assert f"⏭️ AI not run ({reason})" in _log(job)


async def test_an_ai_error_keeps_its_wording(upload, monkeypatch):
    async def run_pipeline(**_k):
        raise RuntimeError("model missing")

    monkeypatch.setattr(pipeline, "run_pipeline", run_pipeline)
    job = await upload()
    assert job.status == JobStatus.COMPLETED_WITH_ERRORS
    assert job.message == "⚠️ Done with issues — 2 uploaded, 0 skipped, 1 AI error(s)"


async def test_a_drive_error_keeps_its_wording(upload, monkeypatch):
    job = await upload(run_ai=False, fail_first=True)
    assert job.status == JobStatus.COMPLETED_WITH_ERRORS
    assert job.message == "⚠️ Done with issues — 1 uploaded, 0 skipped, 1 storage error(s)"
    assert job.result == {"ai": "not_run", "ai_reason": "turned off for this upload"}


# ── The batch's own thumbnails (#620) ──


@pytest.fixture
def stored(monkeypatch):
    """Two archived photos that get media rows; returns (files, batches handed to make_batch_thumbnails)."""
    files = [
        {"deployment_id": DEP, "file_id": f"f{i}", "file_path": f"s3://b/f{i}", "filename": f"{i}.jpg", "timestamp": f"2026:12:0{i + 1} 12:00:00"}
        for i in range(2)
    ]
    batches: list[list[dict]] = []

    async def make(_job_id, rows):
        batches.append(rows)
        return len(rows)

    async def none_reflected(_dep_id):
        return 0

    monkeypatch.setattr(upload_job, "unregistered_uploads", lambda _svc, candidates: candidates)
    monkeypatch.setattr("app.domain.edge_reflection.reflect_edge_deployment", none_reflected)
    monkeypatch.setattr(upload_job, "make_batch_thumbnails", make)
    return files, batches


async def test_a_batch_left_for_the_gpu_run_makes_the_thumbnails_of_its_own_rows(upload, stored, monkeypatch):
    monkeypatch.setattr(settings, "WORKER_BACKEND", "lambda")

    async def reserve(dep_ids, user_id):
        return None, [], {d: AI_JOB for d in dep_ids}, {}

    monkeypatch.setattr(upload_job, "reserve_ai_job", reserve)
    files, batches = stored
    await upload(stored=files)
    assert [[(r["file_path"], r["timestamp"]) for r in rows] for rows in batches] == [
        [("s3://b/f0", "2026-12-01T12:00:00"), ("s3://b/f1", "2026-12-02T12:00:00")]
    ]


async def test_a_batch_whose_ai_ran_leaves_the_thumbnails_to_it(upload, stored, monkeypatch):
    async def run_pipeline(**_k):
        return SimpleNamespace(total_observations=0)

    monkeypatch.setattr(pipeline, "run_pipeline", run_pipeline)
    files, batches = stored
    job = await upload(stored=files)
    assert job.result == {"ai": "ran"}
    assert batches == []


class _ChunkAnswerLost:
    """Supabase where a media chunk insert lands, then loses its answer to a dropped connection.

    A row whose id is there already fails as ``media_pkey`` does. Other tables are a MagicMock,
    as ``upload`` makes them.
    """

    def __init__(self):
        self.ids: list[str] = []
        self.rest = MagicMock()

    def table(self, name: str):
        return self if name == "media" else self.rest.table(name)

    def insert(self, payload):
        self.payload = payload
        return self

    def execute(self):
        rows = self.payload if isinstance(self.payload, list) else [self.payload]
        if any(r["id"] in self.ids for r in rows):
            raise APIError({"code": "23505", "message": 'duplicate key value violates unique constraint "media_pkey"'})
        self.ids += [r["id"] for r in rows]
        if isinstance(self.payload, list):
            raise httpx.RemoteProtocolError("Server disconnected")
        return SimpleNamespace(data=rows)


async def test_a_chunk_that_landed_before_its_answer_was_lost_still_makes_its_thumbnails(upload, stored, monkeypatch):
    """The 7 Dec production upload: 10 rows written, "Registered 0", no thumbnails (#743)."""
    monkeypatch.setattr(settings, "WORKER_BACKEND", "lambda")

    async def reserve(dep_ids, user_id):
        return None, [], {d: AI_JOB for d in dep_ids}, {}

    monkeypatch.setattr(upload_job, "reserve_ai_job", reserve)
    db = _ChunkAnswerLost()
    monkeypatch.setattr("app.services.supabase_client.create_service_client", lambda: db)
    files, batches = stored
    job = await upload(stored=files)
    assert len(db.ids) == 2
    assert [[r["file_path"] for r in rows] for rows in batches] == [["s3://b/f0", "s3://b/f1"]]
    assert "🗂️ Registered 2 image(s) — view them in Annotations" in _log(job)


@pytest.mark.parametrize(
    ("error", "landed"),
    [
        (APIError({"code": "23505", "message": 'duplicate key value violates unique constraint "media_pkey"'}), True),
        (APIError({"code": "23505", "message": 'duplicate key value violates unique constraint "uq_media_id_deployment"'}), False),
        (APIError({"code": "23503", "message": 'insert or update on table "media" violates foreign key constraint'}), False),
        (httpx.RemoteProtocolError("Server disconnected"), False),
    ],
)
def test_only_its_own_id_already_taken_counts_a_row_as_registered(error, landed):
    assert upload_job._landed_already(error) is landed


class _MediaRefused:
    """Supabase that refuses every media insert, as staging did while out of Disk IO (16 Dec 2026)."""

    def __init__(self):
        self.rest = MagicMock()

    def table(self, name: str):
        return self if name == "media" else self.rest.table(name)

    def insert(self, payload):
        return self

    def execute(self):
        raise httpx.ConnectError("connection refused")


async def test_a_photo_stored_without_its_row_ends_the_job_with_issues(upload, stored, monkeypatch):
    """The originals archived on 16 Dec 2026 with no media row, while the job said done (#768)."""
    monkeypatch.setattr("app.services.supabase_client.create_service_client", lambda: _MediaRefused())
    files, batches = stored
    job = await upload(run_ai=False, stored=files)
    assert job.status == JobStatus.COMPLETED_WITH_ERRORS
    assert job.message == "⚠️ Done with issues — 2 uploaded, 0 skipped, 2 storage error(s)"
    assert [m for m in _log(job) if "did not reach the database" in m] == [
        "⚠️ 0.jpg is stored but did not reach the database: upload it again to add it",
        "⚠️ 1.jpg is stored but did not reach the database: upload it again to add it",
    ]
    assert batches == []
