#!/usr/bin/env python3
# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""
detection_smoke.py
==================
Check that detection works against known answers (#437): upload the onboarding image set in
``test-fixtures/detection-smoke/manifest.csv`` to a running backend, wait for the upload job and
the AI it runs, and compare each photo's AI label with the one the manifest expects.

Usage
-----
    python scripts/detection_smoke.py fetch                        # download the LILA photos
    python scripts/detection_smoke.py run --project-id <uuid>      # into a new deployment there
    python scripts/detection_smoke.py run --deployment-id <uuid>   # or into one you have

``fetch`` needs only Python. ``run`` needs:

- the Docker stack, both compose files, with an AI step on in ``.env`` (``FF_SPECIESNET_ENABLED``)
  and ``AWS_PROFILE`` set after ``aws sso login``, so it stores the uploads:
  ``docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d``;
- this script run from a backend venv with ``backend/requirements.txt`` (no model packages): it
  reads EXIF and verdicts with the backend's own code;
- an account that can upload to the project, ``E2E_EMAIL`` and ``E2E_PASSWORD``, as the browser
  flows take them. ``SUPABASE_URL`` and ``SUPABASE_ANON_KEY`` come from the environment or the
  repository's ``.env``.

The API is the local stack by default (``--api``, else ``E2E_API_URL``, else
``http://localhost:8000``): on AWS the AI waits for the REANNZ GPU batch, hours rather than
minutes, and this script refuses a server that takes files through S3. With the fetched ``.env``
the stack writes to cloud dev's database and bucket.

What a run does
---------------
- The LILA photos carry no deployment id, so they go to the deployment named, or to a new one
  ("Detection smoke check <time>", no location) in the project named. A new deployment makes the
  AI run on them again; a photo already in a deployment is not stored twice, so a reused one
  shows the labels its first run wrote.
- The WW500 frames carry their deployment's id in EXIF, so they go to those deployments of the dev
  seed (``test-fixtures/camera-trap/README.md``), the path a camera's card takes.
- The label compared is the photo's verdict as the grid shows it (``photo_verdict``), from the
  cloud AI's rows only: a person's label and the camera's own (edge) result are left out.
- A label matches when its type is the expected one and, for an animal, its name is the expected
  taxon or a broader or narrower one (``Rattus`` matches ``Rattus rattus``; ``Turdus merula``
  matches ``Aves`` through the ``taxa`` lineage). ``min_count`` asks for at least that many.

Exit status: 0 when every photo matches, 1 when one does not or has no AI result, 2 when the run
could not start or finish.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import os
import sys
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

REPO = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

SET_DIR = REPO / "test-fixtures" / "detection-smoke"
MANIFEST = SET_DIR / "manifest.csv"
IMAGES = SET_DIR / "images"  # what ``fetch`` downloads; git-ignored
WW500_ROOT = REPO / "test-fixtures" / "camera-trap"
WW500_CARD = WW500_ROOT / "sdcard" / "dev-sdcard"
LILA_HOST = "https://storage.googleapis.com/public-datasets-lila/"
OBSERVATION_TYPES = {"animal", "human", "vehicle", "blank"}
# The cloud AI's rows: each model's rows and the fused consensus row (domain/pipeline.py).
AI_SOURCES = {"ai", "consensus"}
OBSERVATION_COLUMNS = (
    "id,observation_type,scientific_name,taxon_id,count,source_type,ai_origin,review_status,classification_method,deleted_at,created_at"
)
TAXA_COLUMNS = "id,scientific_name,rank,kingdom,phylum,class,order_name,family,genus,species"
FINISHED = {"completed", "completed_with_errors", "failed"}
POLL_SECONDS = 5


class SmokeError(Exception):
    """The run cannot go on; the message says why."""


@dataclass(frozen=True)
class Entry:
    """One photo of the set and its expected label."""

    id: str
    source: str
    file: str
    licence: str
    observation_type: str
    scientific_name: str
    min_count: int
    conditions: str
    sha256: str

    @property
    def is_lila(self) -> bool:
        return self.source.startswith("lila-")

    def path(self, images: Optional[Path] = None) -> Path:
        """Where the photo is on disk: fetched for LILA, in the repository for a WW500 frame."""
        if self.is_lila:
            return (images or IMAGES) / f"{self.id}{Path(self.file).suffix.lower()}"
        return WW500_ROOT / self.file

    def expected(self) -> str:
        label = " ".join(p for p in (self.observation_type, self.scientific_name) if p)
        return f"{label}, {self.min_count}+" if self.min_count > 1 else label


@dataclass(frozen=True)
class Outcome:
    entry: Entry
    got: str
    ok: bool


def read_manifest(path: Path = MANIFEST) -> list[Entry]:
    """The set, checked: a known type, a name for every animal, a LILA URL with its SHA-256."""
    entries: list[Entry] = []
    with path.open(newline="", encoding="utf-8") as f:
        for line, row in enumerate(csv.DictReader(f), start=2):
            e = Entry(
                id=row["id"].strip(),
                source=row["source"].strip(),
                file=row["file"].strip(),
                licence=row["licence"].strip(),
                observation_type=row["observation_type"].strip(),
                scientific_name=row["scientific_name"].strip(),
                min_count=int(row["min_count"] or 1),
                conditions=row["conditions"].strip(),
                sha256=row["sha256"].strip().lower(),
            )
            where = f"{path.name} line {line}"
            if e.observation_type not in OBSERVATION_TYPES:
                raise ValueError(f"{where}: unknown observation_type {e.observation_type!r}")
            if e.observation_type == "animal" and not e.scientific_name:
                raise ValueError(f"{where}: an animal needs a scientific_name")
            if e.is_lila and (not e.file.startswith(LILA_HOST) or len(e.sha256) != 64):
                raise ValueError(f"{where}: a LILA photo needs a {LILA_HOST} URL and its sha256")
            if not e.licence:
                raise ValueError(f"{where}: no licence")
            entries.append(e)
    ids = [e.id for e in entries]
    if len(set(ids)) != len(ids):
        raise ValueError(f"{path.name}: an id is used twice")
    return entries


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fetch(entries: Sequence[Entry], images: Optional[Path] = None, opener: Callable[..., Any] = urllib.request.urlopen) -> int:
    """Download each LILA photo that is missing or changed; returns how many were downloaded."""
    images = images or IMAGES
    images.mkdir(parents=True, exist_ok=True)
    fetched = 0
    for e in entries:
        if not e.is_lila:
            continue
        dest = e.path(images)
        if dest.exists() and sha256_of(dest) == e.sha256:
            continue
        with opener(e.file, timeout=60) as response:
            content = response.read()
        if hashlib.sha256(content).hexdigest() != e.sha256:
            raise SmokeError(f"{e.id}: {e.file} is not the photo the manifest names (SHA-256 differs)")
        part = dest.with_suffix(dest.suffix + ".part")
        part.write_bytes(content)
        part.replace(dest)
        fetched += 1
        print(f"fetched {e.id} ({len(content) // 1024} KB)")
    return fetched


# ── Judging a photo ─────────────────────────────────────────


def cloud_ai_rows(observations: Sequence[Mapping[str, Any]]) -> list[dict]:
    """The cloud AI's live rows, in the order written: no person's row, no edge result."""
    return [dict(o) for o in observations if not o.get("deleted_at") and o.get("source_type") in AI_SOURCES and o.get("ai_origin") != "edge"]


def names_match(
    expected: str,
    got: Optional[str],
    got_taxon_id: Optional[str],
    taxa_by_id: Mapping[str, dict],
    taxa_by_name: Mapping[str, dict],
) -> bool:
    """The same taxon, or one broader or narrower: by name, else by the ``taxa`` lineage."""
    from app.domain.taxon_lineage import Named, name_key, related

    e, g = name_key(expected), name_key(got)
    if not g:
        return False
    if e == g or g.startswith(e + " ") or e.startswith(g + " "):
        return True
    e_row = taxa_by_name.get(e)
    g_row = taxa_by_id.get(got_taxon_id or "") or taxa_by_name.get(g)
    rows = {r["id"]: r for r in (e_row, g_row) if r}
    return related(Named(expected, e_row["id"] if e_row else None), Named(got or "", g_row["id"] if g_row else None), rows)


def judge(entry: Entry, observations: Sequence[Mapping[str, Any]], taxa_by_id: Mapping[str, dict], taxa_by_name: Mapping[str, dict]) -> Outcome:
    """The photo's cloud AI verdict against its expected label."""
    from app.domain.public_api import photo_verdict

    rows = cloud_ai_rows(observations)
    if not rows:
        return Outcome(entry, "no AI result", False)
    label, empty = photo_verdict(rows)
    if empty or label is None:
        return Outcome(entry, "blank", entry.observation_type == "blank")
    kind = label.get("observation_type") or "unknown"
    name = label.get("scientific_name")
    count = int(label.get("count") or 1)
    got = " ".join(p for p in (kind, name) if p) + (f", {count}" if count > 1 else "")
    if kind != entry.observation_type:
        return Outcome(entry, got, False)
    if entry.scientific_name and not names_match(entry.scientific_name, name, label.get("taxon_id"), taxa_by_id, taxa_by_name):
        return Outcome(entry, got, False)
    return Outcome(entry, got, count >= entry.min_count)


# ── Talking to the backend and Supabase ─────────────────────


def env(name: str) -> str:
    """A setting from the environment, else the repository's ``.env``."""
    if os.environ.get(name):
        return os.environ[name]
    try:
        from dotenv import dotenv_values
    except ImportError:
        return ""
    return str(dotenv_values(REPO / ".env").get(name) or "")


def answer(r) -> dict:
    """The body of an API answer, or a SmokeError with its message."""
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code >= 400 or (isinstance(body, dict) and body.get("error")):
        err = body.get("error") if isinstance(body, dict) else None
        detail = (err or {}).get("message") if isinstance(err, dict) else (body.get("detail") if isinstance(body, dict) else None)
        raise SmokeError(f"{r.request.method} {r.request.url.path} answered {r.status_code}: {detail or r.text[:300]}")
    return body.get("data", body) if isinstance(body, dict) else {}


def sign_in(client, supabase_url: str, anon_key: str, email: str, password: str) -> str:
    r = client.post(
        f"{supabase_url}/auth/v1/token",
        params={"grant_type": "password"},
        headers={"apikey": anon_key},
        json={"email": email, "password": password},
    )
    if r.status_code != 200:
        raise SmokeError(f"sign-in as {email} failed ({r.status_code}): {r.text[:200]}")
    return r.json()["access_token"]


def create_deployment(client, api: str, project_id: str) -> str:
    """A new deployment for the LILA photos, with no location, started before their dates."""
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    r = client.post(
        f"{api}/api/deployments",
        json={
            "project_id": project_id,
            "name": f"Detection smoke check {stamp}",
            "location_name": "Detection smoke check",
            "deployment_start": "2010-01-01T00:00:00+00:00",
        },
    )
    return answer(r)["id"]


def upload(client, api: str, files: Sequence[tuple[str, bytes, Optional[str]]], assigned: Optional[str]) -> str:
    """Send one group of photos as the upload page does; returns the upload job's id."""
    data: dict[str, Any] = {"archive": "true", "run_ai": "true"}
    if assigned:
        data["assigned_deployment_id"] = assigned
    paths = [p for _, _, p in files if p]
    if paths:
        data["paths"] = paths
    r = client.post(
        f"{api}/api/exif/parse",
        data=data,
        files=[("files", (name, content, "image/jpeg")) for name, content, _ in files],
        timeout=600,
    )
    job = answer(r).get("upload_job") or {}
    if job.get("status") != "queued":
        reason = job.get("error") or job.get("reason")
        if reason == "server_disabled":
            reason = "the backend has no S3_BUCKET, so it stores no upload: start the stack with the fetched .env"
        raise SmokeError(f"no upload job: {reason or job}")
    if job.get("duplicates_skipped"):
        print(f"  {job['duplicates_skipped']} already stored, so judged on the labels they have")
    return job["job_id"]


def wait_for(client, api: str, job_id: str, deadline: float) -> dict:
    """Poll a job until it finishes; prints each new message."""
    last = None
    while True:
        job = answer(client.get(f"{api}/api/jobs/{job_id}"))
        if job.get("message") and job["message"] != last:
            last = job["message"]
            print(f"  {job_id[:8]} {job.get('status')}: {last}")
        if job.get("status") in FINISHED:
            return job
        if time.monotonic() > deadline:
            raise SmokeError(f"job {job_id} still {job.get('status')} at the time limit")
        time.sleep(POLL_SECONDS)


def finish_ai(client, api: str, job: dict, deadline: float) -> None:
    """Wait for the AI an upload job ran or queued; a SmokeError when it did not run."""
    if job.get("status") == "failed":
        raise SmokeError(f"upload job {job['job_id']} failed: {job.get('error') or job.get('message')}")
    result = job.get("result") or {}
    if result.get("ai") == "not_run":
        raise SmokeError(
            f"the AI did not run ({result.get('ai_reason')}): set a model step on in .env, such as "
            "FF_SPECIESNET_ENABLED=true, and recreate the api container"
        )
    if result.get("ai") == "queued":
        print(f"  AI queued as job {result['ai_job_id'][:8]}")
        ai = wait_for(client, api, result["ai_job_id"], deadline)
        if ai.get("status") == "failed":
            raise SmokeError(f"AI job {result['ai_job_id']} failed: {ai.get('error') or ai.get('message')}")


def rest(client, supabase_url: str, table: str, params: Mapping[str, str]) -> list[dict]:
    r = client.get(f"{supabase_url}/rest/v1/{table}", params=params)
    if r.status_code != 200:
        raise SmokeError(f"reading {table} failed ({r.status_code}): {r.text[:200]}")
    return r.json()


def read_photos(client, supabase_url: str, deployment_id: str, hashes: Sequence[str]) -> dict[str, dict]:
    """The deployment's media rows with these file hashes, with their observations, by hash."""
    rows = rest(
        client,
        supabase_url,
        "media",
        {
            "select": f"id,file_hash,deleted_at,observations({OBSERVATION_COLUMNS})",
            "deployment_id": f"eq.{deployment_id}",
            "file_hash": f"in.({','.join(hashes)})",
            "observations.order": "created_at.asc,id.asc",
        },
    )
    return {r["file_hash"]: r for r in rows}


def read_taxa(client, supabase_url: str, ids: Sequence[str], names: Sequence[str]) -> tuple[dict[str, dict], dict[str, dict]]:
    """The ``taxa`` rows of these ids and names, by id and by name; none when they cannot be read."""
    from app.domain.taxon_lineage import name_key

    rows: list[dict] = []
    try:
        if ids:
            rows += rest(client, supabase_url, "taxa", {"select": TAXA_COLUMNS, "id": f"in.({','.join(sorted(set(ids)))})"})
        if names:
            quoted = ",".join(f'"{n}"' for n in sorted(set(names)))
            rows += rest(client, supabase_url, "taxa", {"select": TAXA_COLUMNS, "scientific_name": f"in.({quoted})"})
    except SmokeError as exc:
        print(f"  taxa not read, so names compare by name only: {exc}")
    return {r["id"]: r for r in rows}, {name_key(r["scientific_name"]): r for r in rows if r.get("scientific_name")}


def run(args: argparse.Namespace) -> int:
    import httpx

    from app.domain.exif import parse_exif_from_bytes
    from app.services.archive_names import compute_file_hash

    entries = read_manifest()
    missing = [e.id for e in entries if not e.path().exists() or (e.is_lila and sha256_of(e.path()) != e.sha256)]
    if missing:
        raise SmokeError(f"{len(missing)} photos missing or changed ({', '.join(missing[:3])}...): run `fetch` first")
    supabase_url, anon_key = env("SUPABASE_URL").rstrip("/"), env("SUPABASE_ANON_KEY")
    email, password = env("E2E_EMAIL"), env("E2E_PASSWORD")
    if not (supabase_url and anon_key and email and password):
        raise SmokeError("set SUPABASE_URL, SUPABASE_ANON_KEY, E2E_EMAIL and E2E_PASSWORD (or put them in .env)")
    api = args.api.rstrip("/")
    deadline = time.monotonic() + args.timeout * 60

    with httpx.Client(timeout=120) as client:
        token = sign_in(client, supabase_url, anon_key, email, password)
        client.headers.update({"Authorization": f"Bearer {token}", "apikey": anon_key})
        if answer(client.get(f"{api}/api/uploads/config")).get("mode") == "s3":
            raise SmokeError(f"{api} takes files through S3 (AWS): run this against the local Docker stack")
        deployment = args.deployment_id or create_deployment(client, api, args.project_id)
        print(f"LILA photos go to deployment {deployment}")

        target: dict[str, str] = {}  # entry id -> the deployment its photo binds to
        groups: list[tuple[str, list[tuple[str, bytes, Optional[str]]], Optional[str]]] = [("WW500", [], None), ("LILA", [], deployment)]
        for e in entries:
            content = e.path().read_bytes()
            if e.is_lila:
                target[e.id] = deployment
                groups[1][1].append((e.path().name, content, None))
            else:
                target[e.id] = str(parse_exif_from_bytes(content).get("deployment_id") or "")
                groups[0][1].append((e.path().name, content, e.path().relative_to(WW500_CARD).as_posix()))
        for name, files, assigned in groups:
            print(f"Uploading {len(files)} {name} photos")
            job = wait_for(client, api, upload(client, api, files, assigned), deadline)
            finish_ai(client, api, job, deadline)

        by_dep: dict[str, dict[str, Entry]] = {}
        for e in entries:
            if target[e.id]:
                by_dep.setdefault(target[e.id], {})[compute_file_hash(e.path().read_bytes(), target[e.id])] = e
        found: dict[str, dict] = {}
        for dep, by_hash in by_dep.items():
            for h, row in read_photos(client, supabase_url, dep, list(by_hash)).items():
                found[by_hash[h].id] = row
        observations = {eid: row.get("observations") or [] for eid, row in found.items()}
        ids = [o["taxon_id"] for obs in observations.values() for o in obs if o.get("taxon_id")]
        names = [e.scientific_name for e in entries if e.scientific_name]
        names += [o["scientific_name"] for obs in observations.values() for o in obs if o.get("scientific_name")]
        taxa_by_id, taxa_by_name = read_taxa(client, supabase_url, ids, names)

    def outcome(e: Entry) -> Outcome:
        if e.id not in found:
            return Outcome(e, "not stored (deployment not found or not yours)", False)
        if found[e.id].get("deleted_at"):
            return Outcome(e, "deleted earlier, so not stored again", False)
        return judge(e, observations[e.id], taxa_by_id, taxa_by_name)

    outcomes = [outcome(e) for e in entries]
    print()
    print(f"{'photo':<22} {'conditions':<18} {'expected':<34} {'AI said':<34} result")
    for o in outcomes:
        print(f"{o.entry.id:<22} {o.entry.conditions:<18} {o.entry.expected():<34} {o.got:<34} {'ok' if o.ok else 'DIFFERS'}")
    passed = sum(o.ok for o in outcomes)
    print(f"\n{passed} of {len(outcomes)} photos match. LILA photos: deployment {deployment}.")
    return 0 if passed == len(outcomes) else 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check detection against known answers (#437): fetch the onboarding image set, upload it "
        "to the local Docker stack (both compose files, an AI step on) and compare each AI label with the expected one."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("fetch", help="download the LILA photos into test-fixtures/detection-smoke/images/")
    r = sub.add_parser("run", help="upload the set, wait for the AI, compare the labels")
    where = r.add_mutually_exclusive_group(required=True)
    where.add_argument("--project-id", help="make a new deployment in this project for the LILA photos")
    where.add_argument("--deployment-id", help="put the LILA photos in this deployment")
    r.add_argument("--api", default=os.environ.get("E2E_API_URL") or "http://localhost:8000", help="the backend (default: the local stack)")
    r.add_argument("--timeout", type=int, default=30, help="minutes to wait for the upload and the AI (default 30)")
    args = parser.parse_args(argv)
    try:
        if args.command == "fetch":
            n = fetch(read_manifest())
            print(f"{n} downloaded; the set is in {IMAGES.relative_to(REPO).as_posix()}/")
            return 0
        return run(args)
    except SmokeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
