# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The Gemini follow-up (#721): one part a call, parking on a held deployment, the tick, the message.

The whole path, from a part stopped at the deadline to the follow-up's verdicts, is in
``test_batch_inference.py`` (``test_photos_the_deadline_left_unasked_are_asked_by_a_follow_up_after_the_finalise``).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.domain import gemini_followup as domain
from app.domain.pipeline import deployment_lock_name
from app.jobs import gemini_followup
from app.schemas.job import JobStatus
from app.schemas.pipeline import PipelineStepResult, PipelineStepType
from app.services import locks, object_store
from app.services.locks import LockBusy, exclusive

DEP = "d0000000-0000-4000-8000-0000000000aa"
JOB = "f0000000-0000-4000-8000-000000000000"
OTHER = "f0000000-0000-4000-8000-0000000000bb"
GEMINI_RUN = {"steps": ["gemini_presence", "speciesnet", "evidence_fusion"]}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(locks, "_lease_client", lambda: None)
    monkeypatch.setattr(settings, "OBJECT_STORE_BACKEND", "local")
    monkeypatch.setattr(settings, "LOCAL_OBJECT_STORE_DIR", str(tmp_path / "objects"))


@pytest.fixture
def job(monkeypatch):
    """The job's row (processing), its updates and the queue of its calls."""
    env = SimpleNamespace(status=JobStatus.PROCESSING, updates=AsyncMock(), queued=AsyncMock(), missing=[])
    monkeypatch.setattr(gemini_followup, "get_job", AsyncMock(side_effect=lambda job_id: SimpleNamespace(status=env.status)))
    monkeypatch.setattr(gemini_followup, "update_job", env.updates)
    monkeypatch.setattr("app.jobs.dispatch.enqueue_job", env.queued)
    monkeypatch.setattr(domain, "missing", lambda deployment_id, media_ids, model: list(env.missing))
    return env


@pytest.fixture
def answers(monkeypatch, job):
    """``ask_again`` answers from ``answers.next`` (an ``Asked`` or an exception) and records the photos asked."""
    env = SimpleNamespace(next=[], asked=[])

    async def ask_again(job_id, deployment_id, media_ids, steps, confidence_threshold, config):
        env.asked.append(list(media_ids))
        answer = env.next.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(domain, "ask_again", ask_again)
    return env


def _final(job) -> dict:
    return job.updates.await_args_list[-1].kwargs


async def _plan(parts, pipeline=None) -> None:
    await domain.write_plan(JOB, DEP, parts, pipeline)


# ── one part a call ──────────────────────────────────────────────────


async def test_each_call_asks_one_part_and_queues_the_next(job, answers):
    await _plan([["m1", "m2"], ["m3"]])
    answers.next = [domain.Asked(answered=2)]
    await gemini_followup.gemini_followup_job(JOB)

    assert answers.asked == [["m1", "m2"]]
    job.queued.assert_awaited_once_with("gemini_followup_job", JOB)
    assert await domain.read_progress(JOB, 2) == [{"answered": 2, "done": True}, None]

    answers.next = [domain.Asked(answered=1)]
    await gemini_followup.gemini_followup_job(JOB)  # the last part: the job finishes in the same call
    assert answers.asked[-1] == ["m3"] and job.queued.await_count == 1
    final = _final(job)
    assert final["status"] == JobStatus.COMPLETED and final["result"] == {"answered": 3, "missing": []}
    assert final["message"] == "Gemini answered 3 photo(s), and every photo has its verdict"


async def test_a_part_the_deadline_cut_short_again_is_taken_once_more_while_calls_answer_some(job, answers):
    await _plan([["m1", "m2"]])
    answers.next = [domain.Asked(answered=1, unasked=1)]
    await gemini_followup.gemini_followup_job(JOB)
    assert await domain.read_progress(JOB, 1) == [{"answered": 1, "done": False}]
    job.queued.assert_awaited_once()

    answers.next = [domain.Asked(answered=0, unasked=1)]  # nothing answered: no progress, the part is done with
    job.missing = ["m2"]
    await gemini_followup.gemini_followup_job(JOB)
    assert answers.asked == [["m1", "m2"], ["m1", "m2"]] and job.queued.await_count == 1
    final = _final(job)
    assert final["status"] == JobStatus.COMPLETED_WITH_ERRORS and final["result"] == {"answered": 1, "missing": ["m2"]}
    assert final["message"] == "Gemini answered 1 photo(s); 1 still without a verdict"


