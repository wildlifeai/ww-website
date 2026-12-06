# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The REANNZ batch queue: dispatch records, the reaper's batch rules, leases and the worker routes."""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError

from app.config import settings
from app.domain import batch_lease
from app.jobs import dispatch, store
from app.services import lambda_invoke, locks, object_store
from tests.fake_postgrest import STATEMENT_TIMEOUT, postgrest_answering

REAL_PRESIGN_GET = object_store.presign_get

TOKEN = "cluster-token-for-tests"
TOKEN_SHA = hashlib.sha256(TOKEN.encode()).hexdigest()
JOB = "a0000000-0000-4000-8000-000000000001"
DEP = "d0000000-0000-4000-8000-000000000001"


@pytest.fixture(autouse=True)
def _no_shared_locks(monkeypatch):
    """No database behind services.locks: the cross-process lock is a no-op here."""
    monkeypatch.setattr(locks, "_lease_client", lambda: None)


@pytest.fixture(autouse=True)
def _no_archived_projects(monkeypatch):
    """No project is archived here; tests/test_project_archive.py covers archived ones (#657, #682)."""
    monkeypatch.setattr(batch_lease, "_archived_deployments", lambda deployment_ids: set())


def _iso(minutes_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


# ── dispatch ─────────────────────────────────────────────────────────


async def test_lambda_backend_leaves_a_gpu_job_queued_with_a_dispatch_record(monkeypatch):
    monkeypatch.setattr(settings, "WORKER_BACKEND", "lambda")
    recorded = {}

    async def set_job_dispatch(job_id, spec):
        recorded[job_id] = spec
        return True

    monkeypatch.setattr(store, "set_job_dispatch", set_job_dispatch)
    mode = await dispatch.enqueue_job("annotate_deployments_job", JOB, [DEP], "u1", _defer_by=timedelta(seconds=60))

    assert mode == "batch"
    spec = recorded[JOB]
    assert spec["backend"] == "batch" and spec["kind"] == "annotate"
    assert spec["args"] == [[DEP], "u1"] and spec["kwargs"] == {} and spec["attempts"] == 0
    gap = datetime.fromisoformat(spec["not_before"]) - datetime.fromisoformat(spec["queued_at"])
    assert gap == timedelta(seconds=60)


async def test_lambda_backend_sends_cpu_jobs_to_the_cpu_function(monkeypatch):
    monkeypatch.setattr(settings, "WORKER_BACKEND", "lambda")
    monkeypatch.setattr(settings, "CPU_FUNCTION_NAME", "ww-dev-cpu")
    invoke = AsyncMock()
    monkeypatch.setattr(lambda_invoke, "invoke_job", invoke)
    assert await dispatch.enqueue_job("export_camtrapdp_originals_job", JOB, {"p": 1}, {"c": 2}) == "lambda"
    invoke.assert_awaited_once_with("export_camtrapdp_originals_job", (JOB, {"p": 1}, {"c": 2}), {})


async def test_lambda_thumbnail_backfill_goes_to_the_cpu_function(monkeypatch):
    """A background task would stop when the invocation returns, so the job is invoked instead."""
    from app.jobs import definitions

    monkeypatch.setattr(settings, "WORKER_BACKEND", "lambda")
    monkeypatch.setattr(settings, "CPU_FUNCTION_NAME", "ww-dev-cpu")
    monkeypatch.setattr(definitions, "create_job", AsyncMock(return_value=JOB))
    invoke = AsyncMock()
    monkeypatch.setattr(lambda_invoke, "invoke_job", invoke)
    local = []
    monkeypatch.setattr("app.jobs.runner.enqueue_local_job", lambda coro: local.append(coro.close()))
    dep = "d0000000-0000-0000-0000-000000000001"
    assert await definitions.start_thumbnail_backfill(dep, "u1") == JOB
    invoke.assert_awaited_once_with("backfill_thumbnails_job", (JOB, dep), {})
    assert local == []


async def test_local_backend_runs_every_job_in_this_process(monkeypatch):
    """A GPU job included; underscore control kwargs such as ``_defer_by`` are dropped."""
    monkeypatch.setattr(settings, "WORKER_BACKEND", "local")
    ran = []

    async def fake_job(*args, **kwargs):
        ran.append((args, kwargs))

    monkeypatch.setattr("app.jobs.definitions.annotate_deployments_job", fake_job)
    queued = []
    monkeypatch.setattr("app.jobs.runner.enqueue_local_job", queued.append)
    mode = await dispatch.enqueue_job("annotate_deployments_job", JOB, [DEP], "u1", force=True, _defer_by=60)
    assert mode == "local" and len(queued) == 1
    await queued[0]
    assert ran == [((JOB, [DEP], "u1"), {"force": True})]


async def test_lambda_without_a_cpu_function_runs_cpu_jobs_in_this_process(monkeypatch):
    """docker-compose's batch-infer path: the api ingests each part in-process."""
    monkeypatch.setattr(settings, "WORKER_BACKEND", "lambda")
    monkeypatch.setattr(settings, "CPU_FUNCTION_NAME", "")
    invoke = AsyncMock()
    monkeypatch.setattr(lambda_invoke, "invoke_job", invoke)
    monkeypatch.setattr("app.jobs.definitions.generate_manifest_job", AsyncMock())
    monkeypatch.setattr("app.jobs.runner.enqueue_local_job", lambda coro: coro.close())
    assert await dispatch.enqueue_job("generate_manifest_job", JOB, {"x": 1}) == "local"
    invoke.assert_not_awaited()


async def test_an_unknown_job_is_refused(monkeypatch):
    monkeypatch.setattr(settings, "WORKER_BACKEND", "local")
    with pytest.raises(ValueError, match="Unknown job"):
        await dispatch.enqueue_job("no_such_job", JOB)


async def test_invoke_job_inlines_small_payloads_and_spills_large_ones(monkeypatch):
    client = MagicMock()
    lambda_invoke.set_lambda_client(client)
    monkeypatch.setattr(settings, "CPU_FUNCTION_NAME", "ww-dev-cpu")
    stored = {}

    async def store_blob(key, data, metadata=None):
        stored[key] = data

    monkeypatch.setattr(object_store, "store_blob", store_blob)
    try:
        await lambda_invoke.invoke_job("convert_model_job", ["j", "u", "m"], {})
        event = json.loads(client.invoke.call_args.kwargs["Payload"])
        assert event == {"ww-job": "convert_model_job", "args": ["j", "u", "m"], "kwargs": {}}
        assert client.invoke.call_args.kwargs["InvocationType"] == "Event"

        await lambda_invoke.invoke_job("upload_images_job", ["j", {"files": ["x" * 300_000]}], {})
        event = json.loads(client.invoke.call_args.kwargs["Payload"])
        assert event["payload_key"].startswith("payloads/") and "args" not in event
        assert event["payload_key"] in stored
    finally:
        lambda_invoke.set_lambda_client(None)


# ── the reaper's batch rules ─────────────────────────────────────────


def _jd(status="queued", minutes_ago=0, attempts=0, lease=None, backend="batch"):
    jd = {"status": status, "dispatch": {"backend": backend, "queued_at": _iso(minutes_ago), "attempts": attempts}}
    if lease:
        jd["lease"] = {"id": lease}
    return jd


def test_a_queued_batch_job_outlives_the_60_minute_rule():
    assert store.batch_reap_decision("queued", _jd(minutes_ago=180)) == ("keep", "")


def test_a_queued_batch_job_fails_after_the_queue_limit(monkeypatch):
    monkeypatch.setattr(settings, "BATCH_MAX_QUEUE_HOURS", 2)
    action, reason = store.batch_reap_decision("queued", _jd(minutes_ago=181))
    assert action == "fail" and "2 hours" in reason


@pytest.mark.parametrize(
    ("state", "attempts", "expected"),
    [("held", 0, "keep"), ("released", 0, "ingest"), ("expired", 0, "requeue"), ("expired", 1, "fail")],
)
def test_a_leased_job_follows_its_lease_row(monkeypatch, state, attempts, expected):
    monkeypatch.setattr(locks, "lease_state", lambda name: state)
    action, _ = store.batch_reap_decision("processing", _jd("processing", attempts=attempts, lease="L1"))
    assert action == expected


def test_jobs_outside_the_batch_keep_the_60_minute_rule():
    assert store.batch_reap_decision("queued", _jd(backend="lambda"))[0] is None
    assert store.batch_reap_decision("processing", {"status": "processing"})[0] is None


def test_requeued_job_data_uses_an_attempt_and_drops_the_lease():
    out = store.requeued_job_data(_jd("processing", attempts=0, lease="L1"), "Requeued")
    assert out["status"] == "queued" and "lease" not in out and out["dispatch"]["attempts"] == 1


async def test_reaper_requeues_an_expired_lease_and_spares_a_waiting_job(monkeypatch):
    rows = [
        {"id": "j-expired", "status": "processing", "job_data": _jd("processing", lease="L1"), "updated_at": _iso(5)},
        {"id": "j-waiting", "status": "queued", "job_data": _jd(minutes_ago=300), "updated_at": _iso(300)},
        {"id": "j-stalled", "status": "processing", "job_data": {"status": "processing", "updated_at": _iso(90)}, "updated_at": _iso(90)},
    ]
    client = MagicMock()
    client.table.return_value.select.return_value.in_.return_value.execute.return_value = SimpleNamespace(data=rows)
    monkeypatch.setattr(store, "create_service_client", lambda: client)
    monkeypatch.setattr(locks, "lease_state", lambda name: "expired")

    assert await store.reap_stale_jobs(60) == 1
    updates = [c.args[0] for c in client.table.return_value.update.call_args_list]
    by_status = {u["status"]: u for u in updates}
    assert by_status["queued"]["job_data"]["dispatch"]["attempts"] == 1
    assert by_status["failed"]["job_data"]["error"].startswith("Stalled")
    assert len(updates) == 2


@pytest.mark.parametrize(
    ("decision", "failed"),
    [(("keep", ""), None), (("fail", "Results part 1 could not be written"), "the GPU results could not be written"), ((None, ""), "stalled")],
)
async def test_reaper_asks_ingest_about_a_released_lease(monkeypatch, decision, failed):
    """Kept while a part's ingest has tries left, even past 60 minutes; failed with ingest's own message; else the usual rule."""
    from app.jobs import ingest

    jd = {**_jd("processing", lease="L1"), "updated_at": _iso(90)}
    rows = [{"id": "j-released", "status": "processing", "job_data": jd, "updated_at": _iso(90)}]
    client = MagicMock()
    client.table.return_value.select.return_value.in_.return_value.execute.return_value = SimpleNamespace(data=rows)
    monkeypatch.setattr(store, "create_service_client", lambda: client)
    monkeypatch.setattr(locks, "lease_state", lambda name: "released")
    asked = AsyncMock(return_value=decision)
    monkeypatch.setattr(ingest, "released_lease_decision", asked)

    assert await store.reap_stale_jobs(60) == (1 if failed else 0)
    assert asked.await_args is not None and asked.await_args.args == ("L1", "j-released")
    updates = [c.args[0] for c in client.table.return_value.update.call_args_list]
    if failed:
        assert updates[0]["status"] == "failed" and failed in updates[0]["job_data"]["message"]
    else:
        assert updates == []


async def test_reaper_keeps_to_the_60_minute_rule_when_the_ingest_check_fails(monkeypatch):
    from app.jobs import ingest

    rows = [{"id": "j1", "status": "processing", "job_data": {**_jd("processing", lease="L1"), "updated_at": _iso(5)}, "updated_at": _iso(5)}]
    client = MagicMock()
    client.table.return_value.select.return_value.in_.return_value.execute.return_value = SimpleNamespace(data=rows)
    monkeypatch.setattr(store, "create_service_client", lambda: client)
    monkeypatch.setattr(locks, "lease_state", lambda name: "released")
    monkeypatch.setattr(ingest, "released_lease_decision", AsyncMock(side_effect=RuntimeError("S3 is down")))
    assert await store.reap_stale_jobs(60) == 0


# ── the lease row API on locks ───────────────────────────────────────


class _Rows:
    """Enough of PostgREST for the lease functions: insert, select, update, delete with eq and lt."""

    def __init__(self):
        self.rows: dict[str, dict] = {}

    def table(self, name):
        return _Q(self)


class _Q:
    def __init__(self, db):
        self.db, self.op, self.payload, self.preds = db, "select", None, []

    def insert(self, row):
        self.op, self.payload = "insert", row
        return self

    def select(self, *a, **k):
        return self

    def update(self, values):
        self.op, self.payload = "update", values
        return self

    def delete(self):
        self.op = "delete"
        return self

    def _get(self, row, column):
        if "->>" in column:
            col, key = column.split("->>")
            return str((row.get(col) or {}).get(key))
        return row.get(column)

    def eq(self, column, value):
        self.preds.append(lambda r: self._get(r, column) == value)
        return self

    def lt(self, column, value):
        self.preds.append(lambda r: self._get(r, column) < value)
        return self

    def execute(self):
        from postgrest.exceptions import APIError

        if self.op == "insert":
            if self.payload["id"] in self.db.rows:
                raise APIError({"code": "23505", "message": "duplicate"})
            self.db.rows[self.payload["id"]] = dict(self.payload)
            return SimpleNamespace(data=[self.payload])
        hit = [r for r in self.db.rows.values() if all(p(r) for p in self.preds)]
        for r in hit:
            if self.op == "update":
                r.update(self.payload)
            elif self.op == "delete":
                del self.db.rows[r["id"]]
        return SimpleNamespace(data=[dict(r) for r in hit])


def test_a_batch_lease_is_held_renewed_and_released(monkeypatch):
    db = _Rows()
    monkeypatch.setattr(locks, "_lease_client", lambda: db)
    assert locks.lease_state("batch-lease:L1") == "released"
    assert locks.acquire_lease("batch-lease:L1", "L1", 60) is True
    assert locks.acquire_lease("batch-lease:L1", "other", 60) is False
    assert locks.lease_state("batch-lease:L1") == "held"
    assert locks.renew_lease("batch-lease:L1", "L1", 60) is True
    assert locks.renew_lease("batch-lease:L1", "other", 60) is False
    locks.release_lease("batch-lease:L1", "L1")
    assert locks.lease_state("batch-lease:L1") == "released"


def test_an_expired_lease_reads_expired(monkeypatch):
    db = _Rows()
    monkeypatch.setattr(locks, "_lease_client", lambda: db)
    assert locks.acquire_lease("batch-lease:L2", "L2", -5)
    assert locks.lease_state("batch-lease:L2") == "expired"


# ── batch_lease ──────────────────────────────────────────────────────


def _queued_row(job_id=JOB, kind="annotate", minutes_ago=1, name="annotate_deployments_job", args=None):
    return {
        "id": job_id,
        "status": "queued",
        "created_at": _iso(minutes_ago),
        "job_data": {
            "dispatch": {
                "backend": "batch",
                "name": name,
                "kind": kind,
                "args": args if args is not None else [[DEP], "u1"],
                "kwargs": {},
                "queued_at": _iso(minutes_ago),
                "not_before": _iso(minutes_ago),
            }
        },
    }


@pytest.mark.parametrize(("photos", "minutes", "submit"), [(5, 1, False), (5, 61, True), (150, 1, True)])
async def test_pending_gate(monkeypatch, photos, minutes, submit):
    monkeypatch.setattr(batch_lease, "_batch_rows", lambda status: [_queued_row(minutes_ago=minutes)])
    monkeypatch.setattr(batch_lease, "_count_media", lambda deps: photos)
    summary = await batch_lease.pending_summary()
    assert summary["submit"] is submit and summary["jobs"] == 1 and summary["photos"] == photos
    assert 20 <= summary["time_limit_minutes"] <= 360


async def test_the_time_limit_leaves_room_for_the_grouping(monkeypatch):
    """#572: the grouping an annotate job queues runs in the same Slurm job."""
    monkeypatch.setattr(batch_lease, "_count_media", lambda deps: 300)
    monkeypatch.setattr(settings, "BATCH_PART_MAX_PHOTOS", 40)
    monkeypatch.setattr(batch_lease, "_batch_rows", lambda status: [_queued_row(kind="embed", name="embed_deployments_job")])
    alone = (await batch_lease.pending_summary())["time_limit_minutes"]  # a grouping queues nothing more
    monkeypatch.setattr(batch_lease, "_batch_rows", lambda status: [_queued_row()])
    grouped = (await batch_lease.pending_summary())["time_limit_minutes"]
    # 300 photos at 3 s; then a 40-photo part's ingest at 12 s and DINOv3 on 300 photos at 1.2 s.
    assert (alone, grouped) == (10 + 15, 10 + 15 + 8 + 6)


async def test_a_job_still_in_its_debounce_is_not_pending(monkeypatch):
    row = _queued_row()
    row["job_data"]["dispatch"]["not_before"] = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
    monkeypatch.setattr(batch_lease, "_batch_rows", lambda status: [row])
    assert (await batch_lease.pending_summary())["jobs"] == 0


@pytest.fixture
def leasing(monkeypatch, s3_folders):
    """claim() with the database, the lock and the pipeline replaced."""
    from app.schemas.pipeline import PipelineStepType

    monkeypatch.setattr(batch_lease, "_batch_rows", lambda status: [_queued_row()])
    monkeypatch.setattr("app.jobs.definitions.build_pipeline_steps", lambda: [PipelineStepType.SPECIESNET, PipelineStepType.BIOCLIP])
    monkeypatch.setattr(settings, "FF_BIOCLIP_ENABLED", True)
    s3_folders[DEP] = {"p"}
    media = [
        {"id": "m-s3", "deployment_id": DEP, "file_path": f"s3://ww-test-media/originals/p/{DEP}/h.jpg"},
        {"id": "m-drive", "deployment_id": DEP, "file_path": "s3://ww-test-media/abc"},
    ]
    monkeypatch.setattr("app.domain.pipeline.fetch_pipeline_media", lambda svc, dep, steps, **kw: media)
    monkeypatch.setattr(batch_lease, "create_service_client", lambda: MagicMock())
    monkeypatch.setattr(locks, "acquire_lease", lambda name, holder, ttl: True)
    monkeypatch.setattr(locks, "release_lease", lambda name, holder: None)
    patches = []

    async def patch_job_data(job_id, patch, status=None):
        patches.append((job_id, patch, status))
        return patch

    monkeypatch.setattr(batch_lease, "patch_job_data", patch_job_data)
    # A Slurm job has leased once a job written here carries it (#659).
    monkeypatch.setattr(batch_lease, "_run_has_leased", lambda sid: any((p.get("lease") or {}).get("slurm_job_id") == sid for _, p, _ in patches))
    monkeypatch.setattr(object_store, "presign_get", lambda key, ttl=None, bucket=None, filename=None: f"https://s3/{bucket}/{key}?ttl={ttl}")
    return patches


async def test_claim_builds_a_manifest_and_marks_the_job_processing(leasing):
    manifest = await batch_lease.claim(slurm_job_id="12345")
    lease_id = manifest["lease_id"]
    job = manifest["jobs"][0]
    assert job["job_id"] == JOB and job["kind"] == "annotate"
    assert job["models"] == {"speciesnet": True, "bioclip": True}
    assert job["config"]["confidence_threshold"] == 0.2 and "bioclip_rank" in job["config"]
    s3_item, drive_item = job["items"]
    assert s3_item["url"].startswith(f"https://s3/ww-test-media/originals/p/{DEP}/h.jpg")
    # Never a raw user-writable URL: everything not in S3 goes through the API's resolver.
    assert drive_item == {"media_id": "m-drive", "deployment_id": DEP, "path": f"/api/worker/lease/{lease_id}/media/m-drive"}
    assert "items_total" not in job  # a cluster that does not ask for pages gets today's manifest
    (job_id, patch, status), *_ = leasing
    assert job_id == JOB and status == store.JobStatus.PROCESSING and patch["lease"]["id"] == lease_id
    assert patch["lease"]["slurm_job_id"] == "12345"


async def test_claim_completes_a_job_with_nothing_left(leasing, monkeypatch):
    monkeypatch.setattr("app.domain.pipeline.fetch_pipeline_media", lambda svc, dep, steps, **kw: [])
    assert await batch_lease.claim() is None
    (_, patch, status), *_ = leasing
    assert status == store.JobStatus.COMPLETED and "No new photos" in patch["message"]


async def test_claim_returns_none_when_the_queue_is_empty(monkeypatch):
    monkeypatch.setattr(batch_lease, "_batch_rows", lambda status: [])
    assert await batch_lease.claim() is None


@pytest.mark.parametrize(
    ("error", "failed"),
    [
        (httpx.ReadTimeout("stalled"), False),
        (APIError({"code": "57014", "message": "canceling statement due to statement timeout"}), False),  # #670
        (ValueError("a bad dispatch"), True),
        (APIError({"code": "42703", "message": "column media.x does not exist"}), True),
    ],
)
async def test_a_database_that_does_not_answer_fails_no_job(leasing, monkeypatch, error, failed):
    """#628: the lease says ask again, in the form an older GPU image follows too; a job that cannot be prepared still fails."""

    def media(svc, dep, steps, **kw):
        raise error

    monkeypatch.setattr("app.domain.pipeline.fetch_pipeline_media", media)
    answer = await batch_lease.lease_answer(paged=True)
    assert answer == ({"lease_id": None} if failed else {"lease_id": None, "retry_after_seconds": batch_lease.RETRY_AFTER_SECONDS})
    assert any(status == store.JobStatus.FAILED for _, _, status in leasing) is failed


@pytest.mark.parametrize(
    ("status", "headers", "content"),
    [
        (500, STATEMENT_TIMEOUT, b""),  # production, 4 Dec 2026: no body, the code in Proxy-Status
        (500, STATEMENT_TIMEOUT, b"canceling statement due to statement timeout"),  # a body that is not JSON
        (502, {}, b"<html>Bad Gateway</html>"),  # a proxy's page
    ],
)
async def test_a_count_the_database_was_too_busy_for_asks_again(leasing, monkeypatch, status, headers, content):
    """#670: the photo count of a queued job timed out under an ingest and the lease answered 500,
    which ended the GPU run with 5.4 hours left. The lease says ask again, logs why, and fails no job."""
    from structlog.testing import capture_logs

    monkeypatch.setattr(batch_lease, "create_service_client", lambda: postgrest_answering(status, headers, content))
    monkeypatch.setattr(batch_lease, "awaiting_grouping", AsyncMock(return_value=batch_lease.GroupingWait()))
    with capture_logs() as logs:
        answer = await batch_lease.lease_answer(slurm_job_id="11345968", paged=True, deadline=_deadline(5 * 3600))
    assert answer == {"lease_id": None, "retry_after_seconds": batch_lease.RETRY_AFTER_SECONDS}
    (unanswered,) = [e for e in logs if e["event"] == "batch_lease_database_unanswered"]
    assert unanswered["cause"] == ("57014" if headers else str(status)) and unanswered["slurm_job_id"] == "11345968"
    assert leasing == []  # no job written: none failed, none leased


async def test_a_count_asked_a_wrong_question_is_still_an_error(leasing, monkeypatch):
    """A question that fails the same way each time is a 500, so a run does not ask it until its deadline."""
    monkeypatch.setattr(batch_lease, "create_service_client", lambda: postgrest_answering(400, {"Proxy-Status": "PostgREST; error=42703"}))
    monkeypatch.setattr(batch_lease, "awaiting_grouping", AsyncMock(return_value=batch_lease.GroupingWait()))
    with pytest.raises(APIError):
        await batch_lease.lease_answer(slurm_job_id="77", paged=True, deadline=_deadline(3600))


# ── a lease sized to the Slurm job's time left (#619) ────────────────


@pytest.fixture
def queue(leasing, monkeypatch):
    """claim() over a queue built by ``add(photos, kind, to_analyse, crops)``, oldest first, each job
    over a deployment of its own of ``photos`` photos, of which ``to_analyse`` are still to analyse
    and ``crops`` have a crop (both all of them by default).

    ``counted`` records the photo counts, ``read`` the deployments whose photos or crops were read,
    ``patches`` the jobs written (``leasing``).
    """
    photos: dict[str, int] = {}
    to_analyse: dict[str, int] = {}
    with_crops: dict[str, int] = {}
    rows: list[dict] = []
    counted: list[list[str]] = []
    read: list[str] = []

    def add(n: int, kind: str = "annotate", analyse: int | None = None, crops: int | None = None) -> str:
        dep, job = f"d{len(rows):07d}-0000-4000-8000-000000000000", f"a{len(rows):07d}-0000-4000-8000-000000000000"
        name = "embed_deployments_job" if kind == "embed" else "annotate_deployments_job"
        rows.append(_queued_row(job_id=job, kind=kind, name=name, minutes_ago=90 - len(rows), args=[[dep], "u1"]))
        photos[dep] = n
        to_analyse[dep] = n if analyse is None else analyse
        with_crops[dep] = n if crops is None else crops
        return job

    def media(svc, dep, steps, **kw):
        read.append(dep)
        return [{"id": f"{dep}-{i}", "deployment_id": dep, "file_path": "s3://ww-test-media/x"} for i in range(to_analyse[dep])]

    async def crops(dep):
        read.append(dep)
        return [{"id": f"{dep}-{i}", "deployment_id": dep, "crop_url": "https://x"} for i in range(with_crops[dep])]

    def count_media(deps):
        counted.append(deps)
        return sum(photos[d] for d in deps)

    # A job leased, completed or failed leaves the queue.
    monkeypatch.setattr(batch_lease, "_batch_rows", lambda status: [r for r in rows if r["id"] not in {j for j, _, s in leasing if s is not None}])
    monkeypatch.setattr("app.domain.pipeline.fetch_pipeline_media", media)
    monkeypatch.setattr("app.domain.wildlife_brain._fetch_crops", crops)
    monkeypatch.setattr(batch_lease, "_count_media", count_media)
    monkeypatch.setattr(settings, "BATCH_PART_MAX_PHOTOS", 40)
    return SimpleNamespace(add=add, counted=counted, read=read, patches=leasing)


def _deadline(seconds: float) -> datetime:
    return datetime.now(timezone.utc) + timedelta(seconds=seconds)


def _leased_jobs(manifest) -> list[str]:
    return [j["job_id"] for j in (manifest or {}).get("jobs") or []]


async def test_a_job_that_does_not_fit_before_the_deadline_stays_queued(queue):
    """1 Dec 2026 on dev: a Slurm job submitted for 22 photos would have taken a 1,439-photo upload queued after it."""
    small, upload, later = queue.add(22), queue.add(1439), queue.add(10)
    manifest = await batch_lease.claim(slurm_job_id="77", deadline=_deadline(19 * 60))
    assert _leased_jobs(manifest) == [small, later]  # a later job that fits still goes
    assert upload not in {job_id for job_id, _, _ in queue.patches}  # left queued, untouched
    assert len(queue.read) == 4  # its photos and crops counted (#650), the other two jobs' photos read once


async def test_a_job_counts_the_photos_it_still_has_to_analyse(queue):
    """4 Dec 2026 on production (#650): at 17:05:15 an upload to a deployment of about 11,000 photos,
    most of them analysed, counted as the 6-hour cap, 21,000 s, with 20,994 s left, and waited for
    the next day's run. Its 1,000 photos still to analyse and its grouping need under 2 hours."""
    upload = queue.add(11000, analyse=1000, crops=2000)
    manifest = await batch_lease.claim(slurm_job_id="77", deadline=_deadline(20994 + batch_lease.LEASE_MARGIN_SECONDS))
    assert _leased_jobs(manifest) == [upload]
    assert len(queue.read) == 2  # its photos read once, its crops once, to count its grouping


async def test_a_counted_job_with_nothing_to_analyse_is_completed(queue):
    done = queue.add(11000, analyse=0)
    assert await batch_lease.claim(deadline=_deadline(60 * 60)) is None
    assert [(job_id, status) for job_id, _, status in queue.patches] == [(done, store.JobStatus.COMPLETED)]


async def test_the_grouping_never_counts_more_than_the_deployment_photos(queue):
    """Crops plus the photos sent can pass the bound when photos with a crop are sent again."""
    queue.add(100, analyse=80, crops=90)
    dispatch = _queued_row(args=[["d0000000-0000-4000-8000-000000000000"], "u1"])["job_data"]["dispatch"]
    sources = [{"id": str(i)} for i in range(80)]
    assert await batch_lease._sent_cost(dispatch, sources, (300.0, 100)) == (80 * batch_lease.SECONDS_PER_PHOTO_BUDGET, 100)


async def test_a_job_over_its_deployments_is_counted_once(queue):
    """#670: a job's photos and its grouping's came from two count queries of the same deployments,
    on every lease call and every cron check, and one timed out under an ingest. One serves both,
    and the run is sized as before."""
    queue.add(300)
    queue.add(200, kind="embed")
    summary = await batch_lease.pending_summary()
    # 500 photos at 3 s; then a 40-photo part's ingest at 12 s and DINOv3 on the annotate job's 300 at 1.2 s.
    assert summary["photos"] == 500 and summary["time_limit_minutes"] == 10 + math.ceil((1500 + 480 + 360) / 60)
    assert len(queue.counted) == 2
    queue.counted.clear()
    assert len(_leased_jobs(await batch_lease.claim(slurm_job_id="77", deadline=_deadline(6 * 3600)))) == 2
    assert len(queue.counted) == 2


def test_a_selection_counts_its_deployments_for_its_grouping_only(monkeypatch):
    counted: list[list[str]] = []
    monkeypatch.setattr(batch_lease, "_count_media", lambda deps: counted.append(deps) or 50)
    selection = {"name": "annotate_deployments_job", "kind": "annotate", "args": [[DEP], "u1", False, ["m1", "m2", "m3"]]}
    assert batch_lease._job_photos(selection) == (3, 50) and counted == [[DEP]]
    assert batch_lease._job_cost(selection) == (3 * batch_lease.SECONDS_PER_PHOTO_BUDGET, 50)
    grouping = {"name": "embed_deployments_job", "kind": "embed", "args": [[DEP], "u1"]}
    assert batch_lease._job_photos(grouping) == (50, 0) and len(counted) == 3


async def test_without_a_deadline_the_lease_is_sized_by_photos_as_before(queue):
    """An older GPU image sends no deadline: the same jobs and the same reads as before #619."""
    jobs = [queue.add(22), queue.add(1439), queue.add(10)]
    assert _leased_jobs(await batch_lease.claim(slurm_job_id="77")) == jobs
    assert queue.counted == []


async def test_a_job_with_no_time_left_leases_nothing_and_reads_no_queue(queue, monkeypatch):
    queue.add(1)
    monkeypatch.setattr(batch_lease, "_batch_rows", MagicMock(side_effect=AssertionError("the queue was read")))
    assert await batch_lease.claim(deadline=_deadline(batch_lease.LEASE_MARGIN_SECONDS - 1)) is None


@pytest.mark.parametrize(
    "jobs",
    [
        [(22, "annotate")],
        [(500, "annotate")],
        [(500, "annotate")] * 3,  # the last part's ingest counts once, as the cron counts it
        [(3000, "annotate")],
        [(8000, "annotate")],  # past the 6-hour cap
        [(500, "embed")],
    ],
)
async def test_the_run_the_cron_sized_takes_the_whole_queue(queue, jobs):
    """Up to half the --time's overhead may go on start-up before the first lease."""
    ids = [queue.add(n, kind) for n, kind in jobs]
    minutes = (await batch_lease.pending_summary())["time_limit_minutes"]
    started = 4 * 60
    assert _leased_jobs(await batch_lease.claim(deadline=_deadline(minutes * 60 - started))) == ids


async def test_a_job_longer_than_any_run_waits_for_one_at_the_cap_and_goes_alone(queue):
    huge, small = queue.add(8000), queue.add(10)
    assert _leased_jobs(await batch_lease.claim(deadline=_deadline(60 * 60))) == [small]
    capped = _deadline(batch_lease.TIME_LIMIT_MAX_MINUTES * 60 - 60)
    assert _leased_jobs(await batch_lease.claim(deadline=capped)) == [huge]


def _at_the_cap() -> datetime:
    """The deadline a run sized at the cap gives its first claim, 20 s in."""
    return _deadline(batch_lease.TIME_LIMIT_MAX_MINUTES * 60 - 20)


async def test_the_runs_first_lease_takes_a_job_over_the_cap_alone(queue):
    """4 Dec 2026 on production (#659): the 04:00 UTC run, sized at the cap for 417aab55, leased the
    older jobs first, and 417aab55 then counted 21,000 s with 20,994 s left and waited for the next run."""
    small, huge = queue.add(10), queue.add(8000)
    assert (await batch_lease.pending_summary())["time_limit_minutes"] == batch_lease.TIME_LIMIT_MAX_MINUTES
    assert _leased_jobs(await batch_lease.claim(slurm_job_id="77", deadline=_at_the_cap())) == [huge]
    assert small not in {job_id for job_id, _, _ in queue.patches}  # left queued, untouched
    # The rest of the run takes what fits.
    assert _leased_jobs(await batch_lease.claim(slurm_job_id="77", deadline=_deadline(60 * 60))) == [small]


@pytest.mark.parametrize("left", [20994, 17000])
async def test_a_late_first_claim_still_takes_the_job_over_the_cap(queue, left):
    """The first claim can come minutes into the run (#624): the job goes first however late it comes."""
    small, huge = queue.add(10), queue.add(8000)
    assert _leased_jobs(await batch_lease.claim(slurm_job_id="77", deadline=_deadline(left + batch_lease.LEASE_MARGIN_SECONDS))) == [huge]
    assert small not in {job_id for job_id, _, _ in queue.patches}


async def test_of_two_jobs_over_the_cap_the_oldest_goes_first_and_the_other_waits_a_run(queue):
    small, older, newer = queue.add(10), queue.add(8000), queue.add(9000)
    assert _leased_jobs(await batch_lease.claim(slurm_job_id="77", deadline=_at_the_cap())) == [older]
    assert _leased_jobs(await batch_lease.claim(slurm_job_id="77", deadline=_deadline(3 * 60 * 60))) == [small]
    assert _leased_jobs(await batch_lease.claim(slurm_job_id="78", deadline=_at_the_cap())) == [newer]


async def test_a_job_over_the_cap_by_its_bound_alone_is_counted_by_its_photos_and_not_leased_alone(queue):
    """#650: 1,000 of 11,000 photos still to analyse need under 2 hours, so the run takes the rest of the queue too."""
    upload, small = queue.add(11000, analyse=1000, crops=2000), queue.add(10)
    assert _leased_jobs(await batch_lease.claim(slurm_job_id="77", deadline=_at_the_cap())) == [upload, small]
    assert len(queue.read) == 3  # the upload's photos and crops once each, the small job's photos


async def test_a_job_over_the_cap_with_nothing_to_analyse_is_completed_once(queue):
    done, small = queue.add(11000, analyse=0), queue.add(10)
    assert _leased_jobs(await batch_lease.claim(slurm_job_id="77", deadline=_at_the_cap())) == [small]
    assert [(job_id, status) for job_id, _, status in queue.patches] == [(done, store.JobStatus.COMPLETED), (small, store.JobStatus.PROCESSING)]


def test_a_run_has_leased_once_a_job_carries_its_slurm_job(monkeypatch):
    client = MagicMock()
    query = client.table.return_value.select.return_value.eq.return_value.limit.return_value
    monkeypatch.setattr(batch_lease, "create_service_client", lambda: client)
    query.execute.return_value = SimpleNamespace(data=[])
    assert batch_lease._run_has_leased("77") is False
    query.execute.return_value = SimpleNamespace(data=[{"id": JOB}])
    assert batch_lease._run_has_leased("77") is True
    client.table.assert_called_with("api_jobs")
    client.table.return_value.select.return_value.eq.assert_called_with("job_data->lease->>slurm_job_id", "77")


async def test_the_grouping_fits_the_time_the_cron_kept_for_it(queue):
    """#572: the embed job an annotate job queues runs DINOv3 alone, budgeted at 1.2 s a crop, not 3 s."""
    grouping = queue.add(1000, "embed")
    kept = 1000 * batch_lease.EMBED_SECONDS_PER_PHOTO_BUDGET + batch_lease.LEASE_MARGIN_SECONDS + 30
    assert _leased_jobs(await batch_lease.claim(deadline=_deadline(kept))) == [grouping]


# ── the grouping a Slurm job's annotate job queues (#572) ────────────


@pytest.fixture
def slurm_job(monkeypatch, tmp_path):
    """An annotate job leased in Slurm job 77 and reported done; ``rows`` are its processing jobs, ``log`` the reads."""
    monkeypatch.setattr(settings, "OBJECT_STORE_BACKEND", "local")
    monkeypatch.setattr(settings, "LOCAL_OBJECT_STORE_DIR", str(tmp_path))
    dispatch = _queued_row()["job_data"]["dispatch"]
    rows = [{"id": JOB, "job_data": {"lease": {"id": "L1", "slurm_job_id": "77"}, "dispatch": dispatch}}]
    log: list[str] = []

    def slurm_job_rows(slurm_job_id):
        log.append("jobs")
        return [r for r in rows if r["job_data"]["lease"]["slurm_job_id"] == slurm_job_id]

    async def claim(max_photos=None, slurm_job_id="", paged=False, deadline=None):
        log.append("queue")

    monkeypatch.setattr(batch_lease, "_slurm_job_rows", slurm_job_rows)
    monkeypatch.setattr(batch_lease, "claim", claim)
    (tmp_path / "results" / "L1" / JOB).mkdir(parents=True)
    (tmp_path / "results" / "L1" / JOB / "_done.json").write_text("{}")
    return SimpleNamespace(rows=rows, dispatch=dispatch, log=log, done=tmp_path / "results" / "L1" / JOB / "_done.json")


async def test_the_lease_says_ask_again_until_the_annotate_job_is_finalised(slurm_job):
    answer = await batch_lease.lease_answer(slurm_job_id="77", paged=True)
    assert answer == {"lease_id": None, "awaiting": [JOB], "retry_after_seconds": batch_lease.RETRY_AFTER_SECONDS}
    slurm_job.rows.clear()  # finalised: its grouping is queued, or it had none
    assert await batch_lease.lease_answer(slurm_job_id="77", paged=True) == {"lease_id": None}


@pytest.mark.parametrize("case", ["another slurm job", "no slurm job", "not reported done", "an embed job"])
async def test_the_lease_answers_a_bare_null_when_nothing_more_can_come(slurm_job, case):
    slurm_id = {"another slurm job": "78", "no slurm job": ""}.get(case, "77")
    if case == "not reported done":  # a lease the heartbeat cancelled: the reaper requeues or fails the job
        slurm_job.done.unlink()
    if case == "an embed job":
        slurm_job.dispatch["kind"] = "embed"
    assert await batch_lease.lease_answer(slurm_job_id=slurm_id, paged=True) == {"lease_id": None}
    if case == "no slurm job":
        assert slurm_job.log == ["queue"]


async def test_the_jobs_are_read_before_the_queue(slurm_job, monkeypatch):
    """A job finalised between the two reads has queued its grouping already, so the queue holds it."""
    grouping = {"lease_id": "L2", "jobs": [{"job_id": "the-grouping", "kind": "embed"}]}

    async def claim(max_photos=None, slurm_job_id="", paged=False, deadline=None):
        slurm_job.log.append("queue")
        return grouping

    monkeypatch.setattr(batch_lease, "claim", claim)
    assert await batch_lease.lease_answer(slurm_job_id="77", paged=True) == grouping
    assert slurm_job.log == ["jobs", "queue"]


# ── waiting for a grouping only while it can end before the deadline (#629) ──


def _seconds_ago(seconds: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


@pytest.fixture
def ingesting(slurm_job, monkeypatch):
    """The slurm_job's annotate job, 1,461 photos reported in 37 parts, as on dev on 1 Dec 2026.

    ``part(n, ...)`` writes part n's markers as ``jobs/ingest.py`` does: ingested after ``took``
    seconds, started ``ran`` seconds ago and still running, queued, or stopped.
    """
    root = slurm_job.done.parent
    slurm_job.done.write_text(json.dumps({"parts_total": 37, "finished_at": _iso()}))
    monkeypatch.setattr(batch_lease, "_count_media", lambda deps: 1461)
    monkeypatch.setattr(settings, "CPU_FUNCTION_CONCURRENCY", 5)
    monkeypatch.setattr(settings, "CPU_FUNCTION_TIMEOUT_SECONDS", 900)
    monkeypatch.setattr(settings, "BATCH_PART_MAX_PHOTOS", 40)

    def part(n: int, took: float = 0, ran: float = 0, queued: bool = False, stopped: bool = False) -> None:
        stem = f"part-{n:04d}"
        if queued:
            attempt = {"attempt": 2, "queued": True, "queued_at": _iso()}
        else:
            attempt = {"attempt": 1, "started_at": _seconds_ago(ran + took + 60 * bool(took))}
            if stopped:
                attempt["stopped_at"] = _iso()
        (root / f"{stem}.attempt").write_text(json.dumps(attempt))
        if took:
            (root / f"{stem}.ingested").write_text(json.dumps({"at": _seconds_ago(60), "photos": 40, "misses": {}}))

    return SimpleNamespace(part=part, rows=slurm_job.rows)


def _dev_on_1_dec(ingesting) -> None:
    """10 parts in at 600 s each, 5 running for 5 minutes, 22 waiting for a cpu instance."""
    for n in range(1, 11):
        ingesting.part(n, took=600)
    for n in range(11, 16):
        ingesting.part(n, ran=300)


async def test_the_ingest_left_runs_on_the_free_cpu_instances_at_the_measured_pace(ingesting):
    now = datetime.now(timezone.utc)
    # Nothing measured or started: 37 parts at 40 photos x 12 s, five at a time.
    assert await batch_lease.ingest_seconds_left("L1", JOB, now) == pytest.approx(8 * 480)
    _dev_on_1_dec(ingesting)
    # The running five end in 300 s, then 22 parts take five more rounds of 600 s.
    assert await batch_lease.ingest_seconds_left("L1", JOB, now) == pytest.approx(300 + 5 * 600, abs=5)
    for n in range(11, 38):
        ingesting.part(n, took=600)
    assert await batch_lease.ingest_seconds_left("L1", JOB, now) == 0


async def test_a_stopped_or_timed_out_try_waits_for_an_instance_again(ingesting):
    now = datetime.now(timezone.utc)
    for n in range(1, 36):
        ingesting.part(n, took=600)
    ingesting.part(36, stopped=True)
    ingesting.part(37, ran=901)  # longer than the cpu function's Timeout: the tick sends it again
    assert await batch_lease.ingest_seconds_left("L1", JOB, now) == pytest.approx(600, abs=5)


@pytest.mark.parametrize(
    ("minutes_left", "answer"),
    [
        (60, {"lease_id": None, "grouping_at_next_run": [JOB]}),
        (120, {"lease_id": None, "awaiting": [JOB], "retry_after_seconds": batch_lease.RETRY_AFTER_SECONDS}),
        (None, {"lease_id": None, "awaiting": [JOB], "retry_after_seconds": batch_lease.RETRY_AFTER_SECONDS}),
    ],
)
async def test_the_lease_waits_for_a_grouping_only_while_it_can_end_before_the_deadline(ingesting, minutes_left, answer):
    """1 Dec 2026 on dev: 55 minutes of ingest left, then 29 of DINOv3 on 1,461 photos, plus the lease's margin.

    An hour left: the job exits and frees the GPU, and the grouping runs at the next run. Two: it
    waits. No deadline (an older image): it waits, as before #629.
    """
    _dev_on_1_dec(ingesting)
    deadline = _deadline(minutes_left * 60) if minutes_left else None
    assert await batch_lease.lease_answer(slurm_job_id="77", paged=True, deadline=deadline) == answer


async def test_a_grouping_too_long_for_the_time_left_is_not_waited_for_even_with_the_ingest_done(ingesting):
    for n in range(1, 38):
        ingesting.part(n, took=600)
    deadline = _deadline(20 * 60)  # 1,461 photos at 1.2 s is 29 minutes
    assert await batch_lease.lease_answer(slurm_job_id="77", paged=True, deadline=deadline) == {
        "lease_id": None,
        "grouping_at_next_run": [JOB],
    }


# A Lambda role's session token, about as long as AWS issues, goes into every presigned GET.
SESSION_TOKEN = "IQoJb3JpZ2luX2VjE" + "A" * 1100
LAMBDA_ANSWER_MAX = 6 * 1024 * 1024


def _lambda_answer_bytes(payload) -> int:
    """Bytes of a JSON answer once the Lambda Web Adapter wraps it as a string, quotes escaped."""
    return len(json.dumps(json.dumps(payload, separators=(",", ":"))))


@pytest.fixture
def lambda_presign(monkeypatch):
    """presign_get as on Lambda: a real SigV4 URL from temporary credentials, offline."""
    monkeypatch.setattr(object_store, "presign_get", REAL_PRESIGN_GET)
    client = object_store.new_s3_client(
        region_name="ap-southeast-6", aws_access_key_id="ASIATESTKEY", aws_secret_access_key="testing", aws_session_token=SESSION_TOKEN
    )
    object_store.set_s3_client(client)
    yield
    object_store.set_s3_client(None)


def _leased_as(lease_id: str) -> list[dict]:
    return [{"id": JOB, "status": "processing", "job_data": {"lease": {"id": lease_id}, "dispatch": _queued_row()["job_data"]["dispatch"]}}]


async def test_a_3000_photo_lease_fits_lambdas_answer_when_paged(leasing, lambda_presign, monkeypatch, tmp_path):
    """#457: the manifest names the job's size only; each page of signed URLs stays far under 6 MB."""
    media = [
        {"id": f"m{n:05d}", "deployment_id": DEP, "file_path": f"s3://ww-test-media/originals/p/{DEP}/{n:064x}.jpg", "file_name": "x.jpg"}
        for n in range(3000)
    ]
    monkeypatch.setattr("app.domain.pipeline.fetch_pipeline_media", lambda svc, dep, steps, **kw: media)
    monkeypatch.setattr(settings, "OBJECT_STORE_BACKEND", "local")
    monkeypatch.setattr(settings, "LOCAL_OBJECT_STORE_DIR", str(tmp_path))

    manifest = await batch_lease.claim(paged=True)
    (job,) = manifest["jobs"]
    assert "items" not in job and job["items_total"] == 3000
    assert _lambda_answer_bytes(manifest) < 10_000
    (_, patch, _), *_ = leasing
    assert patch["message"] == "Running on the GPU cluster (3000 photos)"

    monkeypatch.setattr(batch_lease, "_lease_rows", _leased_as)
    seen: list[str] = []
    offset = 0
    while offset < job["items_total"]:
        page = await batch_lease.items_page(manifest["lease_id"], JOB, offset, limit=5000)
        assert page["total"] == 3000 and len(page["items"]) == batch_lease.ITEMS_PAGE_MAX
        assert _lambda_answer_bytes(page) < LAMBDA_ANSWER_MAX / 2
        assert "X-Amz-Security-Token" in page["items"][0]["url"]
        seen.extend(i["media_id"] for i in page["items"])
        offset += len(page["items"])
    assert seen == [m["id"] for m in media]


# ── part edges at burst gaps (#531) ──────────────────────────────────

# Burst sizes in two folders whose triggers interleave in time, with a tagged burst and an
# untimed photo: what one upload of a camera's SD card can hold.
BURSTS_A = [3, 1, 5, 2, 7, 4, 1, 6, 2, 3]
BURSTS_B = [2, 4, 1, 3, 5]


def _burst_media() -> list[dict]:
    """``fetch_pipeline_media`` rows in its own order (timestamp, then id)."""
    start = datetime(2026, 11, 27, tzinfo=timezone.utc)
    rows: list[dict] = []
    for folder, sizes, offset in (("A", BURSTS_A, 0), ("B", BURSTS_B, 30)):
        t = offset
        for b, size in enumerate(sizes):
            for f in range(size):
                ts = (start + timedelta(seconds=t + 3 * f)).isoformat()
                rows.append(
                    {"id": f"{folder}{b:02d}-{f}", "deployment_id": DEP, "file_path": f"s3://ww-test-media/{folder}/{b}-{f}.jpg", "timestamp": ts}
                )
            t += 600
    rows += [
        {
            "id": f"T-{f}",
            "deployment_id": DEP,
            "file_path": "s3://ww-test-media/A/t.jpg",
            "timestamp": rows[f]["timestamp"],
            "trigger_id": "77",
            "frame_index": str(f + 1),
        }
        for f in range(3)
    ]
    rows.append({"id": "U-0", "deployment_id": DEP, "file_path": "s3://ww-test-media/A/u.jpg", "timestamp": None})
    return sorted(rows, key=lambda r: (r["timestamp"] or "~", r["id"]))


def _bursts_of(media: list[dict]) -> list[set[str]]:
    from app.domain.burst_evidence import group_bursts

    rows = [{**m, "exif_metadata": {"trigger_id": m.get("trigger_id"), "frame_index": m.get("frame_index")}} for m in media]
    return [{m["id"] for m in burst} for burst in group_bursts(rows, settings.BURST_GAP_SECONDS)]


async def _cluster_parts(monkeypatch, tmp_path, media: list[dict], part_size: int) -> list[list[str]]:
    """Lease ``media`` in pages and run the cluster's own part loop (batch_infer.run_job) over them."""
    from app.jobs import batch_infer

    monkeypatch.setattr("app.domain.pipeline.fetch_pipeline_media", lambda svc, dep, steps, **kw: media)
    monkeypatch.setattr(settings, "OBJECT_STORE_BACKEND", "local")
    monkeypatch.setattr(settings, "LOCAL_OBJECT_STORE_DIR", str(tmp_path))
    manifest = await batch_lease.claim(paged=True)
    (job,) = manifest["jobs"]
    monkeypatch.setattr(batch_lease, "_lease_rows", _leased_as)
    parts: list[list[str]] = []

    async def download(api, items, work):
        parts.append([i["media_id"] for i in items])
        return [], []

    class Api:
        async def get(self, path, params):
            return await batch_lease.items_page(manifest["lease_id"], JOB, params["offset"], params["limit"])

        async def post(self, path, body):
            return {"method": "PUT", "path": path}

        async def put(self, target, data):
            return None

    monkeypatch.setattr(batch_infer, "download", download)
    monkeypatch.setattr(batch_infer, "infer_annotate", AsyncMock(return_value=[]))
    report = await batch_infer.run_job(Api(), manifest["lease_id"], job, tmp_path, batch_infer.default_models(), part_size, batch_infer.Progress())  # pyright: ignore[reportArgumentType]
    assert report["parts_total"] == len(parts)
    return parts


@pytest.mark.parametrize("part_size", [7, 10, 16])
async def test_no_burst_spans_two_parts(leasing, monkeypatch, tmp_path, part_size):
    media = _burst_media()
    parts = await _cluster_parts(monkeypatch, tmp_path, media, part_size)

    assert sorted(m for part in parts for m in part) == sorted(m["id"] for m in media)
    assert all(0 < len(part) <= part_size for part in parts)
    part_of = {m: n for n, part in enumerate(parts) for m in part}
    for burst in _bursts_of(media):
        assert len({part_of[m] for m in burst}) == 1, burst


async def test_a_burst_longer_than_a_part_is_cut_at_the_part_size(leasing, monkeypatch, tmp_path):
    media = _burst_media()
    parts = await _cluster_parts(monkeypatch, tmp_path, media, 5)  # folder A has bursts of 6 and 7
    assert sorted(m for part in parts for m in part) == sorted(m["id"] for m in media)
    assert all(0 < len(part) <= 5 for part in parts)
    part_of = {m: n for n, part in enumerate(parts) for m in part}
    split = [burst for burst in _bursts_of(media) if len({part_of[m] for m in burst}) > 1]
    assert sorted(len(b) for b in split) == [6, 7]


def test_part_end_stops_before_the_burst_it_would_cut():
    sources = [{"burst": b} for b in [0, 0, 0, 1, 1, 2, 2, 2, 2, 3]]
    assert batch_lease.part_end(sources, 0, 4) == 3  # burst 1 would be cut: the part ends before it
    assert batch_lease.part_end(sources, 0, 3) == 3  # already between two bursts
    assert batch_lease.part_end(sources, 5, 7) == 7  # burst 2 fills the page: cut at the part size
    assert batch_lease.part_end(sources, 3, 40) == 40  # the last page
    assert batch_lease.part_end([{"id": "m1"}, {"id": "m2"}, {"id": "m3"}], 0, 2) == 2  # an _items.json from before #531


def test_the_lease_asks_for_the_sequence_tag_only_when_told(monkeypatch):
    from app.domain import pipeline
    from app.schemas.pipeline import PipelineStepType

    svc = MagicMock()
    monkeypatch.setattr(pipeline, "read_all", lambda build: (build(), [])[1])
    pipeline.fetch_pipeline_media(svc, DEP, [PipelineStepType.SPECIESNET], force=True, sequence_tag=True)
    assert "trigger_id:exif_metadata->>trigger_id, frame_index:exif_metadata->>frame_index" in svc.table.return_value.select.call_args.args[0]
    pipeline.fetch_pipeline_media(svc, DEP, [PipelineStepType.SPECIESNET], force=True)
    assert "exif_metadata" not in svc.table.return_value.select.call_args.args[0]


async def test_items_page_needs_a_paged_job_of_the_lease(leased, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "OBJECT_STORE_BACKEND", "local")
    monkeypatch.setattr(settings, "LOCAL_OBJECT_STORE_DIR", str(tmp_path))
    with pytest.raises(batch_lease.LeaseError):
        await batch_lease.items_page("L1", JOB)  # leased with the photos inline
    with pytest.raises(batch_lease.LeaseError):
        await batch_lease.items_page("L1", "someone-elses-job")
    await object_store.put_object(
        batch_lease.items_key("L1", JOB), json.dumps([{"id": "m1", "deployment_id": DEP, "file_path": "s3://ww-test-media/a"}]).encode()
    )
    page = await batch_lease.items_page("L1", JOB, 0, 10)
    assert page == {"items": [{"media_id": "m1", "deployment_id": DEP, "path": "/api/worker/lease/L1/media/m1"}], "offset": 0, "total": 1}


async def test_embed_leases_hand_out_public_crops_and_proxy_the_rest(monkeypatch):
    monkeypatch.setattr(settings, "RENDITIONS_BASE_URL", "https://d111abcdef8.cloudfront.net")
    crops = [
        {"id": "m1", "deployment_id": DEP, "crop_url": "https://d111abcdef8.cloudfront.net/crops/c1.jpg"},
        {"id": "m2", "deployment_id": DEP, "crop_url": "https://example.org/c2.jpg"},
    ]
    monkeypatch.setattr("app.domain.wildlife_brain._fetch_crops", AsyncMock(return_value=crops))
    work = await batch_lease._embed_work({"name": "embed_deployment_job", "args": [DEP, None]})
    assert work["models"] == {"dinov3": settings.EMBEDDING_DEFAULT_MODEL}
    items = await batch_lease._items("L1", "embed", work["sources"])
    assert items[0]["url"].endswith("/c1.jpg")
    assert items[1] == {"media_id": "m2", "deployment_id": DEP, "path": "/api/worker/lease/L1/media/m2?crop=1"}


@pytest.fixture
def leased(monkeypatch):
    rows = [{"id": JOB, "status": "processing", "job_data": {"lease": {"id": "L1"}, "dispatch": _queued_row()["job_data"]["dispatch"]}}]
    monkeypatch.setattr(batch_lease, "_lease_rows", lambda lease_id: rows if lease_id == "L1" else [])
    return rows


async def test_part_target_is_a_presigned_put_on_s3_and_the_api_otherwise(leased, monkeypatch):
    monkeypatch.setattr(settings, "OBJECT_STORE_BACKEND", "s3")
    monkeypatch.setattr(object_store, "presign_put", lambda key, ttl, ct: f"https://s3/{key}")
    target = await batch_lease.part_target("L1", JOB, 3)
    assert target["url"] == f"https://s3/results/L1/{JOB}/part-0003.jsonl.gz"
    monkeypatch.setattr(settings, "OBJECT_STORE_BACKEND", "local")
    assert (await batch_lease.part_target("L1", JOB, 3))["path"] == f"/api/worker/lease/L1/part/{JOB}/3"


async def test_part_target_refuses_a_job_outside_the_lease(leased):
    with pytest.raises(batch_lease.LeaseError):
        await batch_lease.part_target("L1", "someone-elses-job", 1)
    with pytest.raises(batch_lease.LeaseError):
        await batch_lease.part_target("L-unknown", JOB, 1)


async def test_part_complete_starts_ingest_only_for_an_uploaded_part(leased, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "OBJECT_STORE_BACKEND", "local")
    monkeypatch.setattr(settings, "LOCAL_OBJECT_STORE_DIR", str(tmp_path))
    enqueue = AsyncMock()
    monkeypatch.setattr(dispatch, "enqueue_job", enqueue)
    with pytest.raises(batch_lease.LeaseError):
        await batch_lease.part_complete("L1", JOB, 1)
    await batch_lease.store_part("L1", JOB, 1, b"gz")
    await batch_lease.part_complete("L1", JOB, 1)
    enqueue.assert_awaited_once_with("ingest_results_part_job", "L1", JOB, 1)


async def test_finish_records_part_counts_releases_and_finalises(leased, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "OBJECT_STORE_BACKEND", "local")
    monkeypatch.setattr(settings, "LOCAL_OBJECT_STORE_DIR", str(tmp_path))
    released = []
    monkeypatch.setattr(locks, "release_lease", lambda name, holder: released.append(name))
    enqueue = AsyncMock()
    monkeypatch.setattr(dispatch, "enqueue_job", enqueue)
    await batch_lease.finish("L1", [{"job_id": JOB, "parts_total": 2, "failed_media": ["m9"]}])
    done = json.loads((tmp_path / "results" / "L1" / JOB / "_done.json").read_text())
    assert datetime.fromisoformat(done.pop("finished_at")) <= datetime.now(timezone.utc)
    assert done == {"parts_total": 2, "failed_media": ["m9"]}
    assert released == ["batch-lease:L1"]
    enqueue.assert_awaited_once_with("finalize_batch_job", "L1", JOB)


async def test_a_done_sent_again_finds_its_jobs_recorded(leased, monkeypatch, tmp_path):
    """#628: the cluster sends done again when its answer was lost, by which time the job may have left processing."""
    monkeypatch.setattr(settings, "OBJECT_STORE_BACKEND", "local")
    monkeypatch.setattr(settings, "LOCAL_OBJECT_STORE_DIR", str(tmp_path))
    monkeypatch.setattr(locks, "release_lease", lambda name, holder: None)
    monkeypatch.setattr(dispatch, "enqueue_job", AsyncMock())
    report = {"job_id": JOB, "parts_total": 2, "failed_media": []}
    await batch_lease.finish("L1", [report])
    leased.clear()  # finalised since
    await batch_lease.finish("L1", [report])
    with pytest.raises(batch_lease.LeaseError):  # a job it never reported is still refused
        await batch_lease.finish("L1", [{**report, "job_id": "another"}])
    with pytest.raises(batch_lease.LeaseError):
        await batch_lease.finish("L1", [])


async def test_media_bytes_refuses_media_outside_the_leased_deployments(leased, monkeypatch):
    client = MagicMock()
    client.table.return_value.select.return_value.eq.return_value.execute.return_value = SimpleNamespace(
        data=[{"id": "m1", "deployment_id": "another-deployment", "file_path": "s3://ww-test-media/x"}]
    )
    monkeypatch.setattr(batch_lease, "create_service_client", lambda: client)
    with pytest.raises(batch_lease.LeaseError):
        await batch_lease.media_served("L1", "m1")


async def test_heartbeat_renews_or_cancels(leased, monkeypatch):
    monkeypatch.setattr(locks, "renew_lease", lambda name, holder, ttl: False)
    assert await batch_lease.heartbeat("L1", 1, 2) == {"cancel": True}
    monkeypatch.setattr(locks, "renew_lease", lambda name, holder, ttl: True)
    patches = []

    async def patch_job_data(job_id, patch, status=None):
        patches.append(patch)

    monkeypatch.setattr(batch_lease, "patch_job_data", patch_job_data)
    out = await batch_lease.heartbeat("L1", 50, 100)
    assert out["cancel"] is False and patches[0]["message"] == "GPU cluster: 50 of 100 photos"


# ── the worker router ────────────────────────────────────────────────


def test_worker_routes_are_inert_without_a_token_hash(monkeypatch):
    from app.main import app

    monkeypatch.setattr(settings, "WORKER_TOKEN_SHA256", "")
    assert TestClient(app).get("/api/worker/pending", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 404


def test_worker_routes_check_the_bearer_token(monkeypatch):
    from app.main import app

    monkeypatch.setattr(settings, "WORKER_TOKEN_SHA256", TOKEN_SHA)
    monkeypatch.setattr(batch_lease, "pending_summary", AsyncMock(return_value={"submit": False}))
    client = TestClient(app)
    assert client.get("/api/worker/pending").status_code == 401
    assert client.get("/api/worker/pending", headers={"Authorization": "Bearer wrong"}).status_code == 401
    ok = client.get("/api/worker/pending", headers={"Authorization": f"Bearer {TOKEN}"})
    assert ok.status_code == 200 and ok.json() == {"submit": False}


def test_worker_routes_are_not_in_the_openapi_document():
    from app.main import app

    assert not any(p.startswith("/api/worker") for p in app.openapi()["paths"])


def test_lease_route_maps_an_empty_queue_and_lease_errors(monkeypatch):
    from app.main import app

    monkeypatch.setattr(settings, "WORKER_TOKEN_SHA256", TOKEN_SHA)
    monkeypatch.setattr(batch_lease, "claim", AsyncMock(return_value=None))
    monkeypatch.setattr(batch_lease, "part_target", AsyncMock(side_effect=batch_lease.LeaseError("gone")))
    client = TestClient(app)
    auth = {"Authorization": f"Bearer {TOKEN}"}
    assert client.post("/api/worker/lease", json={}, headers=auth).json() == {"lease_id": None}
    assert client.post("/api/worker/lease/L1/part", json={"job_id": JOB, "part": 1}, headers=auth).status_code == 409


def test_lease_route_asks_for_pages_only_when_the_cluster_does(monkeypatch):
    from app.main import app

    monkeypatch.setattr(settings, "WORKER_TOKEN_SHA256", TOKEN_SHA)
    claim = AsyncMock(return_value=None)
    monkeypatch.setattr(batch_lease, "claim", claim)
    monkeypatch.setattr(batch_lease, "awaiting_grouping", AsyncMock(return_value=batch_lease.GroupingWait()))
    client = TestClient(app)
    auth = {"Authorization": f"Bearer {TOKEN}"}
    client.post("/api/worker/lease", json={"slurm_job_id": "7"}, headers=auth)  # an image from before paging
    client.post("/api/worker/lease", json={"slurm_job_id": "8", "paged": True}, headers=auth)
    assert [c.kwargs["paged"] for c in claim.await_args_list] == [False, True]


def test_lease_route_passes_the_deadline_and_serves_an_image_from_before_it(monkeypatch):
    """#619: the Slurm job's end time, with its offset; a request without one leases as before."""
    from app.main import app

    monkeypatch.setattr(settings, "WORKER_TOKEN_SHA256", TOKEN_SHA)
    claim = AsyncMock(return_value=None)
    monkeypatch.setattr(batch_lease, "claim", claim)
    monkeypatch.setattr(batch_lease, "awaiting_grouping", AsyncMock(return_value=batch_lease.GroupingWait()))
    client = TestClient(app)
    auth = {"Authorization": f"Bearer {TOKEN}"}
    body = {"slurm_job_id": "8", "paged": True}
    assert client.post("/api/worker/lease", json={**body, "deadline": "2026-12-03T14:20:00+13:00"}, headers=auth).json() == {"lease_id": None}
    assert client.post("/api/worker/lease", json=body, headers=auth).json() == {"lease_id": None}
    assert client.post("/api/worker/lease", json={**body, "deadline": "2026-12-03T14:20:00"}, headers=auth).status_code == 422
    assert [c.kwargs["deadline"] for c in claim.await_args_list] == [datetime(2026, 12, 3, 1, 20, tzinfo=timezone.utc), None]


@pytest.fixture
def stalled_supabase(monkeypatch):
    """A Supabase that takes connections and never answers, as dev's did for half a minute on 1 Dec 2026."""
    import socket

    from app.services import supabase_client

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(64)  # never accepted: the connection opens, the answer never comes
    monkeypatch.setattr(settings, "SUPABASE_URL", f"http://127.0.0.1:{server.getsockname()[1]}")
    monkeypatch.setattr(settings, "WORKER_DB_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(settings, "WORKER_TOKEN_SHA256", TOKEN_SHA)
    supabase_client.reset_service_client()
    yield supabase_client
    supabase_client.reset_service_client()
    server.close()


def test_worker_routes_answer_in_time_when_supabase_stalls(stalled_supabase):
    """#628: within API Gateway's 30 s, so the cluster gets an answer it can act on: ask again."""
    import time

    from app.main import app

    client = TestClient(app)
    auth = {"Authorization": f"Bearer {TOKEN}"}
    started = time.monotonic()
    lease = client.post("/api/worker/lease", json={"slurm_job_id": "77", "paged": True}, headers=auth)
    assert lease.status_code == 200
    assert lease.json() == {"lease_id": None, "retry_after_seconds": batch_lease.RETRY_AFTER_SECONDS}
    part = client.post("/api/worker/lease/L1/part", json={"job_id": JOB, "part": 1}, headers=auth)
    assert part.status_code == 503 and part.headers["Retry-After"] == str(batch_lease.RETRY_AFTER_SECONDS)
    assert part.json()["retry_after_seconds"] == batch_lease.RETRY_AFTER_SECONDS
    # Each waited for its call to give up (a refused connection would fail at once), then answered.
    assert 2 * settings.WORKER_DB_TIMEOUT_SECONDS <= time.monotonic() - started < 4 * settings.WORKER_DB_TIMEOUT_SECONDS + 3
    assert stalled_supabase._service_client is None  # only the bounded client was asked


def test_items_route_serves_pages_and_maps_lease_errors(monkeypatch):
    from app.main import app

    monkeypatch.setattr(settings, "WORKER_TOKEN_SHA256", TOKEN_SHA)
    page = AsyncMock(return_value={"items": [], "offset": 500, "total": 600})
    monkeypatch.setattr(batch_lease, "items_page", page)
    client = TestClient(app)
    auth = {"Authorization": f"Bearer {TOKEN}"}
    resp = client.get(f"/api/worker/lease/L1/items/{JOB}", params={"offset": 500, "limit": 500}, headers=auth)
    assert resp.json() == {"items": [], "offset": 500, "total": 600}
    page.assert_awaited_once_with("L1", JOB, 500, 500)
    page.side_effect = batch_lease.LeaseError("gone")
    assert client.get(f"/api/worker/lease/L1/items/{JOB}", headers=auth).status_code == 409


def test_lease_media_route_redirects_a_large_original_and_answers_a_small_one(monkeypatch):
    from app.domain.media_resolver import ServedMedia
    from app.main import app

    monkeypatch.setattr(settings, "WORKER_TOKEN_SHA256", TOKEN_SHA)
    served = AsyncMock(return_value=ServedMedia(url="https://s3/buffer/media/abc?sig"))
    monkeypatch.setattr(batch_lease, "media_served", served)
    client = TestClient(app)
    auth = {"Authorization": f"Bearer {TOKEN}"}
    big = client.get("/api/worker/lease/L1/media/m1", headers=auth, follow_redirects=False)
    assert big.status_code == 307 and big.headers["location"] == "https://s3/buffer/media/abc?sig"
    served.return_value = ServedMedia(data=b"jpeg", content_type="image/jpeg")
    small = client.get("/api/worker/lease/L1/media/m1", headers=auth)
    assert small.status_code == 200 and small.content == b"jpeg"
