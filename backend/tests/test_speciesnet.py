# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the SpeciesNet parsing + observation-mapping (pure logic).

Exercises the SpeciesNet output parser, taxonomy-string parsing, and the
domain mapping to CamtrapDP observation rows — all without the heavy
``speciesnet`` package, a GPU, or a database.
"""

from app.domain.pipeline import (
    DetectionCutoffs,
    build_crop_classification_observation,
    build_speciesnet_observations,
    rollup_taxon,
    run_pipeline,
)
from app.jobs.definitions import _is_uuid
from app.services.bioclip_service import CropPrediction
from app.services.speciesnet_service import (
    Detection,
    ImagePrediction,
    category_to_observation_type,
    parse_prediction_string,
    parse_speciesnet_output,
    parse_taxonomy,
)

_KIWI = "12345678-1234-1234-1234-1234567890ab;mammalia;apterygiformes;apterygidae;apteryx;mantelli;north island brown kiwi"

_RAW = {
    "predictions": [
        {
            "filepath": "/tmp/a.jpg",
            "detections": [
                {
                    "category": "1",
                    "label": "animal",
                    "conf": 0.93,
                    "bbox": [0.1, 0.2, 0.3, 0.4],
                    "processed_classification": {"class": _KIWI, "score": 0.87, "source": "classifier"},
                },
                {"category": "1", "label": "animal", "conf": 0.10, "bbox": [0.5, 0.5, 0.1, 0.1]},
            ],
        },
        {
            "filepath": "/tmp/blank.jpg",
            "detections": [],
        },
    ]
}


def test_category_to_observation_type():
    assert category_to_observation_type("1") == "animal"
    assert category_to_observation_type("2") == "human"
    assert category_to_observation_type("3") == "vehicle"
    assert category_to_observation_type("banana") == "unknown"


def test_parse_prediction_string_extracts_scientific_and_common():
    sci, common = parse_prediction_string(
        "12345678-1234-1234-1234-1234567890ab;mammalia;apterygiformes;apterygidae;apteryx;mantelli;north island brown kiwi"
    )
    assert sci == "Apteryx mantelli"
    assert common == "north island brown kiwi"


def test_parse_prediction_string_empty():
    assert parse_prediction_string("") == (None, None)
    assert parse_prediction_string(None) == (None, None)


def test_parse_prediction_string_drops_no_cv_result_sentinel():
    """SpeciesNet's 'no cv result' (unclassifiable detection) must not surface as a species
    name (was showing 'No cv result no cv result')."""
    uuid = "12345678-1234-1234-1234-123456789abc"
    assert parse_prediction_string(f"{uuid};no cv result") == (None, None)
    assert parse_prediction_string(f"{uuid};no cv result;no cv result") == (None, None)
    # A real classification alongside is unaffected.
    sci, common = parse_prediction_string(f"{uuid};aves;;;apteryx;mantelli;north island brown kiwi")
    assert sci == "Apteryx mantelli"


def test_parse_speciesnet_output_shapes():
    preds = parse_speciesnet_output(_RAW)
    assert len(preds) == 2
    a, blank = preds
    assert a.filepath == "/tmp/a.jpg"
    assert len(a.detections) == 2
    assert a.detections[0].observation_type == "animal"
    assert a.detections[0].bbox == (0.1, 0.2, 0.3, 0.4)
    assert a.scientific_name == "Apteryx mantelli"
    assert a.classification_score == 0.87
    assert not a.is_blank
    assert blank.is_blank


# Labels captured from a real speciesnet 5.0.6 run of the pinned v4.0.1a model on a
# grey heron frame. The classification lives on each classified detection.
_BIRD = "b1352069-a39c-4a84-a949-60044271c0c1;aves;;;;;bird"
_EGRET = "f8db21f0-6b79-4444-8be4-b87906d56e6a;aves;pelecaniformes;ardeidae;ardea;albus;great egret"


def _sn_det(conf: float, label: str | None = None, score: float = 0.0, category: str = "1") -> dict:
    det: dict = {"category": category, "label": "animal", "conf": conf, "bbox": [0.36, 0.62, 0.32, 0.28]}
    if label:
        det["raw_classifications"] = {"classes": [label], "scores": [score]}
        det["processed_classification"] = {"class": label, "score": score, "source": "classifier"}
    return det


def test_parse_speciesnet_reads_processed_classification():
    raw = {
        "info": {"format_version": "20261015"},
        "predictions": [
            {
                "filepath": "/tmp/a.jpg",
                "country": "NZL",
                "detections": [_sn_det(0.9415, _BIRD, 0.8927)],
                "model_version": "4.0.1a",
            }
        ],
    }
    (pred,) = parse_speciesnet_output(raw)
    assert pred.common_name == "bird"
    assert pred.classification_score == 0.8927
    assert pred.taxonomy["class"] == "aves"
    assert len(pred.detections) == 1


def test_parse_speciesnet_takes_highest_confidence_classified_detection():
    raw = {
        "predictions": [
            {
                "filepath": "/tmp/a.jpg",
                # Not in confidence order on purpose; an unclassified box outranks both.
                "detections": [_sn_det(0.40, _BIRD, 0.9), _sn_det(0.95), _sn_det(0.80, _EGRET, 0.6)],
            }
        ]
    }
    (pred,) = parse_speciesnet_output(raw)
    assert pred.scientific_name == "Ardea albus"
    assert pred.classification_score == 0.6
    assert len(pred.detections) == 3


def test_parse_speciesnet_whole_image_pseudo_detection():
    # The whole-image classifier (v4.0.3b) adds a category "0" full-frame box carrying the
    # classification. It is not a detection, so it must not become an observation.
    whole = _sn_det(1.0, _EGRET, 0.7, category="0")
    raw = {"predictions": [{"filepath": "/tmp/a.jpg", "detections": [whole, _sn_det(0.9)]}]}
    (pred,) = parse_speciesnet_output(raw)
    assert pred.scientific_name == "Ardea albus"
    assert [d.category for d in pred.detections] == ["1"]


def test_parse_speciesnet_unclassified_and_blank():
    raw = {
        "predictions": [
            {"filepath": "/tmp/low.jpg", "detections": [_sn_det(0.05)]},
            {"filepath": "/tmp/blank.jpg", "detections": []},
        ]
    }
    low, blank = parse_speciesnet_output(raw)
    assert (low.scientific_name, low.classification_score, low.taxonomy) == (None, None, {})
    assert not low.is_blank
    assert blank.is_blank


def test_build_observations_filters_by_threshold_and_sets_bbox():
    preds = parse_speciesnet_output(_RAW)
    rows = build_speciesnet_observations({"id": "media-1"}, "dep-1", preds[0], "speciesnet-vX", "2026-06-06T00:00:00Z", confidence_threshold=0.2)
    # Only the 0.93 detection survives the 0.2 threshold.
    assert len(rows) == 1
    r = rows[0]
    assert r["deployment_id"] == "dep-1"
    assert r["media_id"] == "media-1"
    assert r["observation_level"] == "media"
    assert r["observation_type"] == "animal"
    assert r["source_type"] == "ai"
    assert r["ai_origin"] == "cloud"
    assert r["review_status"] == "ai_reviewed"
    assert r["confidence"] == 0.93
    assert r["scientific_name"] == "Apteryx mantelli"
    assert r["vernacular_name"] == "north island brown kiwi"
    assert (r["bbox_x"], r["bbox_y"], r["bbox_w"], r["bbox_h"]) == (0.1, 0.2, 0.3, 0.4)
    assert "id" in r


def test_build_observations_blank_when_all_below_threshold():
    preds = parse_speciesnet_output(_RAW)
    rows = build_speciesnet_observations({"id": "media-1"}, "dep-1", preds[0], "speciesnet-vX", "2026-06-06T00:00:00Z", confidence_threshold=0.99)
    assert len(rows) == 1
    assert rows[0]["observation_type"] == "blank"
    assert rows[0]["ai_origin"] == "cloud"  # cloud provenance on blanks too
    assert "bbox_x" not in rows[0]  # blank rows carry no bbox (chk_bbox_complete)


def test_build_observations_blank_image():
    preds = parse_speciesnet_output(_RAW)
    rows = build_speciesnet_observations({"id": "media-2"}, "dep-1", preds[1], "speciesnet-vX", "2026-06-06T00:00:00Z")
    assert len(rows) == 1
    assert rows[0]["observation_type"] == "blank"


# ── Per-detection mode (FF_PER_CROP_CLASSIFY_ENABLED) ─────────────────────────


def _pred(*detections, sci="Turdus merula", common="Common Blackbird", score=0.7):
    return ImagePrediction(
        filepath="/tmp/x.jpg",
        detections=list(detections),
        scientific_name=sci,
        common_name=common,
        classification_score=score,
        taxonomy={},
    )


def _det(conf, bbox, obs_type="animal", category="1"):
    return Detection(category=category, observation_type=obs_type, confidence=conf, bbox=bbox)


def test_build_observations_collapse_is_the_default():
    # Two same-type boxes collapse into ONE row carrying count=N (legacy behaviour).
    pred = _pred(_det(0.9, (0.1, 0.1, 0.2, 0.2)), _det(0.8, (0.5, 0.5, 0.2, 0.2)))
    rows = build_speciesnet_observations({"id": "m"}, "dep", pred, "v", "2026-01-01T00:00:00Z")
    assert len(rows) == 1
    assert rows[0]["count"] == 2
    assert (rows[0]["bbox_x"], rows[0]["bbox_y"]) == (0.1, 0.1)  # highest-confidence box


def test_build_observations_per_detection_one_row_per_box():
    # Two of the same species → two observations, each count=1, distinct bbox,
    # both carrying the provisional image-level species.
    pred = _pred(_det(0.9, (0.1, 0.1, 0.2, 0.2)), _det(0.8, (0.5, 0.5, 0.2, 0.2)))
    rows = build_speciesnet_observations({"id": "m"}, "dep", pred, "v", "2026-01-01T00:00:00Z", per_detection=True)
    assert len(rows) == 2
    assert all(r["observation_type"] == "animal" and r["count"] == 1 for r in rows)
    assert {(r["bbox_x"], r["bbox_y"]) for r in rows} == {(0.1, 0.1), (0.5, 0.5)}
    assert all(r["scientific_name"] == "Turdus merula" for r in rows)
    assert len({r["id"] for r in rows}) == 2  # distinct observation ids
    assert all(r["confidence"] == det_conf for r, det_conf in zip(rows, (0.9, 0.8)))


def test_build_observations_per_detection_mixed_types_not_merged():
    # An animal + a human box stay as two separate observations in both modes,
    # but per-detection also keeps multiple animals separate.
    pred = _pred(
        _det(0.9, (0.1, 0.1, 0.2, 0.2), obs_type="animal"),
        _det(0.85, (0.3, 0.3, 0.2, 0.2), obs_type="animal"),
        _det(0.7, (0.6, 0.6, 0.2, 0.2), obs_type="human", category="2"),
    )
    rows = build_speciesnet_observations({"id": "m"}, "dep", pred, "v", "2026-01-01T00:00:00Z", per_detection=True)
    assert len(rows) == 3
    assert sum(r["observation_type"] == "animal" for r in rows) == 2
    assert sum(r["observation_type"] == "human" for r in rows) == 1
    # only animal rows carry a species
    assert all("scientific_name" not in r for r in rows if r["observation_type"] == "human")


def test_build_observations_per_detection_threshold_and_blank():
    pred = _pred(_det(0.9, (0.1, 0.1, 0.2, 0.2)), _det(0.1, (0.5, 0.5, 0.2, 0.2)))
    rows = build_speciesnet_observations({"id": "m"}, "dep", pred, "v", "2026-01-01T00:00:00Z", confidence_threshold=0.5, per_detection=True)
    assert len(rows) == 1  # only the 0.9 box survives
    # all-below-threshold → single blank, no bbox
    blank = build_speciesnet_observations({"id": "m"}, "dep", pred, "v", "2026-01-01T00:00:00Z", confidence_threshold=0.99, per_detection=True)
    assert len(blank) == 1 and blank[0]["observation_type"] == "blank" and "bbox_x" not in blank[0]


# ── Phase 3: per-crop classification (build_crop_classification_observation) ──


def _crop(sci="Felis catus", common="Domestic Cat", score=0.8):
    return CropPrediction(filepath="/tmp/c.jpg", scientific_name=sci, common_name=common, score=score, rank="species")


_DETECTION = {
    "id": "speciesnet-row",
    "media_id": "m1",
    "crop_url": "crops/dep/m1/speciesnet-row.jpg",
    "confidence": 0.91,
    "bbox_x": 0.1,
    "bbox_y": 0.2,
    "bbox_w": 0.3,
    "bbox_h": 0.4,
}


def test_crop_classification_is_its_own_row_on_the_detection_box():
    """#162: the classifier writes beside the SpeciesNet row, never onto it."""
    row = build_crop_classification_observation(_DETECTION, "dep", _crop(), "bioclip-v1", "2026-01-01T00:00:00Z")
    assert row["id"] != _DETECTION["id"]
    assert (row["media_id"], row["deployment_id"]) == ("m1", "dep")
    assert (row["scientific_name"], row["vernacular_name"]) == ("Felis catus", "Domestic Cat")
    assert row["source_model_version"] == row["classified_by"] == "bioclip-v1"
    assert (row["source_type"], row["ai_origin"], row["review_status"]) == ("ai", "cloud", "ai_reviewed")
    assert row["classification_probability"] == 0.8
    # The detection's box and confidence link it to that detection; the crop stays the detector's.
    assert (row["bbox_x"], row["bbox_y"], row["bbox_w"], row["bbox_h"]) == (0.1, 0.2, 0.3, 0.4)
    assert row["confidence"] == 0.91
    assert "crop_url" not in row