async def test_a_job_already_finished_or_without_a_plan_is_not_continued(job, answers):
    job.status = JobStatus.FAILED  # the reaper failed it while its call waited
    await _plan([["m1"]])
    await gemini_followup.gemini_followup_job(JOB)
    assert answers.asked == [] and job.updates.await_count == 0

    job.status = JobStatus.PROCESSING
    await gemini_followup.gemini_followup_job(OTHER)  # no plan
    assert _final(job)["status"] == JobStatus.FAILED and answers.asked == []


async def test_a_call_sent_twice_does_its_part_once(job, answers):
    """A holder and the tick can both send a parked call: the second finds the job's lock held and returns."""
    await _plan([["m1"]])
    async with exclusive(f"gemini-followup:{JOB}"):
        await gemini_followup.gemini_followup_job(JOB)
    assert answers.asked == [] and job.queued.await_count == 0


async def test_an_error_fails_the_job_and_so_does_a_call_that_cannot_be_queued(job, answers):
    await _plan([["m1"], ["m2"]])
    answers.next = [RuntimeError("Gemini key revoked")]
    await gemini_followup.gemini_followup_job(JOB)
    assert _final(job)["status"] == JobStatus.FAILED and _final(job)["error"] == "Gemini key revoked"

    answers.next = [domain.Asked(answered=1)]
    job.queued.side_effect = RuntimeError("invoke refused")
    await gemini_followup.gemini_followup_job(JOB)
    assert _final(job)["status"] == JobStatus.FAILED and "could not be queued" in _final(job)["error"]


# ── parking ──────────────────────────────────────────────────────────


@pytest.fixture
def steps_seen(monkeypatch):
    """The steps ask_again runs, each answering as the test sets; the database is in memory."""
    from tests.fake_postgrest import FakeDB

    seen: list[PipelineStepType] = []
    answered = {"n": 1}
    db = FakeDB({"media": [{"id": "m1", "deployment_id": DEP}, {"id": "m2", "deployment_id": DEP}], "observations": []})

    class Step:
        def __init__(self, step_type):
            self.step_type = step_type

        async def run(self, media, deployment_id, config):
            seen.append(self.step_type)
            assert config["force"] is False
            if self.step_type == PipelineStepType.GEMINI_PRESENCE:
                return PipelineStepResult(step=self.step_type, observations_created=answered["n"], counts={"photos_unasked": 0})
            return PipelineStepResult(step=self.step_type)

    monkeypatch.setattr("app.domain.pipeline.get_step", Step)
    monkeypatch.setattr("app.domain.pipeline.create_service_client", lambda: db)
    monkeypatch.setattr(domain, "create_service_client", lambda: db)
    return SimpleNamespace(seen=seen, answered=answered, db=db)


async def test_a_call_that_finds_the_deployment_held_parks_and_the_run_holding_it_sends_it_when_it_lets_go(job, steps_seen):
    from app.domain.pipeline import run_pipeline

    await _plan([["m1", "m2"]], GEMINI_RUN)

    async def while_held() -> None:
        await gemini_followup.gemini_followup_job(JOB)  # the run below holds the deployment

    # Any run of the pipeline holds the deployment: here one with nothing to do.
    await run_pipeline(DEP, [PipelineStepType.SPECIESNET], media_ids=["gone"], on_start=while_held, wait=False)

    assert steps_seen.seen == []  # it never waited
    assert "Waiting for another run on the deployment" in job.updates.await_args_list[-1].kwargs["message"]
    job.queued.assert_awaited_once_with("gemini_followup_job", JOB)  # sent by the run as it let go
    assert not await domain.is_parked(JOB, DEP)

    await gemini_followup.gemini_followup_job(JOB)  # the call the run sent
    assert steps_seen.seen == [PipelineStepType.GEMINI_PRESENCE, PipelineStepType.EVIDENCE_FUSION]
    assert _final(job)["status"] == JobStatus.COMPLETED


