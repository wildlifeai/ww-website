# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The inference split: results parts, the precomputed providers, the cluster job, ingest, and parity.

The parity tests run the real pipeline steps twice on the same fixture photos, once with the
models answering in-process and once from a results part the cluster code wrote, and require
identical observation rows. The models are fakes at the service boundary (deterministic in
the image bytes), so CI needs no weights.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from app.config import settings
from app.domain import gpu_usage
from app.jobs import batch_infer, ingest
from app.services import bioclip_service, dinov3, inference_cache, locks, object_store, speciesnet_service
from app.services.bioclip_service import CropPrediction
from app.services.speciesnet_service import Detection, ImagePrediction

DEP = "d0000000-0000-4000-8000-0000000000aa"
JOB = "a0000000-0000-4000-8000-0000000000aa"
LEASE = "1ea5e000-0000-4000-8000-0000000000aa"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(locks, "_lease_client", lambda: None)
    monkeypatch.setattr(settings, "OBJECT_STORE_BACKEND", "local")
    monkeypatch.setattr(settings, "LOCAL_OBJECT_STORE_DIR", str(tmp_path / "objects"))


def _photo(seed: int) -> bytes:
    img = Image.new("RGB", (64, 48), (seed * 40 % 256, seed * 90 % 256, 120))
    img.putpixel((seed % 64, seed % 48), (255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)
    return buf.getvalue()


PHOTOS = {f"m000000{n}-0000-4000-8000-000000000000": _photo(n) for n in range(1, 4)}


def _h(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FakeSpeciesNet:
    """Two animals per photo, boxes and scores from the bytes."""

    version = speciesnet_service.SPECIESNET_VERSION

    async def predict(self, image_paths):
        out = []
        for path in image_paths:
            h = _h(Path(path).read_bytes())
            a, b = int(h[:2], 16) / 2550, int(h[2:4], 16) / 2550
            dets = [
                Detection("1", "animal", 0.9, (0.1 + a, 0.1, 0.3, 0.4)),
                Detection("1", "animal", 0.55, (0.5, 0.4 + b, 0.2, 0.25)),
            ]
            out.append(ImagePrediction(path, dets, f"genus species{h[:4]}", f"animal {h[:4]}", 0.8, {"species": f"species{h[:4]}"}))
        return out


class FakeBioCLIP:
    version = bioclip_service.BIOCLIP_VERSION

    async def predict(self, image_paths, labels=None, rank="species", keys=None):
        out = []
        for path in image_paths:
            h = _h(Path(path).read_bytes())
            out.append(CropPrediction(path, f"bioclip {h[:6]}", f"common {h[:6]}", 0.5 + int(h[:2], 16) / 600, rank))
        return out


class FakeDino:
    def __init__(self, name=None):
        from app.registries.embedding_registry import get_model_spec

        self.model_name = name or settings.EMBEDDING_DEFAULT_MODEL
        self.dim = get_model_spec(self.model_name).embedding_dim
        self.version = "fake"

    async def embed(self, images, keys=None):
        return [[int(_h(img)[i % 64], 16) / 15 for i in range(self.dim)] for img in images]


FAKES = batch_infer.Models(speciesnet=FakeSpeciesNet, bioclip=FakeBioCLIP, dinov3=FakeDino)


# ── the results part ─────────────────────────────────────────────────


def test_a_part_round_trips_and_checks_its_contract_lease_and_job():
    records = [{"media_id": "m1", "deployment_id": DEP, "speciesnet": None, "bioclip": [{"bbox": [0.1, 0.2, 0.3, 0.4], "score": 0.7}]}]
    data = inference_cache.encode_part({"lease_id": LEASE, "job_id": JOB, "part": 1, "kind": "annotate"}, records)
    part = inference_cache.decode_part(data, lease_id=LEASE, job_id=JOB)
    assert part.records == records
    assert ("m1", (0.1, 0.2, 0.3, 0.4)) in part.bioclip
    with pytest.raises(inference_cache.ContractMismatch):
        inference_cache.decode_part(data, lease_id="another-lease")
    with pytest.raises(inference_cache.ContractMismatch):
        inference_cache.decode_part(data, job_id="another-job")
    old = gzip.compress(json.dumps({"contract": 0, "lease_id": "x", "job_id": "y"}).encode())
    with pytest.raises(inference_cache.ContractMismatch):
        inference_cache.decode_part(old)


def test_unreadable_photos_are_kept_out_of_the_run():
    part = inference_cache.ResultsPart(
        header={}, records=[{"media_id": "m1", "deployment_id": DEP}, {"media_id": "m2", "deployment_id": DEP, "error": "download: 404"}]
    )
    assert part.by_deployment() == {DEP: ["m1"]} and part.media_ids == ["m1"]


def test_bbox_keys_survive_a_float_round_trip():
    assert inference_cache.bbox_key([0.1 + 1e-12, 0.2, 0.3, 0.4]) == inference_cache.bbox_key((0.1, 0.2, 0.3, 0.4))


async def test_getters_answer_from_the_part_only_while_it_is_active():
    part = inference_cache.ResultsPart(header={"bioclip_rank": "species"}, records=[])
    assert not isinstance(speciesnet_service.get_speciesnet_service(), inference_cache.PrecomputedSpeciesNet)
    with inference_cache.use(part):
        assert isinstance(speciesnet_service.get_speciesnet_service(), inference_cache.PrecomputedSpeciesNet)
        assert isinstance(bioclip_service.get_bioclip_service(), inference_cache.PrecomputedBioCLIP)
        assert isinstance(dinov3.get_dinov3_service(), inference_cache.PrecomputedDinoV3)
    assert inference_cache.active() is None


async def test_precomputed_bioclip_refuses_other_labels_or_missing_keys():
    provider = inference_cache.PrecomputedBioCLIP(inference_cache.ResultsPart(header={"bioclip_rank": "species"}, records=[]))
    with pytest.raises(inference_cache.ContractMismatch):
        await provider.predict(["a.jpg"], labels=["cat"], keys=[("m", None)])
    with pytest.raises(inference_cache.ContractMismatch):
        await provider.predict(["a.jpg"])
    assert await provider.predict(["a.jpg"], keys=[("m", None)]) == []
    assert provider.part.misses["bioclip"] == 1


async def test_precomputed_dinov3_checks_ids_and_dimensions():
    dim = FakeDino().dim
    part = inference_cache.ResultsPart(header={}, records=[{"media_id": "m1", "dinov3": [0.0] * dim}, {"media_id": "m2", "dinov3": [0.0] * 3}])
    provider = inference_cache.PrecomputedDinoV3(part)
    assert await provider.embed([b""], keys=["m1"]) == [[0.0] * dim]
    for keys in (["m2"], ["m9"], None):
        with pytest.raises(inference_cache.ContractMismatch):
            await provider.embed([b""], keys=keys)


# ── the cluster job ──────────────────────────────────────────────────


class FakeApi:
    """The lease endpoints in memory, one lease of one annotate job; ``paged_items`` answers the items pages."""

    def __init__(self, manifest: dict, paged_items: list[dict] | None = None):
        self.manifest, self.parts, self.calls = manifest, {}, []
        self.served = False
        self.paged_items = paged_items or []

    async def post(self, path: str, body: dict) -> dict:
        self.calls.append((path, body))
        if path == "/api/worker/lease":
            if self.served:
                return {"lease_id": None}
            self.served = True
            return self.manifest
        if path.endswith("/part"):
            return {"method": "PUT", "path": f"/parts/{body['job_id']}/{body['part']}", "headers": {}}
        return {}

    async def get(self, path: str, params: dict) -> dict:
        self.calls.append((path, params))
        start = params["offset"]
        return {"items": self.paged_items[start : start + params["limit"]], "offset": start, "total": len(self.paged_items)}

    async def fetch(self, item: dict) -> bytes:
        if item["media_id"] not in PHOTOS:
            raise OSError("404")
        return PHOTOS[item["media_id"]]

    async def put(self, target: dict, data: bytes) -> None:
        self.parts[target["path"]] = data


def _manifest(items, kind="annotate", per_detection=True, models=None):
    config = {"confidence_threshold": 0.2, "per_detection": per_detection, "bioclip_rank": "species", "bioclip_labels": None}
    from app.domain.pipeline import DetectionCutoffs

    config.update(DetectionCutoffs.from_config(config).as_config())
    return {
        "lease_id": LEASE,
        "heartbeat_seconds": 3600,
        "part_max_photos": 2,
        "jobs": [{"job_id": JOB, "kind": kind, "models": models or {"speciesnet": True, "bioclip": True}, "config": config, "items": items}],
    }


async def test_the_cluster_job_uploads_parts_reports_failures_and_stops_when_the_queue_is_empty(tmp_path):
    items = [{"media_id": m, "deployment_id": DEP, "path": f"/media/{m}"} for m in PHOTOS] + [
        {"media_id": "gone", "deployment_id": DEP, "path": "/x"}
    ]
    api = FakeApi(_manifest(items))
    assert await batch_infer.run(api, tmp_path / "work", FAKES) == 1  # pyright: ignore[reportArgumentType]

    assert sorted(api.parts) == [f"/parts/{JOB}/1", f"/parts/{JOB}/2"]
    done = [b for p, b in api.calls if p.endswith("/done")][0]
    assert done == {"jobs": [{"job_id": JOB, "parts_total": 2, "failed_media": ["gone"]}]}
    completes = [b["part"] for p, b in api.calls if p.endswith("/part/complete")]
    assert completes == [1, 2]
    second = inference_cache.decode_part(api.parts[f"/parts/{JOB}/2"], lease_id=LEASE, job_id=JOB)
    assert [r.get("error", "").startswith("download") for r in second.records] == [False, True]
    first = inference_cache.decode_part(api.parts[f"/parts/{JOB}/1"])
    assert all(r["speciesnet"] and len(r["bioclip"]) == 2 for r in first.records)
    assert not list((tmp_path / "work").iterdir())  # the photos are cleaned up after each part


async def test_the_cluster_job_times_each_parts_model_calls_with_the_models_loaded(tmp_path, monkeypatch):
    """#585: a part's header carries its model calls' time, the models loaded before the clock starts."""
    from types import SimpleNamespace

    events: list[str] = []

    class Loaded(FakeSpeciesNet):
        def load(self):
            events.append("load")

        async def predict(self, image_paths):
            events.append("predict")
            return await super().predict(image_paths)

    clock = iter([100.0, 102.25, 200.0, 201.0])
    monkeypatch.setattr(batch_infer, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    api = FakeApi(_manifest([{"media_id": m, "deployment_id": DEP, "path": f"/media/{m}"} for m in PHOTOS]))
    models = batch_infer.Models(speciesnet=Loaded, bioclip=FakeBioCLIP, dinov3=FakeDino)
    assert await batch_infer.run(api, tmp_path / "work", models) == 1  # pyright: ignore[reportArgumentType]

    headers = [inference_cache.decode_part(api.parts[f"/parts/{JOB}/{n}"]).header for n in (1, 2)]
    assert [h["gpu_seconds"] for h in headers] == [2.25, 1.0]
    assert events == ["load", "predict", "load", "predict"]


async def test_annotate_gives_speciesnet_each_photos_deployment_point(tmp_path):
    """#714: the lease's points reach SpeciesNet, one per photo; without them it is called as before."""
    seen: list = []

    class Located(FakeSpeciesNet):
        async def predict(self, image_paths, locations=None):
            seen.append(locations)
            return await super().predict(image_paths)

    fetched = []
    for n, (mid, dep) in enumerate([("m1", DEP), ("m2", "elsewhere")]):
        path = tmp_path / f"{mid}.jpg"
        path.write_bytes(bytes([n + 1]) * 16)
        fetched.append({"media_id": mid, "deployment_id": dep, "local_path": str(path), "bytes": path.read_bytes()})
    models = batch_infer.Models(speciesnet=Located, bioclip=FakeBioCLIP, dinov3=FakeDino)  # pyright: ignore[reportArgumentType]

    job = {"models": {"speciesnet": True}, "config": {"locations": {DEP: [-41.29, 174.78]}}}
    records = await batch_infer.infer_annotate(fetched, job, models, tmp_path)
    await batch_infer.infer_annotate(fetched, {"models": {"speciesnet": True}, "config": {}}, models, tmp_path)

    assert seen == [[[-41.29, 174.78], None], None]
    assert all(r["speciesnet"] for r in records)


def test_the_cluster_job_keeps_one_dinov3_per_model(monkeypatch):
    """A new DINOv3 service per part loaded the weights again for every part, inside its timing."""
    monkeypatch.setattr(dinov3, "DinoV3Service", FakeDino)
    models = batch_infer.default_models()
    assert models.dinov3(None) is models.dinov3(None)


async def test_the_cluster_job_asks_for_pages_and_reads_each_part_just_before_it(tmp_path):
    """#457: the photos of a paged job come a part at a time, so their URLs are signed just before use."""
    items = [{"media_id": m, "deployment_id": DEP, "path": f"/media/{m}"} for m in PHOTOS] + [
        {"media_id": "gone", "deployment_id": DEP, "path": "/x"}
    ]
    manifest = _manifest([])
    job = manifest["jobs"][0]
    del job["items"]
    job["items_total"] = len(items)
    api = FakeApi(manifest, paged_items=items)
    assert await batch_infer.run(api, tmp_path / "work", FAKES) == 1  # pyright: ignore[reportArgumentType]

    assert api.calls[0] == ("/api/worker/lease", {"slurm_job_id": "", "paged": True})
    paths = [p for p, _ in api.calls]
    page_path = f"/api/worker/lease/{LEASE}/items/{JOB}"
    assert [b for p, b in api.calls if p == page_path] == [{"offset": 0, "limit": 2}, {"offset": 2, "limit": 2}]
    second_page = len(paths) - 1 - paths[::-1].index(page_path)
    assert paths.index(f"/api/worker/lease/{LEASE}/part/complete") < second_page
    done = [b for p, b in api.calls if p.endswith("/done")][0]
    assert done == {"jobs": [{"job_id": JOB, "parts_total": 2, "failed_media": ["gone"]}]}


class ScriptedApi(FakeApi):
    """FakeApi whose lease route gives ``answers`` in turn."""

    def __init__(self, answers: list[dict]):
        super().__init__({})
        self.answers = list(answers)

    async def post(self, path: str, body: dict) -> dict:
        if path == "/api/worker/lease":
            self.calls.append((path, body))
            return self.answers.pop(0)
        return await super().post(path, body)


@pytest.mark.parametrize("grouping", [True, False])
async def test_the_cluster_job_asks_again_while_the_api_says_a_grouping_may_follow(tmp_path, grouping):
    """#572: the annotate job it ran is still being ingested; the grouping it queues, if any, runs in this job."""
    photos = [{"media_id": m, "deployment_id": DEP, "path": f"/media/{m}"} for m in PHOTOS]
    crops = [{"media_id": m, "deployment_id": DEP, "url": f"https://crops/{m}"} for m in PHOTOS]
    wait = {"lease_id": None, "awaiting": [JOB], "retry_after_seconds": 0.01}
    then = [_manifest(crops, kind="embed", models={"dinov3": settings.EMBEDDING_DEFAULT_MODEL})] if grouping else []
    api = ScriptedApi([_manifest(photos), wait, wait, *then, {"lease_id": None}])

    assert await batch_infer.run(api, tmp_path / "work", FAKES) == 1 + len(then)  # pyright: ignore[reportArgumentType]
    assert not api.answers  # it stopped at the bare null, not before
    assert len([p for p, _ in api.calls if p.endswith("/done")]) == 1 + len(then)


async def test_the_cluster_job_exits_when_the_api_leaves_the_grouping_to_the_next_run(tmp_path):
    """#629: the ingest and grouping cannot end before the deadline, so the GPU is freed, with the reason logged."""
    from structlog.testing import capture_logs

    photos = [{"media_id": m, "deployment_id": DEP, "path": f"/media/{m}"} for m in PHOTOS]
    wait = {"lease_id": None, "awaiting": [JOB], "retry_after_seconds": 0.01}
    api = ScriptedApi([_manifest(photos), wait, {"lease_id": None, "grouping_at_next_run": [JOB]}])

    with capture_logs() as logs:
        assert await batch_infer.run(api, tmp_path / "work", FAKES) == 1  # pyright: ignore[reportArgumentType]
    assert not api.answers
    assert [e["jobs"] for e in logs if e["event"] == "batch_grouping_at_next_run"] == [[JOB]]


def _in_an_hour_nz() -> str:
    """An end time as ``date -Is`` writes it on a node in New Zealand daylight time, an hour from now."""
    return (datetime.now(timezone.utc) + timedelta(hours=1)).astimezone(timezone(timedelta(hours=13))).isoformat(timespec="seconds")


@pytest.mark.parametrize("value", ["in an hour", "", "2026-12-03T14:20:00", "Unknown"])
async def test_every_lease_request_carries_the_slurm_jobs_deadline(tmp_path, monkeypatch, value):
    """#619: ww_infer.sl passes the end time; one it could not read (no offset, squeue's "Unknown") is left out."""
    value = _in_an_hour_nz() if value == "in an hour" else value
    sent = value if value.endswith("+13:00") else None
    monkeypatch.setenv("WW_JOB_DEADLINE", value)
    photos = [{"media_id": m, "deployment_id": DEP, "path": f"/media/{m}"} for m in PHOTOS]
    wait = {"lease_id": None, "awaiting": [JOB], "retry_after_seconds": 0.01}
    api = ScriptedApi([_manifest(photos), wait, {"lease_id": None}])

    assert await batch_infer.run(api, tmp_path / "work", FAKES) == 1  # pyright: ignore[reportArgumentType]
    requests = [b for p, b in api.calls if p == "/api/worker/lease"]
    assert len(requests) == 3
    assert all(r == {"slurm_job_id": "", "paged": True, **({"deadline": sent} if sent else {})} for r in requests)


def _refused(status: int, body: dict | None = None) -> httpx.HTTPStatusError:
    """An answer that is not 2xx, as ``Api`` raises it; a gateway's 503 has no ``retry_after_seconds``."""
    request = httpx.Request("POST", "https://api.test/api/worker/x")
    response = httpx.Response(status, json=body if body is not None else {"message": "Service Unavailable"}, request=request)
    return httpx.HTTPStatusError(f"{status}", request=request, response=response)


class FlakyApi(ScriptedApi):
    """ScriptedApi whose calls first meet ``failures[path suffix]`` in turn (``PUT`` for an upload); ``tries`` lists every try."""

    def __init__(self, answers: list[dict], failures: dict[str, list[BaseException]]):
        super().__init__(answers)
        self.failures, self.tries = failures, []

    def _maybe_fail(self, what: str) -> None:
        self.tries.append(what)
        for suffix, errors in self.failures.items():
            if what.endswith(suffix) and errors:
                raise errors.pop(0)

    async def post(self, path: str, body: dict) -> dict:
        self._maybe_fail(path)
        return await super().post(path, body)

    async def put(self, target: dict, data: bytes) -> None:
        self._maybe_fail("PUT")
        await super().put(target, data)


@pytest.fixture
def quick_retries(monkeypatch):
    """The API's pace, which a gateway's answer does not state, at 10 ms."""
    from app.domain import batch_lease

    monkeypatch.setattr(batch_lease, "RETRY_AFTER_SECONDS", 0.01)


def _photo_items() -> list[dict]:
    return [{"media_id": m, "deployment_id": DEP, "path": f"/media/{m}"} for m in PHOTOS]


async def test_a_5xx_or_a_dropped_connection_on_the_lease_leaves_the_job_asking_again(tmp_path, quick_retries):
    """#628: 1 Dec 2026 on dev, one 503 from API Gateway ended Slurm job 11207705."""
    database_down = {"lease_id": None, "retry_after_seconds": 0.01}  # the API's own answer (#628)
    failures: dict[str, list[BaseException]] = {"/api/worker/lease": [_refused(503), httpx.ConnectError("dropped"), _refused(504)]}
    api = FlakyApi([database_down, _manifest(_photo_items()), {"lease_id": None}], failures)

    assert await batch_infer.run(api, tmp_path / "work", FAKES) == 1  # pyright: ignore[reportArgumentType]
    assert api.tries.count("/api/worker/lease") == 6 and not api.answers
    assert len([p for p, _ in api.calls if p.endswith("/done")]) == 1


async def test_a_refused_part_upload_is_sent_again_and_never_dropped(tmp_path, quick_retries):
    """The target is asked for again with its PUT; part complete and done are sent again too."""
    failures: dict[str, list[BaseException]] = {
        "/part": [_refused(503, {"retry_after_seconds": 0.01})],  # the API's own 503, with its pace
        "PUT": [_refused(503)],  # S3's SlowDown
        "/part/complete": [httpx.ReadTimeout("slow")],
        "/done": [_refused(502)],
    }
    api = FlakyApi([_manifest(_photo_items()), {"lease_id": None}], failures)

    assert await batch_infer.run(api, tmp_path / "work", FAKES) == 1  # pyright: ignore[reportArgumentType]
    assert sorted(api.parts) == [f"/parts/{JOB}/1", f"/parts/{JOB}/2"]
    assert [b["part"] for p, b in api.calls if p.endswith("/part/complete")] == [1, 2]
    assert len([t for t in api.tries if t.endswith("/part")]) == 2 + 2  # one 503, one PUT refused
    assert [b for p, b in api.calls if p.endswith("/done")] == [{"jobs": [{"job_id": JOB, "parts_total": 2, "failed_media": []}]}]


async def test_the_job_stops_asking_at_its_deadline_and_leaves_the_lease_to_expire(tmp_path, monkeypatch):
    """Past the deadline Slurm would stop it anyway: no done, so the reaper requeues the lease's jobs."""
    from app.domain import batch_lease

    monkeypatch.setattr(batch_lease, "RETRY_AFTER_SECONDS", 0.2)
    monkeypatch.setenv("WW_JOB_DEADLINE", (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat())
    api = FlakyApi([_manifest(_photo_items())], {"PUT": [_refused(503) for _ in range(50)]})

    assert await batch_infer.run(api, tmp_path / "work", FAKES) == 0  # pyright: ignore[reportArgumentType]
    assert 2 <= api.tries.count("PUT") <= 6
    assert not [p for p, _ in api.calls if p.endswith("/done")]


@pytest.mark.parametrize("status", [400, 401, 409, 500])
async def test_a_refusal_is_not_sent_again(tmp_path, quick_retries, status):
    """Only a 502, 503 or 504, or no answer, means ask again."""
    api = FlakyApi([_manifest(_photo_items())], {"/api/worker/lease": [_refused(status)]})
    with pytest.raises(httpx.HTTPStatusError):
        await batch_infer.run(api, tmp_path / "work", FAKES)  # pyright: ignore[reportArgumentType]
    assert api.tries == ["/api/worker/lease"]


async def test_fetch_follows_the_apis_redirect_without_the_token():
    """An original too large for the API's answer comes from a presigned copy; the token stays with the API."""
    import httpx

    seen: list[tuple] = []

    def api_side(request: httpx.Request) -> httpx.Response:
        seen.append(("api", request.url.path, request.url.params.get("offset"), request.headers.get("authorization")))
        if request.url.path.endswith("/items/j1"):
            return httpx.Response(200, json={"items": [], "offset": 4, "total": 4})
        return httpx.Response(307, headers={"location": "https://s3.example/buffer/media/abc?sig=1"})

    def plain_side(request: httpx.Request) -> httpx.Response:
        seen.append(("plain", str(request.url), request.headers.get("authorization")))
        return httpx.Response(200, content=b"big-jpeg")

    authed = httpx.AsyncClient(base_url="https://api.example", headers={"Authorization": "Bearer t"}, transport=httpx.MockTransport(api_side))
    plain = httpx.AsyncClient(transport=httpx.MockTransport(plain_side))
    api = batch_infer.Api("https://api.example", "t", authed=authed, plain=plain)
    try:
        assert await api.fetch({"media_id": "m1", "path": "/api/worker/lease/L/media/m1"}) == b"big-jpeg"
        assert (await api.get("/api/worker/lease/L/items/j1", {"offset": 4, "limit": 2}))["total"] == 4
    finally:
        await api.aclose()
    assert seen == [
        ("api", "/api/worker/lease/L/media/m1", None, "Bearer t"),
        ("plain", "https://s3.example/buffer/media/abc?sig=1", None),
        ("api", "/api/worker/lease/L/items/j1", "4", "Bearer t"),
    ]


# ── parity: in-process models versus the cluster's part ──────────────


class FakeSvc:
    """A Supabase client that records inserts and answers the crop reads of the per-crop step."""

    def __init__(self, crop_rows=None):
        self.inserts: dict[str, list[dict]] = {}
        self.crop_rows = crop_rows or []

    def table(self, name):
        return _FakeQuery(self, name)


class _FakeQuery:
    def __init__(self, svc, table):
        self.svc, self.table, self.cols, self.op = svc, table, "", "select"

    def select(self, cols="*", **kw):
        self.cols = cols
        return self

    def insert(self, rows):
        self.op = "insert"
        rows = rows if isinstance(rows, list) else [rows]
        self.svc.inserts.setdefault(self.table, []).extend(rows)
        return self

    @property
    def not_(self):
        return self

    def __getattr__(self, name):
        return lambda *a, **k: self

    def execute(self):
        from types import SimpleNamespace

        if self.op == "select" and self.table == "observations" and "crop_url" in self.cols:
            return SimpleNamespace(data=self.svc.crop_rows, count=0)
        return SimpleNamespace(data=[], count=0)


def _rows(svc: FakeSvc) -> list[dict]:
    """Observation rows minus what differs run to run (ids, times, run ids)."""
    out = []
    for r in svc.inserts.get("observations", []):
        out.append({k: v for k, v in r.items() if k != "id" and "timestamp" not in k and not k.endswith("_at") and k != "run_id"})
    return sorted(out, key=lambda r: json.dumps(r, sort_keys=True, default=str))


async def _cluster_part(tmp_path, per_detection: bool) -> inference_cache.ResultsPart:
    items = [{"media_id": m, "deployment_id": DEP, "path": f"/media/{m}"} for m in PHOTOS]
    manifest = _manifest(items, per_detection=per_detection)
    manifest["part_max_photos"] = 10
    api = FakeApi(manifest)
    await batch_infer.run(api, tmp_path / f"work-{per_detection}", FAKES)  # pyright: ignore[reportArgumentType]
    (data,) = api.parts.values()
    return inference_cache.decode_part(data)


@pytest.fixture
def photos_on_disk(monkeypatch):
    """resolve_media serves the fixture photos, and crops of them as generate_observation_crops stores them."""
    from app.domain.media_registry import CROP_PADDING
    from app.services import image_processing as imgproc

    async def resolve_media(path, size="full", media=None):
        if path.startswith("crop://"):
            mid, box = path[len("crop://") :].split("|")
            return imgproc.crop_bbox(PHOTOS[mid], tuple(json.loads(box)), CROP_PADDING), "image/jpeg"
        return PHOTOS[path], "image/jpeg"

    monkeypatch.setattr("app.domain.media_resolver.resolve_media", resolve_media)
    monkeypatch.setattr(speciesnet_service, "_service", FakeSpeciesNet())
    monkeypatch.setattr(bioclip_service, "_service", FakeBioCLIP())
    monkeypatch.setattr(settings, "FF_BIOCLIP_ENABLED", True)


def _media():
    return [{"id": m, "deployment_id": DEP, "file_path": m, "file_name": f"{m}.jpg"} for m in PHOTOS]


@pytest.mark.parametrize("per_detection", [True, False])
async def test_speciesnet_rows_are_identical_from_the_cluster(tmp_path, monkeypatch, photos_on_disk, per_detection):
    from app.domain.pipeline import SpeciesNetStep

    monkeypatch.setattr(settings, "FF_PER_CROP_CLASSIFY_ENABLED", per_detection)
    config = {"confidence_threshold": 0.2}
    real = FakeSvc()
    monkeypatch.setattr("app.domain.pipeline.create_service_client", lambda: real)
    await SpeciesNetStep().run(_media(), DEP, dict(config))

    part = await _cluster_part(tmp_path, per_detection)
    cached = FakeSvc()
    monkeypatch.setattr("app.domain.pipeline.create_service_client", lambda: cached)
    with inference_cache.use(part):
        await SpeciesNetStep().run(_media(), DEP, dict(config))

    assert _rows(real) and _rows(real) == _rows(cached)
    assert part.misses["speciesnet"] == 0


async def test_per_crop_bioclip_rows_are_identical_from_the_cluster(tmp_path, monkeypatch, photos_on_disk):
    from app.domain.pipeline import BioCLIPStep, SpeciesNetStep, bbox_of

    monkeypatch.setattr(settings, "FF_PER_CROP_CLASSIFY_ENABLED", True)
    # The SpeciesNet rows the per-crop step reads back, with the crops the crop step stored.
    seed = FakeSvc()
    monkeypatch.setattr("app.domain.pipeline.create_service_client", lambda: seed)
    await SpeciesNetStep().run(_media(), DEP, {"confidence_threshold": 0.2})
    crop_rows = [
        {**r, "crop_url": f"crop://{r['media_id']}|{json.dumps(list(bbox_of(r)))}"}
        for r in seed.inserts["observations"]
        if r.get("observation_type") == "animal" and bbox_of(r)
    ]
    assert len(crop_rows) == 2 * len(PHOTOS)

    real = FakeSvc(crop_rows)
    monkeypatch.setattr("app.domain.pipeline.create_service_client", lambda: real)
    await BioCLIPStep().run(_media(), DEP, {"confidence_threshold": 0.0})

    part = await _cluster_part(tmp_path, per_detection=True)
    monkeypatch.setattr(bioclip_service, "_service", None)  # the model must not be reachable now
    cached = FakeSvc(crop_rows)
    monkeypatch.setattr("app.domain.pipeline.create_service_client", lambda: cached)
    with inference_cache.use(part):
        await BioCLIPStep().run(_media(), DEP, {"confidence_threshold": 0.0})

    assert _rows(real) and _rows(real) == _rows(cached)
    assert part.misses["bioclip"] == 0


async def test_embed_vectors_are_identical_from_the_cluster(tmp_path):
    crops = {m: data for m, data in PHOTOS.items()}
    items = [{"media_id": m, "deployment_id": DEP, "url": f"https://crops/{m}"} for m in crops]
    manifest = _manifest(items, kind="embed", models={"dinov3": settings.EMBEDDING_DEFAULT_MODEL})
    manifest["part_max_photos"] = 10
    api = FakeApi(manifest)
    await batch_infer.run(api, tmp_path / "work", FAKES)  # pyright: ignore[reportArgumentType]
    (data,) = api.parts.values()
    part = inference_cache.decode_part(data)
    expected = await FakeDino().embed(list(crops.values()))
    with inference_cache.use(part):
        got = await dinov3.get_dinov3_service().embed([b""] * len(crops), keys=list(crops))
    assert got == expected


async def test_an_embed_lease_labels_only_the_crops_it_marks_classify(tmp_path):
    """#165: BioCLIP on the recovered crops the lease marks, each label with no box (the hero crop)."""
    marked = list(PHOTOS)[:2]
    items = [{"media_id": m, "deployment_id": DEP, "url": f"https://crops/{m}", **({"classify": True} if m in marked else {})} for m in PHOTOS]
    for models, labelled in (
        ({"dinov3": settings.EMBEDDING_DEFAULT_MODEL, "bioclip": True}, marked),
        ({"dinov3": settings.EMBEDDING_DEFAULT_MODEL}, []),
    ):
        manifest = _manifest(items, kind="embed", models=models)
        manifest["part_max_photos"] = 10
        api = FakeApi(manifest)
        await batch_infer.run(api, tmp_path / f"work-{len(labelled)}", FAKES)  # pyright: ignore[reportArgumentType]
        (data,) = api.parts.values()
        part = inference_cache.decode_part(data)
        assert part.header["contract"] == inference_cache.INFERENCE_CONTRACT == 1
        assert sorted(part.dinov3) == sorted(PHOTOS)
        assert sorted(part.bioclip) == sorted((m, None) for m in labelled)


async def test_recovered_crop_species_rows_are_identical_from_the_cluster(tmp_path, monkeypatch, photos_on_disk):
    """#165: the species rows of the photos only Gemini's box or the motion ROI localised are the
    same whether BioCLIP runs in process or in the embed lease the annotate job's grouping queues."""
    from app.domain import batch_lease, crop_recovery
    from app.services import media_evidence
    from tests.fake_postgrest import FakeDB

    ids = list(PHOTOS)
    methods = dict(zip(ids, ["vlm_bbox", "motion_roi", "detector"]))

    def database() -> FakeDB:
        signal = {
            "signal": "crop_method",
            "value": None,
            "source": "crop",
            "source_version": "animal-crop-v1",
            "computed_at": "2026-12-06T00:00:00+00:00",
        }
        consensus = {"source_type": "consensus", "observation_type": "animal", "review_status": "ai_reviewed", "deleted_at": None}
        return FakeDB(
            {
                "media": [{"id": m, "deployment_id": DEP, "deleted_at": None} for m in ids],
                "media_assets": [{"media_id": m, "animal_crop_url": m} for m in ids],  # photos_on_disk serves a path's photo
                "media_evidence": [{"id": f"e-{m}", "media_id": m, "deployment_id": DEP, "value_text": methods[m], **signal} for m in ids],
                "observations": [{"id": f"c-{m}", "media_id": m, "deployment_id": DEP, **consensus} for m in ids],
            }
        )

    def species(db: FakeDB) -> list[dict]:
        rows = [
            {k: v for k, v in r.items() if k not in ("id", "classification_timestamp")}
            for r in db.rows("observations")
            if r.get("source_type") == "ai"
        ]
        return sorted(rows, key=lambda r: json.dumps(r, sort_keys=True, default=str))

    monkeypatch.setattr(settings, "FF_LABEL_CHECKS_ENABLED", False)
    monkeypatch.setattr(settings, "BIOCLIP_MIN_SCORE", 0.0)
    media_evidence.reset_probe()

    real = database()
    monkeypatch.setattr("app.services.supabase_client.create_service_client", real.client)
    assert await crop_recovery.classify_recovered_crops(DEP) == 2

    leasing = database()
    monkeypatch.setattr("app.services.supabase_client.create_service_client", leasing.client)
    monkeypatch.setattr(batch_lease, "create_service_client", leasing.client)
    work = await batch_lease._embed_work({"name": "embed_deployments_job", "args": [[DEP]]})
    job = {
        "job_id": JOB,
        "kind": "embed",
        "models": work["models"],
        "config": work["config"],
        "items": await batch_lease._items(LEASE, "embed", work["sources"]),
    }
    api = FakeApi({"lease_id": LEASE, "heartbeat_seconds": 3600, "part_max_photos": 10, "jobs": [job]})
    await batch_infer.run(api, tmp_path / "work", FAKES)  # pyright: ignore[reportArgumentType]
    (data,) = api.parts.values()
    part = inference_cache.decode_part(data)

    monkeypatch.setattr(bioclip_service, "_service", None)  # the model must not be reachable now
    cached = database()
    monkeypatch.setattr("app.services.supabase_client.create_service_client", cached.client)
    with inference_cache.use(part):
        assert await crop_recovery.classify_recovered_crops(DEP) == 2

    assert len(species(real)) == 2 and species(real) == species(cached)
    assert part.misses["bioclip"] == 0
    media_evidence.reset_probe()


# ── ingest ───────────────────────────────────────────────────────────


async def _store_part(records, part=1, kind="annotate", **header):
    from app.domain.batch_lease import part_key

    data = inference_cache.encode_part({"lease_id": LEASE, "job_id": JOB, "part": part, "kind": kind, **header}, records)
    await object_store.put_object(part_key(LEASE, JOB, part), data)


def _ingest_doubles(monkeypatch) -> None:
    """What ingest reads beside the part: the job's dispatch record and row, and the camera's own scores."""
    from app.schemas.pipeline import PipelineStepType

    monkeypatch.setattr("app.domain.edge_reflection.reflect_edge_deployment", AsyncMock())
    monkeypatch.setattr("app.jobs.definitions.build_pipeline_steps", lambda: [PipelineStepType.SPECIESNET])
    monkeypatch.setattr(ingest, "refresh_job", AsyncMock(return_value=True))
    monkeypatch.setattr(ingest, "update_job", AsyncMock())
    dispatch = {"backend": "batch", "name": "annotate_deployments_job", "kind": "annotate", "args": [[DEP], "u1"], "kwargs": {}}
    monkeypatch.setattr(ingest, "_dispatch_of", AsyncMock(return_value=dispatch))


@pytest.fixture
def ingest_env(monkeypatch):
    seen: list[tuple[str, list[str], Any]] = []

    async def run_pipeline(deployment_id, steps, user_id=None, force=False, media_ids=None, **kw):
        seen.append((deployment_id, list(media_ids or []), inference_cache.active()))

    monkeypatch.setattr("app.domain.pipeline.run_pipeline", run_pipeline)
    _ingest_doubles(monkeypatch)
    return seen


async def test_ingest_runs_the_pipeline_on_the_part_once(ingest_env, monkeypatch):
    finalize = AsyncMock(return_value=False)
    monkeypatch.setattr(ingest, "finalize_if_complete", finalize)
    await _store_part([{"media_id": "m1", "deployment_id": DEP}, {"media_id": "m2", "deployment_id": DEP, "error": "download: 404"}])

    assert await ingest.ingest_results_part(LEASE, JOB, 1) == "ingested"
    ((dep, media_ids, active),) = ingest_env
    assert dep == DEP and media_ids == ["m1"] and active is not None
    assert await ingest.ingest_results_part(LEASE, JOB, 1) == "skipped"
    assert len(ingest_env) == 1 and finalize.await_count == 1


async def test_ingest_shares_a_parts_gpu_time_among_its_deployments(ingest_env, monkeypatch):
    """#585: each deployment's run gets its photos' share of the part's GPU time, under an id
    derived from the part, so a second try of the part records the same row."""
    other = "d0000000-0000-4000-8000-0000000000bb"
    runs: dict[str, tuple] = {}

    async def run_pipeline(deployment_id, steps, **kw):
        runs[deployment_id] = (kw.get("gpu_seconds"), kw.get("annotation_run_id"))

    monkeypatch.setattr("app.domain.pipeline.run_pipeline", run_pipeline)
    monkeypatch.setattr(ingest, "finalize_if_complete", AsyncMock(return_value=False))
    records = [{"media_id": m, "deployment_id": DEP} for m in ("m1", "m2", "m3")] + [{"media_id": "m4", "deployment_id": other}]
    await _store_part(records, gpu_seconds=8.0)

    assert await ingest.ingest_results_part(LEASE, JOB, 1) == "ingested"
    assert runs == {DEP: (6.0, gpu_usage.run_id(LEASE, JOB, "1", DEP)), other: (2.0, gpu_usage.run_id(LEASE, JOB, "1", other))}


async def test_a_part_without_gpu_time_records_none(ingest_env, monkeypatch):
    """A part from a GPU image that did not time its calls leaves the column NULL."""
    runs: dict[str, Any] = {}

    async def run_pipeline(deployment_id, steps, **kw):
        runs[deployment_id] = kw.get("gpu_seconds")

    monkeypatch.setattr("app.domain.pipeline.run_pipeline", run_pipeline)
    monkeypatch.setattr(ingest, "finalize_if_complete", AsyncMock(return_value=False))
    await _store_part([{"media_id": "m1", "deployment_id": DEP}])
    await ingest.ingest_results_part(LEASE, JOB, 1)
    assert runs == {DEP: None}


async def test_ingest_refuses_a_part_of_another_job(ingest_env):
    from app.domain.batch_lease import part_key

    data = inference_cache.encode_part({"lease_id": LEASE, "job_id": "someone-else", "part": 1, "kind": "annotate"}, [])
    await object_store.put_object(part_key(LEASE, JOB, 1), data)
    with pytest.raises(inference_cache.ContractMismatch):
        await ingest.ingest_results_part(LEASE, JOB, 1)


async def test_finalize_waits_for_every_part_then_closes_the_job_once(ingest_env, monkeypatch):
    from app.domain.batch_lease import done_key

    created = AsyncMock(return_value="e0000000-0000-4000-8000-000000000000")
    monkeypatch.setattr(ingest, "create_job", created)

    async def queued(*args):
        # Before the job is marked complete: the cluster reads "complete" as "grouping queued" (#572).
        assert not any(c.kwargs.get("status") for c in ingest.update_job.await_args_list)  # pyright: ignore[reportAttributeAccessIssue]

    enqueue = AsyncMock(side_effect=queued)
    monkeypatch.setattr("app.jobs.dispatch.enqueue_job", enqueue)
    monkeypatch.setattr("app.services.notifications_service.emit_detection_notifications", AsyncMock())

    await object_store.put_object(done_key(LEASE, JOB), json.dumps({"parts_total": 2, "failed_media": ["m9"]}).encode())
    await _store_part([{"media_id": "m1", "deployment_id": DEP}], part=1)
    await _store_part([{"media_id": "m2", "deployment_id": DEP}], part=2)
    await ingest.ingest_results_part(LEASE, JOB, 1)
    assert not await ingest.finalize_if_complete(LEASE, JOB)  # part 2 is not ingested yet
    await ingest.ingest_results_part(LEASE, JOB, 2)  # this one finishes the job

    enqueue.assert_awaited_once_with("embed_deployments_job", created.return_value, [DEP])
    final = ingest.update_job.await_args_list[-1]  # pyright: ignore[reportAttributeAccessIssue]
    assert final.kwargs["status"].value == "completed" and "1 photo(s) could not be read" in final.kwargs["message"]
    assert not await ingest.finalize_if_complete(LEASE, JOB)  # already finalised


# ── a stopped ingest is tried again (#531) ───────────────────────────


def _at(minutes: float) -> datetime:
    return datetime.now(timezone.utc) + timedelta(minutes=minutes)


async def _done(parts_total: int, finished_minutes_ago: float = 0) -> None:
    from app.domain.batch_lease import done_key

    body = {"parts_total": parts_total, "failed_media": [], "finished_at": _at(-finished_minutes_ago).isoformat()}
    await object_store.put_object(done_key(LEASE, JOB), json.dumps(body).encode())


async def _marker(part: int = 1) -> dict:
    from app.domain.batch_lease import attempt_key

    found = await object_store.get_object(attempt_key(LEASE, JOB, part))
    assert found
    return json.loads(found[0])


@pytest.fixture
def requeue(monkeypatch):
    enqueue = AsyncMock()
    monkeypatch.setattr("app.jobs.dispatch.enqueue_job", enqueue)
    monkeypatch.setattr(settings, "BATCH_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(settings, "CPU_FUNCTION_TIMEOUT_SECONDS", 900)
    monkeypatch.setattr(settings, "CPU_EVENT_MAX_AGE_SECONDS", 21600)
    return enqueue


@pytest.fixture
def clock(monkeypatch):
    """Sets the time the ingest writes in its markers, minutes from the test's start: ``clock(21)``."""
    start = datetime.now(timezone.utc)

    def at(minutes: float) -> datetime:
        monkeypatch.setattr(ingest, "_now", lambda: start + timedelta(minutes=minutes))
        return start + timedelta(minutes=minutes)

    return at


# A started try is over 20 minutes after its start: the cpu function's 900 s Timeout and the part
# lock's 300 s TTL. An event never started is dropped 6 hours after it was sent, and one delivered
# by then has ended 20 minutes later.
OVER = 20
DROPPED = 6 * 60 + OVER


def test_the_ends_come_from_the_cpu_functions_own_limits(monkeypatch):
    monkeypatch.setattr(settings, "CPU_FUNCTION_TIMEOUT_SECONDS", 600)
    monkeypatch.setattr(settings, "CPU_EVENT_MAX_AGE_SECONDS", 3600)
    assert ingest.ingest_over_after() == timedelta(seconds=600 + 300)
    assert ingest.event_over_after() == timedelta(seconds=3600 + 600 + 300)


async def test_a_timed_out_ingest_is_queued_again_and_the_job_fails_after_its_last_try(ingest_env, requeue, clock):
    await _store_part([{"media_id": "m1", "deployment_id": DEP}])
    await _done(1)
    clock(0)
    assert await ingest._start_try(LEASE, JOB, 1) == 1  # the cluster's ingest starts, then Lambda stops it

    for minutes in (5, OVER - 0.1):  # it may still be running, or its dead holder's lock still held
        assert await ingest.released_lease_decision(LEASE, JOB, now=clock(minutes)) == ("keep", "")
    requeue.assert_not_awaited()
    assert await ingest.released_lease_decision(LEASE, JOB, now=clock(OVER + 0.1)) == ("keep", "")  # it has ended
    requeue.assert_awaited_once_with("ingest_results_part_job", LEASE, JOB, 1)
    assert (await _marker())["attempt"] == 2 and (await _marker())["queued"]

    clock(OVER + 50)
    assert await ingest._start_try(LEASE, JOB, 1) == 2  # the queued try was counted when it was queued; it stops too
    assert await ingest.released_lease_decision(LEASE, JOB, now=clock(OVER + 50 + OVER - 0.1)) == ("keep", "")
    action, reason = await ingest.released_lease_decision(LEASE, JOB, now=clock(OVER + 50 + OVER + 0.1))
    assert action == "fail" and "part 1" in reason and "2 tries" in reason
    assert requeue.await_count == 1


async def test_a_queued_try_ingests_the_part_and_the_tick_then_only_finalises(ingest_env, requeue, monkeypatch):
    finalize = AsyncMock(return_value=False)
    monkeypatch.setattr(ingest, "finalize_if_complete", finalize)
    await _store_part([{"media_id": "m1", "deployment_id": DEP}])
    await _done(1)
    await ingest._start_try(LEASE, JOB, 1)
    await ingest.released_lease_decision(LEASE, JOB, now=_at(OVER + 1))

    assert await ingest.ingest_results_part(LEASE, JOB, 1) == "ingested"
    assert len(ingest_env) == 1 and (await _marker())["attempt"] == 2
    assert await ingest.released_lease_decision(LEASE, JOB, now=_at(60)) == ("keep", "")
    assert finalize.await_args.args == (LEASE, JOB) and finalize.await_args.kwargs == {}
    assert requeue.await_count == 1


async def test_a_part_waiting_for_a_cpu_instance_is_left_alone_until_its_event_is_dropped(ingest_env, requeue, clock):
    # 1 Dec 2026 on dev: 37 parts for 5 cpu instances, the parts' events waited in the async queue
    # for over 17 minutes, and the tick sent each again, then again, so the job failed.
    for part in (1, 2):
        await _store_part([{"media_id": f"m{part}", "deployment_id": DEP}], part=part)
    await _done(2)
    clock(0)
    await ingest._start_try(LEASE, JOB, 1)  # part 1 runs; part 2's event waits for an instance
    for minutes in range(15, DROPPED, 15):  # dev's tick, every 15 minutes, for 6 hours
        assert await ingest.released_lease_decision(LEASE, JOB, now=clock(minutes)) == ("keep", "")
        if minutes > OVER:
            assert [c.args for c in requeue.await_args_list] == [("ingest_results_part_job", LEASE, JOB, 1)]  # part 1 ended
    assert await ingest.released_lease_decision(LEASE, JOB, now=clock(DROPPED + 1)) == ("keep", "")  # the queue dropped it
    assert requeue.await_args.args == ("ingest_results_part_job", LEASE, JOB, 2) and requeue.await_count == 2
    assert await ingest._start_try(LEASE, JOB, 2) == 1  # the cluster's own event or the tick's: one try either way


async def test_a_queued_try_waits_for_an_instance_however_long_then_counts_once_dropped(ingest_env, requeue, clock):
    await _store_part([{"media_id": "m1", "deployment_id": DEP}])
    await _done(1)
    clock(0)
    await ingest._start_try(LEASE, JOB, 1)
    await ingest.ingest_stopped(LEASE, JOB, 1, "PostgREST 502")
    assert await ingest.released_lease_decision(LEASE, JOB, now=clock(1)) == ("keep", "")  # try 2 queued at once
    for minutes in range(16, DROPPED, 15):
        assert await ingest.released_lease_decision(LEASE, JOB, now=clock(minutes)) == ("keep", "")
    assert requeue.await_count == 1
    action, reason = await ingest.released_lease_decision(LEASE, JOB, now=clock(1 + DROPPED + 1))
    assert action == "fail" and "2 tries" in reason  # its event was dropped: try 2 is spent


async def test_a_queued_try_that_finds_its_part_held_waits_for_the_holder_to_end(ingest_env, requeue, clock, monkeypatch):
    monkeypatch.setattr(settings, "BATCH_MAX_ATTEMPTS", 3)
    await _store_part([{"media_id": "m1", "deployment_id": DEP}])
    await _done(1)
    clock(0)
    await ingest._start_try(LEASE, JOB, 1)
    await ingest.ingest_stopped(LEASE, JOB, 1, "boom")
    await ingest.released_lease_decision(LEASE, JOB, now=clock(1))  # queues try 2

    async with locks.exclusive(f"batch-ingest:{LEASE}:{JOB}:1"):  # a holder the stopped try left, or a redrive
        clock(2)
        assert await ingest.ingest_results_part(LEASE, JOB, 1) == "busy"
    assert await _marker() == {"attempt": 2, "started_at": clock(2).isoformat()}
    assert await ingest.released_lease_decision(LEASE, JOB, now=clock(2 + OVER - 0.1)) == ("keep", "")
    assert requeue.await_count == 1
    assert await ingest.released_lease_decision(LEASE, JOB, now=clock(2 + OVER + 0.1)) == ("keep", "")
    assert requeue.await_count == 2 and (await _marker())["attempt"] == 3


async def test_a_try_the_tick_could_not_send_is_sent_by_the_next_tick(ingest_env, requeue):
    await _store_part([{"media_id": "m1", "deployment_id": DEP}])
    await _done(1)
    await ingest._start_try(LEASE, JOB, 1)
    await ingest.ingest_stopped(LEASE, JOB, 1, "boom")
    stopped = await _marker()
    requeue.side_effect = [RuntimeError("Lambda throttled the invoke"), None]

    assert await ingest.released_lease_decision(LEASE, JOB) == ("keep", "")
    assert await _marker() == stopped  # not left queued for an event that was never sent
    assert await ingest.released_lease_decision(LEASE, JOB) == ("keep", "")
    assert requeue.await_count == 2 and (await _marker())["attempt"] == 2 and (await _marker())["queued"]


async def test_the_job_is_not_failed_while_another_part_still_runs(ingest_env, requeue):
    await _store_part([{"media_id": "m1", "deployment_id": DEP}], part=1)
    await _store_part([{"media_id": "m2", "deployment_id": DEP}], part=2)
    await _done(2)
    await ingest._start_try(LEASE, JOB, 1)
    await ingest.ingest_stopped(LEASE, JOB, 1, "boom")
    await ingest.released_lease_decision(LEASE, JOB)  # queues try 2 of part 1
    await ingest._start_try(LEASE, JOB, 1)
    await ingest.ingest_stopped(LEASE, JOB, 1, "boom again")
    await ingest._start_try(LEASE, JOB, 2)  # part 2 is being written

    assert await ingest.released_lease_decision(LEASE, JOB, now=_at(1)) == ("keep", "")
    assert requeue.await_count == 1  # part 1 is out of tries, part 2 still runs
    from app.domain.batch_lease import ingested_key

    await object_store.put_object(ingested_key(LEASE, JOB, 2), b"{}")  # part 2 is written
    assert (await ingest.released_lease_decision(LEASE, JOB, now=_at(2)))[0] == "fail"


async def test_the_usual_rule_applies_without_the_clusters_done_or_once_finalised(ingest_env, requeue):
    from app.domain.batch_lease import finalized_key

    assert await ingest.released_lease_decision(LEASE, JOB) == (None, "")
    await _done(1)
    await object_store.put_object(finalized_key(LEASE, JOB), b"{}")
    assert await ingest.released_lease_decision(LEASE, JOB, now=_at(60)) == (None, "")
    requeue.assert_not_awaited()


# ── a finalise that stopped is run by the tick (#531) ────────────────


@pytest.fixture
def every_part_in(ingest_env, monkeypatch):
    """Part 1 of 1 is ingested and nothing finalised the job: its finalise stopped, or never ran."""
    from app.domain.batch_lease import ingested_key

    monkeypatch.setattr(ingest, "create_job", AsyncMock(return_value="e0000000-0000-4000-8000-000000000000"))
    monkeypatch.setattr("app.jobs.dispatch.enqueue_job", AsyncMock())
    monkeypatch.setattr("app.services.notifications_service.emit_detection_notifications", AsyncMock())

    async def setup() -> None:
        await _done(1)
        await object_store.put_object(ingested_key(LEASE, JOB, 1), b"{}")

    return setup


async def test_the_tick_finalises_an_annotate_job_no_finalise_closed(every_part_in):
    from app.domain.batch_lease import finalized_key

    await every_part_in()
    assert await ingest.released_lease_decision(LEASE, JOB) == ("keep", "")  # keep: the reaper must not fail the row
    assert await object_store.object_exists(finalized_key(LEASE, JOB))
    assert ingest.update_job.await_args.kwargs["status"].value == "completed"  # pyright: ignore[reportAttributeAccessIssue]
    assert await ingest.released_lease_decision(LEASE, JOB) == (None, "")
    assert not await ingest.finalize_if_complete(LEASE, JOB)  # the cluster's own finalize_batch_job, if it comes, does nothing


async def test_the_tick_leaves_a_running_finalise_an_embed_job_and_an_error_alone(every_part_in, monkeypatch):
    from app.domain.batch_lease import finalized_key

    await every_part_in()
    async with locks.exclusive(f"batch-finalize:{JOB}"):  # a finalise runs now
        assert await ingest.released_lease_decision(LEASE, JOB) == ("keep", "")
    assert not await object_store.object_exists(finalized_key(LEASE, JOB))

    monkeypatch.setattr(ingest, "refresh_job", AsyncMock(side_effect=RuntimeError("PostgREST 502")))
    assert await ingest.released_lease_decision(LEASE, JOB) == (None, "")  # the 60-minute rule, as before

    monkeypatch.setattr(ingest, "_dispatch_of", AsyncMock(return_value={"backend": "batch", "kind": "embed"}))
    assert await ingest.released_lease_decision(LEASE, JOB) == (None, "")  # its clustering is too long for the tick
    assert not await object_store.object_exists(finalized_key(LEASE, JOB))


async def test_an_ingest_error_is_tried_again_and_fails_the_job_only_on_the_last_try(ingest_env, requeue, monkeypatch):
    from app.jobs import definitions

    async def broken(*a, **k):
        raise RuntimeError("PostgREST 502")

    monkeypatch.setattr("app.domain.pipeline.run_pipeline", broken)
    updates = AsyncMock()
    monkeypatch.setattr(definitions, "update_job", updates)
    await _store_part([{"media_id": "m1", "deployment_id": DEP}])
    await _done(1)

    with pytest.raises(RuntimeError):
        await definitions.ingest_results_part_job(LEASE, JOB, 1)
    assert "status" not in updates.await_args.kwargs and "tried again" in updates.await_args.kwargs["message"]
    assert (await _marker())["stopped_at"] and (await _marker())["attempt"] == 1

    assert await ingest.released_lease_decision(LEASE, JOB) == ("keep", "")  # an error is queued again at once
    requeue.assert_awaited_once_with("ingest_results_part_job", LEASE, JOB, 1)
    with pytest.raises(RuntimeError):
        await definitions.ingest_results_part_job(LEASE, JOB, 1)
    assert updates.await_args.kwargs["status"].value == "failed"
    assert updates.await_args.kwargs["message"] == ingest.INGEST_FAILED_MESSAGE


async def test_a_part_of_another_job_fails_the_job_at_once(ingest_env, monkeypatch):
    from app.domain.batch_lease import part_key
    from app.jobs import definitions

    updates = AsyncMock()
    monkeypatch.setattr(definitions, "update_job", updates)
    data = inference_cache.encode_part({"lease_id": LEASE, "job_id": "someone-else", "part": 1, "kind": "annotate"}, [])
    await object_store.put_object(part_key(LEASE, JOB, 1), data)
    with pytest.raises(inference_cache.ContractMismatch):
        await definitions.ingest_results_part_job(LEASE, JOB, 1)
    assert updates.await_args.kwargs["status"].value == "failed"


async def test_a_second_ingest_of_a_running_part_does_nothing(ingest_env):
    await _store_part([{"media_id": "m1", "deployment_id": DEP}])
    async with locks.exclusive(f"batch-ingest:{LEASE}:{JOB}:1"):
        assert await ingest.ingest_results_part(LEASE, JOB, 1) == "busy"
    assert ingest_env == []


# ── nothing waits for the finalise lock (#684) ───────────────────────


def _finalise_doubles(monkeypatch) -> None:
    monkeypatch.setattr(ingest, "create_job", AsyncMock(return_value="e0000000-0000-4000-8000-000000000000"))
    monkeypatch.setattr("app.jobs.dispatch.enqueue_job", AsyncMock())
    monkeypatch.setattr("app.services.notifications_service.emit_detection_notifications", AsyncMock())


def _completed() -> int:
    calls = ingest.update_job.await_args_list  # pyright: ignore[reportAttributeAccessIssue]
    return sum(1 for c in calls if getattr(c.kwargs.get("status"), "value", None) == "completed")


async def test_an_ingest_never_waits_for_the_finalise_lock_and_the_holder_checks_again(ingest_env, monkeypatch):
    from app.domain.batch_lease import finalize_wanted_key, finalized_key, ingested_key

    _finalise_doubles(monkeypatch)
    await _done(2)
    await object_store.put_object(ingested_key(LEASE, JOB, 1), b"{}")
    await _store_part([{"media_id": "m2", "deployment_id": DEP}], part=2)

    # A finalise reads part 2 as missing, then stalls before it lets go of the lock.
    real_exists = object_store.object_exists
    read, stalled = asyncio.Event(), asyncio.Event()
    first = True

    async def exists(key: str) -> bool:
        nonlocal first
        found = await real_exists(key)
        if first and key == ingested_key(LEASE, JOB, 2):
            first = False
            read.set()
            await stalled.wait()
        return found

    monkeypatch.setattr(object_store, "object_exists", exists)
    holder = asyncio.create_task(ingest.finalize_if_complete(LEASE, JOB))
    await read.wait()

    # Part 2's ingest writes its rows and returns at once, leaving the record for the holder.
    assert await asyncio.wait_for(ingest.ingest_results_part(LEASE, JOB, 2), 5) == "ingested"
    assert await real_exists(finalize_wanted_key(LEASE, JOB))
    assert not await real_exists(finalized_key(LEASE, JOB))

    stalled.set()
    assert await holder  # its own check missed part 2; the record made it check again
    assert await real_exists(finalized_key(LEASE, JOB))
    assert not await real_exists(finalize_wanted_key(LEASE, JOB))
    assert _completed() == 1


async def test_a_finalise_lock_left_behind_holds_no_ingest_and_the_tick_finalises_once_it_is_free(ingest_env, monkeypatch):
    from app.domain.batch_lease import finalized_key
    from app.jobs.definitions import finalize_batch_job

    _finalise_doubles(monkeypatch)
    await _done(1)
    await _store_part([{"media_id": "m1", "deployment_id": DEP}], part=1)

    taken, runs_out = asyncio.Event(), asyncio.Event()

    async def gone_holder() -> None:
        # Holds the lock and never checks again, as a lease left behind by a call that is gone (5 Dec 2026).
        async with locks.exclusive(f"batch-finalize:{JOB}"):
            taken.set()
            await runs_out.wait()

    lease = asyncio.create_task(gone_holder())
    await taken.wait()
    assert await asyncio.wait_for(ingest.ingest_results_part(LEASE, JOB, 1), 5) == "ingested"
    await asyncio.wait_for(finalize_batch_job(LEASE, JOB), 5)  # the cluster's own finalise does not wait either
    assert await ingest.released_lease_decision(LEASE, JOB) == ("keep", "")
    assert not await object_store.object_exists(finalized_key(LEASE, JOB))

    runs_out.set()
    await lease
    assert await ingest.released_lease_decision(LEASE, JOB) == ("keep", "")  # the tick, once the lease is free
    assert await object_store.object_exists(finalized_key(LEASE, JOB))
    assert _completed() == 1


# ── parts of one deployment park instead of waiting for its lock (#531) ──


@pytest.fixture
def lined_up(monkeypatch):
    """Ingest through the real ``run_pipeline`` and its deployment lock, with the run itself faked.

    ``ran`` logs the start and end of each run by its first photo. ``hold(media_id)`` keeps that
    photo's run on the deployment until the event it returns is set; ``entered[media_id]`` is set
    once the run holds the deployment. A run of a photo in ``fail`` raises once it lets go of the hold.
    """
    from types import SimpleNamespace

    from app.domain.pipeline import PipelineRunResult

    state = SimpleNamespace(ran=[], holds={}, entered={}, fail=set())

    def hold(media_id: str) -> asyncio.Event:
        state.holds[media_id], state.entered[media_id] = asyncio.Event(), asyncio.Event()
        return state.holds[media_id]

    async def held(deployment_id, steps, confidence_threshold, config, user_id, only_unannotated, force, media_ids, *rest, **kw):
        state.ran.append(f"start {media_ids[0]}")
        if media_ids[0] in state.holds:
            state.entered[media_ids[0]].set()
            await state.holds[media_ids[0]].wait()
        if media_ids[0] in state.fail:
            raise RuntimeError("PostgREST 502")
        state.ran.append(f"end {media_ids[0]}")
        return PipelineRunResult(deployment_id=deployment_id)

    state.hold = hold
    monkeypatch.setattr("app.domain.pipeline._run_pipeline_held", held)
    monkeypatch.setattr(ingest, "finalize_if_complete", AsyncMock(return_value=False))
    _ingest_doubles(monkeypatch)
    return state


async def _deliver(requeue, sent: int = 0) -> list[tuple[int, str]]:
    """Run each event sent to the ``cpu`` function from the ``sent``-th on, in order, as a free instance
    would, including those sent meanwhile: ``[(part, outcome)]``."""
    outcomes = []
    while sent < requeue.await_count:
        _name, lease_id, job_id, part = requeue.await_args_list[sent].args
        sent += 1
        outcomes.append((part, await ingest.ingest_results_part(lease_id, job_id, part)))
    return outcomes


async def _parts_of_one_deployment(count: int) -> None:
    for part in range(1, count + 1):
        await _store_part([{"media_id": f"m{part}", "deployment_id": DEP}], part=part)


async def test_parts_of_one_deployment_never_wait_in_their_invocation_and_run_one_after_another(lined_up, requeue):
    # 5 Dec 2026 in production: parts of a one-deployment job waited for its lock inside their
    # invocations, and two were cut off at the cpu function's 900 s Timeout.
    await _parts_of_one_deployment(4)
    release = lined_up.hold("m1")
    first = asyncio.create_task(ingest.ingest_results_part(LEASE, JOB, 1))
    await lined_up.entered["m1"].wait()  # part 1 holds the deployment

    for part in (2, 3, 4):  # their events reach free cpu instances meanwhile
        assert await ingest.ingest_results_part(LEASE, JOB, part) == "parked"
        marker = await _marker(part)
        assert marker["attempt"] == 0 and marker["deployment"] == DEP and marker["parked_at"]  # no try spent
    assert not first.done()  # each returned while part 1 still runs: none waited for it
    requeue.assert_not_awaited()

    release.set()
    assert await first == "ingested"
    assert [c.args for c in requeue.await_args_list] == [("ingest_results_part_job", LEASE, JOB, 2)]  # the first parked part only
    assert await _deliver(requeue) == [(2, "ingested"), (3, "ingested"), (4, "ingested")]  # each sends the next
    assert lined_up.ran == [f"{edge} m{part}" for part in range(1, 5) for edge in ("start", "end")]
    assert [(await _marker(part))["attempt"] for part in range(1, 5)] == [1, 1, 1, 1]  # one try each


async def test_a_part_whose_signal_is_lost_is_sent_by_the_tick_once_the_deployment_is_free(lined_up, requeue, clock):
    from app.domain.pipeline import deployment_lock_name

    await _parts_of_one_deployment(2)
    await _done(2)
    clock(0)
    # A run that sends no signal holds the deployment: a person's run, or an ingest the Timeout stops.
    async with locks.exclusive(deployment_lock_name(DEP)):
        assert [await ingest.ingest_results_part(LEASE, JOB, part) for part in (1, 2)] == ["parked", "parked"]
        for minutes in range(15, DROPPED + 60, 15):  # dev's tick, however long the deployment is held
            assert await ingest.released_lease_decision(LEASE, JOB, now=clock(minutes)) == ("keep", "")
        requeue.assert_not_awaited()  # waiting, not stopped: nothing sent and no try spent

    assert await ingest.released_lease_decision(LEASE, JOB, now=clock(DROPPED + 75)) == ("keep", "")
    requeue.assert_awaited_once_with("ingest_results_part_job", LEASE, JOB, 1)  # the first parked part only
    assert await ingest.released_lease_decision(LEASE, JOB, now=clock(DROPPED + 90)) == ("keep", "")
    assert requeue.await_count == 1  # its event waits for an instance: not sent again
    assert await _deliver(requeue) == [(1, "ingested"), (2, "ingested")]  # part 1 sends part 2
    assert [(await _marker(part))["attempt"] for part in (1, 2)] == [1, 1]


async def test_a_signal_that_could_not_be_sent_leaves_the_part_parked_for_the_tick(lined_up, requeue):
    await _parts_of_one_deployment(2)
    await _done(2)
    release = lined_up.hold("m1")
    first = asyncio.create_task(ingest.ingest_results_part(LEASE, JOB, 1))
    await lined_up.entered["m1"].wait()
    assert await ingest.ingest_results_part(LEASE, JOB, 2) == "parked"
    requeue.side_effect = [RuntimeError("Lambda throttled the invoke"), None]

    release.set()
    assert await first == "ingested"  # its own rows are written whatever became of the signal
    assert (await _marker(2))["parked_at"]  # put back as it was
    assert await ingest.released_lease_decision(LEASE, JOB) == ("keep", "")
    assert requeue.await_count == 2 and requeue.await_args.args == ("ingest_results_part_job", LEASE, JOB, 2)
    assert await _deliver(requeue, sent=1) == [(2, "ingested")] and (await _marker(2))["attempt"] == 1


async def test_a_part_that_stops_on_an_error_still_sends_the_next_one(lined_up, requeue, monkeypatch):
    from app.jobs import definitions

    monkeypatch.setattr(definitions, "update_job", AsyncMock())
    await _parts_of_one_deployment(2)
    release = lined_up.hold("m1")
    lined_up.fail.add("m1")
    first = asyncio.create_task(definitions.ingest_results_part_job(LEASE, JOB, 1))
    await lined_up.entered["m1"].wait()
    assert await ingest.ingest_results_part(LEASE, JOB, 2) == "parked"

    release.set()
    with pytest.raises(RuntimeError):
        await first
    assert (await _marker(1))["stopped_at"]  # its own try is spent, as on any error, and the tick sends it again
    assert await _deliver(requeue) == [(2, "ingested")]  # the deployment is free: part 2 goes on now


async def test_a_signal_that_fails_never_fails_the_part_that_sends_it(lined_up, requeue, monkeypatch):
    await _parts_of_one_deployment(1)
    monkeypatch.setattr(object_store, "list_keys", AsyncMock(side_effect=RuntimeError("S3 503")))
    assert await ingest.ingest_results_part(LEASE, JOB, 1) == "ingested"
    requeue.assert_not_awaited()


async def test_the_tick_sends_no_parked_part_while_the_deployment_lock_cannot_be_read(lined_up, requeue, monkeypatch):
    from app.domain.pipeline import deployment_lock_name

    await _parts_of_one_deployment(1)
    await _done(1)
    async with locks.exclusive(deployment_lock_name(DEP)):
        assert await ingest.ingest_results_part(LEASE, JOB, 1) == "parked"
    monkeypatch.setattr(locks, "is_held", AsyncMock(side_effect=RuntimeError("PostgREST 502")))
    assert await ingest.released_lease_decision(LEASE, JOB) == ("keep", "")  # the next tick looks again
    requeue.assert_not_awaited()


async def test_a_parked_part_is_ingested_once_however_many_events_reach_it(lined_up, requeue):
    await _parts_of_one_deployment(2)
    release = lined_up.hold("m1")
    first = asyncio.create_task(ingest.ingest_results_part(LEASE, JOB, 1))
    await lined_up.entered["m1"].wait()
    # The cluster's part/complete for part 2 was sent twice, its first answer lost: both park it.
    assert [await ingest.ingest_results_part(LEASE, JOB, 2) for _ in range(2)] == ["parked", "parked"]
    assert (await _marker(2))["attempt"] == 0

    release.set()
    assert await first == "ingested"
    running = lined_up.hold("m2")
    signalled = asyncio.create_task(_deliver(requeue))  # part 1's signal
    await lined_up.entered["m2"].wait()
    assert await ingest.ingest_results_part(LEASE, JOB, 2) == "busy"  # a dead-letter redrive while it runs
    running.set()
    assert await signalled == [(2, "ingested")]
    assert await ingest.ingest_results_part(LEASE, JOB, 2) == "skipped"  # and one after
    assert lined_up.ran.count("start m2") == 1 and (await _marker(2))["attempt"] == 1


async def test_a_part_whose_holder_lets_go_while_it_parks_runs_at_once(lined_up, requeue, monkeypatch):
    from app.domain.pipeline import deployment_lock_name

    await _parts_of_one_deployment(1)
    taken, let_go = asyncio.Event(), asyncio.Event()

    async def holder() -> None:  # a run that ends between the part's two looks at the lock, and sends nothing
        async with locks.exclusive(deployment_lock_name(DEP)):
            taken.set()
            await let_go.wait()

    holding = asyncio.create_task(holder())
    await taken.wait()
    park = ingest._park

    async def park_then_let_go(*args) -> None:
        await park(*args)
        let_go.set()
        await holding

    monkeypatch.setattr(ingest, "_park", park_then_let_go)
    assert await ingest.ingest_results_part(LEASE, JOB, 1) == "ingested"  # recorded first, then the lock was free
    marker = await _marker()
    assert lined_up.ran == ["start m1", "end m1"] and marker["attempt"] == 1 and "parked_at" not in marker
    requeue.assert_not_awaited()


# ── a later try finishes the photos a stopped one began, writing no row twice (#531) ──


class _Stopped(BaseException):
    """The ``cpu`` function's timeout: the process stops and no handler runs."""


@pytest.fixture
def real_ingest(tmp_path, monkeypatch, photos_on_disk):
    """``ingest_results_part`` on the real pipeline over an in-memory database: Gemini presence
    (answered at the call, one at a time), then SpeciesNet from the cluster's own results part.

    ``asked`` lists the photos Gemini was asked about; asking about a photo in ``stop_at`` stops
    the process. ``reset()`` empties the database and the part's markers.
    """
    from types import SimpleNamespace

    from app.domain.batch_lease import attempt_key, ingested_key, part_key
    from app.schemas.pipeline import PipelineStepType
    from app.services import gemini_presence as gp
    from tests.fake_postgrest import FakeDB

    photos = list(PHOTOS)
    state = SimpleNamespace(db=None, asked=[], stop_at=set(), photos=photos)

    async def reset() -> None:
        media = [
            {"id": m, "deployment_id": DEP, "file_path": m, "file_name": f"{m}.jpg", "timestamp": f"2026-11-27T03:41:0{n}+00:00"}
            for n, m in enumerate(photos)
        ]
        state.db = FakeDB({"media": media, "observations": []})
        state.asked.clear()
        for key in (attempt_key(LEASE, JOB, 1), ingested_key(LEASE, JOB, 1)):
            await object_store.delete_object(key)

    state.reset = reset
    frames = {data: m for m, data in PHOTOS.items()}

    def presence(images, variant, model, **kw):
        (media_id,) = [frames[i] for i in images]
        if media_id in state.stop_at:
            raise _Stopped()
        state.asked.append(media_id)
        verdict = gp.PresenceVerdict(has_animal=True, confidence=0.9, description="a rat by the bait")
        return gp.PresenceResult(model=model, variant=variant, verdicts=[verdict])

    monkeypatch.setattr(gp, "presence", presence)
    monkeypatch.setattr(settings, "FF_GEMINI_PRESENCE_ENABLED", True)
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(settings, "GEMINI_PRESENCE_VARIANT", "single")
    monkeypatch.setattr(settings, "GEMINI_PRESENCE_CONCURRENCY", 1)
    monkeypatch.setattr(settings, "FF_PER_CROP_CLASSIFY_ENABLED", False)
    monkeypatch.setattr("app.services.media_evidence.table_available", lambda svc: False)
    monkeypatch.setattr("app.domain.pipeline.create_service_client", lambda: state.db)
    monkeypatch.setattr("app.domain.edge_reflection.reflect_edge_deployment", AsyncMock())
    steps = [PipelineStepType.GEMINI_PRESENCE, PipelineStepType.SPECIESNET]
    monkeypatch.setattr("app.jobs.definitions.build_pipeline_steps", lambda: steps)
    monkeypatch.setattr(ingest, "refresh_job", AsyncMock(return_value=True))
    monkeypatch.setattr(ingest, "update_job", AsyncMock())
    monkeypatch.setattr(ingest, "finalize_if_complete", AsyncMock(return_value=False))
    dispatch = {"backend": "batch", "name": "annotate_deployments_job", "kind": "annotate", "args": [[DEP], "u1"], "kwargs": {}}
    monkeypatch.setattr(ingest, "_dispatch_of", AsyncMock(return_value=dispatch))

    async def setup() -> SimpleNamespace:
        items = [{"media_id": m, "deployment_id": DEP, "path": f"/media/{m}"} for m in photos]
        manifest = _manifest(items, per_detection=False)
        manifest["part_max_photos"] = 10
        api = FakeApi(manifest)
        await batch_infer.run(api, tmp_path / "work", FAKES)  # pyright: ignore[reportArgumentType]
        (data,) = api.parts.values()
        await object_store.put_object(part_key(LEASE, JOB, 1), data)
        await reset()
        return state

    return setup


def _observations(db) -> list[dict]:
    """The observation rows minus what differs try to try (ids, times)."""
    rows = [{k: v for k, v in r.items() if k != "id" and "timestamp" not in k and not k.endswith("_at")} for r in db.tables["observations"]]
    return sorted(rows, key=lambda r: json.dumps(r, sort_keys=True, default=str))


async def test_a_later_try_finishes_the_photos_a_stopped_one_began_and_writes_no_row_twice(real_ingest, requeue):
    state = await real_ingest()
    photos, gemini = state.photos, settings.GEMINI_PRESENCE_MODEL
    assert await ingest.ingest_results_part(LEASE, JOB, 1) == "ingested"  # one try, nothing in its way
    clean = _observations(state.db)
    assert {r["media_id"] for r in clean if r["source_model_version"] == gemini} == set(photos)
    assert {r["media_id"] for r in clean if r["source_model_version"] == speciesnet_service.SPECIESNET_VERSION} == set(photos)

    await state.reset()
    state.stop_at.add(photos[-1])  # the cpu function stops while Gemini looks at the last photo
    with pytest.raises(_Stopped):
        await ingest.ingest_results_part(LEASE, JOB, 1)
    kept = _observations(state.db)
    assert {r["media_id"] for r in kept} == set(photos[:-1]) and {r["source_model_version"] for r in kept} == {gemini}

    await _done(1)
    assert await ingest.released_lease_decision(LEASE, JOB, now=_at(OVER + 1)) == ("keep", "")  # the tick queues try 2
    state.stop_at.clear()
    assert await ingest.ingest_results_part(LEASE, JOB, 1) == "ingested"
    assert _observations(state.db) == clean  # every photo has every step's rows, none twice
    assert state.asked == photos  # Gemini was asked again only about the photo it had no verdict for

    await ingest._write_part(LEASE, JOB, 1, attempt=3)  # one more try over the same photos
    assert _observations(state.db) == clean and state.asked == photos


async def test_near_the_invocations_deadline_gemini_stops_and_the_part_is_still_ingested(real_ingest, monkeypatch):
    from structlog.testing import capture_logs

    from app.domain.batch_lease import ingested_key
    from app.services import deadline
    from app.services import gemini_presence as gp

    state = await real_ingest()
    photos, gemini = state.photos, settings.GEMINI_PRESENCE_MODEL
    clock = {"now": 1000.0}
    answer = gp.presence

    def slow(images, variant, model, **kw):
        clock["now"] += 100  # each Gemini call takes 100 s, as ServerError waits made them on 1 Dec
        return answer(images, variant, model, **kw)

    monkeypatch.setattr(gp, "presence", slow)
    monkeypatch.setattr(deadline, "now", lambda: clock["now"])
    monkeypatch.setattr(settings, "GEMINI_PRESENCE_RESERVE_SECONDS", 120)
    # Gemini may start calls until 1150, 120 s before the deadline: two of the three photos.
    with capture_logs() as logs, deadline.use(1000.0 + 150 + 120):
        assert await ingest.ingest_results_part(LEASE, JOB, 1) == "ingested"

    assert await object_store.object_exists(ingested_key(LEASE, JOB, 1))
    rows = _observations(state.db)
    assert state.asked == photos[:2] and {r["media_id"] for r in rows if r["source_model_version"] == gemini} == set(photos[:2])
    speciesnet = {r["media_id"] for r in rows if r["source_model_version"] == speciesnet_service.SPECIESNET_VERSION}
    assert speciesnet == set(photos)  # every step after Gemini still ran on every photo
    (stop,) = [e for e in logs if e["event"] == "gemini_presence_stopped_for_deadline"]
    assert stop["photos_unasked"] == 1 and stop["reserve_seconds"] == 120


async def test_photos_the_deadline_left_unasked_are_asked_by_a_follow_up_after_the_finalise(real_ingest, monkeypatch):
    """#721: the part records its photos of a deployment whose Gemini step stopped for the deadline,
    the job's finalise queues one follow-up a deployment, and the follow-up asks the photo left out."""
    from types import SimpleNamespace

    from app.domain.batch_lease import results_prefix
    from app.domain.gemini_followup import read_plan
    from app.jobs import gemini_followup
    from app.schemas.job import JobStatus
    from app.services import deadline
    from app.services import gemini_presence as gp

    state = await real_ingest()
    photos, gemini = state.photos, settings.GEMINI_PRESENCE_MODEL
    clock = {"now": 1000.0}
    answer = gp.presence

    def slow(images, variant, model, **kw):
        clock["now"] += 100
        return answer(images, variant, model, **kw)

    monkeypatch.setattr(gp, "presence", slow)
    monkeypatch.setattr(deadline, "now", lambda: clock["now"])
    monkeypatch.setattr(settings, "GEMINI_PRESENCE_RESERVE_SECONDS", 120)
    with deadline.use(1000.0 + 150 + 120):  # two of the three photos are asked
        assert await ingest.ingest_results_part(LEASE, JOB, 1) == "ingested"
    found = await object_store.get_object(ingest.unasked_key(LEASE, JOB, 1))
    assert found and json.loads(found[0]) == {"deployments": {DEP: photos}}

    created = AsyncMock(return_value="f0000000-0000-4000-8000-000000000000")
    enqueue = AsyncMock()
    monkeypatch.setattr(ingest, "create_job", created)
    monkeypatch.setattr("app.jobs.dispatch.enqueue_job", enqueue)
    dispatch = {"kind": "annotate", "args": [[DEP], "u1"], "kwargs": {}}
    words = await ingest._queue_gemini_followups(LEASE, JOB, dispatch, "u1")
    assert "1 deployment(s)" in words and created.await_args.kwargs["kind"] == "gemini_followup"  # pyright: ignore[reportOptionalMemberAccess]
    follow_id = created.return_value
    enqueue.assert_awaited_once_with("gemini_followup_job", follow_id)  # the call reads its plan
    assert await read_plan(follow_id) == {"deployment_id": DEP, "parts": [photos], "pipeline": None}

    # The follow-up runs on the cpu function, with no deadline near: one call asks the last photo.
    monkeypatch.setattr(gp, "presence", answer)
    monkeypatch.setattr("app.domain.gemini_followup.create_service_client", lambda: state.db)
    monkeypatch.setattr(gemini_followup, "get_job", AsyncMock(return_value=SimpleNamespace(status=JobStatus.PROCESSING)))
    updates = AsyncMock()
    monkeypatch.setattr(gemini_followup, "update_job", updates)
    state.asked.clear()
    await gemini_followup.gemini_followup_job(follow_id)

    assert state.asked == photos[2:]  # only the photo left unasked
    rows = _observations(state.db)
    assert {r["media_id"] for r in rows if r["source_model_version"] == gemini} == set(photos)
    final = updates.await_args_list[-1]
    assert final.kwargs["status"] == JobStatus.COMPLETED and final.kwargs["result"] == {"answered": 1, "missing": []}
    assert final.kwargs["message"] == "Gemini answered 1 photo(s), and every photo has its verdict"
    assert enqueue.await_count == 1  # no second call was needed

    # A later try of the same part that asks every photo leaves no marker behind.
    await ingest._write_part(LEASE, JOB, 1, attempt=2)
    assert not await object_store.object_exists(ingest.unasked_key(LEASE, JOB, 1))
    assert all(not k.endswith(".unasked") for k in await object_store.list_keys(results_prefix(LEASE, JOB)))


def test_a_resumed_run_keeps_out_only_the_photos_a_person_ruled_on():
    from app.domain.pipeline import fetch_pipeline_media
    from app.schemas.pipeline import PipelineStepType
    from tests.fake_postgrest import FakeDB

    m1, m2, m3 = PHOTOS
    rows = [
        {"id": "o1", "deployment_id": DEP, "media_id": m1, "source_type": "ai", "ai_origin": "cloud", "review_status": "ai_reviewed"},
        {"id": "o2", "deployment_id": DEP, "media_id": m2, "source_type": "human", "review_status": "human_reviewed"},
    ]
    db = FakeDB({"media": [{"id": m, "deployment_id": DEP} for m in PHOTOS], "observations": rows})
    steps = [PipelineStepType.GEMINI_PRESENCE, PipelineStepType.SPECIESNET]

    assert [m["id"] for m in fetch_pipeline_media(db, DEP, steps, media_ids=[m1, m2, m3])] == [m3]  # m1 reads as done
    assert [m["id"] for m in fetch_pipeline_media(db, DEP, steps, media_ids=[m1, m2, m3], resume=True)] == [m1, m3]
    with pytest.raises(ValueError):
        fetch_pipeline_media(db, DEP, steps, resume=True)  # never the whole deployment


async def test_finalize_runs_an_embed_job_on_all_its_vectors(monkeypatch):
    from app.domain.batch_lease import done_key

    dispatch = {"backend": "batch", "name": "embed_deployment_job", "kind": "embed", "args": [DEP, None], "kwargs": {}}
    monkeypatch.setattr(ingest, "_dispatch_of", AsyncMock(return_value=dispatch))
    monkeypatch.setattr(ingest, "refresh_job", AsyncMock(return_value=True))
    seen = {}

    async def embed_deployment_job(job_id, deployment_id, model_name=None):
        part = inference_cache.active()
        seen.update(job=job_id, dep=deployment_id, vectors=sorted(part.dinov3) if part else None)

    monkeypatch.setattr("app.jobs.definitions.embed_deployment_job", embed_deployment_job)
    await _store_part([{"media_id": "m1", "deployment_id": DEP, "dinov3": [0.1]}], part=1, kind="embed")
    await _store_part([{"media_id": "m2", "deployment_id": DEP, "dinov3": [0.2]}], part=2, kind="embed")
    await object_store.put_object(done_key(LEASE, JOB), json.dumps({"parts_total": 2}).encode())
    await ingest.ingest_results_part(LEASE, JOB, 1)
    await ingest.ingest_results_part(LEASE, JOB, 2)
    assert seen == {"job": JOB, "dep": DEP, "vectors": ["m1", "m2"]}


async def test_finalize_records_an_embed_jobs_gpu_time_per_deployment(monkeypatch):
    """#585: an embed job's GPU time goes on one DINOv3 run per deployment, owned by the job's
    owner, by its photos; a finalise run again adds nothing."""
    from app.domain.batch_lease import done_key
    from tests.fake_postgrest import FakeDB

    other = "d0000000-0000-4000-8000-0000000000bb"
    db = FakeDB({"api_jobs": [{"id": JOB, "status": "running", "job_data": {"user_id": "u1"}}], "annotation_runs": []})
    monkeypatch.setattr(ingest, "create_service_client", db.client)
    dispatch = {"backend": "batch", "name": "embed_deployment_job", "kind": "embed", "args": [DEP, None], "kwargs": {}}
    monkeypatch.setattr(ingest, "_dispatch_of", AsyncMock(return_value=dispatch))
    monkeypatch.setattr(ingest, "refresh_job", AsyncMock(return_value=True))
    monkeypatch.setattr("app.jobs.definitions.embed_deployment_job", AsyncMock())
    part_one = [{"media_id": m, "deployment_id": DEP, "dinov3": [0.1]} for m in ("m1", "m2")]
    await _store_part(part_one, part=1, kind="embed", gpu_seconds=3.0, embedding_model="dinov3-vits16")
    await _store_part([{"media_id": "m3", "deployment_id": other, "dinov3": [0.2]}], part=2, kind="embed", gpu_seconds=1.5)
    await object_store.put_object(done_key(LEASE, JOB), json.dumps({"parts_total": 2}).encode())
    await ingest.ingest_results_part(LEASE, JOB, 1)
    await ingest.ingest_results_part(LEASE, JOB, 2)

    rows = {r["deployment_id"]: r for r in db.rows("annotation_runs")}
    assert {d: r["gpu_seconds"] for d, r in rows.items()} == {DEP: 3.0, other: 1.5}
    assert {r["model_id"] for r in rows.values()} == {gpu_usage.DINOV3_MODEL_ID}
    assert {r["created_by"] for r in rows.values()} == {"u1"}
    assert rows[DEP]["config"] == {"steps": ["embedding"], "embedding_model": "dinov3-vits16", "job_id": JOB}
    await ingest._record_embed_gpu(LEASE, JOB, inference_cache.ResultsPart(header={}, records=part_one), 3.0)
    assert len(db.rows("annotation_runs")) == 2


async def test_wildlife_brain_embeds_only_crops_with_a_cluster_vector(monkeypatch):
    from app.domain import wildlife_brain

    crops = [{"id": "m1", "deployment_id": DEP, "crop_url": "u1"}, {"id": "m2", "deployment_id": DEP, "crop_url": "u2"}]
    monkeypatch.setattr(wildlife_brain, "_fetch_crops", AsyncMock(return_value=crops))
    monkeypatch.setattr(wildlife_brain, "_create_embedding_run", AsyncMock(return_value="run1"))
    monkeypatch.setattr(wildlife_brain, "_finish_embedding_run", AsyncMock())
    resolve = AsyncMock()
    monkeypatch.setattr(wildlife_brain, "_resolve_crops_concurrent", resolve)
    captured = {}

    class Store:
        async def upsert(self, ids, vectors, payloads):
            captured["ids"] = ids

    monkeypatch.setattr("app.services.vector_store.get_vector_service", lambda model: Store())
    monkeypatch.setattr(wildlife_brain, "reduce_umap", lambda e, n, p: [(0.0, 0.0)] * len(e))
    monkeypatch.setattr(wildlife_brain, "cluster_hdbscan", lambda x: ([0] * len(x), [1.0] * len(x)))
    monkeypatch.setattr("app.services.supabase_client.create_service_client", lambda: FakeSvc())
    dim = FakeDino().dim
    part = inference_cache.ResultsPart(header={}, records=[{"media_id": "m1", "dinov3": [0.5] * dim}])
    with inference_cache.use(part):
        out = await wildlife_brain.embed_and_cluster_deployment(DEP)
    resolve.assert_not_awaited()  # no crop downloads at ingest
    assert captured["ids"] == ["m1"] and out["image_count"] == 1


def test_a_default_part_fits_one_ingest_call_on_the_measured_timings():
    """``BATCH_PART_MAX_PHOTOS`` comes from dev's measured ingests (#531, the deployment guide's row): the steps after
    Gemini, 1.5 s a photo, fit ``GEMINI_PRESENCE_RESERVE_SECONDS``, and Gemini at its slowest measured 9.4 s a photo ends
    before the reserve begins. A larger part needs a larger reserve and a new measurement."""
    from app.config import Settings

    fields = Settings.model_fields
    part = fields["BATCH_PART_MAX_PHOTOS"].default
    reserve = fields["GEMINI_PRESENCE_RESERVE_SECONDS"].default
    timeout = fields["CPU_FUNCTION_TIMEOUT_SECONDS"].default
    assert part * 1.5 <= reserve
    assert part * 9.4 <= timeout - reserve
