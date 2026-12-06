# Copyright (c) 2024
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the iNaturalist token service and its routes."""

import base64
import hashlib
import json
import os
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet, InvalidToken
from fastapi.testclient import TestClient

# Ensure iNat config vars exist for import
os.environ.setdefault("INAT_CLIENT_SECRET", "test_client_secret_for_encryption_key_derivation")

from app.config import settings
from app.schemas.inaturalist import INatConnectionStatus
from app.services import inat_oauth
from app.services.inat_oauth import (
    INatKeyError,
    INatOAuthError,
    decrypt_token,
    encrypt_token,
    inat_settings_problems,
    is_token_expired,
    resolve_api_jwt,
    token_key_problem,
)

# A sound token key: 32 characters or more.
SOUND_KEY = "x" * 43
OTHER_KEY = "y" * 43


class TestTokenEncryption:
    @pytest.fixture(autouse=True)
    def _sound_key(self, monkeypatch):
        # settings may be built before this module's setdefault runs, so set the key here.
        monkeypatch.setattr(settings, "INAT_TOKEN_KEY", SOUND_KEY)

    def test_encrypt_decrypt_roundtrip(self):
        token = {
            "access_token": "at_12345",
            "refresh_token": "rt_67890",
            "expires_in": 86400,
            "obtained_at": 1700000000,
        }
        encrypted = encrypt_token(token)
        decrypted = decrypt_token(encrypted)
        assert decrypted == token

    def test_encrypted_is_not_plaintext(self):
        token = {"access_token": "secret_token_value"}
        encrypted = encrypt_token(token)
        assert "secret_token_value" not in encrypted

    def test_different_tokens_produce_different_ciphertexts(self):
        t1 = {"access_token": "token_1"}
        t2 = {"access_token": "token_2"}
        assert encrypt_token(t1) != encrypt_token(t2)


def _no_service_client():
    raise AssertionError("no token is read or written without a sound key")


def _keys(monkeypatch, token_key: str, client_secret: str) -> None:
    monkeypatch.setattr(settings, "INAT_TOKEN_KEY", token_key)
    monkeypatch.setattr(settings, "INAT_CLIENT_SECRET", client_secret)


def _stored_with(key: str, token: dict) -> str:
    """A token as stored under ``key``: SHA-256 of the key as the Fernet key, as before INAT_TOKEN_KEY."""
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest())).encrypt(json.dumps(token).encode()).decode()


class TestTokenKey:
    """INAT_TOKEN_KEY keys the stored tokens, INAT_CLIENT_SECRET in its place while it is unset. An
    empty or short key is one anyone can derive (#123)."""

    def test_the_new_name_is_used(self, monkeypatch):
        _keys(monkeypatch, SOUND_KEY, "")
        assert settings.inat_token_key_name == "INAT_TOKEN_KEY"
        assert token_key_problem() is None
        assert decrypt_token(encrypt_token({"access_token": "at"})) == {"access_token": "at"}
        assert decrypt_token(_stored_with(SOUND_KEY, {"api_token": "jwt"})) == {"api_token": "jwt"}

    @pytest.mark.parametrize("token_key", ["", "   "])
    def test_without_it_the_client_secret_keeps_stored_tokens_readable(self, monkeypatch, token_key):
        # Padded as a secret store might hand it over: the key was always derived unstripped.
        secret = f" {SOUND_KEY}\n"
        _keys(monkeypatch, token_key, secret)
        assert settings.inat_token_key_name == "INAT_CLIENT_SECRET"
        assert settings.inat_token_key == secret
        assert token_key_problem() is None
        assert decrypt_token(_stored_with(secret, {"api_token": "jwt"})) == {"api_token": "jwt"}

    def test_when_both_are_set_the_new_name_wins(self, monkeypatch):
        _keys(monkeypatch, OTHER_KEY, SOUND_KEY)
        assert settings.inat_token_key == OTHER_KEY
        assert decrypt_token(_stored_with(OTHER_KEY, {"api_token": "jwt"})) == {"api_token": "jwt"}
        # A different value from the old secret's: what was stored under the secret is lost.
        with pytest.raises(InvalidToken):
            decrypt_token(_stored_with(SOUND_KEY, {"api_token": "jwt"}))

    def test_a_short_new_key_is_refused_though_the_client_secret_is_sound(self, monkeypatch):
        _keys(monkeypatch, "changeme", SOUND_KEY)
        assert token_key_problem() == "iNaturalist accounts can't be connected on this server: INAT_TOKEN_KEY is shorter than 32 characters"

    @pytest.mark.parametrize(
        ("token_key", "client_secret", "reason"),
        [
            ("", "", "INAT_TOKEN_KEY is not set"),
            ("   ", "   ", "INAT_TOKEN_KEY is not set"),
            ("changeme", "", "INAT_TOKEN_KEY is shorter than 32 characters"),
            ("", "changeme", "INAT_TOKEN_KEY is not set, and INAT_CLIENT_SECRET, used in its place, is shorter than 32 characters"),
        ],
    )
    def test_a_missing_or_short_key_is_refused_and_named(self, monkeypatch, token_key, client_secret, reason):
        _keys(monkeypatch, token_key, client_secret)
        problem = token_key_problem()
        assert problem == f"iNaturalist accounts can't be connected on this server: {reason}"
        with pytest.raises(INatKeyError, match="INAT_TOKEN_KEY"):
            encrypt_token({"access_token": "at"})

    async def test_no_token_is_stored_or_read_without_a_sound_key(self, monkeypatch):
        _keys(monkeypatch, "", "")
        monkeypatch.setattr(inat_oauth, "create_service_client", _no_service_client)
        with pytest.raises(INatKeyError):
            await inat_oauth.store_user_token("u1", {"api_token": "jwt"})
        assert await inat_oauth.get_user_token("u1") is None

    def test_settings_check_names_the_key_problem(self, monkeypatch):
        _keys(monkeypatch, "", "")
        assert inat_settings_problems() == [token_key_problem()]

        # The pasted token needs only the key.
        monkeypatch.setattr(settings, "INAT_TOKEN_KEY", SOUND_KEY)
        assert inat_settings_problems() == []


class _TokenTable:
    """The ``inat_tokens`` table as the token service reads and writes it."""

    def __init__(self):
        self.rows: dict[str, dict] = {}
        self._user = None

    def table(self, name):
        assert name == "inat_tokens"
        return self

    def upsert(self, row, on_conflict=None):
        self.rows[row["user_id"]] = row
        return self

    def select(self, *_a):
        return self

    def eq(self, _col, value):
        self._user = value
        return self

    def execute(self):
        row = self.rows.get(self._user)
        return SimpleNamespace(data=[row] if row else [])


class TestPastedToken:
    """The pasted personal token is the only way to connect (#562)."""

    @pytest.fixture(autouse=True)
    def _sound_key(self, monkeypatch):
        monkeypatch.setattr(settings, "INAT_TOKEN_KEY", SOUND_KEY)

    async def test_a_fresh_pasted_token_is_read_back_and_used_as_the_jwt(self, monkeypatch):
        import time

        db = _TokenTable()
        monkeypatch.setattr(inat_oauth, "create_service_client", lambda: db)
        token = {"api_token": "jwt", "manual": True, "inat_username": "kiwi", "obtained_at": int(time.time()), "expires_in": 86400}
        await inat_oauth.store_user_token("u1", token)

        assert db.rows["u1"]["inat_username"] == "kiwi"
        stored = await inat_oauth.get_user_token("u1")
        assert stored == token
        assert resolve_api_jwt(stored) == "jwt"

    async def test_an_expired_pasted_token_reads_as_not_connected(self, monkeypatch):
        db = _TokenTable()
        monkeypatch.setattr(inat_oauth, "create_service_client", lambda: db)
        await inat_oauth.store_user_token("u1", {"api_token": "jwt", "manual": True, "obtained_at": 1_000_000_000, "expires_in": 86400})

        assert await inat_oauth.get_user_token("u1") is None

    def test_a_token_from_the_removed_oauth_sign_in_asks_for_a_pasted_one(self):
        with pytest.raises(INatOAuthError, match="paste a new API token"):
            resolve_api_jwt({"access_token": "at", "refresh_token": "rt"})


@pytest.fixture
def api(monkeypatch):
    from app.dependencies import get_current_user
    from app.main import app

    monkeypatch.setattr(settings, "FF_INAT_ENABLED", True)
    _keys(monkeypatch, "", "")
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="u1")
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("post", "/api/inat/token", {"api_token": "jwt"}),
        ("get", "/api/inat/status", None),
        ("post", "/api/inat/publish", {"media_ids": ["m1"]}),
    ],
)
def test_routes_refuse_to_connect_or_publish_without_a_sound_key(api, monkeypatch, method, path, body):
    async def never(*_args, **_kwargs):
        raise AssertionError("a refused call must not reach iNaturalist or the database")

    monkeypatch.setattr("app.routers.inaturalist.validate_api_token", never)
    monkeypatch.setattr("app.routers.inaturalist.writable_media_ids", never)
    resp = api.request(method, path, json=body)
    assert resp.status_code == 503
    assert "INAT_TOKEN_KEY is not set" in resp.json()["detail"]


class TestTokenExpiry:
    def test_fresh_token_not_expired(self):
        import time

        token = {
            "obtained_at": int(time.time()),
            "expires_in": 86400,
        }
        assert not is_token_expired(token)

    def test_old_token_is_expired(self):
        token = {
            "obtained_at": 1000000000,  # Year 2001
            "expires_in": 3600,
        }
        assert is_token_expired(token)

    def test_buffer_window(self):
        import time

        # Token that expires in exactly 200 seconds
        token = {
            "obtained_at": int(time.time()),
            "expires_in": 200,
        }
        # With default 300s buffer, this should be "expired"
        assert is_token_expired(token, buffer_seconds=300)
        # With 100s buffer, still valid
        assert not is_token_expired(token, buffer_seconds=100)


class TestINatSchemas:
    def test_connection_status_disconnected(self):
        status = INatConnectionStatus(connected=False)
        assert status.connected is False
        assert status.inat_username is None

    def test_connection_status_connected(self):
        status = INatConnectionStatus(
            connected=True,
            inat_username="wildlife_user",
            inat_user_id=12345,
        )
        assert status.connected is True
        assert status.inat_username == "wildlife_user"
