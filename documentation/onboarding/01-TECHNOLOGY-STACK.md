# 01 — Technology Stack

The dependencies the web app runs on and why. Versions live only in
[`frontend/package.json`](../../frontend/package.json) and
[`backend/requirements.txt`](../../backend/requirements.txt).

## Frontend

| Area | Package | Notes |
|------|---------|-------|
| Framework | `react` / `react-dom` | Function components + hooks only |
| Build | `vite` | Dev server + `tsc -b && vite build` |
| Language | `typescript` | `strict` mode; `tsc -b --noEmit` gate (plain `tsc --noEmit` checks nothing here) |
| Routing | `react-router-dom` | `useSearchParams`, `NavLink`, nested routes |
| Server state | `@tanstack/react-query` | All backend/API reads (`useQuery`/`useMutation`) |
| Auth/data | `@supabase/supabase-js` | Direct DB reads/writes (RLS-scoped) + Auth |
| Auth UI | `@supabase/auth-ui-react` | Login screen |
| Charts | `vega-embed` (Vega-Lite) | All charts; Recharts fully removed |
| Maps | `leaflet` + `react-leaflet` | Deployment maps |
| Icons | `lucide-react` | UI icons |
| Tests | `vitest` | `npm test`; `*.integration.test.ts` skip there and run in CI |
| Tooling | `eslint`, `typescript-eslint`, `husky`, `lint-staged`, `@commitlint/cli` | Lint + pre-commit, commit messages |

**Conventions**: no Tailwind — components use inline `style={{}}` objects with CSS variables
(`--primary`, `--surface`, `--border`, `--radius`). Shared primitives live in
`src/components/ui/` (`Modal`, `Ribbon`, `DataTable`, `FilterSelect`, `StatusBadge`,
`VegaChart`).

## Backend

