# 00 — Getting Started

Set up the Wildlife Watcher web app locally and verify both services work. This is the
deeper companion to the root [`readme.md`](../../readme.md).

## Architecture in one minute

```
Browser (React + Vite, :5173) ──REST + Supabase JWT──▶ FastAPI (:8000)
                              └──Supabase Auth / data──▶ Supabase (PostgreSQL + RLS, Auth, Storage)
FastAPI ──▶ upload buffer (S3) ──▶ async job ──▶ originals (S3)
```

A local backend started with the `.env` from `scripts/fetch-env.sh` buffers uploads in a local
directory, runs its jobs in its own process with the AI switched off, and stores originals in the
dev bucket ([below](#1-clone-and-configure-environment)). Without that `.env`, uploads still buffer
in a local directory, and with no `S3_BUCKET` they are parsed only: no original is stored and no
media row written.

- The **frontend** reads/writes most data **directly from Supabase** (scoped by RLS) and calls the
  **backend** only for work the browser can't do: EXIF parsing, storing uploaded originals, model
  conversion, the AI pipeline, and a few privileged RPCs.
- The **backend** is layered **router → domain → service** (see [02-CODEBASE-GUIDE](./02-CODEBASE-GUIDE.md)).

## Prerequisites

- Node.js 22 (LTS) or higher
- Python 3.11+
- A Supabase project with the Wildlife Watcher schema (owned by `ww-backend`)
- _(optional)_ Docker + Docker Compose

## 1. Clone and configure environment

Both services share **one `.env` at the repo root** — `frontend/vite.config.ts` loads it from `../`,
and the backend reads `../.env` before `backend/.env`.

```bash
git clone https://github.com/wildlifeai/ww-website.git
cd ww-website
cp .env.example .env          # blank template, or, Wildlife.ai team:
bash scripts/fetch-env.sh     # write .env from the dev settings in AWS SSM (/ww/dev/)
```

Team members first sign in to AWS with a `ww-dev` profile from a maintainer; the readme's
[Secrets & Access](../../readme.md#secrets--access) section has the steps and the options.

The fetched `.env` holds every `/ww/dev/` parameter, cloud dev's settings (the three `SUPABASE_*`
values among them), then `RENDITIONS_BASE_URL` from the `ww-dev` stack's outputs
([`STACK_OUTPUTS`](../../scripts/ssm_env.py)), and then a block of local overrides the script writes
([`LOCAL_STORAGE` and `LOCAL_AI_OFF`](../../scripts/ssm_env.py)). Each replaces a fetched setting
of the same name (the script names each one it replaced):

- Uploads buffer in a local directory (`OBJECT_STORE_BACKEND=local`), jobs run in the API process
  (`WORKER_BACKEND=local`), and originals go to the dev bucket (`S3_BUCKET`, `S3_REGION`). The
  backend reaches that bucket with your AWS sign-in, so start it, venv or Docker, with
  `AWS_PROFILE=ww-dev` set in its shell (PowerShell: `$env:AWS_PROFILE = 'ww-dev'`); without it
  an upload's job fails.
- Thumbnails, previews and crops go to `renditions/` in that bucket, served by dev's CloudFront
  distribution (`RENDITIONS_BASE_URL`), as on cloud dev
  ([#688](https://github.com/wildlifeai/ww-website/issues/688)). If the script could not read the
  stack (it prints a warning), the `.env` has no `RENDITIONS_BASE_URL` and they go to Supabase
  Storage's `media-renditions` bucket instead, which
  [ww-backend#428](https://github.com/wildlifeai/ww-backend/issues/428) removes: rerun it with
  `--force` once your profile can read the stack.
- The AI is off: every flag that starts a model run is `false` (the pipeline steps, model
  training). To test one, set it to `true` by hand; a `--force` rerun turns it off again. The
  Wildlife Brain has no flag: its embed skips a process without the ML stack or `HF_TOKEN`.
- Everything else is cloud dev's own: its database, its Storage and its bucket. An upload or an
  edit made locally is made on dev, where everyone who uses dev sees it, so sign in as a
  [seed user](../resources/testing-with-seed-users.md) and work in a test project. A local
  Supabase from `ww-backend` is what the integration tests run against (the header of each
  `*.integration.test.ts` says how), not a target for the app.

The frontend needs no `VITE_*` lines, see below. Without `VITE_GOOGLE_CLIENT_ID`, which only the
production build has, `/login` and `/signup` offer no Google sign-in, only the email forms. Google
sign-in on a local run needs an OAuth client of its own, never the production one.

### Environment variables

Defined and validated in [`backend/app/config.py`](../../backend/app/config.py) — that file is the
**complete, authoritative list**; the tables below are only what you need to run locally. For the
per-subsystem cloud set (storage, AI pipeline, demo, integrations) see the
[full-pipeline config checklist](../resources/deployment-guide.md#full-pipeline-config-checklist-per-subsystem).
Missing **required** values make the backend refuse to start.

**Required**

| Variable | Description |
|----------|-------------|
| `SUPABASE_URL` | Supabase project URL |
| `SUPABASE_ANON_KEY` | Anonymous/public key (used by the browser) |
| `SUPABASE_SERVICE_ROLE_KEY` | Service-role key — bypasses RLS, **keep secret** |

**Common optional**

| Variable | Default | Description |
|----------|---------|-------------|
| `VITE_API_BASE_URL` | `http://localhost:8000` | Backend URL the frontend calls |
| `ALLOWED_ORIGINS` | `…,http://localhost:5173` | CORS origins (comma-separated) |
| `S3_BUCKET` | _(empty)_ | The bucket uploaded originals archive to; empty means uploads are parsed only |
| `OBJECT_STORE_BACKEND` | `local` | Where uploads buffer and the CamtrapDP export ZIPs go: `local` (a directory) or `s3` (`S3_BUCKET`, as on AWS) |
| `SENTRY_DSN` / `LOG_LEVEL` | _/ `info`_ | Error tracking / lowest log level printed (`debug`, `info`, `warning`, `error`) |

Vite maps root vars into the frontend (`SUPABASE_URL` → `VITE_SUPABASE_URL`, etc.) — you do **not**
need a `frontend/.env`. See [03-DATA-AND-SYNC](./03-DATA-AND-SYNC.md) for the full integration list.

## 2. Backend (FastAPI)

```bash
cd backend
python -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install -r requirements.txt
pip install -r requirements-dev.txt   # optional: tests + linting
uvicorn app.main:app --reload --port 8000
```

With `AWS_PROFILE` set as above, a venv backend stores uploads and reads originals as cloud dev
does. So does the Docker stack
([Running the AI/ML pipeline locally](../../readme.md#running-the-aiml-pipeline-locally)), which
also has the model packages: compose passes the container `S3_BUCKET`, `S3_REGION` and
`AWS_PROFILE`, and mounts your `~/.aws` read-only for the sign-in, so run `aws sso login` on this
machine first and again when it expires. Run one or the other: with both running, the container
takes the requests meant for the venv server ([Troubleshooting](../../readme.md#troubleshooting)).

## 3. Frontend (React/Vite)

```bash
cd frontend
npm install
npm run dev
```

## 4. Verification checklist

| Check | How | Expected |
|-------|-----|----------|
| Backend up | `curl http://localhost:8000/health` | `{"status":"ok"}` |
| Swagger | open `http://localhost:8000/docs` | interactive API docs |
| Frontend up | open `http://localhost:5173` | landing page loads |
| Auth | click **Login** | the log-in form appears |
| Signed-in nav | log in | top tabs: **Toolkit · Media · Insights** (the Media tab is `/annotations` in the code) (plus **Realtime**, greyed out unless the selected projects have a camera deployed with LoRaWAN) |
| Data reads | open **Insights** | your projects / deployments |
| Upload path | log in as a [seed user](../resources/testing-with-seed-users.md) and drag a folder from [`test-fixtures/camera-trap/sdcard/dev-sdcard/MEDIA/`](../../test-fixtures/camera-trap/README.md) into **Upload Data** | pipeline reaches **✅ Done**; the images appear in **Media** |
| Detection | with the Docker stack up (both compose files, `AWS_PROFILE` set) and an AI step on in `.env` (`FF_SPECIESNET_ENABLED=true`), from the backend's venv: `python scripts/detection_smoke.py fetch`, then `python scripts/detection_smoke.py run --project-id <project>` ([the image set and what it needs](../../test-fixtures/detection-smoke/README.md)) | `27 of 27 photos match`; a `DIFFERS` line names the photo, the expected label and the AI's |

If observation edits fail with `permission denied for table observations`, the database is missing
write GRANTs for the `authenticated` role — that's a `ww-backend` migration, see
[03-DATA-AND-SYNC](./03-DATA-AND-SYNC.md).

## Next steps

- [01-TECHNOLOGY-STACK](./01-TECHNOLOGY-STACK.md) — what's installed and why
- [02-CODEBASE-GUIDE](./02-CODEBASE-GUIDE.md) — how the code is organised