def test_crop_classification_adds_nothing_without_a_name():
    assert build_crop_classification_observation(_DETECTION, "dep", _crop(sci=None), "bioclip-v1", "t") is None


def test_crop_classification_keeps_a_crop_at_or_above_the_floor():
    for score in (0.5, 0.74):
        row = build_crop_classification_observation(_DETECTION, "dep", _crop(score=score), "bioclip-v1", "t", min_score=0.5)
        assert row is not None and row["classification_probability"] == score


def test_crop_classification_adds_nothing_below_the_floor():
    # #433: the dog crop BioCLIP called a mite at 0.21.
    mite = _crop(sci="Demodex canis", common=None, score=0.21)
    assert build_crop_classification_observation(_DETECTION, "dep", mite, "bioclip-v1", "t", min_score=0.5) is None


def test_crop_classification_allows_missing_score():
    # A None score is not "below the floor": the classifier just didn't report a probability.
    row = build_crop_classification_observation(_DETECTION, "dep", _crop(score=None), "bioclip-v1", "t", min_score=0.5)
    assert row is not None and row["classification_probability"] is None


def test_bioclip_floor_comes_from_settings_unless_the_run_overrides():
    from app.config import settings
    from app.domain.pipeline import bioclip_min_score

    assert settings.BIOCLIP_MIN_SCORE == 0.5
    assert bioclip_min_score({}) == 0.5
    # The run's detector threshold is not BioCLIP's floor.
    assert bioclip_min_score({"confidence_threshold": 0.2}) == 0.5
    assert bioclip_min_score({"confidence_threshold": 0.2, "bioclip_min_score": 0.3}) == 0.3


