# Copyright (c) 2024
# SPDX-License-Identifier: GPL-3.0-or-later
"""Standard API response envelope.

Every endpoint returns either:
  { "data": ..., "meta": { "request_id": "..." } }
or:
  { "error": { "code": "...", "message": "...", "retryable": bool }, "meta": { ... } }
"""

from typing import Any, Optional

from pydantic import BaseModel, Field


class ApiError(BaseModel):
    """Structured error payload."""

    code: str = Field(..., description="Machine-readable error code")
    message: str = Field(..., description="Human-readable error message")
    retryable: bool = Field(default=False, description="Whether the client should retry")
    details: Optional[str] = Field(default=None, description="Extra diagnostic info")


class ApiMeta(BaseModel):
    """Response metadata."""

    request_id: Optional[str] = None
    total: Optional[int] = None
    page: Optional[int] = None


class ApiResponse(BaseModel):
    """Standard response envelope wrapping all API responses."""

    data: Optional[Any] = None
    error: Optional[ApiError] = None
    meta: ApiMeta = Field(default_factory=ApiMeta)


def feature_disabled(request_id: Optional[str], message: str) -> ApiResponse:
    """The answer of a route whose feature flag is off: HTTP 200 with ``FEATURE_DISABLED``, which
    the website's probes read (``frontend/src/lib/featureFlags.ts``). ``message`` names the flag."""
    return ApiResponse(error=ApiError(code="FEATURE_DISABLED", message=message), meta=ApiMeta(request_id=request_id))
