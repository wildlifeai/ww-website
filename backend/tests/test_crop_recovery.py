# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Localisation recovery (#165): ``crop_method``, the photos to classify, and their species rows.

The rows the embed lease's labels write are the same as these in-process ones: the parity test
is with the other cluster parity tests, in ``test_batch_inference.py``.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.domain import batch_lease, crop_recovery
from app.domain.crop_recovery import crop_method_of, recovered_media_ids
from app.domain.pipeline import AnimalCropStep
from app.services import bioclip_service, media_evidence
from app.services.bioclip_service import BIOCLIP_VERSION, CropPrediction
from tests.fake_postgrest import FakeDB

DEP = "d0000000-0000-4000-8000-000000000165"
SN = "speciesnet-v4.0.1a"
GEM = "gemini-3.1-flash-lite"
BOX = {"bbox_x": 0.1, "bbox_y": 0.2, "bbox_w": 0.3, "bbox_h": 0.4}
NO_BOX = {"bbox_x": None, "bbox_y": None, "bbox_w": None, "bbox_h": None}


@pytest.fixture(autouse=True)
def _probe():
    media_evidence.reset_probe()
    yield
    media_evidence.reset_probe()


def _ai(oid: str, media_id: str, version: str, box: bool = True) -> dict:
    return {
        "id": oid,
        "media_id": media_id,
        "deployment_id": DEP,
        "source_type": "ai",
        "observation_type": "animal",
        "source_model_version": version,
        "review_status": "ai_reviewed",
        "deleted_at": None,
        **(BOX if box else NO_BOX),
    }


def _consensus(media_id: str, verdict: str = "animal") -> dict:
    return {
        "id": f"c-{media_id}",
        "media_id": media_id,
        "deployment_id": DEP,
        "source_type": "consensus",
        "observation_type": verdict,
        "review_status": "ai_reviewed",
        "deleted_at": None,
    }


def _method(media_id: str, method: str, version: str = "animal-crop-v1", at: str = "2026-12-06T01:00:00+00:00") -> dict:
    return {
        "id": f"e-{media_id}-{version}",
        "media_id": media_id,
        "deployment_id": DEP,
        "signal": "crop_method",
        "value": None,
        "value_text": method,
        "source": "crop",
        "source_version": version,
        "computed_at": at,
        "run_id": None,
    }


# ── crop_method ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "rows, motion, method",
    [
        ([_ai("1", "m", SN), _ai("2", "m", GEM)], False, "detector"),
        ([_ai("1", "m", GEM)], True, "vlm_bbox"),
        ([_ai("1", "m", GEM, box=False)], True, "motion_roi"),
        ([], True, "motion_roi"),
        ([], False, None),
        # A classifier's row with a box (the per-crop path) is not a detector's.
        ([_ai("1", "m", BIOCLIP_VERSION), _ai("2", "m", GEM)], False, "vlm_bbox"),
    ],
)
def test_the_method_is_the_detector_then_gemini_then_the_motion_roi(rows, motion, method):
    assert crop_method_of(rows, motion) == method


@pytest.mark.parametrize("motion_on", [True, False])
async def test_the_crop_step_records_how_each_cropped_photo_was_localised(monkeypatch, motion_on):
    db = FakeDB(
        {
            "observations": [_ai("o1", "m1", SN), _ai("o2", "m1", GEM), _ai("o3", "m2", GEM), _ai("o4", "m3", GEM, box=False)],
            "media_evidence": [],
        }
    )
    monkeypatch.setattr("app.domain.pipeline.create_service_client", db.client)
    monkeypatch.setattr(
        "app.domain.media_registry.generate_observation_crops", AsyncMock(side_effect=lambda mid: "u" if mid in ("m1", "m2") else None)
    )
    motion = AsyncMock(return_value=["m3"])
    monkeypatch.setattr("app.domain.media_registry.generate_motion_roi_crops", motion)
    monkeypatch.setattr(settings, "FF_MOTION_ROI_FALLBACK_ENABLED", motion_on)
    media = [{"id": m, "deployment_id": DEP} for m in ("m1", "m2", "m3", "m4")]

    await AnimalCropStep().run(media, DEP, {})
    await AnimalCropStep().run(media, DEP, {})  # a second run replaces each photo's row

    expected = {"m1": "detector", "m2": "vlm_bbox", **({"m3": "motion_roi"} if motion_on else {})}
    rows = db.rows("media_evidence")
    assert {r["media_id"]: r["value_text"] for r in rows} == expected
    assert len(rows) == len(expected)
    assert {(r["source"], r["source_version"]) for r in rows} == {("crop", "animal-crop-v1")}
    assert motion.await_count == (2 if motion_on else 0)