def test_delete_superseded_ai_observations_scopes_and_cleans_crops(monkeypatch):
    """Replace-on-rerun deletes only this model's machine rows for the given
    media (never human-reviewed ones) and removes their orphaned crops."""
    from unittest.mock import MagicMock

    from app.domain.pipeline import delete_superseded_ai_observations
    from app.services import storage

    captured = {}
    table = MagicMock()
    table.select.return_value = table
    table.delete.return_value = table
    table.in_.side_effect = lambda col, vals: (captured.update(in_col=col, in_vals=vals), table)[1]
    table.eq.side_effect = lambda col, val: (captured.setdefault("eq", {}).update({col: val}), table)[1]
    # The doomed rows the select returns → drive crop-path construction.
    table.execute.return_value = MagicMock(
        data=[
            {"id": "o1", "media_id": "m1", "deployment_id": "dep1"},
            {"id": "o2", "media_id": "m2", "deployment_id": "dep1"},
        ]
    )
    svc = MagicMock()
    svc.table.return_value = table
    removed = {}
    monkeypatch.setattr(storage, "remove_renditions", lambda paths: removed.update(paths=paths))

    delete_superseded_ai_observations(svc, ["m1", "m2"], "speciesnet-v4.0.1a")

    svc.table.assert_called_with("observations")
    table.delete.assert_called_once()
    assert captured["in_col"] == "media_id"
    assert captured["in_vals"] == ["m1", "m2"]
    # Scoped to this model version and only the unreviewed machine state.
    assert captured["eq"] == {"source_model_version": "speciesnet-v4.0.1a", "review_status": "ai_reviewed"}
    # Per-observation crops removed at their deterministic paths.
    assert removed["paths"] == ["crops/dep1/m1/o1.jpg", "crops/dep1/m2/o2.jpg"]


