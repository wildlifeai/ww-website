# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""GPU time on ``annotation_runs`` (#585): the part header's figure, its split by photos, the
row's id derived from the part, and the insert that tolerates a database without the column."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from postgrest.exceptions import APIError

from app.domain import gpu_usage


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ({"gpu_seconds": 12.5}, 12.5),
        ({"gpu_seconds": 3}, 3.0),
        ({"gpu_seconds": 0}, 0.0),
        ({}, None),  # an image that did not time its calls
        ({"gpu_seconds": None}, None),
        ({"gpu_seconds": True}, None),
        ({"gpu_seconds": "4"}, None),
        ({"gpu_seconds": -1}, None),
    ],
)
def test_the_part_header_gives_its_gpu_seconds_or_none(header, expected):
    assert gpu_usage.gpu_seconds_of(header) == expected


def test_gpu_time_is_shared_by_photos():
    assert gpu_usage.split_by_photos(8.0, {"a": 3, "b": 1}) == {"a": 6.0, "b": 2.0}
    assert gpu_usage.split_by_photos(None, {"a": 3}) == {"a": None}
    assert gpu_usage.split_by_photos(8.0, {"a": 0}) == {"a": None}
    assert gpu_usage.split_by_photos(8.0, {}) == {}


def test_a_run_id_is_the_same_for_the_same_part_and_deployment():
    first = gpu_usage.run_id("lease", "job", "1", "dep")
    assert first == gpu_usage.run_id("lease", "job", "1", "dep")
    assert first != gpu_usage.run_id("lease", "job", "2", "dep")
    assert first != gpu_usage.run_id("lease", "job", "1", "other")


class Svc:
    """``annotation_runs`` inserts that raise ``errors`` in turn, then succeed."""

    def __init__(self, *errors: Exception):
        self.errors, self.rows = list(errors), []

    def table(self, name):
        assert name == "annotation_runs"
        return self

    def insert(self, row):
        self.pending = row
        return self

    def execute(self):
        if self.errors:
            raise self.errors.pop(0)
        self.rows.append(self.pending)


ROW = {"id": "r1", "deployment_id": "dep", "run_type": "ai_inference", "gpu_seconds": 2.0}


def test_a_run_is_inserted_once():
    svc = Svc()
    assert gpu_usage.insert_run(svc, dict(ROW)) == "inserted" and svc.rows == [ROW]
    svc = Svc(APIError({"code": "23505", "message": "duplicate key value violates unique constraint"}))
    assert gpu_usage.insert_run(svc, dict(ROW)) == "exists" and svc.rows == []


@pytest.mark.parametrize(
    "error",
    [
        APIError({"code": "PGRST204", "message": "Could not find the 'gpu_seconds' column of 'annotation_runs' in the schema cache"}),
        APIError({"code": "42703", "message": 'column "gpu_seconds" of relation "annotation_runs" does not exist'}),
    ],
)
def test_a_database_without_the_column_gets_the_row_without_it(error):
    svc = Svc(error)
    assert gpu_usage.insert_run(svc, dict(ROW)) == "inserted"
    assert svc.rows == [{k: v for k, v in ROW.items() if k != "gpu_seconds"}]
    # A row that is only there for its GPU time (an embed job's) is not written at all.
    svc = Svc(error)
    assert gpu_usage.insert_run(svc, dict(ROW), without_gpu=False) == "no_column" and svc.rows == []


def test_any_other_error_is_raised():
    with pytest.raises(APIError):
        gpu_usage.insert_run(Svc(APIError({"code": "23514", "message": "chk_annotation_run_provenance"})), dict(ROW))
    # A missing column that is not gpu_seconds is a real fault, not the old schema.
    with pytest.raises(APIError):
        gpu_usage.insert_run(Svc(APIError({"code": "PGRST204", "message": "Could not find the 'config' column"})), dict(ROW))


async def test_run_pipeline_records_the_gpu_time_under_the_id_it_is_given():
    from app.domain import pipeline
    from app.schemas.pipeline import PipelineStepResult, PipelineStepType

    dep = "00000000-0000-0000-0000-0000000000d1"
    inserted: list[dict] = []

    class Query:
        def __init__(self, name):
            self.name, self.rows = name, ([{"id": "m1", "deployment_id": dep, "file_path": "f.jpg"}] if name == "media" else [])

        def __getattr__(self, attr):
            if attr == "not_":
                return self
            return lambda *a, **k: self

        def insert(self, payload):
            if self.name == "annotation_runs":
                inserted.append(payload)
            return self

        def execute(self):
            return type("Result", (), {"data": self.rows})()

    class Svc:
        def table(self, name):
            return Query(name)

    class Step:
        step_type = PipelineStepType.SPECIESNET

        async def run(self, media, deployment_id, config):
            return PipelineStepResult(step=self.step_type, media_processed=len(media))

    run_id = gpu_usage.run_id("lease", "job", "1", dep)
    with patch.object(pipeline, "create_service_client", lambda: Svc()), patch.object(pipeline, "get_step", lambda t: Step()):
        await pipeline.run_pipeline(dep, [PipelineStepType.SPECIESNET], only_unannotated=False, gpu_seconds=4.5, annotation_run_id=run_id)
        await pipeline.run_pipeline(dep, [PipelineStepType.SPECIESNET], only_unannotated=False)

    assert inserted[0]["id"] == run_id and inserted[0]["gpu_seconds"] == 4.5
    assert "gpu_seconds" not in inserted[1] and inserted[1]["id"] != run_id  # off the cluster: NULL, a new id
