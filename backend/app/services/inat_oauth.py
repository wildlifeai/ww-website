# Copyright (c) 2024
# SPDX-License-Identifier: GPL-3.0-or-later
"""iNaturalist tokens: the personal API token a person pastes, stored encrypted.

The person copies the JWT from https://www.inaturalist.org/users/api_token and pastes it
(``POST /api/inat/token``). It is checked against ``/v1/users/me``, stored encrypted in
``inat_tokens`` and sent as is to https://api.inaturalist.org/v1. It lasts about a day and cannot
be refreshed: once it expires the person reads as not connected and pastes a new one.

The OAuth sign-in was removed in #562: its state lived in one process's memory, which Lambda
does not keep between requests.
"""

import base64
import hashlib
import json
import time
from typing import Any, Dict, Optional

import httpx
import structlog
from cryptography.fernet import Fernet

from app.config import settings
from app.services.db_utils import rows_of
from app.services.supabase_client import create_service_client

logger = structlog.get_logger()

INAT_API_BASE = "https://api.inaturalist.org/v1"


class INatOAuthError(Exception):
    """Raised when a pasted token is missing, refused or cannot be used."""

    pass


class INatKeyError(INatOAuthError):
    """Raised when this server has no sound key to encrypt iNaturalist tokens with."""


# ── Encryption helpers ───────────────────────────────────────────────

# An empty or short key (settings.inat_token_key) is one anyone can derive, so tokens are neither
# stored nor read with it (#123).
MIN_TOKEN_KEY_CHARS = 32
_CANNOT_CONNECT = "iNaturalist accounts can't be connected on this server"


def token_key_problem() -> Optional[str]:
    """Why this server cannot encrypt iNaturalist tokens, or None when it can."""
    key = settings.inat_token_key.strip()
    if not key:
        return f"{_CANNOT_CONNECT}: INAT_TOKEN_KEY is not set"
    if len(key) < MIN_TOKEN_KEY_CHARS:
        if settings.inat_token_key_name == "INAT_TOKEN_KEY":
            return f"{_CANNOT_CONNECT}: INAT_TOKEN_KEY is shorter than {MIN_TOKEN_KEY_CHARS} characters"
        return (
            f"{_CANNOT_CONNECT}: INAT_TOKEN_KEY is not set, and INAT_CLIENT_SECRET, used in its place, "
            f"is shorter than {MIN_TOKEN_KEY_CHARS} characters"
        )
    return None


def inat_settings_problems() -> list[str]:
    """What stops iNaturalist working with this server's settings, for the startup log: only the
    token key, since people connect with a pasted token."""
    return [p for p in [token_key_problem()] if p]


def _get_fernet() -> Fernet:
    """Derive a Fernet key from ``settings.inat_token_key`` (SHA-256 of it).

    Changing the key makes every stored token unreadable, which disconnects everyone. Refuses
    (INatKeyError) when the key is missing or too short (token_key_problem).
    """
    problem = token_key_problem()
    if problem:
        raise INatKeyError(problem)
    key_material = hashlib.sha256(settings.inat_token_key.encode()).digest()
    fernet_key = base64.urlsafe_b64encode(key_material)
    return Fernet(fernet_key)


def encrypt_token(token_data: Dict[str, Any]) -> str:
    """Encrypt token JSON for storage in Supabase."""
    f = _get_fernet()
    plaintext = json.dumps(token_data).encode()
    return f.encrypt(plaintext).decode()


def decrypt_token(encrypted: str) -> Dict[str, Any]:
    """Decrypt token JSON from Supabase storage."""
    f = _get_fernet()
    plaintext = f.decrypt(encrypted.encode())
    return json.loads(plaintext.decode())


def is_token_expired(token_data: Dict[str, Any], buffer_seconds: int = 300) -> bool:
    """Check if a token is expired (with a safety buffer)."""
    obtained_at = token_data.get("obtained_at", 0)
    expires_in = token_data.get("expires_in", 0)
    return time.time() > (obtained_at + expires_in - buffer_seconds)


# ── Token persistence (Supabase) ─────────────────────────────────────


async def store_user_token(user_id: str, token_data: Dict[str, Any]) -> None:
    """Store encrypted iNat token in Supabase for a user.

    Uses upsert so reconnecting overwrites the old token. Raises INatKeyError, before any
    write, when the server has no sound key.
    """
    encrypted = encrypt_token(token_data)
    client = create_service_client()

    client.table("inat_tokens").upsert(
        {
            "user_id": user_id,
            "encrypted_token": encrypted,
            "inat_username": token_data.get("inat_username", ""),
        },
        on_conflict="user_id",
    ).execute()

    logger.info("inat_token_stored", user_id=user_id)


async def get_user_token(user_id: str) -> Optional[Dict[str, Any]]:
    """Retrieve and decrypt a stored iNat token.

    Returns:
        Token dict, or None if not connected, or once the token has expired: a pasted token
        cannot be refreshed, so the person pastes a new one. None too without a sound key
        (token_key_problem): the routes that connect an account say why.
    """
    if token_key_problem():
        return None
    client = create_service_client()

    response = client.table("inat_tokens").select("encrypted_token").eq("user_id", user_id).execute()

    if not response.data:
        return None

    try:
        token_data = decrypt_token(rows_of(response)[0]["encrypted_token"])
    except Exception as e:
        logger.error("inat_token_decrypt_failed", user_id=user_id, error=str(e))
        return None

    if is_token_expired(token_data):
        return None

    return token_data


async def revoke_user_token(user_id: str) -> bool:
    """Delete stored iNat token (disconnect)."""
    client = create_service_client()

    client.table("inat_tokens").delete().eq("user_id", user_id).execute()

    logger.info("inat_token_revoked", user_id=user_id)
    return True


# ── API JWT ──────────────────────────────────────────────────────────


def resolve_api_jwt(token_data: Dict[str, Any]) -> str:
    """The api.inaturalist.org JWT of a stored token: the pasted ``api_token``. A token stored by
    the OAuth sign-in (removed in #562) has none, so its owner pastes one."""
    jwt = token_data.get("api_token")
    if not jwt:
        raise INatOAuthError("Reconnect iNaturalist: paste a new API token")
    return jwt


async def validate_api_token(api_jwt: str) -> str:
    """Validate a pasted iNaturalist API JWT.

    Calls ``GET /v1/users/me`` with the JWT and returns the account login, so we
    confirm the token works AND capture a username for display before storing it.

    Raises:
        INatOAuthError: if the token is missing, invalid, or expired.
    """
    if not api_jwt:
        raise INatOAuthError("No token provided")

    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.get(
            f"{INAT_API_BASE}/users/me",
            headers={"Authorization": api_jwt},
        )

    if response.status_code != 200:
        raise INatOAuthError("Invalid or expired iNaturalist token")

    results = response.json().get("results") or []
    if not results:
        raise INatOAuthError("Could not read your iNaturalist profile from this token")
    return results[0].get("login") or results[0].get("name") or ""