def test_delete_superseded_ai_observations_noop_on_empty():
    from unittest.mock import MagicMock

    from app.domain.pipeline import delete_superseded_ai_observations

    svc = MagicMock()
    delete_superseded_ai_observations(svc, [], "speciesnet-v4.0.1a")
    svc.table.assert_not_called()


# ── Taxonomy parsing + confidence-based roll-up (Tier 2 #5) ──────────────────


def test_parse_taxonomy_full_lineage():
    tax = parse_taxonomy("12345678-1234-1234-1234-1234567890ab;mammalia;apterygiformes;apterygidae;apteryx;mantelli;north island brown kiwi")
    assert tax["class"] == "mammalia"
    assert tax["family"] == "apterygidae"
    assert tax["genus"] == "apteryx"
    assert tax["species"] == "mantelli"
    assert tax["common"] == "north island brown kiwi"


def test_parse_taxonomy_keeps_hyphenated_first_field_without_uuid():
    # No UUID prefix: a hyphenated first field must NOT be mistaken for a UUID and dropped.
    tax = parse_taxonomy("actinopterygii-class;perciformes;;;;;ray-finned fish")
    assert tax["class"] == "actinopterygii-class"
    assert tax["order"] == "perciformes"


def test_parse_taxonomy_empty():
    assert parse_taxonomy("") == {}
    assert parse_taxonomy(None) == {}


# SpeciesNet's label for a detection its classifier can't name, as it comes from the model.
_NO_CV = "f2efdae9-efb8-48fb-8a91-eccf79ab4ffb;no cv result;no cv result;no cv result;no cv result;no cv result;no cv result"


def test_parse_taxonomy_drops_no_cv_result_sentinel():
    # #741: the sentinel in every rank reached rollup_taxon as a confident binomial.
    assert parse_taxonomy(_NO_CV) == dict.fromkeys(("class", "order", "family", "genus", "species", "common"))


