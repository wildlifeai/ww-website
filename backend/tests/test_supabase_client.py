# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the Supabase client factories (service-client caching) and what counts as no answer (#628, #670)."""

import pytest

import app.services.supabase_client as sc
from tests.fake_postgrest import STATEMENT_TIMEOUT, postgrest_answering


def test_service_client_is_cached(monkeypatch):
    # Build a sentinel instead of a real client so the test is env-independent.
    sc._service_client = None
    built = []
    monkeypatch.setattr(sc, "create_client", lambda url, key: built.append((url, key)) or object())

    c1 = sc.create_service_client()
    c2 = sc.create_service_client()

    assert c1 is c2  # same instance reused
    assert len(built) == 1  # create_client called exactly once

    sc._service_client = None  # don't leak the sentinel into other tests


def test_anon_client_is_not_cached(monkeypatch):
    # The anon client must be fresh per call — it's mutated with the caller's JWT.
    built = []
    monkeypatch.setattr(sc, "create_client", lambda url, key: built.append(1) or object())

    a1 = sc.create_anon_client()
    a2 = sc.create_anon_client()

    assert a1 is not a2
    assert len(built) == 2


def count_error(status: int, headers: dict | None = None, content: bytes = b"") -> Exception:
    """The error postgrest raises for a photo count (a HEAD request) answered so."""
    client = postgrest_answering(status, headers, content)
    try:
        client.table("media").select("id", count="exact", head=True).in_("deployment_id", ["d1"]).execute()  # pyright: ignore[reportArgumentType]
    except Exception as exc:  # noqa: BLE001 - the test looks at what was raised
        return exc
    raise AssertionError("the count did not fail")


def test_a_statement_timeout_on_a_count_is_not_an_answer():
    """#670, production 4 Dec 2026: a count's HEAD answer has no body, so postgrest reads the code
    from Proxy-Status, after pydantic fails on the empty body; the API answered the lease 500."""
    from pydantic import ValidationError

    exc = count_error(500, STATEMENT_TIMEOUT)
    assert exc.code == "57014" and isinstance(exc.__cause__, ValidationError)  # type: ignore[attr-defined]
    assert sc.did_not_answer(exc) and sc.unanswered_cause(exc) == "57014"


@pytest.mark.parametrize(
    ("status", "headers", "content", "asked_again"),
    [
        (500, STATEMENT_TIMEOUT, b"", True),
        (503, {"Proxy-Status": "PostgREST; error=53300"}, b"", True),  # too many connections
        (502, {}, b"<html>Bad Gateway</html>", True),  # a proxy's page: the HTTP status is the code
        (500, {}, b"upstream timed out", True),
        (400, {"Proxy-Status": "PostgREST; error=42703"}, b"", False),  # no such column: wrong every time
        (404, {}, b"", False),
    ],
)
def test_an_error_without_a_json_body_is_judged_by_its_code(status, headers, content, asked_again):
    exc = count_error(status, headers, content)
    assert sc.did_not_answer(exc) is asked_again


@pytest.mark.parametrize(
    ("code", "asked_again"),
    [
        ("57014", True),  # statement timeout
        ("55P03", True),  # lock timeout
        ("40001", True),  # serialisation failure
        ("40P01", True),  # deadlock
        ("57P01", True),  # shut down by an administrator, as in a failover
        ("08006", True),  # connection failure
        ("53300", True),  # too many connections
        ("PGRST002", True),
        ("503", True),
        ("23505", False),  # a duplicate key: the same answer again
        ("22P02", False),  # bad input
        ("42501", False),  # permission denied
        ("PGRST116", False),
        (None, False),
    ],
)
def test_postgres_too_busy_is_asked_again_and_a_wrong_question_is_not(code, asked_again):
    from postgrest.exceptions import APIError

    assert sc.did_not_answer(APIError({"code": code, "message": "m"})) is asked_again


def test_the_cause_names_the_code_or_the_error_type():
    import httpx
    from postgrest.exceptions import APIError

    assert sc.unanswered_cause(APIError({"code": "PGRST002"})) == "PGRST002"
    assert sc.unanswered_cause(APIError({"message": "no code"})) == "APIError"
    assert sc.unanswered_cause(httpx.ReadTimeout("stalled")) == "ReadTimeout"
