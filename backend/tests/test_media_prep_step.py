# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""MediaPreparationStep: newest first, a few at a time, progress as it goes (#286), it keeps
the renditions a photo has (#641), and it records each photo's image quality (#164)."""

import asyncio
from unittest.mock import MagicMock

import pytest

import app.domain.pipeline as pipeline
from app.config import settings
from app.domain import media_registry
from app.domain.image_quality import QUALITY_VERSION, QualityReport
from app.domain.pipeline import PREP_CONCURRENCY, MediaPreparationStep, newest_first
from app.schemas.pipeline import PipelineStepResult, PipelineStepType
from app.services import media_evidence

DEP = "00000000-0000-0000-0000-0000000000d1"


class _Refused(Exception):
    code = "42501"


def _media(n: int) -> list[dict]:
    # Registered oldest first, as run_pipeline fetches them.
    return [
        {"id": f"m{i}", "deployment_id": DEP, "file_path": f"s3://ww-test-media/{i}", "timestamp": f"2026-10-08T00:{i:02d}:00+00:00"}
        for i in range(n)
    ]


def _fake_prepare(monkeypatch, refuse: set[str] = frozenset()):
    """Record the order photos start in and the most prepared at once."""
    started: list[str] = []
    state = {"in_flight": 0, "peak": 0}

    async def prepare(m, reports=None):
        started.append(m["id"])
        if m["id"] in refuse:
            raise _Refused("permission denied for table media_assets")
        if reports is not None:
            reports[m["id"]] = QualityReport("good", sharpness=50.0)
        state["in_flight"] += 1
        state["peak"] = max(state["peak"], state["in_flight"])
        await asyncio.sleep(0.001)
        state["in_flight"] -= 1
        return {"thumbnail_url": "cdn/t.jpg"}

    monkeypatch.setattr(media_registry, "prepare_media_assets_with_retry", prepare)
    return started, state


def test_newest_first_puts_undated_last_and_leaves_the_input_alone():
    media = [
        {"id": "a", "timestamp": "2026-10-01T00:00:00+00:00"},
        {"id": "u", "timestamp": None},
        {"id": "b", "timestamp": "2026-10-02T00:00:00+00:00"},
    ]
    assert [m["id"] for m in newest_first(media)] == ["b", "a", "u"]
    assert [m["id"] for m in media] == ["a", "u", "b"]


async def test_prepares_newest_first_and_a_few_at_a_time(monkeypatch):
    started, state = _fake_prepare(monkeypatch)
    media = _media(10)

    result = await MediaPreparationStep().run(media, DEP, {})

    assert started == [f"m{i}" for i in range(9, -1, -1)]
    assert state["peak"] == PREP_CONCURRENCY
    assert (result.media_processed, result.errors) == (10, 0)


async def test_reports_progress_as_it_goes(monkeypatch):
    _fake_prepare(monkeypatch)
    monkeypatch.setattr(media_registry, "_PROGRESS_EVERY", 2)
    seen: list[tuple[int, int]] = []

    async def progress(done, total):
        seen.append((done, total))

    step = MediaPreparationStep()
    step.on_progress = progress
    await step.run(_media(5), DEP, {})

    assert seen == [(2, 5), (4, 5), (5, 5)]


async def test_stops_on_a_permission_error(monkeypatch):
    # The newest photo is taken first and refused: nothing else starts.
    started, _ = _fake_prepare(monkeypatch, refuse={"m9"})

    result = await MediaPreparationStep().run(_media(10), DEP, {})

    assert started == ["m9"]
    assert result.errors == 10


async def test_photos_in_flight_finish_but_no_new_ones_start_after_a_refusal(monkeypatch):
    started, _ = _fake_prepare(monkeypatch, refuse={"m8"})

    result = await MediaPreparationStep().run(_media(10), DEP, {})

    # m9 was already running when m8 was refused; the six never started count as failed.
    assert started == ["m9", "m8"]
    assert result.errors == 1 + 8


async def test_run_pipeline_hands_each_step_its_progress_callback(monkeypatch):
    class _Query:
        def __init__(self, table):
            self.table = table

        def __getattr__(self, name):
            return self if name == "not_" else (lambda *a, **k: self)

        def execute(self):
            # Only the media read returns rows; observation reads (human verdicts) find none.
            return type("Result", (), {"data": _media(2) if self.table == "media" else []})()

    class _Step:
        on_progress = None

        def __init__(self, step_type):
            self.step_type = step_type

        async def run(self, media, deployment_id, config):
            if self.on_progress is not None:
                await self.on_progress(1, len(media))
            return PipelineStepResult(step=self.step_type, media_processed=len(media), duration_seconds=0.1)

    monkeypatch.setattr(pipeline, "create_service_client", lambda: type("Svc", (), {"table": lambda self, name: _Query(name)})())
    monkeypatch.setattr(pipeline, "get_step", _Step)
    seen: list[tuple[str, int, int]] = []

    async def progress(step, done, total):
        seen.append((step, done, total))

    await pipeline.run_pipeline(deployment_id=DEP, steps=[PipelineStepType.MEDIA_PREP], only_unannotated=False, on_progress=progress)

    assert seen == [("media_prep", 1, 2)]


async def test_auto_annotate_reports_thumbnail_progress(monkeypatch):
    from app.domain import edge_reflection
    from app.jobs import definitions

    async def run(**kwargs):
        await kwargs["on_progress"]("media_prep", 2, 4)

    async def nothing(*args, **kwargs):
        return None

    updates: list[dict] = []

    async def update_job(job_id, **fields):
        updates.append(fields)

    steps = [PipelineStepType.MEDIA_PREP, PipelineStepType.SPECIESNET]
    monkeypatch.setattr(definitions, "build_pipeline_steps", lambda: steps)
    monkeypatch.setattr(edge_reflection, "reflect_edge_deployment", nothing)
    monkeypatch.setattr(pipeline, "run_pipeline", run)
    monkeypatch.setattr(definitions, "emit_detection_notifications", nothing)
    monkeypatch.setattr(definitions, "auto_embed_deployment", nothing)
    monkeypatch.setattr(definitions, "update_job", update_job)

    await definitions.auto_annotate_deployments([DEP], job_id="job-1")

    # Half the thumbnails of the first of two steps: a quarter of the way.
    assert updates[0]["progress"] == 0.25
    assert updates[0]["message"] == "🔬 Preparing thumbnails, 2 of 4, deployment 1/1"


def _with_renditions(m: dict, preview: str | None = "cdn/p.jpg") -> dict:
    return {**m, "media_assets": {"thumbnail_url": "cdn/t.jpg", "preview_url": preview}}


async def test_keeps_the_renditions_a_photo_has_unless_the_run_is_forced(monkeypatch):
    # A results part's ingest runs the step on photos whose upload made both renditions (#641).
    started, _state = _fake_prepare(monkeypatch)
    m0, m1, m2, m3 = _media(4)
    media = [_with_renditions(m0), _with_renditions(m1, preview=None), m2, {**m3, "media_assets": []}]

    result = await MediaPreparationStep().run(media, DEP, {})

    assert started == ["m3", "m2", "m1"]  # m1 has no preview yet
    assert (result.media_processed, result.errors, result.counts) == (3, 0, {"skipped_existing": 1})

    started.clear()
    result = await MediaPreparationStep().run(media, DEP, {"force": True})

    assert started == ["m3", "m2", "m1", "m0"]
    assert (result.media_processed, result.counts) == (4, {})


def test_the_pipeline_reads_the_renditions_only_for_media_prep(monkeypatch):
    svc = MagicMock()
    monkeypatch.setattr(pipeline, "read_all", lambda build: (build(), [])[1])

    pipeline.fetch_pipeline_media(svc, DEP, [PipelineStepType.MEDIA_PREP, PipelineStepType.SPECIESNET], force=True)
    assert "media_assets(thumbnail_url, preview_url)" in svc.table.return_value.select.call_args.args[0]

    pipeline.fetch_pipeline_media(svc, DEP, [PipelineStepType.SPECIESNET], force=True)
    assert "media_assets" not in svc.table.return_value.select.call_args.args[0]


# ── Image quality (#164) ─────────────────────────────────────────────

OTHER = "00000000-0000-0000-0000-0000000000d2"


def _quality(monkeypatch, have: frozenset = frozenset(), table: bool = True, write_error: Exception | None = None):
    """Flag on and media_evidence faked; returns the rows written and the photos measured from their originals."""
    monkeypatch.setattr(settings, "FF_IMAGE_QUALITY_ENABLED", True)
    monkeypatch.setattr(pipeline, "create_service_client", lambda: object())
    monkeypatch.setattr(media_evidence, "table_available", lambda svc: table)
    monkeypatch.setattr(media_evidence, "media_with_signal", lambda svc, ids, signal, source=None: {i for i in ids if i in have})
    written: list[dict] = []
    measured: list[str] = []

    def write(svc, rows, deployment_id=None):
        if write_error is not None:
            raise write_error
        written.extend(rows)
        return len(rows)

    async def measure(m):
        measured.append(m["id"])
        return {"m1": QualityReport("dark", sharpness=3.0), "m4": QualityReport("corrupted")}.get(m["id"])

    monkeypatch.setattr(media_evidence, "write_signals", write)
    monkeypatch.setattr(media_registry, "measure_quality", measure)
    return written, measured


def _signals(rows: list[dict]) -> dict[str, dict]:
    return {f"{r['media_id']}:{r['signal']}": r for r in rows}


async def test_records_the_quality_of_each_photo_it_prepares_or_keeps_without_a_row(monkeypatch):
    _fake_prepare(monkeypatch)
    written, measured = _quality(monkeypatch, have=frozenset({"m0"}))
    m0, m1, m2, m3, m4, m5 = _media(6)
    media = [_with_renditions(m0), _with_renditions(m1), m2, {**m3, "deployment_id": OTHER}, _with_renditions(m4), _with_renditions(m5)]

    result = await MediaPreparationStep().run(media, f"{DEP},{OTHER}", {})

    # m0 has a row; m5's original does not resolve; m2 and m3 are measured while prepared.
    assert sorted(measured) == ["m1", "m4", "m5"]
    rows = _signals(written)
    assert sorted(rows) == [
        "m1:quality_class",
        "m1:quality_sharpness",
        "m2:quality_class",
        "m2:quality_sharpness",
        "m3:quality_class",
        "m3:quality_sharpness",
        "m4:quality_class",  # corrupted: no sharpness
    ]
    assert (rows["m1:quality_class"]["value_text"], rows["m1:quality_sharpness"]["value"]) == ("dark", 3.0)
    assert rows["m4:quality_class"]["value_text"] == "corrupted"
    assert {(r["source"], r["source_version"]) for r in written} == {("quality", QUALITY_VERSION)}
    assert rows["m3:quality_class"]["deployment_id"] == OTHER and rows["m2:quality_class"]["deployment_id"] == DEP
    assert (result.media_processed, result.errors) == (2, 0)


async def test_a_forced_run_measures_every_photo_while_it_prepares_it(monkeypatch):
    _fake_prepare(monkeypatch)
    written, measured = _quality(monkeypatch, have=frozenset({"m0"}))

    await MediaPreparationStep().run([_with_renditions(m) for m in _media(3)], DEP, {"force": True})

    assert measured == []
    assert sorted({r["media_id"] for r in written}) == ["m0", "m1", "m2"]


async def test_writes_nothing_with_the_flag_off(monkeypatch):
    seen: list = []

    async def prepare(m, reports=None):
        seen.append(reports)
        return {"thumbnail_url": "cdn/t.jpg"}

    def no_client():
        raise AssertionError("no media_evidence access with the flag off")

    monkeypatch.setattr(settings, "FF_IMAGE_QUALITY_ENABLED", False)
    monkeypatch.setattr(media_registry, "prepare_media_assets_with_retry", prepare)
    monkeypatch.setattr(pipeline, "create_service_client", no_client)

    result = await MediaPreparationStep().run(_media(2) + [_with_renditions(_media(3)[2])], DEP, {})

    assert seen == [None, None] and result.errors == 0


@pytest.mark.parametrize("table, write_error", [(False, None), (True, RuntimeError("Server disconnected"))])
async def test_a_missing_table_or_a_failed_write_leaves_the_step_alone(monkeypatch, table, write_error):
    _fake_prepare(monkeypatch)
    written, measured = _quality(monkeypatch, table=table, write_error=write_error)
    m0, m1 = _media(2)

    result = await MediaPreparationStep().run([_with_renditions(m0), m1], DEP, {})

    assert written == [] and measured == ([] if not table else ["m0"])
    assert (result.media_processed, result.errors) == (1, 0)