async def test_a_holder_that_lets_go_before_the_second_look_leaves_the_lock_free_for_it(job, steps_seen, monkeypatch):
    """Parked while nothing holds the lock any more: the second look runs the part, so it is never stranded."""
    await _plan([["m1"]], GEMINI_RUN)
    real = domain.ask_again
    looks = []

    async def first_busy(*args):
        looks.append(await domain.is_parked(JOB, DEP))
        if len(looks) == 1:
            raise LockBusy(deployment_lock_name(DEP))  # held at the first look, let go before the second
        return await real(*args)

    monkeypatch.setattr(domain, "ask_again", first_busy)
    await gemini_followup.gemini_followup_job(JOB)

    assert looks == [False, True]  # recorded as parked before the second look
    assert steps_seen.seen and not await domain.is_parked(JOB, DEP)  # it ran, and took its record away
    assert _final(job)["status"] == JobStatus.COMPLETED and job.queued.await_count == 0


async def test_a_follow_up_call_that_lets_the_deployment_go_sends_the_one_parked_longest(job, steps_seen):
    await domain.park(OTHER, DEP)
    await domain.park("f0000000-0000-4000-8000-0000000000cc", DEP)
    await _plan([["m1"]], GEMINI_RUN)
    await gemini_followup.gemini_followup_job(JOB)

    job.queued.assert_awaited_once_with("gemini_followup_job", OTHER)  # one, the first parked
    assert not await domain.is_parked(OTHER, DEP) and await domain.is_parked("f0000000-0000-4000-8000-0000000000cc", DEP)


async def test_the_tick_sends_a_parked_call_once_no_run_holds_the_deployment(job):
    """A holder stopped at the Timeout lets go without sending: the tick does, so no call is stranded."""
    jd = {"kind": "gemini_followup", "deployment_ids": [DEP]}
    await domain.park(JOB, DEP)
    async with exclusive(deployment_lock_name(DEP)):
        assert await gemini_followup.reap_decision(JOB, jd) == "keep"  # still held: kept, not sent
    job.queued.assert_not_awaited()

    assert await gemini_followup.reap_decision(JOB, jd) == "keep"
    job.queued.assert_awaited_once_with("gemini_followup_job", JOB)
    assert not await domain.is_parked(JOB, DEP)