_KIWI_TAX = {
    "class": "mammalia",
    "order": "apterygiformes",
    "family": "apterygidae",
    "genus": "apteryx",
    "species": "mantelli",
    "common": "north island brown kiwi",
}


def test_rollup_keeps_species_when_confident():
    sci, vern = rollup_taxon(_KIWI_TAX, 0.87)
    assert sci == "Apteryx mantelli"
    assert vern == "north island brown kiwi"


def test_rollup_backs_off_to_genus_on_mid_score():
    sci, vern = rollup_taxon(_KIWI_TAX, 0.40)
    assert sci == "Apteryx"
    assert vern is None  # no species-level common name claimed


def test_rollup_backs_off_to_family_on_low_score():
    sci, vern = rollup_taxon(_KIWI_TAX, 0.10)
    assert sci == "Apterygidae"
    assert vern is None


def test_rollup_empty_taxonomy_uses_fallback():
    sci, vern = rollup_taxon({}, 0.9, fallback_scientific="Felis catus", fallback_vernacular="cat")
    assert (sci, vern) == ("Felis catus", "cat")


def test_rollup_ignores_no_cv_result_ranks():
    # A GPU results part from an image built before #741 still carries the sentinel ranks.
    stale = dict.fromkeys(("class", "order", "family", "genus", "species", "common"), "no cv result")
    assert rollup_taxon(stale, 0.83) == (None, None)


def test_no_cv_result_detection_is_an_animal_with_no_species():
    # #741, end to end: the model's raw label to the row the review panel shows as "Animal".
    raw = {
        "predictions": [
            {
                "filepath": "/tmp/leaves.jpg",
                "detections": [
                    {
                        "category": "1",
                        "label": "animal",
                        "conf": 0.6,
                        "bbox": [0.6, 0.7, 0.3, 0.3],
                        "processed_classification": {"class": _NO_CV, "score": 0.83, "source": "classifier"},
                    }
                ],
            }
        ]
    }
    (pred,) = parse_speciesnet_output(raw)
    rows = build_speciesnet_observations({"id": "m"}, "dep", pred, "v", "2026-01-01T00:00:00Z")
    assert len(rows) == 1
    assert rows[0]["observation_type"] == "animal"
    assert rows[0].get("scientific_name") is None
    assert rows[0].get("vernacular_name") is None


# ── Detection dedup → one observation per type with count (Tier 2 #6) ────────


# ── Non-UUID deployment-id guard (unconfigured-camera "00000000" bug) ─────────


def test_is_uuid_accepts_real_uuid_rejects_folder_prefix():
    assert _is_uuid("7785fabb-e00e-4da2-aed6-a0fb906e6d79") is True
    assert _is_uuid("00000000") is False  # SD-card folder prefix, not a deployment
    assert _is_uuid("") is False
    assert _is_uuid(None) is False


async def test_run_pipeline_skips_non_uuid_deployment_without_db():
    # "00000000" (unconfigured camera) must NOT reach Postgres (would raise
    # 'invalid input syntax for type uuid'); the guard returns an empty result
    # before any DB access, so this runs with no Supabase client.
    result = await run_pipeline(deployment_id="00000000", steps=[])
    assert result.deployment_id == "00000000"
    assert result.total_observations == 0
    assert result.total_media == 0


def test_build_observations_dedups_animal_boxes_into_one_with_count():
    preds = parse_speciesnet_output(_RAW)
    # Threshold 0.0 keeps BOTH animal boxes (0.93 and 0.10).
    rows = build_speciesnet_observations({"id": "media-1"}, "dep-1", preds[0], "speciesnet-vX", "2026-06-06T00:00:00Z", confidence_threshold=0.0)
    # One animal observation, not two duplicates.
    assert len(rows) == 1
    r = rows[0]
    assert r["observation_type"] == "animal"
    assert r["count"] == 2
    # Representative bbox + confidence come from the highest-confidence box.
    assert r["confidence"] == 0.93
    assert (r["bbox_x"], r["bbox_y"], r["bbox_w"], r["bbox_h"]) == (0.1, 0.2, 0.3, 0.4)


