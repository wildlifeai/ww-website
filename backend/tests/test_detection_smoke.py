# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""scripts/detection_smoke.py (#437): the onboarding image set and how its labels are judged.

The manifest is checked against the fixtures it names and the demo labels of the WW500 frames;
``fetch`` keeps only the photo the manifest's hash names; ``judge`` reads the cloud AI's verdict
as the grid does and compares it with the expected label. The upload itself needs a running
backend and is not exercised here.
"""

from __future__ import annotations

import csv
import hashlib
import importlib.util
import io
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

_spec = importlib.util.spec_from_file_location("detection_smoke", ROOT / "scripts" / "detection_smoke.py")
assert _spec and _spec.loader
ds = importlib.util.module_from_spec(_spec)
sys.modules["detection_smoke"] = ds  # its dataclasses look their module up while it loads
_spec.loader.exec_module(ds)


def entry(**over):
    base = dict(
        id="x",
        source="lila-wellington",
        file=ds.LILA_HOST + "a.JPG",
        licence="CDLA-Permissive-1.0",
        observation_type="animal",
        scientific_name="Felis catus",
        min_count=1,
        conditions="day",
        sha256="0" * 64,
    )
    base.update(over)
    return ds.Entry(**base)


def ai(**over) -> dict:
    row = {"source_type": "ai", "ai_origin": "cloud", "review_status": "ai_reviewed", "classification_method": "machine", "count": 1}
    row.update(over)
    return row


# ── The manifest ────────────────────────────────────────────


def test_the_manifest_holds_lila_photos_and_ww500_frames_that_exist():
    entries = ds.read_manifest()
    lila = [e for e in entries if e.is_lila]
    ww500 = [e for e in entries if not e.is_lila]
    assert 20 <= len(lila) <= 30 and 5 <= len(ww500) <= 6
    assert {e.observation_type for e in entries} == ds.OBSERVATION_TYPES
    assert all(e.licence == "CDLA-Permissive-1.0" for e in lila)
    assert all(e.path().is_file() for e in ww500)
    assert any(e.min_count > 1 for e in entries) and any("night" in e.conditions for e in entries)


def test_the_ww500_frames_expect_their_demo_labels():
    with (ds.WW500_ROOT / "demo-labels.csv").open(newline="", encoding="utf-8") as f:
        demo = {r["path"]: r for r in csv.DictReader(f)}
    for e in ds.read_manifest():
        if not e.is_lila:
            assert (demo[e.file]["observation_type"], demo[e.file]["scientific_name"]) == (e.observation_type, e.scientific_name), e.id


@pytest.mark.parametrize(
    "row, error",
    [
        ("a,lila-wellington,https://example.org/a.jpg,CDLA,animal,Felis catus,Cat,,day," + "0" * 64, "URL"),
        ("a,lila-wellington," + ds.LILA_HOST + "a.jpg,CDLA,mammal,Felis catus,Cat,,day," + "0" * 64, "observation_type"),
        ("a,ww500,sdcard/x.JPG,GPL,animal,,,,day,", "scientific_name"),
    ],
)
def test_read_manifest_refuses_a_row_it_cannot_judge_or_fetch(tmp_path, row, error):
    header = "id,source,file,licence,observation_type,scientific_name,vernacular_name,min_count,conditions,sha256"
    path = tmp_path / "manifest.csv"
    path.write_text(f"{header}\n{row}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=error):
        ds.read_manifest(path)


# ── fetch ───────────────────────────────────────────────────


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_fetch_downloads_a_missing_photo_once_and_checks_its_hash(tmp_path):
    content = b"photo"
    e = entry(sha256=hashlib.sha256(content).hexdigest())
    calls = []

    def opener(url, timeout):
        calls.append(url)
        return Response(content)

    assert ds.fetch([e], tmp_path, opener) == 1
    assert e.path(tmp_path).read_bytes() == content
    assert ds.fetch([e], tmp_path, opener) == 0
    assert calls == [e.file]


def test_fetch_keeps_no_file_whose_hash_differs(tmp_path):
    e = entry(sha256="1" * 64)
    with pytest.raises(ds.SmokeError, match="SHA-256"):
        ds.fetch([e], tmp_path, lambda url, timeout: Response(b"something else"))
    assert list(tmp_path.iterdir()) == []


# ── judge ───────────────────────────────────────────────────


def test_a_matching_species_passes():
    assert ds.judge(entry(), [ai(observation_type="animal", scientific_name="Felis catus")], {}, {}).ok


def test_a_broader_or_narrower_name_passes_by_name():
    assert ds.judge(entry(scientific_name="Rattus rattus"), [ai(observation_type="animal", scientific_name="Rattus")], {}, {}).ok
    assert ds.judge(entry(scientific_name="Capra"), [ai(observation_type="animal", scientific_name="Capra hircus")], {}, {}).ok
    assert ds.judge(entry(scientific_name="Gallus gallus"), [ai(observation_type="animal", scientific_name="Gallus gallus domesticus")], {}, {}).ok


def test_a_class_matches_a_species_through_the_taxa_lineage():
    aves = {"id": "t-aves", "scientific_name": "Aves", "rank": "class", "class": "Aves"}
    blackbird = {"id": "t-merula", "scientific_name": "Turdus merula", "rank": "species", "class": "Aves", "genus": "Turdus"}
    blackbird["species"] = "Turdus merula"
    by_id = {"t-merula": blackbird}
    by_name = {"aves": aves}
    obs = [ai(observation_type="animal", scientific_name="Turdus merula", taxon_id="t-merula")]
    assert ds.judge(entry(scientific_name="Aves"), obs, by_id, by_name).ok
    assert not ds.judge(entry(scientific_name="Aves"), obs, {}, {}).ok


def test_another_species_or_type_differs():
    assert not ds.judge(entry(), [ai(observation_type="animal", scientific_name="Trichosurus vulpecula")], {}, {}).ok
    outcome = ds.judge(entry(observation_type="vehicle", scientific_name=""), [ai(observation_type="human")], {}, {})
    assert not outcome.ok and outcome.got == "human"


def test_a_blank_verdict_passes_only_a_blank_expectation():
    blank = [ai(observation_type="blank")]
    assert ds.judge(entry(observation_type="blank", scientific_name=""), blank, {}, {}).ok
    assert ds.judge(entry(), blank, {}, {}).got == "blank"
    assert not ds.judge(entry(), blank, {}, {}).ok


def test_min_count_asks_for_that_many_animals():
    two = [ai(observation_type="animal", scientific_name="Capra hircus", count=2)]
    one = [ai(observation_type="animal", scientific_name="Capra hircus", count=1)]
    assert ds.judge(entry(scientific_name="Capra", min_count=2), two, {}, {}).ok
    assert not ds.judge(entry(scientific_name="Capra", min_count=2), one, {}, {}).ok


def test_only_the_cloud_ai_counts():
    person = {"source_type": "human", "review_status": "human_reviewed", "observation_type": "animal", "scientific_name": "Felis catus"}
    edge = ai(ai_origin="edge", observation_type="animal", scientific_name="Felis catus")
    deleted = ai(observation_type="animal", scientific_name="Felis catus", deleted_at="2026-12-06T00:00:00Z")
    outcome = ds.judge(entry(), [person, edge, deleted], {}, {})
    assert (outcome.ok, outcome.got) == (False, "no AI result")
    assert not ds.judge(entry(), [person, ai(observation_type="animal", scientific_name="Mus musculus")], {}, {}).ok


def test_the_consensus_decides_presence_as_the_grid_shows_it():
    rows = [ai(observation_type="animal", scientific_name="Felis catus"), {"source_type": "consensus", "observation_type": "blank"}]
    assert ds.judge(entry(observation_type="blank", scientific_name=""), rows, {}, {}).ok


# ── run, against a stand-in backend and Supabase ────────────


API = "http://api.test"
SUPABASE = "http://supabase.test"


@pytest.fixture
def stand_in(tmp_path, monkeypatch):
    """One LILA photo and one WW500 frame, and an httpx transport that answers as the stack does."""
    import json
    from urllib.parse import parse_qs

    import httpx

    lila = entry(id="lila-cat", sha256=hashlib.sha256(b"cat photo").hexdigest())
    ww500 = next(e for e in ds.read_manifest() if e.id == "ww500-blackbird")
    monkeypatch.setattr(ds, "IMAGES", tmp_path)
    lila.path().write_bytes(b"cat photo")
    monkeypatch.setattr(ds, "read_manifest", lambda: [lila, ww500])
    monkeypatch.setattr(ds, "POLL_SECONDS", 0)
    for name, value in {"SUPABASE_URL": SUPABASE, "SUPABASE_ANON_KEY": "anon", "E2E_EMAIL": "a@b.c", "E2E_PASSWORD": "pw"}.items():
        monkeypatch.setenv(name, value)

    state = {"mode": "multipart", "ai": {"ai": "ran"}, "labels": {"dep-new": "Felis catus"}, "uploads": []}

    def reply(data, status=200):
        return httpx.Response(status, json={"data": data})

    def handler(request: httpx.Request) -> httpx.Response:
        url, method = str(request.url), request.method
        if url.startswith(f"{SUPABASE}/auth/v1/token"):
            return httpx.Response(200, json={"access_token": "token"})
        assert request.headers["Authorization"] == "Bearer token"
        if url == f"{API}/api/uploads/config":
            return reply({"mode": state["mode"], "max_bytes": 1})
        if (method, url) == ("POST", f"{API}/api/deployments"):
            assert json.loads(request.content)["project_id"] == "project-1"
            return reply({"id": "dep-new"})
        if (method, url) == ("POST", f"{API}/api/exif/parse"):
            state["uploads"].append(request.read())
            return reply({"upload_job": {"enabled": True, "job_id": f"job-{len(state['uploads'])}", "status": "queued"}})
        if url.startswith(f"{API}/api/jobs/"):
            return reply({"job_id": url.rsplit("/", 1)[1], "status": "completed", "result": state["ai"]})
        if url.startswith(f"{SUPABASE}/rest/v1/media"):
            query = parse_qs(request.url.query.decode())
            dep = query["deployment_id"][0].removeprefix("eq.")
            hashes = query["file_hash"][0].removeprefix("in.(").removesuffix(")").split(",")
            name = state["labels"].get(dep, "Turdus merula")
            return httpx.Response(
                200, json=[{"id": h, "file_hash": h, "observations": [ai(observation_type="animal", scientific_name=name)]} for h in hashes]
            )
        if url.startswith(f"{SUPABASE}/rest/v1/taxa"):
            return httpx.Response(200, json=[])
        raise AssertionError(f"unexpected {method} {url}")

    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    return state


def test_run_uploads_both_groups_and_passes_when_every_label_matches(stand_in, capsys):
    assert ds.main(["run", "--project-id", "project-1", "--api", API]) == 0
    ww500_upload, lila_upload = stand_in["uploads"]
    assert b'name="paths"' in ww500_upload and b"assigned_deployment_id" not in ww500_upload
    assert b'name="assigned_deployment_id"\r\n\r\ndep-new' in lila_upload
    assert "2 of 2 photos match" in capsys.readouterr().out


def test_run_fails_on_a_wrong_label(stand_in, capsys):
    stand_in["labels"]["dep-new"] = "Trichosurus vulpecula"
    assert ds.main(["run", "--project-id", "project-1", "--api", API]) == 1
    assert "1 of 2 photos match" in capsys.readouterr().out


@pytest.mark.parametrize(
    "change, message",
    [({"mode": "s3"}, "local Docker stack"), ({"ai": {"ai": "not_run", "ai_reason": "no steps"}}, "FF_SPECIESNET_ENABLED")],
)
def test_run_stops_on_aws_or_with_the_ai_off(stand_in, capsys, change, message):
    stand_in.update(change)
    assert ds.main(["run", "--project-id", "project-1", "--api", API]) == 2
    assert message in capsys.readouterr().err
