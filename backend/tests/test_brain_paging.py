# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Wildlife Brain reads page past PostgREST's 1,000-row cap.

A read without ``.range()`` stops at 1,000 rows without an error, so confirming a cluster of
more than 1,000 photos labelled only 1,000 of them (pinned in ``test_human_verdicts.py``), and
UMAP drew only 1,000 points. The runs, clusters and deployments a Brain read lists, and the
pipeline's reads by photo, do the same (#599).
"""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.authz import require_deployment_access
from app.config import settings
from app.dependencies import get_current_user
from app.domain import classifiers, embedding_lifecycle, media_resolver, pipeline
from app.domain.pipeline import read_by_media
from app.main import app
from app.routers import brain
from app.services.bioclip_service import CropPrediction
from app.services.db_utils import read_all
from tests.fake_postgrest import FakeDB

MEMBERS = [{"media_id": f"m{i:05d}"} for i in range(2345)]


class _Query:
    """One query: chains like supabase-py and, like PostgREST, returns 1,000 rows at most."""

    def __init__(self, table: str):
        self.table, self.bounds = table, None

    def __getattr__(self, _name):  # select, eq, order, ...: chain
        return lambda *a, **k: self

    def range(self, start: int, end: int):
        self.bounds = (start, end)
        return self

    def execute(self):
        if self.table == "media_embeddings":
            start, end = self.bounds or (0, 999)
            return SimpleNamespace(data=MEMBERS[start : min(end, start + 999) + 1])
        return SimpleNamespace(data=[])


class _DB:
    def table(self, name):
        return _Query(name)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(brain, "create_service_client", lambda: _DB())
    overrides = {
        get_current_user: lambda: SimpleNamespace(id="u1", email="u@ww.ai"),
        require_deployment_access: lambda: None,
    }
    app.dependency_overrides.update(overrides)
    yield TestClient(app)
    for dep in overrides:
        app.dependency_overrides.pop(dep, None)


def test_read_all_pages_until_a_short_page():
    assert len(read_all(lambda: _DB().table("media_embeddings").select("media_id").order("media_id"))) == len(MEMBERS)


def test_umap_returns_every_point_past_1000(client):
    r = client.get("/api/brain/umap/d1")
    assert r.status_code == 200
    assert r.json()["data"]["count"] == len(MEMBERS)


# ── Runs, clusters and deployments past 1,000 rows (#599) ─────────────

D_NEW, D_OLD = "d0000000-0000-4000-8000-000000000001", "d0000000-0000-4000-8000-000000000002"
WHEN = "2026-11-01T00:00:00+00:00"


def _run(run_id: str, deployment_id: str, created_at: str) -> dict:
    return {"id": run_id, "deployment_id": deployment_id, "model_name": "dinov3-vits", "status": "complete", "created_at": created_at}


def _cluster(n: int, run_id: str, deployment_id: str) -> dict:
    return {
        "id": f"c{n:05d}",
        "deployment_id": deployment_id,
        "embedding_run_id": run_id,
        "cluster_id": n,
        "image_count": n % 7 + 1,
        "created_at": WHEN,
    }


@pytest.fixture
def fake_db(monkeypatch):
    """Point the Brain routes at a FakeDB, which returns 1,000 rows a read as PostgREST does."""
    holder = {}
    monkeypatch.setattr(brain, "create_service_client", lambda: holder["db"])
    monkeypatch.setattr(brain, "accessible_deployment_ids", AsyncMock(side_effect=lambda user_id, ids: ids))
    monkeypatch.setattr(settings, "WW_LAMBDA_ROLE", "")  # no photo cap
    overrides = {
        get_current_user: lambda: SimpleNamespace(id="u1", email="u@ww.ai", app_metadata={}, user_metadata={}),
        require_deployment_access: lambda: None,
    }
    app.dependency_overrides.update(overrides)
    yield holder
    for dep in overrides:
        app.dependency_overrides.pop(dep, None)


def test_clusters_multi_keeps_a_deployment_whose_latest_run_is_past_row_1000(fake_db):
    # One deployment's 1,000 newer runs put the other's only run at row 1,001, newest first.
    runs = [_run(f"r{i:04d}", D_NEW, f"2026-11-02T00:{i // 60:02d}:{i % 60:02d}+00:00") for i in range(1000)]
    latest = "r0999"
    clusters = [_cluster(n, latest, D_NEW) for n in range(1001)] + [_cluster(5000, "r-old", D_OLD)]
    fake_db["db"] = FakeDB({"embedding_runs": runs + [_run("r-old", D_OLD, WHEN)], "cluster_assignments": clusters, "media_embeddings": []})

    r = TestClient(app).post("/api/brain/clusters/multi", json={"deployment_ids": [D_NEW, D_OLD]})

    assert r.status_code == 200
    data = r.json()["data"]
    assert len(data["clusters"]) == 1002  # every cluster of both latest runs
    assert {c["embedding_run_id"] for c in data["clusters"]} == {latest, "r-old"}
    assert sorted(data["model_groups"][0]["deployment_ids"]) == sorted([D_NEW, D_OLD])


def test_clusters_lists_every_cluster_of_a_run_past_1000(fake_db):
    clusters = [_cluster(n, "r1", D_NEW) for n in range(1001)]
    fake_db["db"] = FakeDB({"embedding_runs": [_run("r1", D_NEW, WHEN)], "cluster_assignments": clusters})

    r = TestClient(app).get(f"/api/brain/clusters/{D_NEW}")

    assert r.status_code == 200
    counts = [c["image_count"] for c in r.json()["data"]["clusters"]]
    assert len(counts) == 1001
    assert counts == sorted(counts, reverse=True)  # largest first, as before


def _deployments(n: int) -> list[dict]:
    return [{"id": f"d{i:05d}", "project_id": "p1" if i % 2 else "p2", "deleted_at": None, "created_at": WHEN} for i in range(n)]


async def test_reprocess_covers_every_deployment_past_1000(monkeypatch):
    db = FakeDB({"deployments": _deployments(2500)})
    monkeypatch.setattr("app.services.supabase_client.create_service_client", lambda: db)

    assert len(await embedding_lifecycle.live_deployment_ids()) == 2500
    assert len(await embedding_lifecycle.project_deployment_ids("p1")) == 1250


async def test_compare_runs_counts_every_cluster_past_1000(monkeypatch):
    clusters = [{**_cluster(n, "rb", D_NEW), "is_outlier_cluster": False} for n in range(1001)]
    db = FakeDB({"cluster_assignments": clusters})
    monkeypatch.setattr("app.services.supabase_client.create_service_client", lambda: db)

    result = await embedding_lifecycle.compare_runs("ra", "rb")

    assert result["run_b"]["clusters"] == 1001
    assert result["cluster_delta"] == 1001


def test_read_by_media_reads_every_row_of_every_chunk_of_ids():
    ids = [f"m{i:04d}" for i in range(250)]  # three chunks of ids
    rows = [{"id": f"o{i:05d}", "media_id": ids[i % 2], "source_model_version": "v1"} for i in range(1200)]  # 1,200 in chunk one
    rows.append({"id": "o99999", "media_id": ids[249], "source_model_version": "v1"})  # one in chunk three
    db = FakeDB({"observations": rows})

    found = read_by_media(
        ids, lambda chunk: db.table("observations").select("media_id").in_("media_id", chunk).eq("source_model_version", "v1").order("id")
    )

    assert len(found) == 1201


def _speciesnet_rows(media_ids: list[str]) -> list[dict]:
    """Confident SpeciesNet animal rows with a crop each, ``o00000`` on, in the order given."""
    base = {"deployment_id": "d1", "source_type": "ai", "observation_type": "animal", "source_model_version": "speciesnet-v4.0.1a"}
    box = {"bbox_x": 0.1, "bbox_y": 0.1, "bbox_w": 0.2, "bbox_h": 0.2, "confidence": 0.9, "deleted_at": None}
    return [{**base, **box, "id": f"o{i:05d}", "media_id": m, "crop_url": f"crop://o{i:05d}"} for i, m in enumerate(media_ids)]


@pytest.fixture
def classify_offline(monkeypatch):
    """Every photo or crop reads as a few bytes, and nothing old is deleted."""

    async def resolve(url, size="full", media=None):
        return b"jpeg", "image/jpeg"

    monkeypatch.setattr(media_resolver, "resolve_media", resolve)
    monkeypatch.setattr(pipeline, "delete_superseded_ai_observations", lambda *a: None)


async def test_per_crop_classifier_reads_every_detection_past_1000(monkeypatch, classify_offline):
    db = FakeDB({"observations": _speciesnet_rows(["m1"] * 1001)})
    monkeypatch.setattr(pipeline, "create_service_client", lambda: db)
    crops: list[str] = []

    class Classifier:
        name = "bioclip"

        async def classify(self, paths, config):
            crops.extend(paths)
            return []

    step = pipeline.BioCLIPStep()
    await step._refine_crops_per_detection([{"id": "m1", "deployment_id": "d1"}], "d1", {}, Classifier(), "bioclip-v1", 0.0, time.monotonic())

    assert len(crops) == 1001  # every detection's crop, not the first 1,000


async def test_classifier_skips_a_photo_whose_confident_speciesnet_row_is_past_1000(monkeypatch, classify_offline):
    # m1 holds 1,000 confident SpeciesNet rows, so m2's one row is the 1,001st.
    db = FakeDB({"observations": _speciesnet_rows(["m1"] * 1000 + ["m2"]), "media_assets": []})
    monkeypatch.setattr(pipeline, "create_service_client", lambda: db)
    monkeypatch.setattr(settings, "FF_BIOCLIP_ENABLED", True)
    monkeypatch.setattr(settings, "FF_PER_CROP_CLASSIFY_ENABLED", False)

    class Classifier:
        name = "bioclip"
        version = "bioclip-v1"

        async def classify(self, paths, config):
            return [CropPrediction(filepath=p, scientific_name="Felis catus", common_name=None, score=0.9, rank="species") for p in paths]

    monkeypatch.setitem(classifiers._REGISTRY, "bioclip", Classifier)
    media = [{"id": m, "deployment_id": "d1", "file_path": f"s3://bucket/{m}.jpg"} for m in ("m1", "m2")]

    result = await pipeline.BioCLIPStep().run(media, "d1", {})

    assert result.observations_created == 0  # both photos already carry a confident SpeciesNet label
