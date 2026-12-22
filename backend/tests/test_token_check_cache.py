# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The bearer-token check asks Supabase Auth once per token, then reuses the answer for a while."""

import base64
import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from app import dependencies
from app.dependencies import TOKEN_CHECK_TTL_SECONDS, get_current_user, get_optional_user


def _jwt(exp: float) -> str:
    def part(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{part({'alg': 'HS256'})}.{part({'sub': 'u1', 'exp': int(exp)})}.sig"


def _request():
    return SimpleNamespace(state=SimpleNamespace())


@pytest.fixture
def auth_client(monkeypatch):
    client = MagicMock()
    client.auth.get_user.return_value = SimpleNamespace(user=SimpleNamespace(id="u1"))
    monkeypatch.setattr(dependencies.supabase_client, "create_anon_client", lambda: client)
    return client


async def test_asks_supabase_auth_once_per_token(auth_client):
    token = _jwt(time.time() + 3600)
    for _ in range(5):
        user = await get_current_user(_request(), authorization=f"Bearer {token}")
        assert user.id == "u1"
    assert auth_client.auth.get_user.call_count == 1


async def test_each_token_is_checked_on_its_own(auth_client):
    await get_current_user(_request(), authorization=f"Bearer {_jwt(time.time() + 3600)}")
    await get_current_user(_request(), authorization=f"Bearer {_jwt(time.time() + 3601)}")
    assert auth_client.auth.get_user.call_count == 2


async def test_a_refused_token_is_not_cached(auth_client):
    token = _jwt(time.time() + 3600)
    auth_client.auth.get_user.side_effect = Exception("invalid JWT")
    with pytest.raises(HTTPException) as exc:
        await get_current_user(_request(), authorization=f"Bearer {token}")
    assert exc.value.status_code == 401
    auth_client.auth.get_user.side_effect = None
    assert (await get_current_user(_request(), authorization=f"Bearer {token}")).id == "u1"
    assert auth_client.auth.get_user.call_count == 2


async def test_no_user_is_a_401_and_not_cached(auth_client):
    token = _jwt(time.time() + 3600)
    auth_client.auth.get_user.return_value = SimpleNamespace(user=None)
    with pytest.raises(HTTPException):
        await get_current_user(_request(), authorization=f"Bearer {token}")
    assert await get_optional_user(_request(), authorization=f"Bearer {token}") is None
    assert auth_client.auth.get_user.call_count == 2


async def test_an_expired_token_is_refused_without_asking(auth_client):
    with pytest.raises(HTTPException) as exc:
        await get_current_user(_request(), authorization=f"Bearer {_jwt(time.time() - 5)}")
    assert exc.value.status_code == 401
    assert auth_client.auth.get_user.call_count == 0


async def test_the_answer_never_outlives_the_token(auth_client, monkeypatch):
    seen: list[int] = []
    real_cached = dependencies.cached

    async def spy(key, ttl, fetch_fn):
        seen.append(ttl)
        return await real_cached(key=key, ttl=ttl, fetch_fn=fetch_fn)

    monkeypatch.setattr(dependencies, "cached", spy)
    await get_current_user(_request(), authorization=f"Bearer {_jwt(time.time() + 60)}")
    await get_current_user(_request(), authorization=f"Bearer {_jwt(time.time() + 3600)}")
    assert 0 < seen[0] <= 60
    assert seen[1] == TOKEN_CHECK_TTL_SECONDS


async def test_optional_user_shares_the_cache(auth_client):
    token = _jwt(time.time() + 3600)
    request = _request()
    assert (await get_optional_user(request, authorization=f"Bearer {token}")).id == "u1"
    assert request.state.verified_user_id == "u1"
    assert (await get_current_user(_request(), authorization=f"Bearer {token}")).id == "u1"
    assert auth_client.auth.get_user.call_count == 1


async def test_a_token_that_is_not_a_jwt_is_still_checked(auth_client):
    assert (await get_current_user(_request(), authorization="Bearer not-a-jwt")).id == "u1"
    assert auth_client.auth.get_user.call_count == 1