async def test_per_crop_run_inserts_beside_speciesnet_and_never_updates_it(monkeypatch, tmp_path):
    """#162 acceptance: after a per-crop run the SpeciesNet row is untouched and a classifier row exists."""
    import time
    from unittest.mock import MagicMock

    from app.domain import media_resolver, pipeline

    svc = MagicMock()
    like = svc.table.return_value.select.return_value.in_.return_value.eq.return_value.eq.return_value.like
    fetch = like.return_value.order.return_value.range.return_value.execute
    fetch.return_value.data = [_DETECTION]
    monkeypatch.setattr(pipeline, "create_service_client", lambda: svc)
    deleted = []
    monkeypatch.setattr(pipeline, "delete_superseded_ai_observations", lambda _svc, ids, version: deleted.append((set(ids), version)))

    rows_read = []

    async def resolve(url, size="full", media=None):
        rows_read.append(media)
        return b"jpeg", "image/jpeg"

    monkeypatch.setattr(media_resolver, "resolve_media", resolve)

    class Classifier:
        name = "bioclip"

        async def classify(self, paths, config):
            return [CropPrediction(filepath=p, scientific_name="Felis catus", common_name="Domestic Cat", score=0.8, rank="species") for p in paths]

    result = await pipeline.BioCLIPStep()._refine_crops_per_detection(
        [{"id": "m1", "deployment_id": "dep"}], "dep", {}, Classifier(), "bioclip-v1", 0.0, time.monotonic()
    )

    svc.table.return_value.update.assert_not_called()
    inserted = svc.table.return_value.insert.call_args.args[0]
    assert [(r["media_id"], r["source_model_version"], r["bbox_x"]) for r in inserted] == [("m1", "bioclip-v1", 0.1)]
    assert deleted == [({"m1"}, "bioclip-v1")]
    assert result.observations_created == 1
    assert rows_read == [media_resolver.MediaRef("m1", "dep")]  # the crop is read as part of its photo


async def test_per_crop_rows_take_the_bioclip_floor_not_the_run_threshold(monkeypatch):
    """#433: a crop under BIOCLIP_MIN_SCORE gets no BioCLIP row, whatever the run's confidence_threshold."""
    from pathlib import Path
    from unittest.mock import MagicMock

    from app.config import settings
    from app.domain import classifiers, media_resolver, pipeline

    monkeypatch.setattr(settings, "FF_BIOCLIP_ENABLED", True)
    monkeypatch.setattr(settings, "FF_PER_CROP_CLASSIFY_ENABLED", True)
    monkeypatch.setattr(pipeline, "delete_superseded_ai_observations", lambda *a: None)

    async def resolve(url, size="full", media=None):
        return b"jpeg", "image/jpeg"

    monkeypatch.setattr(media_resolver, "resolve_media", resolve)

    # Two animals on one photo: a dog crop BioCLIP calls a mite at 0.21, a heron crop at 0.74.
    detections = [_DETECTION, {**_DETECTION, "id": "heron-row", "bbox_x": 0.5}]
    answers = {"speciesnet-row": ("Demodex canis", 0.21), "heron-row": ("Ardea cinerea", 0.74)}

    class Classifier:
        name = "bioclip"
        version = "bioclip-v1"

        async def classify(self, paths, config):
            out = []
            for p in paths:
                name, score = answers[Path(p).stem]
                out.append(CropPrediction(p, name, None, score, "species"))
            return out

    monkeypatch.setitem(classifiers._REGISTRY, "bioclip", Classifier)

    async def written(config):
        svc = MagicMock()
        like = svc.table.return_value.select.return_value.in_.return_value.eq.return_value.eq.return_value.like
        fetch = like.return_value.order.return_value.range.return_value.execute
        fetch.return_value.data = detections
        monkeypatch.setattr(pipeline, "create_service_client", lambda: svc)
        await pipeline.BioCLIPStep().run([{"id": "m1", "deployment_id": "dep"}], "dep", config)
        return sorted(r["scientific_name"] for call in svc.table.return_value.insert.call_args_list for r in call.args[0])

    # The mite clears the run's 0.2 detector threshold but not the floor.
    assert await written({"confidence_threshold": 0.2}) == ["Ardea cinerea"]
    # A detector threshold above the heron's score does not drop it either.
    assert await written({"confidence_threshold": 0.9}) == ["Ardea cinerea"]
    # The run's config can move the floor itself.
    assert await written({"confidence_threshold": 0.2, "bioclip_min_score": 0.2}) == ["Ardea cinerea", "Demodex canis"]


# ── Whole-frame and vehicle box rules (#285) ──────────────────────────────────

_RULES = DetectionCutoffs(whole_frame_area=0.9, whole_frame_min_confidence=0.5, drop_vehicles=True)
_WHOLE = (0.0, 0.0, 1.0, 1.0)


def test_whole_frame_rule_drops_a_low_confidence_box_of_any_class():
    for obs_type in ("animal", "human", "unknown"):
        assert _RULES.drop_reason(_det(0.47, _WHOLE, obs_type=obs_type)) == "whole_frame"
    # 0.95 x 0.95 = 0.9025 of the frame is over the 0.9 cutoff.
    assert _RULES.drop_reason(_det(0.3, (0.02, 0.02, 0.95, 0.95))) == "whole_frame"


