<p align="center">
  <a href="https://github.com/wildlifeai/ww-website">
    <img src="frontend/public/favicon.png" alt="Wildlife Watcher" width="110">
  </a>
</p>

<h1 align="center">Wildlife Watcher Web</h1>

<p align="center">
  <strong>The web platform for uploading, AI-labelling, reviewing and analysing camera-trap data from Wildlife Watcher devices.</strong>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/license-GPL--3.0-blue.svg" alt="License: GPL-3.0">
  <img src="https://img.shields.io/badge/node-22%20LTS-339933?logo=node.js&logoColor=white" alt="Node 22 LTS">
  <img src="https://img.shields.io/badge/python-3.11+-3776AB?logo=python&logoColor=white" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/frontend-React%2019%20%2B%20Vite-61DAFB?logo=react&logoColor=white" alt="React 19 + Vite">
</p>

Welcome to the development repository of the Wildlife Watcher web app. This README covers
local setup and day-to-day commands; everything deeper lives under [`documentation/`](#documentation).

The app is a two-service stack: a **React + Vite** frontend and a **FastAPI** backend, both
talking to **Supabase** (PostgreSQL, Auth, Storage). Conservation teams use it to upload SD-card
images, run the **SpeciesNet** AI pipeline, review/label observations, and export
CamtrapDP / Darwin Core datasets.

## 🤖 Working with a coding agent

Most work in this repo now happens with an agent in the loop, so the prompts below are part of
the documentation rather than a novelty. Each section has a few worth starting from.

Point your agent at [`AGENTS.md`](./AGENTS.md) first. It is the quickstart and carries the rules
that apply to any change, and it links to [`.agents/skills/SKILL.md`](./.agents/skills/SKILL.md),
the map to six reference files: the database and cross-repo boundaries, backend,
frontend, environment and files, gotchas, and documentation. An agent that has read those will
not try to add a column from this repo, or wonder why the AI pipeline silently no-ops.

Two house rules an agent must follow here:

- **Ask before committing or pushing** to a shared branch.
- **Check the agent layer before each commit**, meaning `AGENTS.md`, the skill and its
  references, and fix what the change made wrong, missing or redundant in the same commit.

> 💬 **Ask the agent:** "Read AGENTS.md and the skill, then tell me in ten lines what this
> platform does and which repo owns the database."
>
> 💬 **Ask the agent:** "I need a new field on observations. Where does that change belong, and
> what do I do in this repo?"

## Tech Stack

- **Frontend**: React 19 + TypeScript + Vite 8, React Router 7, TanStack Query 5
- **Backend**: FastAPI (Python 3.11+); async jobs on Lambda with REANNZ GPU batches on AWS, in-process locally, on an ARQ GPU worker on the Azure rollback
- **Database / Auth / Storage**: Supabase (PostgreSQL + RLS, Auth, Storage)
- **AI**: SpeciesNet ensemble (detector + species classifier); DINOv3 "Wildlife Brain" embeddings → HDBSCAN clustering → active-learning review
- **Charts / Maps**: Vega-Lite (`vega-embed`), Leaflet (`react-leaflet`)
- **Hosting**: Cloudflare Pages (frontend) + AWS (backend: Lambda, S3, GPU batches on the REANNZ cluster), the dev site since 2026-11-26 and production since 2026-11-29; Azure Container Apps is production's rollback until step 8 ([cloud infrastructure](./documentation/resources/cloud-infrastructure.md#azure))
- **External services**: Google Drive (originals uploaded before the move to AWS, read only), iNaturalist, Sentry (DINOv3 embedding vectors live in Supabase via **pgvector**)
- **Schema owner**: the database schema is owned by the [`ww-backend`](https://github.com/wildlifeai/ww-backend) repo (see [Database Migrations](#database-migrations))

> For the complete dependency reference with versions and rationale, see the
> [Technology Stack Guide](./documentation/onboarding/01-TECHNOLOGY-STACK.md).

## Architecture at a Glance

How the services fit together on AWS, where the dev site's backend runs since 2026-11-26 and
production's since 2026-11-29 (see the
[Deployment Guide](./documentation/resources/deployment-guide.md)). `<env>` is `dev` or `prod`.

```
                            ┌───────────────────────────┐
          Browser  ───────▶ │  Cloudflare Pages         │   static React/Vite SPA
                            │  (frontend, CDN, DNS)     │   + a dev preview build
                            └───────────────────────────┘
              │                              │
              │ direct reads + observation   │ heavy / privileged work
              │ writes (RLS, user JWT)       │ (VITE_API_BASE_URL)
              ▼                              ▼
   ┌────────────────────┐        ┌──────────────────────────────┐
   │  Supabase          │◀──────▶│  API Gateway HTTP API        │
   │  • Postgres + RLS  │ service│  → Lambda ww-<env>-api       │
   │  • Auth (JWT)      │  role  │    (FastAPI: EXIF, uploads)  │
   │  • Storage:        │        │  → Lambda ww-<env>-cpu       │
   │    media-renditions│        │    (jobs, AI results ingest) │
   │    (public bucket) │        └──────────────────────────────┘
   │  • api_jobs        │             │            │           ▲
   │  • pgvector        │             │            │           │ lease work,
   └────────────────────┘             ▼            ▼           │ send results (HTTPS)
                          ┌───────────────┐ ┌─────────────┐ ┌──┴─────────────┐
                          │ S3 bucket     │ │ Google      │ │ REANNZ cluster │
                          │ • upload      │ │ Drive       │ │ GPU batches:   │
                          │   buffer      │ │ (read only, │ │ SpeciesNet,    │
                          │ • originals   │ │ pre-move    │ │ BioCLIP,       │
                          │ • export ZIPs │ │ originals)  │ │ DINOv3         │
                          └───────────────┘ └─────────────┘ └────────────────┘

   iNaturalist ──▶ taxa autocomplete + lineage, observation publish + community-ID sync
   TTN ──▶ ww-backend lorawan-ingest edge function ──▶ Supabase (the website only reads)
```

**One image upload, end to end** (detail in
[03-DATA-AND-SYNC](./documentation/onboarding/03-DATA-AND-SYNC.md)):

1. Browser (Cloudflare) gets a presigned POST per image from the API (`POST /api/uploads/presign`), sends the images **straight to the S3 bucket**, then calls `POST /api/exif/parse` with their keys.
2. The API parses EXIF, matches the deployment and enqueues the upload job on the `cpu` function.
3. The job **archives the originals in S3** (`originals/<project>/<deployment>/`, keyed by content hash) → **inserts `media` rows in Supabase** (`file_path = s3://…`) → deletes the buffered upload.
4. Thumbnails/previews are generated and stored in the **public Supabase `media-renditions` bucket**, that's what the grid displays (originals are never on the hot path).
5. The **AI run** waits in `api_jobs` for the next REANNZ batch: the cluster leases the photos over HTTPS and runs SpeciesNet → crop → classify, and the `cpu` function ingests the results as `observations`; DINOv3 embeddings go to **Supabase pgvector**.
6. Photos uploaded before 2026-11-29 stay in **Google Drive** (`gdrive://…`) and are read from there.

The browser reads observations **directly from Supabase** (RLS-scoped by the user's JWT) and only calls the **API** for privileged/heavy work. **iNaturalist** is contacted when reviewers publish observations or look up taxa.

> **Azure:** production's rollback until step 8 runs the same flow with Azure Blob and Google Drive
> in place of S3, and an ARQ GPU worker in place of Lambda and the REANNZ batch
> ([cloud infrastructure](./documentation/resources/cloud-infrastructure.md#azure),
> [settings](./documentation/resources/deployment-guide.md#aws-and-the-reannz-batch)).

## Prerequisites

| Tool | Version | Purpose |
|------|---------|---------|
| **Node.js** | 22 (LTS)+ | Frontend dev server and build |
| **Python** | 3.11+ | Backend runtime |
| **Git** | Any | Version control |
| **Docker** + Compose | _(optional)_ | Containerised full-stack run / deploy |

A **Supabase** project with the Wildlife Watcher schema (from `ww-backend`) is required.

## Getting Started

The frontend and backend share a **single `.env` at the repository root** (`vite.config.ts` loads
it from `../`, and the backend reads `../.env` first).

1. **Clone and configure environment**
   ```bash
   git clone https://github.com/wildlifeai/ww-website.git
   cd ww-website
   cp .env.example .env       # then fill in the Supabase keys below
   ```
   ```env
   SUPABASE_URL=https://your-project.supabase.co/
   SUPABASE_ANON_KEY=eyJ...
   SUPABASE_SERVICE_ROLE_KEY=eyJ...   # bypasses RLS, keep secret
   ```
   > **Wildlife.ai team:** skip the manual fill, write the dev `.env` from AWS with
   > `bash scripts/fetch-env.sh` (see [Secrets & Access](#secrets--access)).

2. **Backend (FastAPI)**
   ```bash
   cd backend
   python -m venv venv && source venv/bin/activate   # Windows: venv\Scripts\activate
   pip install -r requirements.txt
   uvicorn app.main:app --reload --port 8000
   ```
   Verify: <http://localhost:8000/health> → `{"status":"ok"}` · Swagger at `/docs`.

3. **Frontend (React/Vite)**, in a second terminal
   ```bash
   cd frontend
   npm install
   npm run dev
   ```
   Opens at <http://localhost:5173> with hot-reload.

> Full step-by-step setup, the env-var reference, and a verification checklist are in
> [00-GETTING-STARTED.md](./documentation/onboarding/00-GETTING-STARTED.md).

## Secrets & Access

`.env` is never committed (this is a public repo). The **shared dev settings live in AWS SSM
Parameter Store**, one parameter per variable under `/ww/dev/` in the `ww-dev` account, the same
ones the dev API reads. Once a maintainer has given you an IAM Identity Center user on `ww-dev`
and you have its profile
([Signing in to AWS](./documentation/resources/cloud-infrastructure.md#signing-in-to-aws)),
setup is:

```bash
aws sso login --sso-session wildlife
bash scripts/fetch-env.sh     # PowerShell: .\scripts\fetch-env.ps1
```

It needs Python 3.9 or later and writes the `.env` readable by you only. `--names-only`
(`-NamesOnly`) lists the variables without reading a value, `--force` (`-Force`) replaces an
existing `.env`, and `--profile` (`-AwsProfile`) names your profile for `ww-dev` if it is not
`ww-dev`. Windows PowerShell refuses to run a script until you allow it for that window,
`Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass`.

- The `.env` holds what cloud dev reads plus the local overrides the script writes, which archive
  uploads to the dev bucket and turn the AI off: start the backend with `AWS_PROFILE=ww-dev` in
  its shell
  ([what is in it](./documentation/onboarding/00-GETTING-STARTED.md#1-clone-and-configure-environment)).
  Anything else, such as the local-only values in the table below, goes in by hand, and a
  `--force` rerun removes it.
- **Maintainers** change a shared dev setting in `/ww/dev/`, not in a `.env`: it reaches the dev
  functions at their next cold start and each developer at their next `fetch-env`.

If you need to rebuild `.env` from first principles, or rotate a single credential, each value
has a canonical source, request the underlying access from a maintainer (Victor / Tobyn), then
self-serve:

| Credential | Where it comes from | Access needed |
|------------|--------------------|---------------|
| `SUPABASE_URL` / `SUPABASE_ANON_KEY` / `SUPABASE_SERVICE_ROLE_KEY` | Supabase dashboard → dev project → *Settings → API* | Invite to the Wildlife.ai Supabase org |
| `AZURE_STORAGE_CONNECTION_STRING` | `az storage account show-connection-string -n wwuploadsae -g WW-AE` | Azure subscription (Entra ID invite) |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | Ships **inline**, on one line, in the `.env` from `fetch-env.sh`, nothing else to obtain. (Also accepts a path to a `service-account.json`; the dev compose mounts one at `/app/service-account.json`.) | AWS access, as above |
| `GOOGLE_DRIVE_FOLDER_ID` | Only with `GOOGLE_DRIVE_ENABLED=true`, the Azure path until [#564](https://github.com/wildlifeai/ww-website/issues/564): the `dev/` folder's id in [Google Drive](./documentation/resources/cloud-infrastructure.md#google-drive). **No default in code**, each environment archives into its own subfolder of the shared `Data` folder, so an unset value fails loudly rather than writing somewhere unwatched |, |
| `SEED_USER_PASSWORD` (seed-user login) | GitHub Actions secret in `ww-backend` / `ww-website`; see [Testing with Seed Users](./documentation/resources/testing-with-seed-users.md) | Ask a maintainer |
| `HF_TOKEN` | Your own HuggingFace token (DINOv3 is a gated model) | Self-serve at huggingface.co |
| `INAT_TOKEN_KEY` | Optional for local dev: any random value of 32 characters or more ([iNaturalist](./documentation/resources/deployment-guide.md#inaturalist)) | None |
| `INAT_CLIENT_*`, `SENTRY_DSN` | Optional for local dev, from a maintainer if you work on those integrations |, |

The full env-var reference lives in [`backend/app/config.py`](./backend/app/config.py) (validated
at boot) and [00-GETTING-STARTED.md](./documentation/onboarding/00-GETTING-STARTED.md). Cloud
resource inventory (which AWS, REANNZ, Azure, Supabase and Drive resources exist and why):
[cloud-infrastructure.md](./documentation/resources/cloud-infrastructure.md).

## Building & Deployment

```bash
# Frontend → static bundle (tsc -b + vite build → frontend/dist/)
cd frontend && npm run build

# Full stack via Docker
cp .env.example .env && docker compose up -d --build
```

Set `VITE_API_BASE_URL` to your production backend URL at build time. Full hosting options
(Cloudflare Pages frontend, AWS backend, the Azure rollback) and the production security checklist are in the
[Deployment Guide](./documentation/resources/deployment-guide.md).

> 💬 **Ask the agent:** "The pipeline is not annotating anything. Check the feature flags
> in `/ww/<env>/` on AWS, or on the API and the ARQ worker on Azure, before anything else."

## Running the AI/ML pipeline locally

The heavy ML dependencies (`torch`, `speciesnet`, `pybioclip`, `transformers`, `hdbscan`, …) and
the OpenCV **system libs** are **not** in the lean production image. They live in the **`dev`**
Docker target (`backend/Dockerfile` → `backend/requirements-ml.txt`). Always start the local stack
with **both** compose files:

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build
```

The dev API is tagged **`ww-website-api-dev`** (distinct from the base `ww-website-api`) so a
base-only `docker compose up` can't clobber the ~10 GB ML image, which was the recurring cause of
`No module named 'speciesnet'`.

**Enable the flags** in `.env`: `FF_SPECIESNET_ENABLED` and `FF_BIOCLIP_ENABLED`, both off by
default; the Wildlife Brain has no flag, and skips the embed without `HF_TOKEN`. What each does:
[the flag table](./documentation/onboarding/01-TECHNOLOGY-STACK.md#feature-flags).

**Model weights download on the first inference** (SpeciesNet from Kaggle; BioCLIP + DINOv3 from
HuggingFace), so the first run is slow then cached. For CPU dev set `EMBEDDING_DEVICE=cpu`,
`BIOCLIP_DEVICE=cpu`, and `EMBEDDING_DEFAULT_MODEL=dinov3-vits` (small/fast). DINOv3 is a **gated**
HF model, put a token in `HF_TOKEN` (SpeciesNet/BioCLIP need none). Architecture:
[04-AI-PIPELINE.md](./documentation/onboarding/04-AI-PIPELINE.md).

> 💬 **Ask the agent:** "This diff is enormous and I only changed one line. Is it real, or
> line endings?"

## Troubleshooting

| Issue | Fix |
|-------|-----|
| Backend refuses to start | A required env var is missing, `config.py` validates them at boot. Check `SUPABASE_*`. |
| Frontend can't reach API | Set `VITE_API_BASE_URL` (defaults to `http://localhost:8000`); confirm backend is running. |
| `permission denied for table observations` | The `authenticated` role lacks write GRANTs, apply the `ww-backend` migration. See [03-DATA-AND-SYNC.md](./documentation/onboarding/03-DATA-AND-SYNC.md). |
| iNaturalist / pipeline endpoints answer `FEATURE_DISABLED` | They are feature-flagged off by default, see [the flag table](./documentation/onboarding/01-TECHNOLOGY-STACK.md#feature-flags). |
| `No module named 'speciesnet'` / `torch` in a job | The container is on the lean base image. Rebuild + start with **both** compose files, see [Running the AI/ML pipeline locally](#running-the-aiml-pipeline-locally). |
| `libxcb.so.1: cannot open shared object file` during inference | OpenCV system libs missing, rebuild the **dev** image (the Dockerfile installs `libgl1`, `libxcb1`, …). |
| Uploaded images don't appear in Media | With the fetched `.env`, the upload job archives to the dev bucket: start the backend with `AWS_PROFILE=ww-dev` in its shell, after `aws sso login`. On the Drive path, the Drive credential file is mounted only by the dev compose, start with both files, or the upload job can't authenticate. |
| Upload ends "✅ Pipeline Complete" but no images appear anywhere | The Azure buffer failed before any job was enqueued, check `drive_upload.status`/`error` in the `POST /api/exif/parse` response. Usually a stale `AZURE_STORAGE_CONNECTION_STRING` (the dev storage account is `wwuploadsae` since Jul 2026). Compose reads `.env` at container start, recreate the API container (both compose files) after editing it. |
| A venv `uvicorn` on :8000 never receives requests | The Docker stack already publishes port 8000, browsers resolve `localhost` to `::1` first and reach the container, silently shadowing a venv server bound to `127.0.0.1`. Use the container, or stop it before running `uvicorn`. |
| Vite env vars undefined | Root `.env` only; `vite.config.ts` maps `SUPABASE_URL`→`VITE_SUPABASE_URL`, etc. No `frontend/.env` needed. |

> 💬 **Ask the agent:** "Verify these column names against ww-backend's schemas before I
> write the query."

## Database Migrations

> [!CAUTION]
> **Never make database schema changes from this repository.** All schema, RLS policies, and
> table GRANTs are owned by the [`ww-backend`](https://github.com/wildlifeai/ww-backend)
> repo. The web app only consumes the schema (and, for the `authenticated` role, whatever
> table privileges `ww-backend` grants). When a write fails with `permission denied for table …`,
> the fix is a `ww-backend` migration, see [03-DATA-AND-SYNC.md](./documentation/onboarding/03-DATA-AND-SYNC.md).

## Testing

```bash
cd backend && python -m pytest tests/ -v          # backend unit/domain tests
cd frontend && npm run lint && npx tsc -b --noEmit # frontend lint + type check (-b: the root tsconfig is references-only)
cd e2e && npm run e2e:smoke                        # browser checks against a running site, see e2e/README.md
```

See the [Testing Guide](./documentation/resources/testing-with-seed-users.md) for seed users and role-based validation, and [`e2e/README.md`](./e2e/README.md) for the Playwright flows and what CI runs them against.

## Additional Commands

| Command | Purpose |
|---------|---------|
| `npm run dev` (frontend) | Vite dev server with hot-reload |
| `npm run build` (frontend) | `tsc -b` type-check + production bundle |
| `npm run lint` (frontend) | ESLint |
| `uvicorn app.main:app --reload` (backend) | Dev API server |
| `ruff check app/ && ruff format app/` (backend) | Lint + format Python |
| `python -m pytest tests/ -v` (backend) | Run the test suite |
| `docker compose up -d --build` | Full-stack container run |

## Documentation

All documentation lives under [`documentation/`](./documentation), see the
**[documentation index](./documentation/README.md)** for the complete, status-tagged list. Summary:

### Onboarding (Start Here)

| Guide | What It Covers |
|-------|----------------|
| [00-GETTING-STARTED.md](./documentation/onboarding/00-GETTING-STARTED.md) | Setup, env reference, run both services, verification checklist |
| [01-TECHNOLOGY-STACK.md](./documentation/onboarding/01-TECHNOLOGY-STACK.md) | Every dependency and integration, and why |
| [02-CODEBASE-GUIDE.md](./documentation/onboarding/02-CODEBASE-GUIDE.md) | Repo layout, frontend pages/nav/routes, backend layered architecture |
| [03-DATA-AND-SYNC.md](./documentation/onboarding/03-DATA-AND-SYNC.md) | Supabase, RLS + GRANT model, the async job system |
| [04-AI-PIPELINE.md](./documentation/onboarding/04-AI-PIPELINE.md) | SpeciesNet pipeline, blank handling, the DINOv3 Wildlife Brain & active learning |
| [05-ANNOTATION-WORKFLOW.md](./documentation/onboarding/05-ANNOTATION-WORKFLOW.md) | Media tab, ribbon, full-screen labeling modal, review provenance |

### Reference Guides & Development Reports

Reference guides, the API reference, deployment + cloud-infrastructure guides, demo account, seed
users, CamtrapDP import, the model pipelines, UI components, and the prod GPU-worker
runbook, live in [`documentation/resources/`](./documentation/resources). Active engineering specs
and the frozen point-in-time archive live in
[`documentation/development reports/`](./documentation/development%20reports). The
**[documentation index](./documentation/README.md)** is the single status-tagged list of all of
them, register new docs there, not here.

## Contributing

Submit a [pull request](https://github.com/wildlifeai/ww-website/pulls). Use
[Conventional Commits](https://www.conventionalcommits.org/) (`feat:`, `fix:`, `docs:`, …),
checked by commitlint on every commit and pull request.
Backend changes follow the **router → domain → service** layering (see
[02-CODEBASE-GUIDE.md](./documentation/onboarding/02-CODEBASE-GUIDE.md)); frontend changes must pass
`npm run lint` and `tsc -b --noEmit`.

- **Ask the maintainer before committing or pushing** to a shared branch.
- **Check the agent layer before each commit**: `AGENTS.md`, the skill and its references.
- **No em dashes** in documents or anything else that gets pasted elsewhere.

### For agents

| File | What It Covers |
|------|----------------|
| [AGENTS.md](./AGENTS.md) | Quickstart, the rules that apply to any change (the non-negotiables), and where everything lives |
| [.agents/skills/SKILL.md](./.agents/skills/SKILL.md) | The map to the reference files: which one to read next |
| [references/database-and-cross-repo.md](./.agents/skills/references/database-and-cross-repo.md) | What this repo does not own, and what breaks elsewhere |
| [references/backend.md](./.agents/skills/references/backend.md) | Layering, async jobs, secrets, feature flags |
| [references/frontend.md](./.agents/skills/references/frontend.md) | Hooks and the API client abstractions to reuse |
| [references/environment-and-files.md](./.agents/skills/references/environment-and-files.md) | One `.env`, both compose files, LF and UTF-8, the AWS stacks (`infra/aws/`, SSM) and the REANNZ scripts (`cluster/reannz/`) |
| [references/gotchas.md](./.agents/skills/references/gotchas.md) | Things that look like bugs in your code and are not |
| [references/documentation.md](./.agents/skills/references/documentation.md) | Where each document lives, validation, and the commit-time check |
| [.agents/DESIGN.md](./.agents/DESIGN.md) | The UI design system |

## Maintainers

- Tobyn Packer
- Victor Anton ([@victor-wildlife](https://github.com/victor-wildlife))

If you find this project helpful, consider [donating to Wildlife.ai](https://givealittle.co.nz/donate/org/wildlifeai).

## License

Licensed under the **GPL-3.0 License**, see [`LICENSE`](LICENSE).
