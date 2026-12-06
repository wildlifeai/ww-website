# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The false-negative dataset (#167): which photos are misses, who missed them, and the export."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.domain.fn_dataset import (
    COLUMNS,
    Signal,
    bad_taxonomy,
    find_misses,
    latest_signals,
    merge,
    miss_row,
    read_index,
    stage_verdicts,
    write_index,
)
from scripts.export_fn_dataset import deployments_of, export
from tests.fake_postgrest import FakeDB

DEP = "dep-1"
T = "2026-12-06T01:00:00+00:00"


def ai(media_id: str, observation_type: str, model: str = "speciesnet-v4.0.1a", **extra) -> dict:
    return {
        "id": f"{media_id}-{model}",
        "media_id": media_id,
        "deployment_id": DEP,
        "observation_type": observation_type,
        "source_type": "ai",
        "review_status": "ai_reviewed",
        "classification_method": "machine",
        "source_model_version": model,
        "created_at": T,
        "deleted_at": None,
        **extra,
    }


def consensus(media_id: str, observation_type: str) -> dict:
    return {**ai(media_id, observation_type, "evidence_fusion_v1"), "id": f"{media_id}-consensus", "source_type": "consensus"}


def human(media_id: str, observation_type: str = "animal", name: str = "Rattus rattus") -> dict:
    return {
        "id": f"{media_id}-human",
        "media_id": media_id,
        "deployment_id": DEP,
        "observation_type": observation_type,
        "scientific_name": name if observation_type == "animal" else None,
        "source_type": "human",
        "review_status": "human_reviewed",
        "classification_method": "human",
        "classified_by": "reviewer@example.org",
        "classification_timestamp": "2026-12-06T02:00:00+00:00",
        "created_at": "2026-12-06T02:00:00+00:00",
        "deleted_at": None,
    }


def signals(**values) -> dict[str, Signal]:
    return {k: Signal(v, None) if not isinstance(v, str) else Signal(None, v) for k, v in values.items()}


@pytest.mark.parametrize(
    ("given", "missed"),
    [
        (signals(speciesnet_presence=0.0), "speciesnet"),
        (signals(gemini_presence=0.0), "gemini"),
        (signals(edge_presence=0.0), "edge"),
        (signals(motion_frac=0.0004), "motion"),
        (signals(motion_frac=0.7), "motion"),
    ],
)
def test_each_stage_that_said_blank_is_named(given, missed):
    row = miss_row([human("m1")], given)
    assert row is not None
    assert row["missed_by"] == missed
    assert row["recovered_by"] == "human"


def test_consensus_blank_is_a_miss_and_the_stages_that_said_animal_recovered_it():
    rows = [ai("m1", "animal", "gemini-2.5-flash:v1"), consensus("m1", "blank"), human("m1")]
    row = miss_row(rows, signals(speciesnet_presence=0.0, gemini_presence=1.0, motion_frac=0.05))
    assert row is not None
    assert row["missed_by"] == "speciesnet;consensus"
    assert row["recovered_by"] == "gemini;motion"


def test_a_speciesnet_blank_row_counts_when_the_photo_has_no_signal():
    row = miss_row([ai("m1", "blank"), human("m1")], {})
    assert row is not None and row["missed_by"] == "speciesnet"


def test_the_signal_wins_over_the_speciesnet_row():
    assert miss_row([ai("m1", "blank"), human("m1")], signals(speciesnet_presence=1.0)) is None


def test_motion_between_the_floor_and_full_strength_is_no_verdict():
    assert stage_verdicts([], signals(motion_frac=0.01)) == {}


@pytest.mark.parametrize(
    "rows",
    [
        [ai("m1", "blank")],  # no person ruled
        [ai("m1", "blank"), human("m1", "blank")],  # a person said blank too
        [ai("m1", "blank"), human("m1", "person")],  # a person, not an animal
        [ai("m1", "animal"), consensus("m1", "animal"), human("m1")],  # nothing said blank
    ],
)
def test_not_a_miss(rows):
    assert miss_row(rows, signals(gemini_presence=1.0)) is None


def test_an_inaturalist_identification_is_not_a_persons_label():
    inat = {**human("m1"), "id": "m1-inat", "source_type": "inaturalist", "review_status": "unreviewed", "classification_method": None}
    assert miss_row([ai("m1", "blank"), inat], {}) is None


def test_a_reviewer_who_confirmed_an_ai_animal_row_counts_as_the_persons_label():
    confirmed = {**ai("m1", "animal", "gemini-2.5-flash:v1"), "review_status": "human_reviewed", "scientific_name": "Felis catus"}
    row = miss_row([ai("m1", "blank"), confirmed], {})
    assert row is not None
    assert row["human_label"] == "Felis catus"


def test_the_row_carries_the_label_burst_strata_and_files():
    given = {**signals(gemini_presence=0.0, burst_len=4.0), "burst_id": Signal(None, f"{DEP}:t1"), "gemini_size": Signal(0.25, "tiny")}
    row = miss_row([human("m1")], given, {"id": "m1", "file_path": "originals/m1.jpg"}, {"preview_url": "https://r/p.jpg", "animal_crop_url": None})
    assert row == {
        "media_id": "m1",
        "deployment_id": DEP,
        "burst_id": f"{DEP}:t1",
        "missed_by": "gemini",
        "recovered_by": "human",
        "taxonomy": "",
        "strata": "burst_len=3+;size=tiny",
        "human_label": "Rattus rattus",
        "labelled_by": "reviewer@example.org",
        "labelled_at": "2026-12-06T02:00:00+00:00",
        "notes": "",
        "file_path": "originals/m1.jpg",
        "preview_url": "https://r/p.jpg",
        "animal_crop_url": "",
    }


