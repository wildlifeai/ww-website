# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The disagreement matrix (#166): each photo's verdicts, the matrix, recall and the v2 weights."""

from __future__ import annotations

import csv

import pytest

from app.domain import disagreement as dm
from app.domain.burst_evidence import WEIGHTS_V1
from app.services import media_evidence
from scripts import disagreement_matrix as script
from tests.fake_postgrest import FakeDB

DEP = "dep-1"


def _sn(mid, kind="animal", conf=0.8):
    return {
        "media_id": mid,
        "source_type": "ai",
        "ai_origin": "cloud",
        "source_model_version": "speciesnet-v4.0.1a",
        "observation_type": kind,
        "confidence": conf,
    }


def _gem(mid, kind="animal"):
    return {"media_id": mid, "source_type": "ai", "ai_origin": "cloud", "source_model_version": "gemini-3.1-flash-lite:v1", "observation_type": kind}


def _edge(mid, kind="animal"):
    return {"media_id": mid, "source_type": "ai", "ai_origin": "edge", "source_model_version": "edge-v1", "observation_type": kind}


def _consensus(mid, kind="animal"):
    return {"media_id": mid, "source_type": "consensus", "review_status": "ai_reviewed", "observation_type": kind}


def _human(mid, kind="animal"):
    return {"media_id": mid, "source_type": "human", "review_status": "human_reviewed", "classification_method": "human", "observation_type": kind}


def _pv(mid="m", **kw):
    return dm.PhotoVerdicts(media_id=mid, deployment_id=DEP, **kw)


# ── One photo's verdicts ─────────────────────────────────────────────


def test_each_source_reads_its_rows():
    obs = [_sn("m", "blank"), _gem("m"), _consensus("m"), _human("m")]
    v = dm.photo_verdicts("m", DEP, obs, {"motion_frac": 0.05, "edge_presence": 0.0, "neighbour_animal": 1.0, "evidence_score": 0.62})
    assert (v.speciesnet, v.edge, v.gemini, v.motion, v.neighbour, v.consensus, v.human) == (0, 0, 1, 1, 1, 1, 1)
    assert v.evidence_score == 0.62
    assert v.pattern == (0, 0, 1, 1, 1)


def test_a_photo_with_no_rows_has_no_verdicts():
    v = dm.photo_verdicts("m", DEP, [], {})
    assert v.pattern == (None,) * 5
    assert v.human is None and v.neighbour is None and v.evidence_score is None


def test_a_non_blank_type_counts_as_animal():
    v = dm.photo_verdicts("m", DEP, [_sn("m", "human"), _human("m", "vehicle")], {})
    assert v.speciesnet == 1 and v.human == 1


@pytest.mark.parametrize(
    ("frac", "expected"),
    [(None, None), (0.0, 0), (0.019, 0), (0.02, 1), (0.6, 1), (0.61, 0)],
)
def test_motion_counts_from_the_full_fraction_and_not_a_camera_shift(frac, expected):
    assert dm.motion_verdict(frac) == expected


def test_edge_comes_from_the_signal_else_from_an_animal_row():
    assert dm.edge_verdict([_edge("m")], 0.0) == 0
    assert dm.edge_verdict([], 1.0) == 1
    assert dm.edge_verdict([_edge("m")], None) == 1
    assert dm.edge_verdict([_edge("m", "human")], None) is None
    assert dm.edge_verdict([], None) is None


def test_the_human_verdict_follows_the_card():
    assert dm.human_verdict([_sn("m")]) is None
    assert dm.human_verdict([_sn("m"), _human("m", "blank")]) == 0
    # An AI row a reviewer confirmed is a verdict too.
    assert dm.human_verdict([{**_sn("m"), "review_status": "human_reviewed"}]) == 1
    # An iNaturalist identification is never one.
    inat = {"media_id": "m", "source_type": "inaturalist", "review_status": "human_reviewed", "observation_type": "animal"}
    assert dm.human_verdict([inat]) is None


def test_build_verdicts_takes_the_latest_evidence_and_keeps_photos_without_rows():
    media = [{"id": "a", "deployment_id": DEP}, {"id": "b", "deployment_id": DEP}]
    evidence = [
        {"media_id": "a", "signal": "motion_frac", "value": 0.001, "computed_at": "2026-12-01T00:00:00Z"},
        {"media_id": "a", "signal": "motion_frac", "value": 0.05, "computed_at": "2026-12-02T00:00:00Z"},
        {"media_id": "a", "signal": "edge_presence", "value": None, "computed_at": "2026-12-02T00:00:00Z"},
    ]
    out = dm.build_verdicts(media, [_sn("a")], evidence)
    assert [v.media_id for v in out] == ["a", "b"]
    assert out[0].motion == 1 and out[0].edge is None and out[0].speciesnet == 1
    assert out[1].pattern == (None,) * 5