def test_whole_frame_rule_cutoffs():
    # An animal at the lens fills the frame: kept at or above the confidence cutoff.
    assert _RULES.drop_reason(_det(0.5, _WHOLE)) is None
    assert _RULES.drop_reason(_det(0.49, _WHOLE)) == "whole_frame"
    # Exactly 0.9 of the frame is not "more than" 0.9, and a box with no bbox is never whole-frame.
    assert _RULES.drop_reason(_det(0.3, (0.0, 0.0, 0.9, 1.0))) is None
    assert _RULES.drop_reason(_det(0.3, None)) is None
    assert _RULES.drop_reason(_det(0.3, (0.1, 0.1, 0.2, 0.2))) is None


def test_vehicle_rule_drops_every_vehicle_and_only_vehicles():
    small = (0.1, 0.1, 0.57, 0.8)  # the planter and fence: under the whole-frame cutoff
    assert _RULES.drop_reason(_det(0.4, small, obs_type="vehicle", category="3")) == "vehicle"
    assert _RULES.drop_reason(_det(0.95, _WHOLE, obs_type="vehicle", category="3")) == "vehicle"
    # Both rules: a whole-frame vehicle under 0.5 is a whole-frame drop.
    assert _RULES.drop_reason(_det(0.3, _WHOLE, obs_type="vehicle", category="3")) == "whole_frame"
    assert _RULES.drop_reason(_det(0.3, small, obs_type="human", category="2")) is None
    # Switched off, a vehicle is held only to the whole-frame rule.
    keep = DetectionCutoffs(whole_frame_area=0.9, whole_frame_min_confidence=0.5, drop_vehicles=False)
    assert keep.drop_reason(_det(0.4, small, obs_type="vehicle", category="3")) is None


def test_default_cutoffs_drop_nothing():
    assert DetectionCutoffs().drop_reason(_det(0.21, _WHOLE, obs_type="vehicle", category="3")) is None


def test_cutoffs_come_from_settings_unless_the_run_overrides():
    from app.config import settings

    assert (settings.SPECIESNET_WHOLE_FRAME_AREA, settings.SPECIESNET_WHOLE_FRAME_MIN_CONFIDENCE, settings.SPECIESNET_DROP_VEHICLES) == (
        0.9,
        0.5,
        True,
    )
    assert DetectionCutoffs.from_config({}) == _RULES
    assert DetectionCutoffs.from_config({"drop_vehicles": False}).drop_vehicles is False
    assert DetectionCutoffs.from_config(_RULES.as_config()) == _RULES
    assert _RULES.as_config() == {"whole_frame_area": 0.9, "whole_frame_min_confidence": 0.5, "drop_vehicles": True}
    assert _RULES.audit() == "frame_area=0.90 frame_conf=0.50 vehicle=dropped"
    assert DetectionCutoffs().audit() == "frame_area=1.00 frame_conf=0.00 vehicle=kept"


def test_max_conf_leaves_out_the_dropped_boxes_but_keeps_sub_threshold_ones():
    from app.domain.pipeline import speciesnet_evidence_signals

    scene = _pred(_det(0.47, _WHOLE, obs_type="vehicle", category="3"), _det(0.45, _WHOLE, obs_type="human", category="2"))
    assert speciesnet_evidence_signals(scene, [{"observation_type": "blank"}], _RULES)["speciesnet_max_conf"] == 0.0
    # Without the cutoffs the scene boxes count, as before #285.
    assert speciesnet_evidence_signals(scene, [{"observation_type": "blank"}])["speciesnet_max_conf"] == 0.47
    # A small sub-threshold animal still feeds near_threshold.
    faint = _pred(_det(0.95, _WHOLE, obs_type="vehicle", category="3"), _det(0.14, (0.4, 0.5, 0.1, 0.1)))
    assert speciesnet_evidence_signals(faint, [{"observation_type": "blank"}], _RULES)["speciesnet_max_conf"] == 0.14


def test_rules_keep_the_animal_and_drop_the_scene_boxes():
    pred = _pred(
        _det(0.47, _WHOLE, obs_type="vehicle", category="3"),
        _det(0.4, (0.0, 0.0, 0.57, 1.0), obs_type="vehicle", category="3"),
        _det(0.3, _WHOLE, obs_type="human", category="2"),
        _det(0.45, (0.4, 0.5, 0.1, 0.1)),
    )
    rows = build_speciesnet_observations({"id": "m"}, "dep", pred, "v", "t", confidence_threshold=0.2, cutoffs=_RULES)
    assert [(r["observation_type"], r["confidence"], r["count"]) for r in rows] == [("animal", 0.45, 1)]


def test_every_detection_dropped_gives_the_blank_row():
    pred = _pred(_det(0.47, _WHOLE, obs_type="vehicle", category="3"), _det(0.55, (0.0, 0.0, 0.6, 0.9), obs_type="vehicle", category="3"))
    for per_detection in (False, True):
        rows = build_speciesnet_observations(
            {"id": "m"}, "dep", pred, "v", "t", confidence_threshold=0.2, per_detection=per_detection, cutoffs=_RULES
        )
        assert len(rows) == 1 and rows[0]["observation_type"] == "blank" and "bbox_x" not in rows[0]
    # Without the rules (the pure default) the same photo is a vehicle, as before #285.
    assert build_speciesnet_observations({"id": "m"}, "dep", pred, "v", "t", confidence_threshold=0.2)[0]["observation_type"] == "vehicle"