async def test_the_crop_step_never_fails_on_the_signal(monkeypatch):
    def broken():
        raise RuntimeError("no database")

    monkeypatch.setattr("app.domain.pipeline.create_service_client", broken)
    monkeypatch.setattr("app.domain.media_registry.generate_observation_crops", AsyncMock(return_value="u"))
    result = await AnimalCropStep().run([{"id": "m1", "deployment_id": DEP}], DEP, {})
    assert result.errors == 0


# ── the photos to classify ───────────────────────────────────────────


def test_only_recovered_photos_the_consensus_calls_animal_are_classified():
    db = FakeDB(
        {
            "media_evidence": [
                _method("m1", "detector"),
                _method("m2", "vlm_bbox"),
                _method("m3", "motion_roi"),
                _method("m4", "vlm_bbox"),
                # The latest row wins.
                _method("m5", "detector", "v1", "2026-12-06T01:00:00+00:00"),
                _method("m5", "vlm_bbox", "v2", "2026-12-06T02:00:00+00:00"),
                _method("m6", "vlm_bbox", "v1", "2026-12-06T01:00:00+00:00"),
                _method("m6", "detector", "v2", "2026-12-06T02:00:00+00:00"),
                _method("m7", "vlm_bbox"),
            ],
            "observations": [
                *(_consensus(m) for m in ("m1", "m2", "m3", "m5", "m6")),
                _consensus("m4", "blank"),
                {**_consensus("m7"), "deleted_at": "2026-12-06T03:00:00+00:00"},
            ],
        }
    )
    assert recovered_media_ids(db.client(), DEP) == {"m2", "m3", "m5"}


# ── the species rows, in process ─────────────────────────────────────


class FakeBioCLIP:
    async def predict(self, image_paths, labels=None, rank="species", keys=None):
        out = []
        for path in image_paths:
            h = hashlib.sha256(Path(path).read_bytes()).hexdigest()
            out.append(CropPrediction(path, f"bioclip {h[:6]}", f"common {h[:6]}", 0.9, rank))
        return out


def _recovery_db() -> FakeDB:
    """m2 (Gemini's box) and m3 (motion ROI) to classify, m2 with an earlier BioCLIP row; m8 a
    person has ruled on; m1 the detector boxed."""
    photos = ("m1", "m2", "m3", "m8")
    return FakeDB(
        {
            "media": [{"id": m, "deployment_id": DEP, "deleted_at": None} for m in photos],
            "media_assets": [{"media_id": m, "animal_crop_url": f"crop-{m}"} for m in photos],
            "media_evidence": [_method("m1", "detector"), _method("m2", "vlm_bbox"), _method("m3", "motion_roi"), _method("m8", "vlm_bbox")],
            "observations": [
                *(_consensus(m) for m in photos),
                {**_ai("old", "m2", BIOCLIP_VERSION, box=False), "scientific_name": "stale"},
                {**_ai("h8", "m8", GEM), "source_type": "human", "review_status": "human_reviewed"},
            ],
        }
    )


@pytest.fixture
def in_process(monkeypatch):
    db = _recovery_db()
    monkeypatch.setattr("app.services.supabase_client.create_service_client", db.client)
    monkeypatch.setattr(settings, "FF_BIOCLIP_ENABLED", True)
    monkeypatch.setattr(settings, "FF_LABEL_CHECKS_ENABLED", False)
    monkeypatch.setattr(settings, "BIOCLIP_MIN_SCORE", 0.0)
    monkeypatch.setattr(bioclip_service, "_service", FakeBioCLIP())

    async def resolve_media(path, size="full", media=None):
        return path.encode() * 8, "image/jpeg"

    monkeypatch.setattr("app.domain.media_resolver.resolve_media", resolve_media)
    return db


def _species(db: FakeDB) -> list[dict]:
    return sorted((r for r in db.rows("observations") if r.get("source_model_version") == BIOCLIP_VERSION), key=lambda r: r["media_id"])


async def test_each_recovered_photo_gets_one_species_row_and_a_rerun_replaces_it(in_process):
    assert await crop_recovery.classify_recovered_crops(DEP) == 2
    assert await crop_recovery.classify_recovered_crops(DEP) == 2

    rows = _species(in_process)
    assert [r["media_id"] for r in rows] == ["m2", "m3"]
    assert all(r["scientific_name"].startswith("bioclip ") for r in rows)  # the stale row is gone
    assert all(r.get("bbox_x") is None for r in rows)  # no box: the crop's box is Gemini's row's, or none
    assert {r["source_type"] for r in rows} == {"ai"}