# ── The matrix ───────────────────────────────────────────────────────


def test_the_matrix_counts_each_combination_and_what_people_said():
    verdicts = [
        _pv("1", speciesnet=1, gemini=1, consensus=1, human=1),
        _pv("2", speciesnet=1, gemini=1, consensus=1, human=0),
        _pv("3", speciesnet=1, gemini=1, consensus=1),
        _pv("4", speciesnet=0, gemini=1, consensus=1, human=1),
        _pv("5", speciesnet=0, gemini=0),
    ]
    cells = dm.matrix(verdicts)
    assert [c.pattern for c in cells] == [(1, None, 1, None, 1), (0, None, 0, None, None), (0, None, 1, None, 1)]
    top = cells[0]
    assert (top.frames, top.reviewed, top.human_animal, top.consensus_agrees) == (3, 2, 1, 1)
    assert top.animal_share == 0.5 and top.agreement == 0.5
    # Nobody reviewed it, and there is no consensus: no shares.
    assert cells[1].animal_share is None and cells[1].agreement is None
    assert cells[2].animal_share == 1.0 and cells[2].agreement == 1.0


def test_without_a_consensus_there_is_no_agreement():
    cell = dm.matrix([_pv("1", speciesnet=1, human=1)])[0]
    assert cell.animal_share == 1.0 and cell.agreement is None


def test_the_matrix_of_no_photos_is_empty():
    assert dm.matrix([]) == []


# ── Recall ───────────────────────────────────────────────────────────


def test_recall_counts_each_source_over_the_animals_it_ruled_on():
    verdicts = [
        _pv("1", speciesnet=1, gemini=1, consensus=1, human=1),
        _pv("2", speciesnet=0, gemini=1, consensus=1, human=1),
        _pv("3", speciesnet=0, consensus=0, human=1, evidence_score=0.3),
        _pv("4", speciesnet=1, gemini=1, consensus=1, human=0),
        _pv("5", speciesnet=1),
    ]
    by = {r.source: r for r in dm.recall(verdicts)}
    assert (by["speciesnet"].hits, by["speciesnet"].n, by["speciesnet"].absent) == (1, 3, 0)
    assert (by["gemini"].hits, by["gemini"].n, by["gemini"].absent) == (2, 2, 1)
    assert by["edge"].share is None and by["edge"].absent == 3
    assert by["consensus"].share == pytest.approx(2 / 3)
    band = dm.suspicious_recall(verdicts)
    assert (band.source, band.hits, band.n, band.absent) == ("suspicious_band", 1, 1, 0)


def test_the_suspicious_band_counts_only_the_consensus_misses_with_a_score():
    verdicts = [
        _pv("1", consensus=0, human=1, evidence_score=0.25),
        _pv("2", consensus=0, human=1, evidence_score=0.1),
        _pv("3", consensus=0, human=1, evidence_score=0.5),
        _pv("4", consensus=0, human=1),
        _pv("5", consensus=0, human=0, evidence_score=0.3),
    ]
    band = dm.suspicious_recall(verdicts)
    assert (band.hits, band.n, band.absent) == (1, 3, 1)


# ── v2 weights ───────────────────────────────────────────────────────


def _reviewed(n, human, **kw):
    return [_pv(f"{human}-{i}-{kw}", human=human, **kw) for i in range(n)]


def test_fit_raises_a_reliable_source_and_lowers_a_noisy_one():
    verdicts = (
        _reviewed(40, 1, speciesnet=1, gemini=1)
        + _reviewed(40, 1, speciesnet=0, gemini=1)
        + _reviewed(40, 0, speciesnet=1, gemini=0)
        + _reviewed(40, 0, speciesnet=0, gemini=0)
    )
    fit = dm.fit_weights(verdicts)
    assert set(fit.fitted) == {"speciesnet_presence", "gemini_presence"}
    assert fit.weights["gemini_presence"] == 1.0
    assert fit.weights["speciesnet_presence"] == 0.0
    # Too few positives: the v1 weight stays, and near_threshold is never fitted.
    for signal in ("edge_presence", "motion", "neighbour_animal", "near_threshold"):
        assert fit.weights[signal] == WEIGHTS_V1[signal]
        assert signal in fit.kept
    assert fit.reviewed == 160 and fit.positives["speciesnet_presence"] == 80


def test_fit_with_no_reviewed_photos_keeps_v1():
    fit = dm.fit_weights([_pv("1", speciesnet=1, gemini=1)])
    assert fit.weights == WEIGHTS_V1 and fit.fitted == () and fit.reviewed == 0


def test_fit_holds_each_weight_in_zero_to_one():
    verdicts = _reviewed(50, 1, speciesnet=1) + _reviewed(50, 1, motion=1)
    fit = dm.fit_weights(verdicts, min_positives=1)
    assert all(0.0 <= w <= 1.0 for w in fit.weights.values())
    assert fit.weights["speciesnet_presence"] == 1.0 and fit.weights["motion"] == 1.0


