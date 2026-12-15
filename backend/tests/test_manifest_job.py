"""The SD card package job hands back a link that opens, or fails and says so."""

from unittest.mock import AsyncMock, MagicMock

import pytest


@pytest.fixture
def manifest_env(monkeypatch):
    from app.jobs import store

    monkeypatch.setattr(store, "create_service_client", lambda: MagicMock())
    monkeypatch.setattr("app.domain.manifest.generate_manifest", AsyncMock(return_value=b"PK\x05\x06" + b"\0" * 18))
    upload = AsyncMock(return_value=True)
    monkeypatch.setattr("app.services.storage.upload_to_storage", upload)
    bucket = MagicMock()
    client = MagicMock()
    client.storage.from_.return_value = bucket
    monkeypatch.setattr("app.services.supabase_client.create_service_client", lambda: client)
    return bucket, upload


async def _run():
    from app.jobs import definitions, store

    job_id = await store.create_job(user_id="user-1", kind="manifest")
    await definitions.generate_manifest_job(job_id, {})
    return job_id, await store.get_job(job_id)


async def test_completes_with_the_signed_link(manifest_env):
    bucket, upload = manifest_env
    bucket.create_signed_url.return_value = {"signedURL": "https://storage.example/signed?token=t"}
    job_id, job = await _run()
    assert job.status.value == "completed"
    assert job.result_url == "https://storage.example/signed?token=t"
    assert upload.await_args.args[:2] == ("firmware", f"temp/manifests/{job_id}/Setup_Package.zip")
    assert bucket.create_signed_url.call_args.kwargs == {"expires_in": 900}


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param({"side_effect": RuntimeError("storage unavailable")}, id="signing raises"),
        pytest.param({"return_value": {"signedURL": ""}}, id="empty link"),
        pytest.param({"return_value": None}, id="no answer"),
    ],
)
async def test_fails_when_no_link_can_be_made(manifest_env, answer):
    bucket, _ = manifest_env
    bucket.create_signed_url.configure_mock(**answer)
    _, job = await _run()
    assert job.status.value == "failed"
    assert "no download link" in job.error
    assert job.result_url is None


async def test_fails_when_the_upload_fails(manifest_env):
    bucket, upload = manifest_env
    upload.return_value = False
    _, job = await _run()
    assert job.status.value == "failed" and job.result_url is None
    bucket.create_signed_url.assert_not_called()
