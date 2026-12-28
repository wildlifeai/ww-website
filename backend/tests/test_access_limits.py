# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Who may package a model, how calls are counted, and what the demo account may start."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from app import authz
from app.config import settings
from app.dependencies import get_current_user, get_optional_user
from app.main import app
from app.middleware import rate_limit
from app.middleware.rate_limit import _user_or_ip, limiter
from app.routers import manifest as manifest_router

MEMBER = SimpleNamespace(id="user-1", email_confirmed_at="2026-01-01T00:00:00Z", app_metadata={})
UNCONFIRMED = SimpleNamespace(id="user-2", email_confirmed_at=None, confirmed_at=None, app_metadata={})
DEMO = SimpleNamespace(id="demo-1", email_confirmed_at="2026-01-01T00:00:00Z", app_metadata={"is_demo": True})
PRIVATE_ORG = "11111111-1111-1111-1111-111111111111"


@pytest.fixture(autouse=True)
def _fresh_limits():
    limiter.reset()
    yield
    limiter.reset()
    app.dependency_overrides.clear()


def _request(headers: dict | None = None, client_host: str = "203.0.113.7") -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request({"type": "http", "method": "GET", "path": "/", "headers": raw, "client": (client_host, 1234), "query_string": b""})


# ── The rate-limit key ───────────────────────────────────────────────────────


def test_a_bearer_header_alone_does_not_pick_the_key():
    token = "a.eyJzdWIiOiJzb21lb25lIn0.b"  # {"sub":"someone"}, never verified
    assert _user_or_ip(_request({"Authorization": f"Bearer {token}"})) == "ip:203.0.113.7"


def test_a_verified_caller_is_counted_per_account():
    request = _request()
    request.state.verified_user_id = "user-1"
    assert _user_or_ip(request) == "user:user-1"


@pytest.mark.asyncio
async def test_the_auth_dependencies_record_the_verified_caller(monkeypatch):
    client = MagicMock()
    client.auth.get_user.return_value = SimpleNamespace(user=MEMBER)
    monkeypatch.setattr("app.dependencies.supabase_client.create_anon_client", lambda: client)

    for dependency in (get_current_user, get_optional_user):
        request = _request()
        assert await dependency(request, "Bearer good") is MEMBER
        assert request.state.verified_user_id == "user-1"


@pytest.mark.asyncio
async def test_a_refused_token_records_no_caller(monkeypatch):
    client = MagicMock()
    client.auth.get_user.side_effect = Exception("bad token")
    monkeypatch.setattr("app.dependencies.supabase_client.create_anon_client", lambda: client)

    request = _request()
    assert await get_optional_user(request, "Bearer bad") is None
    with pytest.raises(HTTPException):
        await get_current_user(request, "Bearer bad")
    assert getattr(request.state, "verified_user_id", None) is None


def test_the_demo_sign_in_has_a_cap_across_all_callers(monkeypatch):
    addresses = iter(f"198.51.100.{i}" for i in range(1, 200))
    monkeypatch.setattr(rate_limit, "get_remote_address", lambda _request: next(addresses))
    monkeypatch.setattr(settings, "DEMO_EMAIL", "")
    client = TestClient(app)

    codes = [client.post("/api/auth/demo-session").status_code for _ in range(61)]

    assert codes[:60] == [200] * 60
    assert codes[60] == 429


def test_the_demo_sign_in_keeps_its_per_address_limit(monkeypatch):
    monkeypatch.setattr(settings, "DEMO_EMAIL", "")
    client = TestClient(app)
    codes = [client.post("/api/auth/demo-session").status_code for _ in range(11)]
    assert codes == [200] * 10 + [429]


# ── POST /api/manifest/generate ──────────────────────────────────────────────


@pytest.fixture
def manifest(monkeypatch):
    """The manifest route with the job store and queue replaced; returns (client, create_job, set_user)."""
    create_job = AsyncMock(return_value="job-1")
    monkeypatch.setattr(manifest_router, "create_job", create_job)
    monkeypatch.setattr(manifest_router, "enqueue_job", AsyncMock())

    def set_user(user):
        app.dependency_overrides[get_optional_user] = lambda: user

    set_user(None)
    return TestClient(app), create_job, set_user


