# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Manual deployment assignment: access classification + the create-deployment guard.

Covers the security-critical pieces of the upload-assignment feature — that images can't be
attached to (or created against) a deployment/project the caller has no role on.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException


class _Result:
    def __init__(self, data):
        self.data = data


def _chain(rows):
    """A MagicMock table whose select/eq/in_/is_/limit all chain and execute() returns rows."""
    t = MagicMock()
    for m in ("select", "eq", "in_", "is_", "limit"):
        getattr(t, m).return_value = t
    t.execute.return_value = _Result(rows)
    return t


# ── classify_deployment_access ───────────────────────────────────────────────


async def test_classify_deployment_access(monkeypatch):
    """valid = caller may add photos (project_member or above on the deployment's project);
    no_access = exists, but they may not; not_found = not in the DB."""
    from app.authz import classify_deployment_access

    roles = [{"role": "project_admin", "scope_type": "project", "scope_id": "proj-1", "expires_at": None}]
    dep_rows = [
        {"id": "dep-valid", "project_id": "proj-1", "projects": {"organisation_id": "org-1"}},
        {"id": "dep-blocked", "project_id": "proj-9", "projects": {"organisation_id": "org-9"}},
    ]

    client = MagicMock()
    client.table.side_effect = lambda name: _chain(roles) if name == "user_roles" else _chain(dep_rows)
    monkeypatch.setattr("app.authz.create_service_client", lambda: client)

    result = await classify_deployment_access("user-1", ["dep-valid", "dep-blocked", "dep-missing"])
    assert result == {"dep-valid": "valid", "dep-blocked": "no_access", "dep-missing": "not_found"}


async def test_classify_deployment_access_empty():
    from app.authz import classify_deployment_access

    assert await classify_deployment_access("user-1", []) == {}


# ── POST /api/deployments (create) access guard ──────────────────────────────


@pytest.fixture
def verified_client():
    from fastapi.testclient import TestClient

    from app.dependencies import get_verified_user
    from app.main import app

    mock_user = MagicMock()
    mock_user.id = "user-1"
    app.dependency_overrides[get_verified_user] = lambda: mock_user
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_create_deployment_denied_for_non_member(verified_client, monkeypatch):
    """A caller with no role on the target project is refused (access guard → 404)."""

    async def _deny(*a, **k):
        raise HTTPException(status_code=404, detail="Not found")

    monkeypatch.setattr("app.routers.deployments.assert_write", _deny)

    resp = verified_client.post("/api/deployments", json={"project_id": "proj-x", "name": "Cam 1"})
    assert resp.status_code == 404


def test_create_deployment_refused_for_a_viewer(verified_client, monkeypatch):
    """A project_viewer reads the project but cannot add to it (assert_write -> 403)."""

    async def _refuse(*a, **k):
        raise HTTPException(status_code=403, detail="You need the Project Member role to change this project.")

    monkeypatch.setattr("app.routers.deployments.assert_write", _refuse)

    resp = verified_client.post("/api/deployments", json={"project_id": "proj-1", "name": "Cam 1"})
    assert resp.status_code == 403
    assert resp.json()["detail"] == "You need the Project Member role to change this project."


