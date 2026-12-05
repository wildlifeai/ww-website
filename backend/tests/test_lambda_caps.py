# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Request caps that keep a route inside Lambda's 6 MB answer and 30 s (#457), and only there.

``POST /api/exif/parse`` takes 25 photos a call, counted before any upload key is read.
``POST /api/brain/clusters/multi`` needs no cap on Lambda: it places only the grid's page, 1,000
photos at most, whatever the selection holds (#474).
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.dependencies import get_current_user
from app.domain.pipeline import read_by_media
from app.main import app
from app.routers import brain, exif
from app.schemas import brain as brain_schemas
from app.services.incoming import IncomingError
from tests.fake_postgrest import FakeDB

USER = SimpleNamespace(id="u0000000-0000-4000-8000-000000000001", email="t@wildlife.ai", app_metadata={}, user_metadata={})
DEPS = ["d0000000-0000-4000-8000-000000000001", "d0000000-0000-4000-8000-000000000002"]
WHEN = "2026-11-01T00:00:00+00:00"
LAMBDA_ANSWER_MAX = 6 * 1024 * 1024


# ── clusters/multi ───────────────────────────────────────────────────

PHOTOS = [str(uuid.UUID(int=n + 1)) for n in range(2500)]


def _member(n: int) -> dict:
    row = {"media_id": PHOTOS[n], "deployment_id": DEPS[n % 2], "embedding_run_id": f"r{n % 2}", "cluster_id": n % 3}
    return {**row, "cluster_confidence": 0.9, "is_outlier": n % 10 == 0}


def _run(n: int, deployment_id: str) -> dict:
    return {"id": f"r{n}", "deployment_id": deployment_id, "model_name": "dinov3-vits", "status": "complete", "created_at": WHEN}


@pytest.fixture
def multi(monkeypatch):
    """On Lambda, two deployments, each with a complete run and one cluster row, and 2,500 photos between them."""
    db = FakeDB(
        {
            "embedding_runs": [_run(n, d) for n, d in enumerate(DEPS)],
            "cluster_assignments": [
                {"id": f"c{n}", "deployment_id": d, "embedding_run_id": f"r{n}", "cluster_id": 0, "image_count": 1250, "created_at": WHEN}
                for n, d in enumerate(DEPS)
            ],
            "media_embeddings": [_member(n) for n in range(len(PHOTOS))],
        }
    )
    monkeypatch.setattr(brain, "create_service_client", lambda: db)
    monkeypatch.setattr(brain, "accessible_deployment_ids", AsyncMock(side_effect=lambda user_id, ids: ids))
    monkeypatch.setattr(settings, "WW_LAMBDA_ROLE", "api")
    app.dependency_overrides[get_current_user] = lambda: USER
    yield TestClient(app)
    app.dependency_overrides.pop(get_current_user, None)


def _multi(client: TestClient, media_ids: list[str]):
    return client.post("/api/brain/clusters/multi", json={"deployment_ids": DEPS, "media_ids": media_ids})


def test_clusters_multi_places_only_the_pages_photos_whatever_the_selection_holds(multi):
    page = range(1000, 1100)  # a grid page, past the first 1,000 rows

    body = _multi(multi, [PHOTOS[n] for n in page]).json()

    assert body["error"] is None  # no TOO_MANY_PHOTOS: the answer grows with the page
    data = body["data"]
    assert data["media_clusters"] == {PHOTOS[n]: n % 3 for n in page if n % 10}
    assert sorted(data["outlier_media_ids"]) == sorted(PHOTOS[n] for n in page if n % 10 == 0)
    assert len(data["clusters"]) == 2  # the cluster list stays whole


def test_clusters_multi_takes_up_to_1000_photos(multi):
    limit = brain_schemas.MULTI_CLUSTER_MAX_MEDIA
    assert limit == 1000
    assert _multi(multi, PHOTOS[: limit + 1]).status_code == 422
    assert len(_multi(multi, PHOTOS[:limit]).json()["data"]["media_clusters"]) == 900


def test_clusters_multi_reads_each_photo_id_once_and_skips_placeholders(multi, monkeypatch):
    asked: list[str] = []

    def spy(media_ids, build):
        asked.extend(media_ids)
        return read_by_media(media_ids, build)

    monkeypatch.setattr(brain, "read_by_media", spy)
    # An uploading card's id is not a uuid, and media_embeddings.media_id is: PostgREST would refuse the read.
    body = _multi(multi, [PHOTOS[1], "pending:img_01.jpg", PHOTOS[1], PHOTOS[2]]).json()

    assert asked == [PHOTOS[1], PHOTOS[2]]
    assert body["data"]["media_clusters"] == {PHOTOS[1]: 1, PHOTOS[2]: 2}


def test_a_full_request_answers_well_under_6_mb():
    """Every photo of the largest request in a cluster, the largest form, wrapped and escaped as Lambda answers it."""
    members = {str(uuid.uuid4()): 1234 for _ in range(brain_schemas.MULTI_CLUSTER_MAX_MEDIA)}
    body = {"data": {"clusters": [], "media_clusters": members, "outlier_media_ids": [], "model_groups": []}, "error": None, "meta": {}}
    assert len(json.dumps(json.dumps(body, separators=(",", ":")))) < LAMBDA_ANSWER_MAX * 0.01


# ── exif/parse ───────────────────────────────────────────────────────


@pytest.fixture
def parse(monkeypatch):
    """The parse route with a signed-in caller and the key reader replaced, to see whether it is reached."""
    monkeypatch.setattr(exif, "get_optional_user", AsyncMock(return_value=USER))
    reader = AsyncMock(side_effect=IncomingError(404, "reached the key reader"))
    monkeypatch.setattr(exif, "incoming_files", reader)
    return TestClient(app), reader


def _keys(n: int) -> dict:
    return {"files_key": [f"incoming/{USER.id}/up1/{i}-a.jpg" for i in range(n)]}


def test_parse_on_lambda_refuses_26_photos_before_reading_a_key(parse, monkeypatch):
    client, reader = parse
    monkeypatch.setattr(settings, "WW_LAMBDA_ROLE", "api")
    resp = client.post("/api/exif/parse", data=_keys(26))
    assert resp.status_code == 403
    error = resp.json()["error"]
    assert error["code"] == "IMAGE_LIMIT_EXCEEDED" and "up to 25 images" in error["message"] and "You sent 26" in error["message"]
    reader.assert_not_awaited()


def test_parse_on_lambda_takes_25_and_off_lambda_keeps_its_cap(parse, monkeypatch):
    client, reader = parse
    monkeypatch.setattr(settings, "WW_LAMBDA_ROLE", "api")
    assert client.post("/api/exif/parse", data=_keys(25)).status_code == 404  # past the cap, at the reader
    monkeypatch.setattr(settings, "WW_LAMBDA_ROLE", "")
    assert client.post("/api/exif/parse", data=_keys(26)).status_code == 404
    assert reader.await_count == 2


def test_parse_on_lambda_does_not_ask_an_anonymous_caller_to_log_in_for_more(parse, monkeypatch):
    client, _ = parse
    monkeypatch.setattr(exif, "get_optional_user", AsyncMock(return_value=None))
    monkeypatch.setattr(settings, "WW_LAMBDA_ROLE", "api")
    files = [("files", (f"{i}.jpg", b"jpeg", "image/jpeg")) for i in range(26)]
    message = client.post("/api/exif/parse", files=files).json()["error"]["message"]
    assert "up to 25 images" in message and "log in" not in message