| Area | Package | Notes |
|------|---------|-------|
| Framework | `fastapi` + `uvicorn` | ASGI, async throughout |
| Runtime | Python 3.11+ | |
| Validation | `pydantic` (+ `pydantic-settings`) | request/response models + env validation |
| DB client | `supabase` (supabase-py) | service-role + per-request user clients |
| Jobs | `arq` worker + in-process `asyncio` fallback | Where each job runs: [03-DATA-AND-SYNC](./03-DATA-AND-SYNC.md#async-job-system). AWS (dev and production) runs the REANNZ batch, the Azure rollback the worker; local dev runs in-process |
| Storage | `azure-storage-blob`, `boto3`, Google Drive API | the upload buffer and export ZIPs (Azure Blob or S3, `OBJECT_STORE_BACKEND`), the archive (Drive or S3, `ARCHIVE_BACKEND`); `boto3` also invokes the Lambda `cpu` function |
| HTTP | `httpx` + `tenacity` | retrying external calls |
| AI | SpeciesNet, DINOv3 (Wildlife Brain), `ethos-u-vela` | inference, embeddings, model conversion |
| Hosted VLM | `google-genai` (Gemini API SDK) | animal-presence filter step (`services/gemini_presence.py`); no torch, ships in the lean API image; prices and token rules in `services/gemini_pricing.py` |
| Logging | `structlog` | JSON lines on Lambda for CloudWatch, readable lines elsewhere, filtered at `LOG_LEVEL` (`app/logging_setup.py`) |
| Errors | `sentry-sdk` | optional, via `SENTRY_DSN` |
| Lint/test | `ruff`, `pytest`, `pyright` | `pyproject.toml` config (line length 150, pyright settings) |

One requirements file per kind of image, each installed by a `backend/Dockerfile` target over
`requirements.txt` (every image, and all the lean `api` target has): `requirements-ml.txt` (the
`worker` and `gpu` targets: torch, SpeciesNet, BioCLIP, DINOv3), `requirements-lambda.txt` (the
`lambda` target that both AWS Lambda functions run: the CPU clustering stack, no torch) and
`requirements-dev.txt` (tests and linting, with the ML set in the `dev` target).
`requirements-ml.txt` takes the clustering stack from `requirements-lambda.txt` (`-r`), so the
Dockerfile copies both wherever it installs the ML set. A dependency of code that runs on the
`cpu` Lambda function goes in `requirements-lambda.txt`, or the function fails to import it.

## External services

| Service | Used for | Gate |
|---------|----------|------|
| **Supabase** | PostgreSQL + RLS, Auth, Storage (incl. the public `media-renditions` bucket), RPCs | always |
| **Cloudflare** | Frontend hosting (Pages, builds of `main` and `dev` only), DNS for `wildlifewatcher.ai`, CDN, anonymous web analytics | always (hosting) |
| **Azure** | Production's rollback until step 8 ([cloud-infrastructure](../resources/cloud-infrastructure.md#azure)): backend hosting (Container Apps + ACR); **Blob** = temporary image buffer during upload (deleted after Drive archival); the **ARQ GPU worker** (serverless T4) that runs SpeciesNet / BioCLIP / DINOv3 | hosting; Blob with Drive uploads |
| **Redis** | ARQ job broker between the API and the GPU worker. Runs as an internal **Container App** (`redis:7-alpine`), not Azure Cache for Redis. Unset `REDIS_URL` → jobs run in-process | `REDIS_URL` |
| **Google Drive** | Originals uploaded before the move to AWS (`gdrive://`), read only; a local backend still archives there | `GOOGLE_DRIVE_ENABLED`, under `ARCHIVE_BACKEND=gdrive` |
| **AWS** | Dev and production hosting, which the dev site calls since 2026-11-26 and the production site since 2026-11-29: the API and CPU jobs on Lambda, S3 for uploads, originals and export ZIPs, SSM for settings ([settings](../resources/deployment-guide.md#aws-and-the-reannz-batch), [what exists](../resources/cloud-infrastructure.md#aws)) | `OBJECT_STORE_BACKEND`, `ARCHIVE_BACKEND`, `WORKER_BACKEND` |
| **REANNZ** | GPU batches (SpeciesNet, BioCLIP, DINOv3) for the AWS path, leased from `api_jobs` by a scron job on the cluster, twice a day (`cluster/reannz/`) | `WORKER_BACKEND=lambda`, `WORKER_TOKEN_SHA256` |
| **Vector store** | DINOv3 embeddings for the Wildlife Brain (similarity / clustering). **`pgvector` in the Supabase Postgres** — no new vendor; live since 2026-07-09. Vectors live in `media_embeddings.embedding`; the former Qdrant container has been **removed**. See [Deployment Guide → Vector Store](../resources/deployment-guide.md#vector-store--pgvector-supabase) | `FF_WILDLIFE_BRAIN_ENABLED` |
| **iNaturalist** | Taxa autocomplete + lineage registration, observation publishing + community-ID sync | `FF_INAT_ENABLED` |
| **Sentry** | Error tracking | `SENTRY_DSN` |
| **Edge Impulse** | Trains Species Brains (on-camera classifiers) from a selection on the Media page: Studio + ingestion APIs driven by `services/edge_impulse.py`. Without credentials the action packages a dataset ZIP instead | `FF_MODEL_TRAINING_ENABLED` + `EDGE_IMPULSE_API_KEY` / `EDGE_IMPULSE_PROJECT_ID` (set on the **worker** too on Azure, in `/ww/<env>/` on AWS) |

## Feature flags

Toggle behaviour without code changes (defined in `backend/app/config.py`):

| Flag | Default | Controls |
|------|---------|----------|
| `FF_INAT_ENABLED` | `false` | iNaturalist endpoints |
| `FF_ML_ENABLED` | `false` | ML-assisted classification — **must** be true or `build_pipeline_steps()` returns `[]` |
| `FF_PUBLIC_API_ENABLED` | `false` | Public data API (`/api/v1/*`) |
| `FF_CAMTRAPDP_IMPORT_ENABLED` | `true` | CamtrapDP package import |
| `FF_CAMTRAPDP_EXPORT_ENABLED` | `true` | CamtrapDP export with the original photos; also needs an object store for its ZIPs. Storage, link and limits: [API reference](../resources/api-reference.md#camtrapdp-export) |
| `FF_PIPELINE_ENABLED` | `false` | AI pipeline inference endpoints |
| `FF_GBF_REPORT_ENABLED` | `false` | The GBF contribution report (`GET /api/reports/gbf`) |
| `FF_SPECIESNET_ENABLED` | `false` | SpeciesNet detector+classifier step |
| `FF_BIOCLIP_ENABLED` | `false` | BioCLIP secondary/zero-shot classifier step |
| `FF_PER_CROP_CLASSIFY_ENABLED` | `false` | One AI observation per detection (not collapsed per image); requires the GPU (the ARQ worker on Azure, the REANNZ batch on AWS); see [04-AI-PIPELINE](./04-AI-PIPELINE.md) |
| `FF_EDGE_REFLECT_ENABLED` | `false`¹ | Reflect the camera's on-device (Camera AI) EXIF predictions as `ai_origin='edge'` observations (¹ **on** for dev). See [dual-ai-production-rollout](../resources/dual-ai-production-rollout.md) |
| `FF_MOTION_ROI_FALLBACK_ENABLED` | `false` | Motion-ROI crop fallback when SpeciesNet finds no bbox |
| `FF_GEMINI_PRESENCE_ENABLED` | `false` | Gemini animal-presence step before SpeciesNet (one `animal`/`blank` row per frame, `source_model_version` = the Gemini model id, prompt v1 with its one-sentence description in `observation_comments`); needs `GEMINI_API_KEY`, tuned by `GEMINI_PRESENCE_MODEL` / `GEMINI_PRESENCE_VARIANT` / `GEMINI_PRESENCE_CONCURRENCY` (calls at once, 4). Set on the **worker** on Azure, in `/ww/<env>/` on AWS. See the [false-negatives report §6](../development%20reports/2026-09_false-negatives-and-vlm-audit/README.md) |
| `FF_EVIDENCE_FUSION_ENABLED` | `false` | Evidence-fusion step, last in the pipeline: one `source_type='consensus'` row per frame (`evidence_fusion_v1`) from the SpeciesNet, Gemini and edge rows plus burst motion; tuned by `EVIDENCE_FUSION_THRESHOLD` (0.5) and `BURST_GAP_SECONDS` (10, shared with motion ROI and the contact sheet). Set on the **worker** on Azure, in `/ww/<env>/` on AWS. Design: [evidence-pipeline architecture](../development%20reports/2026-09_evidence-pipeline-architecture/README.md); results: [false-negatives report §6](../development%20reports/2026-09_false-negatives-and-vlm-audit/README.md) |
| `FF_WILDLIFE_BRAIN_ENABLED` | `true` | DINOv3 embedding / clustering / similarity. A process without the ML stack, `HF_TOKEN` or the GPU `EMBEDDING_DEVICE` names skips the embed step (#344) |
| `FF_LOCAL_EMBEDDING_ENABLED` | `false` | Accept client-computed (WebGPU) embedding vectors |
| `FF_LABEL_CHECKS_ENABLED` | `false` | Label checks from DINOv3 fingerprints: `/api/label-checks`, the grid's *Needs a second look*, the recompute after each Brain run and nightly; also the crop file of a box a person draws, which the Brain then fingerprints in place of the AI's crop. Set on the ARQ worker as well; on AWS in `/ww/<env>/`. Needs ww-backend's `label_checks`, promoted to staging with dev on 2026-11-29 (ww-backend#411); the flag is off in production; tuned by `LABEL_CHECK_NEIGHBOURS`, `LABEL_CHECK_MIN_EXAMPLES`, `LABEL_CHECK_ODD_Z` and `LABEL_CHECK_NIGHTLY_HOUR_UTC`. See [label checks](../development%20reports/2026-11_label-checks.md) |
| `FF_MEDIA_REGISTRY_ENABLED` | `false` | Thumbnail/crop generation + resolve endpoints |
| `FF_ACTIVE_LEARNING_ENABLED` | `false` | Active-learning review queue + QA report |
| `FF_INTELLIGENCE_ENABLED` | `false` | Conservation-intelligence endpoints (health, alerts, shift) |
| `FF_MODEL_TRAINING_ENABLED` | `false` | Media → *Create species ID model…* (Edge Impulse training or dataset export). Set on the ARQ worker as well; off on AWS until [#463](https://github.com/wildlifeai/ww-website/issues/463); see [species-brain-training-spec](../development%20reports/species-brain-training-spec.md) |
| `FF_NATIVE_TRAINING_ENABLED` | `false` | Retiring with [#463](https://github.com/wildlifeai/ww-website/issues/463): with `MODEL_TRAINER=gcp`, that action trains in a Cloud Run job instead of Edge Impulse. History: [2026-09_gcp-native-model-training](../development%20reports/_archive/2026-09_gcp-native-model-training/README.md) |
| `FF_BMP_INGEST_ENABLED` | `false`¹ | Raw-BMP ingest → JPEG re-compress on upload (¹ compose default: `true`) |

> Always confirm the current set against `config.py` — flags are added as features land.