def _models(monkeypatch, org_ids: list[str], member_of: list[str]):
    monkeypatch.setattr(authz, "_model_org_ids", lambda _svc, _model_id: org_ids)
    monkeypatch.setattr(authz, "create_service_client", MagicMock())
    roles = [{"role": "organisation_member", "scope_type": "organisation", "scope_id": org, "expires_at": None} for org in member_of]
    monkeypatch.setattr(authz, "_fetch_active_roles", lambda _svc, _user_id: roles)


def _org_model(client):
    return client.post("/api/manifest/generate", json={"model_source": "My Organization Models", "org_model_id": "m-1"})


def _project(client):
    return client.post("/api/manifest/generate", json={"model_source": "My Project", "project_id": "p-1"})


def test_public_sources_stay_open_signed_out(manifest, monkeypatch):
    client, create_job, _ = manifest
    _models(monkeypatch, [settings.GENERAL_ORG_ID], [])

    assert client.post("/api/manifest/generate", json={"model_source": "Pre-trained Model", "model_name": "x"}).status_code == 200
    assert client.post("/api/manifest/generate", json={"model_source": "No Model"}).status_code == 200
    assert _org_model(client).status_code == 200  # a General organisation model
    assert create_job.await_count == 3


def test_a_project_model_needs_a_signed_in_reader(manifest, monkeypatch):
    client, create_job, set_user = manifest
    access = AsyncMock()
    monkeypatch.setattr(authz, "assert_access", access)

    assert _project(client).status_code == 401
    set_user(UNCONFIRMED)
    assert _project(client).status_code == 403
    set_user(DEMO)
    assert _project(client).status_code == 403
    set_user(MEMBER)
    assert _project(client).status_code == 200
    access.assert_awaited_once_with("user-1", project_id="p-1")
    assert create_job.await_args.kwargs["user_id"] == "user-1"

    access.side_effect = HTTPException(status_code=404, detail="Not found")
    assert _project(client).status_code == 404


def test_an_organisation_model_is_for_its_members(manifest, monkeypatch):
    client, create_job, set_user = manifest
    _models(monkeypatch, [PRIVATE_ORG], [PRIVATE_ORG])

    assert _org_model(client).status_code == 401
    set_user(DEMO)
    assert _org_model(client).status_code == 403
    set_user(MEMBER)
    assert _org_model(client).status_code == 200

    _models(monkeypatch, [PRIVATE_ORG], ["another-org"])
    assert _org_model(client).status_code == 404
    _models(monkeypatch, [], [PRIVATE_ORG])  # no such model
    assert _org_model(client).status_code == 404
    assert create_job.await_count == 1


def test_a_shared_model_is_for_the_members_of_any_of_its_organisations(manifest, monkeypatch):
    client, _, set_user = manifest
    set_user(MEMBER)
    _models(monkeypatch, [PRIVATE_ORG, "shared-org"], ["shared-org"])
    assert _org_model(client).status_code == 200


def test_manifests_are_limited_per_caller(manifest):
    client, _, _ = manifest
    codes = [client.post("/api/manifest/generate", json={"model_source": "No Model"}).status_code for _ in range(11)]
    assert codes == [200] * 10 + [429]


def test_model_org_ids_reads_the_owner_and_the_shares():
    svc = MagicMock()
    own = SimpleNamespace(data=[{"organisation_id": PRIVATE_ORG}])
    shared = SimpleNamespace(data=[{"organisation_id": "shared-org"}, {"organisation_id": PRIVATE_ORG}])
    svc.table.return_value.select.return_value.eq.return_value.is_.return_value.limit.return_value.execute.return_value = own
    svc.table.return_value.select.return_value.eq.return_value.execute.return_value = shared
    assert authz._model_org_ids(svc, "m-1") == sorted([PRIVATE_ORG, "shared-org"])

    svc.table.return_value.select.return_value.eq.return_value.is_.return_value.limit.return_value.execute.side_effect = Exception("22P02")
    assert authz._model_org_ids(svc, "not-a-uuid") == []


# ── What the demo account may start ──────────────────────────────────────────


def test_the_demo_cannot_start_a_camtrapdp_export():
    app.dependency_overrides[get_current_user] = lambda: DEMO
    response = TestClient(app).post("/api/exports/camtrapdp", json={"project_id": "00000000-0000-0000-0000-000000000001"})
    assert response.status_code == 403