def test_the_newest_row_of_a_signal_wins():
    evidence = [
        {"media_id": "m1", "signal": "gemini_presence", "value": 1.0, "value_text": None, "computed_at": "2026-12-01T00:00:00+00:00"},
        {"media_id": "m1", "signal": "gemini_presence", "value": 0.0, "value_text": None, "computed_at": "2026-12-05T00:00:00+00:00"},
    ]
    assert latest_signals(evidence)["m1"]["gemini_presence"].value == 0.0


def test_merge_keeps_a_persons_columns_and_only_adds():
    edited = {c: "" for c in COLUMNS} | {"media_id": "m1", "missed_by": "speciesnet", "taxonomy": "camouflage", "notes": "under fern"}
    found = [{c: "" for c in COLUMNS} | {"media_id": "m1", "missed_by": "speciesnet;gemini"}, {c: "" for c in COLUMNS} | {"media_id": "m2"}]
    rows, added = merge([edited], found)
    assert added == 1
    assert rows[0] == edited
    assert [r["media_id"] for r in rows] == ["m1", "m2"]
    assert merge(rows, found) == (rows, 0)


def test_index_round_trip_and_taxonomy_check():
    rows = [
        {c: "" for c in COLUMNS} | {"media_id": "m1", "taxonomy": "small_subject; border"},
        {c: "" for c in COLUMNS} | {"media_id": "m2", "taxonomy": "fog"},
    ]
    assert read_index(write_index(rows)) == rows
    assert bad_taxonomy(rows) == [("m2", "fog")]


def _db() -> FakeDB:
    evidence = [
        {
            "id": "e1",
            "media_id": "m1",
            "deployment_id": DEP,
            "signal": "speciesnet_presence",
            "value": 0.0,
            "value_text": None,
            "source": "speciesnet",
            "computed_at": T,
        },
        {
            "id": "e2",
            "media_id": "m1",
            "deployment_id": DEP,
            "signal": "gemini_presence",
            "value": 1.0,
            "value_text": None,
            "source": "gemini",
            "computed_at": T,
        },
        {
            "id": "e3",
            "media_id": "m2",
            "deployment_id": DEP,
            "signal": "speciesnet_presence",
            "value": 1.0,
            "value_text": None,
            "source": "speciesnet",
            "computed_at": T,
        },
    ]
    return FakeDB(
        {
            "deployments": [{"id": DEP, "project_id": "p1", "deleted_at": None}, {"id": "dep-gone", "project_id": "p1", "deleted_at": T}],
            "media": [
                {"id": "m1", "deployment_id": DEP, "file_path": "originals/m1.jpg", "deleted_at": None},
                {"id": "m2", "deployment_id": DEP, "file_path": "originals/m2.jpg", "deleted_at": None},
                {"id": "m3", "deployment_id": DEP, "file_path": "originals/m3.jpg", "deleted_at": T},
            ],
            "media_assets": [{"media_id": "m1", "preview_url": "https://r/m1.jpg", "animal_crop_url": None}],
            "media_evidence": evidence,
            "observations": [
                ai("m1", "blank"),
                human("m1"),
                ai("m2", "animal"),
                human("m2"),
                ai("m3", "blank"),
                human("m3"),  # a deleted photo
                ai("m4", "blank"),  # no person
            ],
        }
    )


def test_find_misses_reads_the_deployments_live_photos():
    rows = find_misses(_db().client(), [DEP])
    assert [r["media_id"] for r in rows] == ["m1"]
    assert rows[0]["missed_by"] == "speciesnet"
    assert rows[0]["recovered_by"] == "gemini"
    assert rows[0]["preview_url"] == "https://r/m1.jpg"


def test_deployments_of_skips_deleted_ones():
    assert deployments_of(_db().client(), ["p1"]) == [DEP]
    assert deployments_of(_db().client(), []) == []


def test_export_appends_keeps_edits_and_snapshots_once(tmp_path: Path):
    db = _db()
    summary = export(db.client(), [DEP], tmp_path)
    assert (summary.found, summary.added, summary.total) == (1, 1, 1)
    index = tmp_path / "index.csv"
    rows = read_index(index.read_text(encoding="utf-8"))
    rows[0]["taxonomy"] = "camouflage"
    index.write_text(write_index(rows), encoding="utf-8", newline="\n")

    db.tables["observations"] = [o for o in db.tables["observations"] if o["id"] != "m1-human"] + [human("m1", "blank")]
    again = export(db.client(), [DEP], tmp_path, "2026-12-06")
    assert (again.found, again.added, again.total, again.no_longer_missed) == (0, 0, 1, 1)
    assert read_index(index.read_text(encoding="utf-8"))[0]["taxonomy"] == "camouflage"
    snapshot = tmp_path / "snapshots" / "2026-12-06" / "index.csv"
    assert snapshot.read_text(encoding="utf-8") == index.read_text(encoding="utf-8")
    with pytest.raises(FileExistsError):
        export(db.client(), [DEP], tmp_path, "2026-12-06")