async def test_a_queued_call_is_kept_while_its_event_may_still_wait_for_an_instance(job):
    """An event waited 6,141 s for a ``cpu`` instance on dev: the 60-minute rule would fail its job first."""
    from datetime import datetime, timedelta, timezone

    from app.jobs.ingest import event_over_after

    jd = {"kind": "gemini_followup", "deployment_ids": [DEP]}
    ago = lambda seconds: (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()  # noqa: E731
    assert await gemini_followup.reap_decision(JOB, jd, ago(2 * 3600)) == "keep"
    over = event_over_after().total_seconds()
    assert await gemini_followup.reap_decision(JOB, jd, ago(over + 60)) is None  # run or dropped: the 60-minute rule
    assert await gemini_followup.reap_decision(JOB, jd, "") is None
    job.queued.assert_not_awaited()


async def test_a_parked_call_that_cannot_be_sent_stays_parked_for_the_tick(job):
    await domain.park(JOB, DEP)
    job.queued.side_effect = RuntimeError("invoke refused")
    assert await domain.send_parked(DEP) is None  # never raises into the run that let go
    assert await domain.is_parked(JOB, DEP)


async def test_the_reaper_keeps_a_parked_follow_up_however_old(job, monkeypatch):
    from app.jobs import store

    await domain.park(JOB, DEP)
    days_ago = {"kind": "gemini_followup", "deployment_ids": [DEP], "status": "processing", "updated_at": "2026-12-01T00:00:00+00:00"}
    rows = [{"id": JOB, "status": "processing", "job_data": dict(days_ago)}, {"id": OTHER, "status": "processing", "job_data": dict(days_ago)}]
    written = []
    monkeypatch.setattr(store, "create_service_client", lambda: _Rows(rows, written))
    monkeypatch.setattr(store, "delete_finished_jobs", AsyncMock(return_value=0))

    assert await store.reap_stale_jobs() == 1  # OTHER, not parked and its event long over
    assert [w["status"] for w in written] == ["failed"]
    job.queued.assert_awaited_once_with("gemini_followup_job", JOB)  # sent: no run holds the deployment


class _Rows:
    """``api_jobs`` for the reaper: the rows it reads, and the updates it writes."""

    def __init__(self, rows, written):
        self.rows, self.written = rows, written

    def table(self, name):
        return self

    def select(self, *a, **k):
        return self

    def in_(self, *a, **k):
        return self

    def update(self, body):
        self.written.append(body)
        return self

    def eq(self, *a, **k):
        return self

    def execute(self):
        return SimpleNamespace(data=self.rows)


# ── what ask_again runs ──────────────────────────────────────────────


async def test_evidence_fusion_runs_again_only_once_a_verdict_came_in(steps_seen):
    run = [PipelineStepType.GEMINI_PRESENCE, PipelineStepType.SPECIESNET, PipelineStepType.EVIDENCE_FUSION]
    assert await domain.ask_again(JOB, DEP, ["m1", "m2"], run, 0.3, {}) == domain.Asked(answered=1)
    assert steps_seen.seen == [PipelineStepType.GEMINI_PRESENCE, PipelineStepType.EVIDENCE_FUSION]

    steps_seen.seen.clear()
    steps_seen.answered["n"] = 0
    await domain.ask_again(JOB, DEP, ["m1", "m2"], run, 0.3, {})
    assert steps_seen.seen == [PipelineStepType.GEMINI_PRESENCE]  # nothing new to weigh

    steps_seen.seen.clear()
    assert await domain.ask_again(JOB, DEP, ["m1"], [PipelineStepType.SPECIESNET], 0.3, {}) == domain.Asked()
    assert steps_seen.seen == []  # a run without Gemini leaves nothing to ask


def test_missing_names_the_photos_still_without_a_verdict_but_not_a_persons_or_a_gone_one(monkeypatch):
    from tests.fake_postgrest import FakeDB

    media = [{"id": m, "deployment_id": DEP} for m in ("m1", "m2", "m3")]  # m4 was deleted
    rows = [
        {"id": "o1", "deployment_id": DEP, "media_id": "m1", "source_model_version": "gemini-x", "source_type": "ai"},
        {"id": "o2", "deployment_id": DEP, "media_id": "m3", "source_type": "human", "review_status": "human_reviewed"},
    ]
    monkeypatch.setattr(domain, "create_service_client", lambda: FakeDB({"media": media, "observations": rows}))
    assert domain.missing(DEP, ["m1", "m2", "m3", "m4"], "gemini-x") == ["m2"]


async def test_a_follow_up_that_cannot_be_queued_never_fails_the_finalise(monkeypatch):
    from app.jobs import ingest

    monkeypatch.setattr(ingest.object_store, "list_keys", AsyncMock(side_effect=RuntimeError("S3 unreachable")))
    assert await ingest._queue_gemini_followups("lease", JOB, {"kind": "annotate"}, None) == ""


async def test_the_plan_and_the_records_live_under_the_results_folder():
    await _plan([["m1"]])
    await domain.park(JOB, DEP)
    keys = await object_store.list_keys(domain.FOLLOWUP_PREFIX)
    assert sorted(keys) == sorted([domain.parked_key(DEP, JOB), domain.plan_key(JOB)])
    assert all(k.startswith(object_store.RESULTS_PREFIX) for k in keys)
