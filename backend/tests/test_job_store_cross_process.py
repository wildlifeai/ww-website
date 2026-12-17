# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Job store: cross-process hydration, freshness refresh, coalescing lookup, stale reaper.

These guard the fixes for the "stuck Processing banner": the worker process must be able to
update jobs created on the API process (hydration), the API must see the worker's writes
(refresh-if-newer), chunked uploads must coalesce onto queued AI jobs, and orphaned jobs
must eventually be failed by the reaper.
"""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from postgrest import CountMethod, ReturnMethod
from structlog.testing import capture_logs

from app.jobs import store
from app.schemas.job import JobStatus
from app.services import locks


class _Result:
    def __init__(self, data):
        self.data = data


@pytest.fixture(autouse=True)
def _clean_memory():
    store._memory_store.clear()
    store._memory_events.clear()
    yield
    store._memory_store.clear()
    store._memory_events.clear()


def _db_client(job_rows_by_id: dict[str, dict], recorded: list | None = None):
    """Mock service client: select returns the job row; update/upsert are recorded."""
    client = MagicMock()

    def table(name):
        t = MagicMock()
        state = {"id": None}

        def _eq(col, val):
            if col == "id":
                state["id"] = val
            return t

        t.select.return_value = t
        t.eq.side_effect = _eq
        t.in_.return_value = t
        t.order.return_value = t
        t.limit.return_value = t

        def _execute():
            row = job_rows_by_id.get(state["id"])
            if state["id"] is None:  # unfiltered list query (reaper)
                return _Result([{"id": k, **v} for k, v in job_rows_by_id.items()])
            return _Result([row] if row else [])

        t.execute.side_effect = _execute

        def _write(payload):
            # Record the target id lazily: the code chains .update(payload).eq("id", x),
            # so the id is only known when .eq fires on the returned write object.
            entry = [name, state["id"], payload]
            if recorded is not None:
                recorded.append(entry)
            w = MagicMock()

            def _weq(col, val):
                if col == "id":
                    entry[1] = val
                return w

            w.eq.side_effect = _weq
            w.execute.return_value = _Result([])
            return w

        t.update.side_effect = _write
        t.upsert.side_effect = _write
        return t

    client.table.side_effect = table
    return client


# ── Cross-process hydration: worker updating an API-created job ──────────────


async def test_update_job_hydrates_from_supabase(monkeypatch):
    """update_job on a process that never created the job (the worker) must hydrate from
    Supabase and apply the update — previously it silently no-opped, leaving AI jobs
    'queued' forever."""
    job_id = "j-1"
    db = {job_id: {"job_data": {"job_id": job_id, "status": "queued", "progress": 0.0, "updated_at": "2026-01-01T00:00:00+00:00", "_next_seq": 0}}}
    monkeypatch.setattr(store, "create_service_client", lambda: _db_client(db))

    assert f"job:{job_id}" not in store._memory_store  # cross-process: nothing in memory
    await store.update_job(job_id, status=JobStatus.PROCESSING, progress=0.5)

    data = json.loads(store._memory_store[f"job:{job_id}"])
    assert data["status"] == "processing"
    assert data["progress"] == 0.5


async def test_get_job_picks_up_newer_supabase_copy(monkeypatch):
    """A non-terminal job in this process's memory must refresh from Supabase when the DB
    copy is newer (the worker completed it) — otherwise the dock polls 'queued' forever."""
    job_id = "j-2"
    stale = {"job_id": job_id, "status": "queued", "progress": 0.0, "updated_at": "2026-01-01T00:00:00+00:00"}
    store._memory_store[f"job:{job_id}"] = json.dumps(stale)
    fresh = {**stale, "status": "completed", "progress": 1.0, "updated_at": "2026-01-02T00:00:00+00:00", "events": []}
    monkeypatch.setattr(store, "create_service_client", lambda: _db_client({job_id: {"job_data": fresh}}))

    job = await store.get_job(job_id)
    assert job is not None
    assert job.status == JobStatus.COMPLETED
    assert job.progress == 1.0


async def test_get_job_does_not_clobber_newer_memory(monkeypatch):
    """When memory is newer than the DB (job running in THIS process), get_job must keep it."""
    job_id = "j-3"
    newer = {"job_id": job_id, "status": "processing", "progress": 0.7, "updated_at": "2026-01-03T00:00:00+00:00"}
    store._memory_store[f"job:{job_id}"] = json.dumps(newer)
    older = {**newer, "status": "queued", "progress": 0.0, "updated_at": "2026-01-01T00:00:00+00:00", "events": []}
    monkeypatch.setattr(store, "create_service_client", lambda: _db_client({job_id: {"job_data": older}}))

    job = await store.get_job(job_id)
    assert job.status == JobStatus.PROCESSING
    assert job.progress == 0.7


# ── Coalescing lookup ─────────────────────────────────────────────────────────


async def test_find_active_ai_jobs_returns_queued_and_processing_with_status(monkeypatch):
    rows = {
        "a": {"status": "queued", "job_data": {"kind": "ai_pipeline", "deployment_ids": ["d1", "d2"]}},
        "b": {"status": "processing", "job_data": {"kind": "ai_pipeline", "deployment_ids": ["d3"]}},
    }
    client = _db_client(rows)
    tables: list = []
    make_table = client.table.side_effect
    client.table.side_effect = lambda name: tables.append(make_table(name)) or tables[-1]
    monkeypatch.setattr(store, "create_service_client", lambda: client)

    jobs = await store.find_active_ai_jobs()
    assert jobs == [
        {"job_id": "a", "status": "queued", "deployment_ids": ["d1", "d2"]},
        {"job_id": "b", "status": "processing", "deployment_ids": ["d3"]},
    ]
    # Processing jobs are read too, so the upload can queue one follow-up behind them (#284).
    tables[0].in_.assert_called_once_with("status", ["queued", "processing"])


# ── Reaper ────────────────────────────────────────────────────────────────────


async def test_reap_stale_jobs(monkeypatch):
    """Stale queued/processing jobs are failed; recently-updated ones are left alone."""
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    recent = datetime.now(timezone.utc).isoformat()
    rows = {
        "stale": {"job_data": {"kind": "ai_pipeline", "status": "queued", "updated_at": old}},
        "fresh": {"job_data": {"kind": "upload", "status": "processing", "updated_at": recent}},
    }
    recorded: list = []
    monkeypatch.setattr(store, "create_service_client", lambda: _db_client(rows, recorded))

    reaped = await store.reap_stale_jobs(max_age_minutes=60)

    assert reaped == 1
    failed_ids = [rid for (_, rid, payload) in recorded if payload.get("status") == "failed"]
    assert failed_ids == ["stale"]
    # The reaped job's memory copy is consistent too.
    assert json.loads(store._memory_store["job:stale"])["status"] == "failed"


async def test_the_reaper_keeps_a_job_whose_own_next_call_waits_for_an_instance(monkeypatch):
    """A GPS rewrite queues its next call itself, and an event waited 6,141 s
    for a ``cpu`` instance on dev: the job is kept until that event is over, then the 60-minute
    rule applies, as it does once the call has written and to a job with no record (#730)."""
    from app.jobs.ingest import event_over_after

    now = datetime.now(timezone.utc)
    over = event_over_after().total_seconds() / 60

    def ago(minutes: float) -> str:
        return (now - timedelta(minutes=minutes)).isoformat()

    def row(kind: str, updated: str, queued: str | None = None) -> dict:
        jd = {"kind": kind, "status": "processing", "updated_at": updated}
        if queued:
            jd["next_call_queued_at"] = queued
        return {"job_data": jd}

    rows = {
        "gps-waiting": row("gps_rewrite", ago(90), ago(90)),
        "gps-event-over": row("gps_rewrite", ago(over + 1), ago(over + 1)),
        "gps-call-ran": row("gps_rewrite", ago(70), ago(80)),  # the call started, wrote, and stopped
        "gps-no-record": row("gps_rewrite", ago(90)),  # queued by the code before #730
    }
    recorded: list = []
    monkeypatch.setattr(store, "create_service_client", lambda: _db_client(rows, recorded))

    assert await store.reap_stale_jobs(max_age_minutes=60) == 3
    failed = sorted(rid for (_, rid, payload) in recorded if payload.get("status") == "failed")
    assert failed == ["gps-call-ran", "gps-event-over", "gps-no-record"]


async def test_the_write_before_a_queued_next_call_records_it_at_its_own_time(monkeypatch):
    monkeypatch.setattr(store, "_sync_to_supabase", AsyncMock())
    store._memory_store["job:j"] = json.dumps({"job_id": "j", "status": "processing"})

    await store.update_job("j", message="5 rows so far")
    assert "next_call_queued_at" not in json.loads(store._memory_store["job:j"])

    await store.update_job("j", message="7 rows so far", next_call_queued=True)
    jd = json.loads(store._memory_store["job:j"])
    assert jd["next_call_queued_at"] == jd["updated_at"]
    assert store.next_call_reap_decision(jd, jd["updated_at"]) == "keep"


# ── Deleting finished jobs (#486) ─────────────────────────────────────────────


class _ApiJobs:
    """``api_jobs`` rows behind enough of PostgREST for the reaper: select, update and delete,
    filtered with ``in_``, ``eq`` and ``lt``. An update sets ``updated_at``, as ww-backend's
    trigger ``trg_api_jobs_updated_at`` does."""

    def __init__(self, rows: list[dict], *, fail: str | None = None):
        self.rows = rows
        self.fail = fail
        self.deletes: list[tuple[dict, list]] = []

    def table(self, name: str):
        assert name == "api_jobs"
        return _ApiJobsQuery(self)

    def ids(self) -> set[str]:
        return {r["id"] for r in self.rows}


class _ApiJobsQuery:
    def __init__(self, db: _ApiJobs):
        self.db, self.op, self.options, self.payload, self.filters = db, "", {}, {}, []

    def select(self, columns: str):
        self.op = "select"
        return self

    def update(self, payload: dict):
        self.op, self.payload = "update", payload
        return self

    def delete(self, **options):
        self.op, self.options = "delete", options
        return self

    def in_(self, column: str, values):
        self.filters.append(("in", column, list(values)))
        return self

    def eq(self, column: str, value):
        self.filters.append(("eq", column, value))
        return self

    def lt(self, column: str, value: str):
        self.filters.append(("lt", column, value))
        return self

    def _matches(self, row: dict) -> bool:
        for op, column, value in self.filters:
            if op == "in" and row[column] not in value:
                return False
            if op == "eq" and column == "job_data->>kind":
                if (row.get("job_data") or {}).get("kind") != value:
                    return False
            elif op == "eq" and row[column] != value:
                return False
            if op == "lt" and not datetime.fromisoformat(row[column]) < datetime.fromisoformat(value):
                return False
        return True

    def execute(self):
        if self.db.fail == self.op:
            raise RuntimeError(f"{self.op} failed")
        hits = [r for r in self.db.rows if self._matches(r)]
        if self.op == "update":
            for r in hits:
                r.update(self.payload, updated_at=_days_ago(0))
        if self.op == "delete":
            self.db.deletes.append((self.options, self.filters))
            self.db.rows = [r for r in self.db.rows if r not in hits]
            return SimpleNamespace(data=[], count=len(hits))
        return SimpleNamespace(data=hits, count=None)


def _days_ago(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def _row(job_id: str, status: str, days: float, **job_data) -> dict:
    updated = _days_ago(days)
    return {"id": job_id, "status": status, "updated_at": updated, "job_data": {"status": status, "updated_at": updated, **job_data}}


def _batch(**extra) -> dict:
    return {"dispatch": {"backend": "batch", "queued_at": _days_ago(400), "attempts": 0}, **extra}


def _every_status_rows() -> list[dict]:
    """A finished job of each status past 90 days, one just inside, and every open kind, all old."""
    return [
        _row("done-old", "completed", 91),
        _row("partial-old", "completed_with_errors", 91),
        _row("failed-old", "failed", 91),
        _row("done-new", "completed", 89),
        _row("queued-old", "queued", 400),
        _row("processing-old", "processing", 400),
        _row("batch-waiting", "queued", 400, **_batch()),
        _row("batch-leased", "processing", 400, **_batch(lease={"id": "L1"})),
        {"id": "lease-row", "status": "lock", "updated_at": _days_ago(400), "job_data": {"kind": "lock"}},
    ]


@pytest.fixture(autouse=True)
def _cleanup_hour(monkeypatch):
    """The reaper's daily delete is due: its hour is now, and this process has not run it today."""
    monkeypatch.setattr(store, "FINISHED_JOB_CLEANUP_HOUR_UTC", datetime.now(timezone.utc).hour)
    monkeypatch.setattr(store, "_cleanup_day", None)


async def test_finished_jobs_past_90_days_are_deleted_and_newer_or_open_ones_kept(monkeypatch):
    db = _ApiJobs(_every_status_rows())
    monkeypatch.setattr(store, "create_service_client", lambda: db)

    assert await store.delete_finished_jobs() == 3
    assert db.ids() == {"done-new", "queued-old", "processing-old", "batch-waiting", "batch-leased", "lease-row"}


async def test_a_finished_upload_job_is_deleted_after_7_days_and_an_open_one_kept(monkeypatch):
    db = _ApiJobs(
        [
            _row("upload-old", "completed", 8, kind="upload"),
            _row("upload-failed-old", "failed", 8, kind="upload"),
            _row("upload-new", "completed", 6, kind="upload"),
            _row("upload-open", "processing", 8, kind="upload"),
            _row("ai-old", "completed", 8, kind="ai_pipeline"),
            _row("no-kind", "completed", 8),
        ]
    )
    monkeypatch.setattr(store, "create_service_client", lambda: db)

    assert await store.delete_finished_jobs() == 2
    assert db.ids() == {"upload-new", "upload-open", "ai-old", "no-kind"}


async def test_the_deletes_sent_to_postgrest_are_exactly_the_rule(monkeypatch):
    db = _ApiJobs(_every_status_rows())
    monkeypatch.setattr(store, "create_service_client", lambda: db)

    await store.delete_finished_jobs()

    # Two statements, counted, with no rows sent back: the upload jobs, then every kind.
    [(upload_options, upload_filters), (options, filters)] = db.deletes
    assert upload_options == options == {"count": CountMethod.exact, "returning": ReturnMethod.minimal}
    for found, days in ((upload_filters, store.FINISHED_UPLOAD_RETENTION_DAYS), (filters, store.FINISHED_JOB_RETENTION_DAYS)):
        status_filter, age_filter = found[:2]
        assert status_filter == ("in", "status", ["completed", "completed_with_errors", "failed"])
        assert age_filter[:2] == ("lt", "updated_at")
        cutoff = datetime.fromisoformat(age_filter[2])
        assert abs(cutoff - (datetime.now(timezone.utc) - timedelta(days=days))) < timedelta(minutes=1)
    assert upload_filters[2:] == [("eq", "job_data->>kind", "upload")] and filters[2:] == []
    assert (store.FINISHED_UPLOAD_RETENTION_DAYS, store.FINISHED_JOB_RETENTION_DAYS) == (7, 90)


def test_the_delete_is_due_once_a_day_in_its_hour():
    hour = store.FINISHED_JOB_CLEANUP_HOUR_UTC
    at = datetime(2026, 12, 18, hour, 20, tzinfo=timezone.utc)
    assert store.cleanup_due(at, None)
    assert store.cleanup_due(at, "2026-12-17")
    assert not store.cleanup_due(at, "2026-12-18")
    assert not store.cleanup_due(at.replace(hour=(hour + 1) % 24), None)


async def test_the_reaper_sends_the_delete_once_a_day_not_on_every_run(monkeypatch):
    db = _ApiJobs([_row("done-old", "completed", 91)])
    monkeypatch.setattr(store, "create_service_client", lambda: db)

    await store.reap_stale_jobs(max_age_minutes=60)
    await store.reap_stale_jobs(max_age_minutes=60)
    assert len(db.deletes) == 2  # the one run's two statements

    monkeypatch.setattr(store, "FINISHED_JOB_CLEANUP_HOUR_UTC", (datetime.now(timezone.utc).hour + 1) % 24)
    monkeypatch.setattr(store, "_cleanup_day", None)
    await store.reap_stale_jobs(max_age_minutes=60)
    assert len(db.deletes) == 2


async def test_the_reaper_deletes_after_failing_and_keeps_what_it_just_failed(monkeypatch):
    db = _ApiJobs(
        [
            _row("stalled", "queued", 400),
            _row("done-old", "completed", 91),
            _row("batch-leased", "processing", 400, **_batch(lease={"id": "L1"})),
        ]
    )
    monkeypatch.setattr(store, "create_service_client", lambda: db)
    monkeypatch.setattr(locks, "lease_state", lambda name: "held")

    with capture_logs() as logs:
        assert await store.reap_stale_jobs(max_age_minutes=60) == 1

    # The stalled job is failed now, so its updated_at is today and it stays for 90 days.
    assert db.ids() == {"stalled", "batch-leased"}
    assert next(r for r in db.rows if r["id"] == "stalled")["status"] == "failed"
    [deleted] = [e for e in logs if e["event"] == "finished_jobs_deleted"]
    assert deleted["log_level"] == "info" and deleted["count"] == 1


async def test_a_failed_delete_is_a_warning_and_the_reaper_still_answers(monkeypatch):
    db = _ApiJobs([_row("stalled", "processing", 400), _row("done-old", "completed", 91)], fail="delete")
    monkeypatch.setattr(store, "create_service_client", lambda: db)

    with capture_logs() as logs:
        assert await store.reap_stale_jobs(max_age_minutes=60) == 1

    assert db.ids() == {"stalled", "done-old"}
    [warning] = [e for e in logs if e["event"] == "delete_finished_jobs_failed"]
    assert warning["log_level"] == "warning"


async def test_the_delete_runs_when_failing_stale_jobs_did_not(monkeypatch):
    db = _ApiJobs([_row("done-old", "completed", 91)], fail="select")
    monkeypatch.setattr(store, "create_service_client", lambda: db)

    assert await store.reap_stale_jobs(max_age_minutes=60) == 0
    assert db.ids() == set()
