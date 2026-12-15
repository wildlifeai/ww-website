"""A training export without Edge Impulse hands back a link that opens, or fails and says so."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

PARAMS = {
    "media_ids": ["m1", "m2"],
    "model_name": "Rat or not",
    "classes": [{"label": "rat", "scientific_name": "Rattus"}],
}


@pytest.fixture
def export_env(monkeypatch):
    from app.domain import training
    from app.jobs import store

    monkeypatch.setattr(store, "create_service_client", lambda: MagicMock())
    summary = SimpleNamespace(labels=["not rat", "rat"])
    monkeypatch.setattr(training, "build_training_dataset", AsyncMock(return_value=([("a", b"x")], [("b", b"y")], summary)))
    monkeypatch.setattr(training, "build_dataset_zip", lambda *args, **kwargs: b"PK\x05\x06" + b"\0" * 18)
    monkeypatch.setattr(training, "training_mode", lambda: "export_only")
    upload = AsyncMock(return_value=True)
    monkeypatch.setattr("app.services.storage.upload_to_storage", upload)
    bucket = MagicMock()
    client = MagicMock()
    client.storage.from_.return_value = bucket
    monkeypatch.setattr("app.services.supabase_client.create_service_client", lambda: client)
    return bucket, upload


async def _run(fails: bool = False):
    from app.domain.training import TrainingError
    from app.jobs import definitions, store

    job_id = await store.create_job(user_id="user-1", kind="training")
    if fails:
        with pytest.raises(TrainingError):
            await definitions.train_species_brain_job(job_id, "user-1", None, "org-1", PARAMS)
    else:
        await definitions.train_species_brain_job(job_id, "user-1", None, "org-1", PARAMS)
    return job_id, await store.get_job(job_id)


async def test_completes_with_the_signed_link(export_env):
    bucket, upload = export_env
    bucket.create_signed_url.return_value = {"signedURL": "https://storage.example/signed?token=t"}
    job_id, job = await _run()
    assert job.status.value == "completed"
    assert job.result_url == "https://storage.example/signed?token=t"
    assert upload.await_args.args[:2] == ("firmware", f"temp/training/{job_id}/rat_or_not-dataset.zip")


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param({"side_effect": RuntimeError("storage unavailable")}, id="signing raises"),
        pytest.param({"return_value": {"signedURL": ""}}, id="empty link"),
        pytest.param({"return_value": None}, id="no answer"),
    ],
)
async def test_fails_when_no_link_can_be_made(export_env, answer):
    bucket, _ = export_env
    bucket.create_signed_url.configure_mock(**answer)
    _, job = await _run(fails=True)
    assert job.status.value == "failed"
    assert "no download link" in job.error
    assert job.result_url is None