async def test_nothing_is_classified_with_bioclip_off(in_process, monkeypatch):
    monkeypatch.setattr(settings, "FF_BIOCLIP_ENABLED", False)
    assert await crop_recovery.classify_recovered_crops(DEP) == 0
    assert [r["scientific_name"] for r in _species(in_process)] == ["stale"]


async def test_a_failure_is_logged_and_never_raised(monkeypatch):
    monkeypatch.setattr(crop_recovery, "classify_recovered_crops", AsyncMock(side_effect=RuntimeError("boom")))
    await crop_recovery.recover_species(DEP)


# ── the embed lease ──────────────────────────────────────────────────


async def test_the_grouping_after_an_annotate_job_marks_the_recovered_crops_for_bioclip(in_process, monkeypatch):
    monkeypatch.setattr(batch_lease, "create_service_client", in_process.client)

    work = await batch_lease._embed_work({"name": "embed_deployments_job", "args": [[DEP]]})
    assert work["models"] == {"dinov3": settings.EMBEDDING_DEFAULT_MODEL, "bioclip": True}
    assert work["config"] == {"bioclip_rank": settings.BIOCLIP_RANK, "bioclip_labels": None}
    assert {s["id"] for s in work["sources"] if s.get("classify")} == {"m2", "m3", "m8"}
    items = await batch_lease._items("L1", "embed", work["sources"])
    assert {i["media_id"]: bool(i.get("classify")) for i in items} == {"m1": False, "m2": True, "m3": True, "m8": True}

    # A person's Wildlife Brain run classifies nothing, nor does a grouping with BioCLIP off.
    brain = await batch_lease._embed_work({"name": "embed_deployment_job", "args": [DEP, None]})
    monkeypatch.setattr(settings, "FF_BIOCLIP_ENABLED", False)
    off = await batch_lease._embed_work({"name": "embed_deployments_job", "args": [[DEP]]})
    for other in (brain, off):
        assert other["models"] == {"dinov3": settings.EMBEDDING_DEFAULT_MODEL} and other["config"] == {}
        assert not any(s.get("classify") for s in other["sources"])


# ── where it runs ────────────────────────────────────────────────────


async def test_the_embed_job_classifies_each_deployment_before_embedding_it(monkeypatch):
    from app.domain import wildlife_brain
    from app.jobs import definitions

    calls: list[str] = []

    async def recover(dep):
        calls.append(f"recover {dep}")

    async def embed(dep, model_name=None):
        calls.append(f"embed {dep}")
        return {"image_count": 1, "clusters": 1}

    monkeypatch.setattr(crop_recovery, "recover_species", recover)
    monkeypatch.setattr(wildlife_brain, "embed_and_cluster_deployment", embed)
    monkeypatch.setattr(definitions, "update_job", AsyncMock())
    await definitions.embed_deployments_job("j1", ["d1", "d2"])
    assert calls == ["recover d1", "embed d1", "recover d2", "embed d2"]


@pytest.mark.parametrize("with_bioclip", [True, False])
async def test_an_in_process_run_classifies_after_the_pipeline_and_before_the_embedding(monkeypatch, with_bioclip):
    from app.domain import edge_reflection, pipeline
    from app.jobs import definitions

    calls: list[str] = []

    async def note(name, *args, **kwargs):
        calls.append(name)

    steps = [pipeline.PipelineStepType.SPECIESNET] + ([pipeline.PipelineStepType.BIOCLIP] if with_bioclip else [])
    monkeypatch.setattr(definitions, "build_pipeline_steps", lambda: steps)
    monkeypatch.setattr(edge_reflection, "reflect_edge_deployment", AsyncMock(return_value=0))
    monkeypatch.setattr(pipeline, "run_pipeline", lambda **kw: note("pipeline"))
    monkeypatch.setattr(definitions, "emit_detection_notifications", lambda *a: note("notify"))
    monkeypatch.setattr(crop_recovery, "recover_species", lambda *a: note("recover"))
    monkeypatch.setattr(definitions, "auto_embed_deployment", lambda *a, **k: note("embed"))

    await definitions.auto_annotate_deployments(["44444444-4444-4444-4444-444444444444"])
    assert calls == ["pipeline", "notify", *(["recover"] if with_bioclip else []), "embed"]