def test_thumbnail_backfills_are_limited(monkeypatch):
    from app.authz import require_deployment_access
    from app.jobs import definitions

    app.dependency_overrides[get_current_user] = lambda: DEMO
    app.dependency_overrides[require_deployment_access] = lambda: None
    monkeypatch.setattr(definitions, "start_thumbnail_backfill", AsyncMock(return_value="job-1"))
    client = TestClient(app)

    codes = [client.post("/api/media/thumbnails/d-1").status_code for _ in range(7)]
    assert codes == [200] * 6 + [429]


# ── Routes that start a job or hand out upload addresses (#794) ───────────────


# Each starts background work, or mints addresses a browser can upload to: handler, then its
# calls a minute by one account, in one Lambda environment (the limiter's storage is in memory).
# By handler, not by path: FastAPI builds an included router's routes when they are first matched.
LIMITED = {
    "uploads.presign": "120 per 1 minute",
    "camtrapdp.import_camtrapdp": "5 per 1 minute",
    "brain.embed_deployment": "10 per 1 minute",
    "brain.reprocess_deployment_endpoint": "10 per 1 minute",
    "brain.reprocess_project_endpoint": "10 per 1 minute",
    "brain.reprocess_all_endpoint": "5 per 1 minute",
    "media.run_pipeline_selected": "10 per 1 minute",
    "media.enqueue_thumbnail_backfill": "6 per 1 minute",
    "models.convert_model": "10 per 1 minute",
    "models.download_pretrained": "10 per 1 minute",
    "models.train_model": "10 per 1 minute",
    "pipeline.run_inference_pipeline": "10 per 1 minute",
    "inaturalist.publish_to_inat": "30 per 1 minute",
    "inaturalist.sync_inat": "6 per 1 minute",
    "exports.start_camtrapdp_export": "5 per 1 minute",
    "label_checks.recompute_label_checks": "6 per 1 minute",
    "jobs.get_jobs_status": "240 per 1 minute",
}

# Storing files and starting inference take a confirmed email (dependencies.get_verified_user).
VERIFIED = [
    "uploads.presign",
    "camtrapdp.import_camtrapdp",
    "brain.embed_deployment",
    "brain.reprocess_deployment_endpoint",
    "brain.reprocess_project_endpoint",
    "brain.reprocess_all_endpoint",
    "media.run_pipeline_selected",
    "models.convert_model",
    "models.download_pretrained",
    "models.train_model",
]


def _handler(name: str):
    import importlib

    module, function = name.split(".")
    return getattr(importlib.import_module(f"app.routers.{module}"), function)


@pytest.mark.parametrize(("name", "limit"), LIMITED.items(), ids=list(LIMITED))
def test_a_route_that_starts_work_has_its_rate_limit(name, limit):
    """A new route of this kind goes in ``LIMITED`` with its ``@limiter.limit``."""
    handler = _handler(name)
    limits = limiter._route_limits.get(f"{handler.__module__}.{handler.__name__}", [])
    assert [str(lim.limit) for lim in limits] == [limit]


@pytest.mark.parametrize("name", VERIFIED)
def test_a_route_that_stores_files_or_starts_inference_takes_a_confirmed_email(name):
    import inspect

    from app.dependencies import get_verified_user

    user = inspect.signature(_handler(name)).parameters["user"].default
    assert user.dependency is get_verified_user


def test_an_unconfirmed_account_cannot_presign_or_import(monkeypatch):
    app.dependency_overrides[get_current_user] = lambda: UNCONFIRMED
    client = TestClient(app)
    presign = client.post("/api/uploads/presign", json={"purpose": "photos", "files": [{"name": "a.jpg", "size": 10}]})
    package = client.post("/api/camtrapdp/import", files={"file": ("p.zip", b"x", "application/zip")})
    assert presign.status_code == package.status_code == 403
    assert "confirm your email" in presign.json()["detail"]


def test_presign_is_limited_per_account(monkeypatch):
    def _member(request: Request):
        request.state.verified_user_id = MEMBER.id
        return MEMBER

    app.dependency_overrides[get_current_user] = _member
    client = TestClient(app)
    body = {"purpose": "photos", "files": [{"name": "a.jpg", "size": 10}]}
    codes = [client.post("/api/uploads/presign", json=body).status_code for _ in range(121)]
    assert 429 not in codes[:120] and codes[120] == 429
