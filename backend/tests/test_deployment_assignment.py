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

    from app.routers.exif import _auto_create_deployments

    monkeypatch.setattr("app.routers.exif.assert_write", AsyncMock(return_value=None))
    client, inserted = _tables_with_existing_deployments(existing=[{"id": "dep-old"}])
    monkeypatch.setattr("app.routers.exif.create_service_client", lambda: client)

    assert asyncio.run(_auto_create_deployments(["dep-old", "dep-new1"], "proj-1", "user-1")) == ["dep-new1"]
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


class _Deployments:
    """The deployments table seen by one client: answers the id list and the prefix range."""

    def __init__(self, ids):
        self.ids, self.lo = ids, ""
        self.keep = lambda _i: True

    def select(self, *_):
        return self

    def in_(self, _col, values):
        self.keep = lambda i: i in values
        return self

    def gte(self, _col, lo):
        self.lo = lo
        return self

    def lte(self, _col, hi):
        self.keep = lambda i: self.lo <= i <= hi
        return self

    def limit(self, _n):
        return self

    def execute(self):
        return _Result([{"id": i} for i in self.ids if self.keep(i)])


def _validate(monkeypatch, ids, photo_counts):
    import asyncio

    from app.routers.deployments import ValidateDeploymentsRequest, validate_deployments

    admin, user_client = MagicMock(), MagicMock()
    admin.table.side_effect = lambda _name: _Deployments([NOT_IN, VIEWS])
    user_client.table.side_effect = lambda _name: _Deployments([VIEWS])
    monkeypatch.setattr("app.routers.deployments.create_service_client", lambda: admin)
    body = ValidateDeploymentsRequest(deployment_ids=ids, photo_counts=photo_counts)
    return asyncio.run(validate_deployments(body, user=MagicMock(id="user-1"), user_client=user_client))


def test_validate_logs_the_photos_it_will_skip_for_access(monkeypatch):
    """One line per selection, by claim key: an EXIF id and its card folder count once."""
    from structlog.testing import capture_logs

    missing = "ceb77c85-08bd-4868-8b3a-0f0dd4fad62b"
    with capture_logs() as logs:
        resp = _validate(monkeypatch, [NOT_IN, "51CC8FBA", VIEWS, missing], {"51CC8FBA": 1439, "77AA0000": 3})
    assert resp.data == {NOT_IN: "no_access", "51CC8FBA": "no_access", VIEWS: "valid", missing: "not_found"}
    (line,) = [e for e in logs if e["event"] == "upload_skipped_for_access"]
    assert line["user_id"] == "user-1"
    assert line["no_access"] == {"51CC8FBA": 1439}
    assert line["view_only"] == {"77AA0000": 3}


def test_validate_logs_nothing_when_no_photo_is_skipped(monkeypatch):
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        resp = _validate(monkeypatch, ["ceb77c85-08bd-4868-8b3a-0f0dd4fad62b"], {})
    assert resp.data == {"ceb77c85-08bd-4868-8b3a-0f0dd4fad62b": "not_found"}
    assert not [e for e in logs if e["event"] == "upload_skipped_for_access"]


def test_skipped_for_access_without_photo_counts():
    """An older page sends no counts: the deployments are still logged."""
    from app.routers.deployments import skipped_for_access

    assert skipped_for_access({NOT_IN: "no_access"}, {}) == {"no_access": {"51CC8FBA": None}, "view_only": {}}
