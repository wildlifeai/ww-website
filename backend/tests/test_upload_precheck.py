# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The pre-upload check: which photos are already uploaded, in small indexed reads (#749)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.dependencies import get_current_user
from app.domain import upload_precheck
from app.services.archive_names import compute_file_hash

DEP = "00000000-0000-0000-0000-0000000000d1"
OTHER = "00000000-0000-0000-0000-0000000000d2"
USER = SimpleNamespace(id="u0000000-0000-4000-8000-000000000001", email="t@wildlife.ai", app_metadata={}, user_metadata={})


class _Query:
    def __init__(self, client):
        self.client = client
        self.filters: list = []

    def select(self, cols):
        self.client.calls[-1]["select"] = cols
        return self

    def eq(self, col, value):
        self.filters.append(lambda r: r.get(col) == value)
        self.client.calls[-1]["eq"][col] = value
        return self

    def in_(self, col, values):
        values = list(values)
        self.filters.append(lambda r: r.get(col) in values)
        self.client.calls[-1]["in"] = (col, values)
        return self

    def execute(self):
        if self.client.fail_on == len(self.client.calls):
            raise RuntimeError("boom")
        return SimpleNamespace(data=[r for r in self.client.rows if all(f(r) for f in self.filters)])


class _Client:
    def __init__(self, rows: list[dict], fail_on: int | None = None):
        self.rows = rows
        self.fail_on = fail_on
        self.calls: list[dict] = []

    def table(self, name):
        assert name == "media"
        self.calls.append({"eq": {}, "in": None, "select": None})
        return _Query(self)


def _h(i: int) -> str:
    return f"{i:064x}"


def test_the_hash_is_the_archive_key_the_browser_computes():
    # The page hashes the photo's bytes then the deployment id (lib/alreadyUploaded.ts); this pins
    # the value its test pins too.
    assert compute_file_hash(b"photo", DEP) == "ddb01511f4070b8d06a444dad7d24712e781d212c866052d5d6155ed733c6a51"


def test_finds_the_hashes_already_in_their_deployment():
    svc = _Client([{"deployment_id": DEP, "file_hash": _h(i)} for i in range(10)] + [{"deployment_id": OTHER, "file_hash": _h(20)}])

    found = upload_precheck.already_uploaded(svc, {DEP: [_h(1), _h(5), _h(20), _h(99)]})

    # _h(20) is in another deployment, so it is not this photo.
    assert found == {_h(1), _h(5)}


def test_reads_hashes_only_50_at_a_time_scoped_to_the_deployment():
    svc = _Client([])
    upload_precheck.already_uploaded(svc, {DEP: [_h(i) for i in range(120)]})

    assert len(svc.calls) == 3
    assert all(c["eq"] == {"deployment_id": DEP} and c["select"] == "file_hash" for c in svc.calls)
    assert all(c["in"][0] == "file_hash" and len(c["in"][1]) <= upload_precheck.CHUNK for c in svc.calls)


def test_malformed_and_repeated_hashes_are_dropped_before_any_read():
    assert upload_precheck.clean_hashes([_h(1).upper(), _h(1), "nope", "", _h(2)]) == [_h(1), _h(2)]
    svc = _Client([])
    assert upload_precheck.already_uploaded(svc, {DEP: ["nope"]}) == set()
    assert svc.calls == []


def test_a_failed_chunk_undercounts_instead_of_failing():
    rows = [{"deployment_id": DEP, "file_hash": _h(i)} for i in range(100)]
    svc = _Client(rows, fail_on=1)

    found = upload_precheck.already_uploaded(svc, {DEP: [_h(i) for i in range(100)]})

    assert found == {_h(i) for i in range(50, 100)}


@pytest.fixture
def api(monkeypatch):
    from app.main import app
    from app.routers import uploads

    svc = _Client([{"deployment_id": DEP, "file_hash": _h(1)}, {"deployment_id": OTHER, "file_hash": _h(2)}])

    async def classify(_user_id, ids):
        return {d: ("valid" if d == DEP else "no_access") for d in ids}

    monkeypatch.setattr(uploads, "classify_deployment_access", classify)
    monkeypatch.setattr(uploads, "create_service_client", lambda: svc)
    app.dependency_overrides[get_current_user] = lambda: USER
    try:
        yield TestClient(app), svc
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def test_route_answers_only_for_deployments_the_caller_can_upload_to(api):
    client, svc = api
    resp = client.post(
        "/api/uploads/already-uploaded",
        json={"deployments": [{"deployment_id": DEP.upper(), "file_hashes": [_h(1), _h(3)]}, {"deployment_id": OTHER, "file_hashes": [_h(2)]}]},
    )

    assert resp.status_code == 200
    assert resp.json() == {"already_uploaded": [_h(1)]}
    assert {c["eq"]["deployment_id"] for c in svc.calls} == {DEP}


def test_route_refuses_more_than_the_cap(api):
    client, _ = api
    hashes = [_h(i) for i in range(upload_precheck.MAX_HASHES // 2 + 1)]
    resp = client.post(
        "/api/uploads/already-uploaded",
        json={"deployments": [{"deployment_id": DEP, "file_hashes": hashes}, {"deployment_id": OTHER, "file_hashes": hashes}]},
    )

    assert resp.status_code == 413
