# Dead code and debt after the move to AWS

> **Status:** 📋 Plan, 2026-11-29. Two read-only audits of `dev` at `d9d8ec4`, the evening of the production move, with each "dead" claim checked against callers in `frontend/`, `e2e/`, `scripts/`, `cluster/` and the mobile app (which calls Supabase directly, never these routes). Nothing is removed yet; the work is tracked in the issues below. Docs that were already wrong were fixed in [#554](https://github.com/wildlifeai/ww-website/pull/554), and those the move made wrong in the pull request that adds this report.

## Remove now

Dead today, with nothing in the Azure rollback depending on it. About 3,000 lines.

| Issue | What | Size |
|---|---|---|
| [#555](https://github.com/wildlifeai/ww-website/issues/555) | The GCP native training path, behind `FF_NATIVE_TRAINING_ENABLED`, off everywhere since the pilot closed (training moves to REANNZ, [#463](https://github.com/wildlifeai/ww-website/issues/463)) | about 2,000 lines, two packages |
| [#556](https://github.com/wildlifeai/ww-website/issues/556) | Routes with no caller (`/api/brain/backup`, `/api/brain/outliers`, three iNaturalist observation routes), `FF_LOCAL_EMBEDDING_ENABLED`, small helpers, `fakeredis`, `gotrue`, tests that never run | about 500 lines |
| [#557](https://github.com/wildlifeai/ww-website/issues/557) | Six unused scripts, a Streamlit dev container, Vite starter files, an unused barrel and component | about 600 lines |
| [#558](https://github.com/wildlifeai/ww-website/issues/558) | Bug: `clearLocalPreviews` is never called, so preview URLs survive sign-out | small |
| [#559](https://github.com/wildlifeai/ww-website/issues/559) | Routers gated twice: a switched-off feature answers 404, not `FEATURE_DISABLED`, and `openapi.json` misses every `/api/pipeline` route | about 90 lines |
| [#560](https://github.com/wildlifeai/ww-website/issues/560) | Bug: `structlog` is never configured, so `LOG_LEVEL` does nothing and the logs are not JSON | small |
| [#561](https://github.com/wildlifeai/ww-website/issues/561) | The `processing_log` append written twice; `requirements-ml.txt` repeats `requirements-lambda.txt` | small |
| [#565](https://github.com/wildlifeai/ww-website/issues/565) | `@supabase/auth-ui-react`, unmaintained since 2023 and the reason for `overrides` in `package.json` | about 150 lines |

## Decide first

[#562](https://github.com/wildlifeai/ww-website/issues/562) lists what nothing calls but someone may rely on: five documented routes, the event clustering and effort routes, the legacy manifest sources, the iNaturalist OAuth sign-in (which cannot work on Lambda, its state being held in one process), and the Intelligence and Active Learning features (about 1,600 lines, off everywhere). Deleting the last two, or the effort routes, needs ww-backend issues for the tables only they use.

## After production is checked on AWS

[#563](https://github.com/wildlifeai/ww-website/issues/563): delete the flags that are on in dev and production and keep their code (CamtrapDP import and export, edge reflect, media registry, Wildlife Brain, SpeciesNet with ML and pipeline), then their parameters in `/ww/dev/` and `/ww/prod/`.

## At the Azure teardown (migration step 8)

[#564](https://github.com/wildlifeai/ww-website/issues/564), in order: the Azure deploy workflow and Docker stages, ARQ and Redis, Azure Blob, the Drive upload, then the "drive" names in the upload API and the upload job's split. It waits for [#466](https://github.com/wildlifeai/ww-website/issues/466): new developers pull the shared `.env` from Key Vault inside `WW-AE`, which the teardown deletes.

What stays: the Google Drive **read** path, until the copy to S3 ([#465](https://github.com/wildlifeai/ww-website/issues/465)), because originals uploaded before 2026-11-29 live in Drive.

## Largest files

For whoever splits them next; each is large for one reason.

| File | Lines | Why |
|---|---|---|
| `backend/app/jobs/definitions.py` | 2,135 | every job; the upload job alone is 692 (split in #564) |
| `backend/app/domain/pipeline.py` | 2,004 | every pipeline step plus the runner and its lock |
| `backend/app/services/gemini_presence.py` | 962 | three request variants, parsing and backoff |
| `backend/app/jobs/store.py` | 914 | the job store, its Supabase mirror, the reaper and the batch-wait wording |
| `frontend/src/lib/liveViewSession.ts` | 1,006 | the Web Serial live-view state machine |
| `frontend/src/components/upload/UploadFlow.tsx` | 729 | the upload wizard and its orchestration |