async def test_speciesnet_step_applies_the_rules_and_counts_the_drops(monkeypatch):
    from unittest.mock import MagicMock

    from app.config import settings
    from app.domain import media_resolver, pipeline
    from app.services import media_evidence, speciesnet_service

    svc = MagicMock()
    monkeypatch.setattr(pipeline, "create_service_client", lambda: svc)
    monkeypatch.setattr(pipeline, "delete_superseded_ai_observations", lambda *a: None)
    evidence = []
    monkeypatch.setattr(media_evidence, "write_signals", lambda _svc, rows, _dep: evidence.extend(rows) or len(rows))
    monkeypatch.setattr(settings, "FF_PER_CROP_CLASSIFY_ENABLED", False)

    rows_read = []

    async def resolve(url, size="full", media=None):
        rows_read.append(media)
        return b"jpeg", "image/jpeg"

    monkeypatch.setattr(media_resolver, "resolve_media", resolve)

    class Service:
        async def predict(self, paths):
            by_id = {p.replace("\\", "/").rsplit("/", 1)[-1].split(".")[0]: p for p in paths}
            return [
                ImagePrediction(by_id["night"], [_det(0.47, _WHOLE, obs_type="vehicle", category="3")], None, None, None),
                ImagePrediction(by_id["fence"], [_det(0.4, (0.0, 0.0, 0.57, 1.0), obs_type="vehicle", category="3")], None, None, None),
                ImagePrediction(by_id["cat"], [_det(0.8, (0.4, 0.5, 0.1, 0.1))], "Felis catus", "Domestic Cat", 0.9),
            ]

    monkeypatch.setattr(speciesnet_service, "get_speciesnet_service", lambda: Service())

    media = [{"id": i, "deployment_id": "dep", "file_path": f"p/{i}.jpg"} for i in ("night", "fence", "cat")]
    result = await pipeline.SpeciesNetStep().run(media, "dep", {"confidence_threshold": 0.2})
    assert rows_read == [media_resolver.MediaRef(i, "dep") for i in ("night", "fence", "cat")]

    inserted = [r for call in svc.table.return_value.insert.call_args_list for r in call.args[0]]
    assert {r["media_id"]: r["observation_type"] for r in inserted} == {"night": "blank", "fence": "blank", "cat": "animal"}
    assert result.counts["dropped_whole_frame"] == 1 and result.counts["dropped_vehicle"] == 1
    max_conf = {r["media_id"]: r["value"] for r in evidence if r["signal"] == "speciesnet_max_conf"}
    assert max_conf == {"night": 0.0, "fence": 0.0, "cat": 0.8}


async def test_run_pipeline_records_the_effective_cutoffs():
    """#285: annotation_runs.config carries the cutoffs, and every step sees the same values."""
    from unittest.mock import patch

    from app.domain import pipeline
    from app.schemas.pipeline import PipelineStepResult, PipelineStepType

    dep = "00000000-0000-0000-0000-0000000000d1"
    inserted: dict[str, list] = {}

    class Query:
        def __init__(self, name):
            self.name, self.rows = name, ([{"id": "m1", "deployment_id": dep, "file_path": "f.jpg"}] if name == "media" else [])

        def __getattr__(self, attr):
            if attr == "not_":
                return self
            return lambda *a, **k: self

        def insert(self, payload):
            inserted.setdefault(self.name, []).append(payload)
            return self

        def execute(self):
            return type("Result", (), {"data": self.rows})()

    class Svc:
        def table(self, name):
            return Query(name)

    seen = []

    class Step:
        step_type = PipelineStepType.SPECIESNET

        async def run(self, media, deployment_id, config):
            seen.append(dict(config))
            return PipelineStepResult(step=self.step_type, media_processed=len(media))

    with patch.object(pipeline, "create_service_client", lambda: Svc()), patch.object(pipeline, "get_step", lambda t: Step()):
        await pipeline.run_pipeline(
            dep, [PipelineStepType.SPECIESNET], confidence_threshold=0.3, config={"drop_vehicles": False}, only_unannotated=False
        )

    expected = {"confidence_threshold": 0.3, "whole_frame_area": 0.9, "whole_frame_min_confidence": 0.5, "drop_vehicles": False}
    expected["bioclip_min_score"] = 0.5  # BioCLIP's own floor (#433), recorded beside the cutoffs
    assert {k: inserted["annotation_runs"][0]["config"][k] for k in expected} == expected
    assert {k: seen[0][k] for k in expected} == expected