def test_create_deployment_succeeds_for_member(verified_client, monkeypatch):
    """With project access, a deployment (and its placeholder device) is created."""
    monkeypatch.setattr("app.routers.deployments.assert_write", AsyncMock(return_value=None))

    def make_table(name):
        t = MagicMock()
        for m in ("select", "eq", "limit"):
            getattr(t, m).return_value = t
        t.execute.return_value = _Result([])
        ins = MagicMock()
        ins.execute.return_value = _Result([])
        t.insert.return_value = ins
        return t

    client = MagicMock()
    client.table.side_effect = make_table
    monkeypatch.setattr("app.routers.deployments.create_service_client", lambda: client)

    resp = verified_client.post("/api/deployments", json={"project_id": "proj-1", "name": "North Ridge"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["project_id"] == "proj-1"
    assert body["name"] == "North Ridge"
    assert "id" in body


# ── POST /api/deployments with a caller-supplied id (ww-website#140) ─────────
#
# The camera stamps the configured deployment's UUID into every frame (EXIF 0xF200).
# When that deployment never reached the cloud (the phone's push was rejected), the
# upload triage creates it under the same id, so the phone's later sync converges on
# the row instead of producing a duplicate.

STAMPED_ID = "e10f7c43-9b90-4f59-bef5-f35b8e698517"


def _tables_with_existing_deployments(existing: list[dict]):
    inserted: list[dict] = []

    def make_table(name):
        t = MagicMock()
        for m in ("select", "eq", "in_", "limit"):
            getattr(t, m).return_value = t
        rows = {"deployments": existing}.get(name, [])
        t.execute.return_value = _Result(rows)
        ins = MagicMock()
        ins.execute.return_value = _Result([])
        t.insert.side_effect = lambda row: (inserted.append((name, row)), ins)[1]
        return t

    client = MagicMock()
    client.table.side_effect = make_table
    return client, inserted


def test_create_deployment_uses_the_supplied_id(verified_client, monkeypatch):
    monkeypatch.setattr("app.routers.deployments.assert_write", AsyncMock(return_value=None))
    client, inserted = _tables_with_existing_deployments(existing=[])
    monkeypatch.setattr("app.routers.deployments.create_service_client", lambda: client)

    resp = verified_client.post("/api/deployments", json={"project_id": "proj-1", "name": "Bench", "id": STAMPED_ID.upper()})
    assert resp.status_code == 200
    assert resp.json()["id"] == STAMPED_ID  # normalised to canonical lower-case
    dep_rows = [row for name, row in inserted if name == "deployments"]
    assert dep_rows and dep_rows[0]["id"] == STAMPED_ID


def test_create_deployment_registers_a_camera_of_no_organisation(verified_client, monkeypatch):
    """Cameras belong to no organisation (ww-backend#346): the placeholder device carries none,
    and the project is not read for one."""
    monkeypatch.setattr("app.routers.deployments.assert_write", AsyncMock(return_value=None))
    client, inserted = _tables_with_existing_deployments(existing=[])
    monkeypatch.setattr("app.routers.deployments.create_service_client", lambda: client)

    assert verified_client.post("/api/deployments", json={"project_id": "proj-1", "name": "Bench"}).status_code == 200
    (device,) = [row for name, row in inserted if name == "devices"]
    assert "organisation_id" not in device and device["name"] == "[manual] Bench"
    assert "projects" not in [c.args[0] for c in client.table.call_args_list]


def test_sd_card_deployments_register_cameras_of_no_organisation(monkeypatch):
    import asyncio

    from app.domain.upload_intake import create_missing_deployments

    client, inserted = _tables_with_existing_deployments(existing=[{"id": "dep-old"}])
    monkeypatch.setattr("app.domain.upload_intake.create_service_client", lambda: client)

    assert asyncio.run(create_missing_deployments(["dep-old", "dep-new1"], "proj-1", "user-1")) == ["dep-new1"]
    (device,) = [row for name, row in inserted if name == "devices"]
    assert "organisation_id" not in device and device["name"] == "[SD card] dep-new1"
    assert "projects" not in [c.args[0] for c in client.table.call_args_list]


def test_create_deployment_refuses_an_existing_id(verified_client, monkeypatch):
    """A duplicate is a 409, never a silent reuse of a row that may belong to someone else."""
    monkeypatch.setattr("app.routers.deployments.assert_write", AsyncMock(return_value=None))
    client, inserted = _tables_with_existing_deployments(existing=[{"id": STAMPED_ID}])
    monkeypatch.setattr("app.routers.deployments.create_service_client", lambda: client)

    resp = verified_client.post("/api/deployments", json={"project_id": "proj-1", "name": "Bench", "id": STAMPED_ID})
    assert resp.status_code == 409
    assert not [row for name, row in inserted if name == "deployments"]


def test_create_deployment_rejects_a_non_uuid_id(verified_client, monkeypatch):
    monkeypatch.setattr("app.routers.deployments.assert_write", AsyncMock(return_value=None))
    resp = verified_client.post("/api/deployments", json={"project_id": "proj-1", "name": "Bench", "id": "E10F7C43"})
    assert resp.status_code == 400


# ── POST /api/deployments/validate: the skipped-for-access log line (#621) ───

NOT_IN = "51cc8fba-0000-4000-8000-000000000002"
VIEWS = "77aa0000-0000-4000-8000-000000000001"


def _validate(monkeypatch, ids, photo_counts, *, admin_sees=(NOT_IN, VIEWS), user_sees=(VIEWS,)):
    import asyncio

    from starlette.requests import Request

    from app.middleware.rate_limit import limiter
    from app.routers.deployments import ValidateDeploymentsRequest, validate_deployments
    from tests.fake_postgrest import FakeDB

    admin = FakeDB({"deployments": [{"id": i} for i in admin_sees]})
    user_db = FakeDB({"deployments": [{"id": i} for i in user_sees]})
    monkeypatch.setattr("app.routers.deployments.create_service_client", admin.client)
    monkeypatch.setattr(limiter, "enabled", False)
    body = ValidateDeploymentsRequest(deployment_ids=ids, photo_counts=photo_counts)
    request = Request({"type": "http", "method": "POST", "path": "/api/deployments/validate", "headers": [], "client": ("127.0.0.1", 1)})
    resp = asyncio.run(validate_deployments(request, body, user=MagicMock(id="user-1"), user_client=user_db.client()))
    return resp, admin, user_db


def test_validate_logs_the_photos_it_will_skip_for_access(monkeypatch):
    """One line per selection, by claim key: an EXIF id and its card folder count once."""
    from structlog.testing import capture_logs

    missing = "ceb77c85-08bd-4868-8b3a-0f0dd4fad62b"
    with capture_logs() as logs:
        resp, _, _ = _validate(monkeypatch, [NOT_IN, "51CC8FBA", VIEWS, missing], {"51CC8FBA": 1439, "77AA0000": 3})
    assert resp.data == {NOT_IN: "no_access", "51CC8FBA": "no_access", VIEWS: "valid", missing: "not_found"}
    (line,) = [e for e in logs if e["event"] == "upload_skipped_for_access"]
    assert line["user_id"] == "user-1"
    assert line["no_access"] == {"51CC8FBA": 1439}
    assert line["view_only"] == {"77AA0000": 3}


def test_validate_logs_nothing_when_no_photo_is_skipped(monkeypatch):
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        resp, _, _ = _validate(monkeypatch, ["ceb77c85-08bd-4868-8b3a-0f0dd4fad62b"], {})
    assert resp.data == {"ceb77c85-08bd-4868-8b3a-0f0dd4fad62b": "not_found"}
    assert not [e for e in logs if e["event"] == "upload_skipped_for_access"]


def test_skipped_for_access_without_photo_counts():
    """An older page sends no counts: the deployments are still logged."""
    from app.routers.deployments import skipped_for_access

    assert skipped_for_access({NOT_IN: "no_access"}, {}) == {"no_access": {"51CC8FBA": None}, "view_only": {}}


# ── POST /api/deployments/validate and the batch routes: bounded work (#791) ───


def test_validate_looks_up_a_full_list_in_a_fixed_number_of_queries(monkeypatch):
    """200 card-folder claims were 400 queries on the event loop, one pair per claim."""
    from app.routers.deployments import MAX_VALIDATE_CLAIMS

    prefixes = [f"{n:08X}" for n in range(0xA0000000, 0xA0000000 + MAX_VALIDATE_CLAIMS - 2)]
    seen = f"{prefixes[7].lower()}-0000-4000-8000-000000000001"
    hidden = f"{prefixes[150].lower()}-0000-4000-8000-000000000002"
    resp, admin, user_db = _validate(monkeypatch, [*prefixes, NOT_IN, VIEWS], {}, admin_sees=(NOT_IN, VIEWS, seen, hidden), user_sees=(VIEWS, seen))
    assert resp.data[prefixes[7]] == "valid" and resp.data[prefixes[150]] == "no_access"
    assert resp.data[NOT_IN] == "no_access" and resp.data[VIEWS] == "valid"
    assert sum(1 for v in resp.data.values() if v == "not_found") == MAX_VALIDATE_CLAIMS - 4
    # One query for the full ids and one per 40 prefixes, for each of the two clients.
    assert len(admin.requests) == len(user_db.requests) == 1 + 5


def test_validate_reads_a_claim_that_is_neither_a_uuid_nor_a_prefix_as_not_found_without_asking(monkeypatch):
    """A malformed id in the ``in`` list was a database error that hid every other id of the call."""
    resp, admin, _ = _validate(monkeypatch, ["not-a-deployment", "ZZZZZZZZ", "1234567", VIEWS], {})
    assert resp.data == {"not-a-deployment": "not_found", "ZZZZZZZZ": "not_found", "1234567": "not_found", VIEWS: "valid"}
    assert len(admin.requests) == 1


def test_validate_runs_its_lookups_off_the_event_loop(monkeypatch):
    import threading

    from app.routers import deployments as route

    threads = []
    found = route._found_claims
    monkeypatch.setattr(route, "_found_claims", lambda *a: threads.append(threading.current_thread()) or found(*a))
    _validate(monkeypatch, [VIEWS], {})
    assert threads and all(t is not threading.main_thread() for t in threads)


def test_the_deployment_routes_refuse_a_list_over_their_cap():
    import pytest
    from pydantic import ValidationError

    from app.routers.deployments import (
        MAX_BATCH_DEPLOYMENTS,
        MAX_VALIDATE_CLAIMS,
        BatchDeploymentIdsRequest,
        RestoreDeploymentsRequest,
        ValidateDeploymentsRequest,
    )
    from app.schemas.brain import MULTI_CLUSTER_MAX_DEPLOYMENTS, MultiClusterRequest

    ValidateDeploymentsRequest(deployment_ids=["AAAAAAAA"] * MAX_VALIDATE_CLAIMS)
    BatchDeploymentIdsRequest(deployment_ids=[VIEWS] * MAX_BATCH_DEPLOYMENTS)
    MultiClusterRequest(deployment_ids=[VIEWS] * MULTI_CLUSTER_MAX_DEPLOYMENTS)
    for build in (
        lambda: ValidateDeploymentsRequest(deployment_ids=["AAAAAAAA"] * (MAX_VALIDATE_CLAIMS + 1)),
        lambda: ValidateDeploymentsRequest(deployment_ids=[], photo_counts={f"{n:08X}": 1 for n in range(MAX_VALIDATE_CLAIMS + 1)}),
        lambda: ValidateDeploymentsRequest(deployment_ids=["A" * 37]),
        lambda: BatchDeploymentIdsRequest(deployment_ids=[VIEWS] * (MAX_BATCH_DEPLOYMENTS + 1)),
        lambda: RestoreDeploymentsRequest(deployment_ids=[VIEWS] * (MAX_BATCH_DEPLOYMENTS + 1), deleted_at="2026-12-01T00:00:00+00:00"),
        lambda: MultiClusterRequest(deployment_ids=[VIEWS] * (MULTI_CLUSTER_MAX_DEPLOYMENTS + 1)),
    ):
        with pytest.raises(ValidationError):
            build()


def test_validate_is_rate_limited_per_account():
    from fastapi.testclient import TestClient

    from app.dependencies import get_current_user, get_user_client
    from app.main import app
    from app.middleware.rate_limit import limiter
    from tests.fake_postgrest import FakeDB

    def _signed_in(request: __import__("starlette.requests").requests.Request):
        request.state.verified_user_id = "user-1"
        return MagicMock(id="user-1")

    app.dependency_overrides.update({get_current_user: _signed_in, get_user_client: lambda: FakeDB({"deployments": []}).client()})
    limiter.reset()
    try:
        client = TestClient(app)
        codes = [client.post("/api/deployments/validate", json={"deployment_ids": []}).status_code for _ in range(61)]
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_user_client, None)
        limiter.reset()
    assert codes[:60] == [200] * 60 and codes[60] == 429