def test_evaluate_sorts_the_reviewed_photos_by_the_score():
    verdicts = [
        _pv("1", speciesnet=1, human=1),
        _pv("2", motion=1, neighbour=1, human=1),
        _pv("3", gemini=1, human=0),
        _pv("4", human=0),
        _pv("5", speciesnet=1),
    ]
    o = dm.evaluate(verdicts, WEIGHTS_V1)
    assert (o.animals, o.animals_found, o.animals_suspicious, o.blanks, o.blanks_flagged) == (2, 1, 1, 2, 1)


# ── Reading a deployment ─────────────────────────────────────────────


def _db():
    media = [
        {"id": "a", "deployment_id": DEP, "deleted_at": None},
        {"id": "b", "deployment_id": DEP, "deleted_at": None},
        {"id": "gone", "deployment_id": DEP, "deleted_at": "2026-12-01T00:00:00Z"},
        {"id": "other", "deployment_id": "dep-2", "deleted_at": None},
    ]
    observations = [
        {**_sn("a"), "id": "o1", "deployment_id": DEP, "deleted_at": None},
        {**_human("a", "blank"), "id": "o2", "deployment_id": DEP, "deleted_at": None},
        {**_gem("b"), "id": "o3", "deployment_id": DEP, "deleted_at": None},
        {**_human("b"), "id": "o4", "deployment_id": DEP, "deleted_at": "2026-12-01T00:00:00Z"},
    ]
    evidence = [
        {"id": "e1", "media_id": "b", "deployment_id": DEP, "signal": "motion_frac", "value": 0.04, "computed_at": "2026-12-01T00:00:00Z"},
        {"id": "e2", "media_id": "b", "deployment_id": DEP, "signal": "burst_len", "value": 3, "computed_at": "2026-12-01T00:00:00Z"},
    ]
    return FakeDB({"media": media, "observations": observations, "media_evidence": evidence})


def test_fetch_reads_the_deployment_without_deleted_rows():
    media_evidence.reset_probe()
    out = {v.media_id: v for v in dm.fetch_deployment(_db().client(), DEP)}
    media_evidence.reset_probe()
    assert set(out) == {"a", "b"}
    assert (out["a"].speciesnet, out["a"].human) == (1, 0)
    assert (out["b"].gemini, out["b"].motion, out["b"].human) == (1, 1, None)


def test_fetch_without_the_evidence_table_reads_the_rows_only(monkeypatch):
    monkeypatch.setattr(media_evidence, "table_available", lambda svc: False)
    out = {v.media_id: v for v in dm.fetch_deployment(_db().client(), DEP)}
    assert out["b"].motion is None and out["b"].gemini == 1


# ── The script ───────────────────────────────────────────────────────


def test_the_report_has_a_matrix_and_recall_per_deployment_and_the_weights():
    verdicts = _reviewed(35, 1, speciesnet=1, gemini=1, consensus=1) + _reviewed(35, 0, gemini=1, consensus=1)
    fit = dm.fit_weights(verdicts)
    text = script.report({DEP: verdicts}, fit)
    assert f"## Deployment `{DEP}`" in text
    assert "70 photos, 70 reviewed: 35 animal, 35 blank." in text
    assert "| 1 | - | 1 | - | 1 | 35 | 35 | 35 | 100% | 100% |" in text
    assert "| suspicious_band |" in text
    assert "## Weights" in text and "| `gemini_presence` | 0.50 |" in text
    assert "- v2:" in text
    assert chr(0x2014) not in text


def test_the_csv_has_one_row_per_combination(tmp_path):
    verdicts = [_pv("1", speciesnet=1, human=1), _pv("2", speciesnet=0)]
    path = tmp_path / "m.csv"
    script.write_csv(path, {DEP: verdicts})
    rows = list(csv.DictReader(path.open(encoding="utf-8")))
    assert [r["speciesnet"] for r in rows] == ["0", "1"] or [r["speciesnet"] for r in rows] == ["1", "0"]
    one = next(r for r in rows if r["speciesnet"] == "1")
    assert (one["frames"], one["reviewed"], one["animal_share"], one["agreement"], one["gemini"]) == ("1", "1", "1.0000", "", "")


def test_main_writes_the_report(tmp_path, monkeypatch):
    import app.services.supabase_client as sc

    media_evidence.reset_probe()
    monkeypatch.setattr(sc, "create_service_client", lambda: _db().client())
    out = tmp_path / "m.md"
    assert script.main([DEP, "--out", str(out), "--weights", "--csv", str(tmp_path / "m.csv")]) == 0
    media_evidence.reset_probe()
    text = out.read_text(encoding="utf-8")
    assert "2 photos, 1 reviewed: 0 animal, 1 blank." in text
    assert (tmp_path / "m.csv").exists()
