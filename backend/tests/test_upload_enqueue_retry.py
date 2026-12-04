# Copyright (c) 2024
# SPDX-License-Identifier: GPL-3.0-or-later
"""Transient-failure handling on the upload path.

From the 2026-09-05 person-detection bench run: a whole batch lost its archive
job because the shared Supabase client's HTTP/2 connection had been closed
(ConnectionTerminated) while the previous batch's job was using it (domain/upload_intake.py,
_enqueue_upload_job).
"""

import httpx
import pytest

from app.domain import upload_intake
from app.services.supabase_client import is_dropped_connection


class TestEnqueueRetry:
    def test_transient_transport_errors_are_recognised(self):
        assert is_dropped_connection(httpx.RemoteProtocolError("Server disconnected"))
        assert is_dropped_connection(RuntimeError("<ConnectionTerminated error_code:1, last_stream_id:33>"))
        assert not is_dropped_connection(ValueError("bad deployment id"))

    async def test_retries_once_with_a_fresh_client(self, monkeypatch):
        attempts = []
        resets = []

        async def enqueue(**kwargs):
            attempts.append(kwargs)
            if len(attempts) == 1:
                raise RuntimeError("<ConnectionTerminated error_code:1, last_stream_id:33, additional_data:None>")
            return {"enabled": True, "status": "queued", "job_id": "job-2"}

        monkeypatch.setattr(upload_intake, "_enqueue_upload_job", enqueue)
        monkeypatch.setattr(upload_intake, "reset_service_client", lambda: resets.append(1))
        out = await upload_intake._enqueue_upload_job_with_retry(files=[], run_ai=True)
        assert out["job_id"] == "job-2"
        assert len(attempts) == 2 and attempts[0] == attempts[1]
        assert resets == [1]

    async def test_a_second_transport_failure_surfaces(self, monkeypatch):
        async def enqueue(**kwargs):
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")

        monkeypatch.setattr(upload_intake, "_enqueue_upload_job", enqueue)
        monkeypatch.setattr(upload_intake, "reset_service_client", lambda: None)
        with pytest.raises(httpx.RemoteProtocolError):
            await upload_intake._enqueue_upload_job_with_retry(files=[])

    async def test_other_errors_are_not_retried(self, monkeypatch):
        attempts = []
        resets = []

        async def enqueue(**kwargs):
            attempts.append(1)
            raise ValueError("no such deployment")

        monkeypatch.setattr(upload_intake, "_enqueue_upload_job", enqueue)
        monkeypatch.setattr(upload_intake, "reset_service_client", lambda: resets.append(1))
        with pytest.raises(ValueError):
            await upload_intake._enqueue_upload_job_with_retry(files=[])
        assert attempts == [1] and resets == []
