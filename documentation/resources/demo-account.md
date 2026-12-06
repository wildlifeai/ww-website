# Demo account

Wildlife Watcher ships a shared, **read-only demo account** behind the "🔍 Try the
demo" button on the marketing/login page. Anyone can explore real sample camera-trap
data without signing up — and they can't change anything.

- **Account:** `demo@wildlife.ai` (a real Supabase user, flagged `app_metadata.is_demo = true`)
- **Access level:** `project_viewer` on a single curated demo project — browse everything, write nothing
- **Sign-in:** server-side via `POST /api/auth/demo-session` (keeps the password out of the bundle, rate-limited per IP and in total, [API reference](api-reference.md#rate-limiting))
- **Sign-out:** Exit demo, like Log out, ends only that browser's session (`signOutHere` in `frontend/src/hooks/useAuth.ts`), so other visitors stay signed in

---

## Read-only is enforced at three layers

The demo can never mutate data, even though it's a normal signed-in session:

| Layer | Mechanism | Where |
|-------|-----------|-------|
| **Database** | The `project_viewer` role grants `SELECT` on project data; **no write policy accepts it** | `ww-backend` RLS (migration `add_project_viewer_readonly_role`) |
| **API** | The write check refuses a `project_viewer`, so the demo, with **403** on every route that changes project data with the service role ([Access](api-reference.md#access)); `require_not_demo` also returns **403** on the mutating endpoints (CamtrapDP import and export, pipeline run, effort, annotations, iNat, …), and `get_verified_user` on the ones that start work (uploads, AI runs, SD card packages of a project's model) | `backend/app/authz.py`, `backend/app/dependencies.py` |
| **UI** | `DemoGuard` disables write controls with a tooltip, guards write routes (Prepare SD card among them), and shows a friendly toast instead of a raw error; the invitations banner is not shown to the demo | `frontend/src/components/common/DemoGuard.tsx` |

A demo visitor therefore sees disabled buttons and "read-only demo" notices — never a
`new row violates row-level security policy` or a 403 in the console.

---

## How to access / test

### In the browser
Click **"🔍 Try the demo"** on the home or login page. The app calls
`/api/auth/demo-session`, stores the returned session, and drops you into the dashboard
with the read-only banner.

### Via the API
The demo session is a normal Supabase JWT — use it as a `Bearer` token against any
**read** endpoint.

```bash
# 1. Mint a demo session (no auth required)
curl -sX POST https://<backend>/api/auth/demo-session | jq .
# → { "data": { "access_token": "<jwt>", "refresh_token": "..." } }

TOKEN=$(curl -sX POST https://<backend>/api/auth/demo-session | jq -r .data.access_token)

# 2. Use it for reads (works)
curl -s https://<backend>/api/brain/clusters/<deployment_id> \
  -H "Authorization: Bearer $TOKEN" | jq .

# 3. Writes are blocked (403)
curl -sX POST https://<backend>/api/pipeline/run \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -d '{}'
# → 403  "This action is disabled in the demo…"
```

Backend hosts:
- **Dev:** the AWS dev API, the `ww-dev` stack's `ApiUrl` output ([cloud-infrastructure](cloud-infrastructure.md#aws))
- **Staging/prod:** the AWS production API, the `ww-prod` stack's `ApiUrl` output ([API reference](api-reference.md)). Its demo works since 6 Dec 2026 ([#571](https://github.com/wildlifeai/ww-website/issues/571))

If the endpoint returns `{"error":{"code":"DEMO_DISABLED"}}`, the server has no
`DEMO_EMAIL` / `DEMO_PASSWORD` configured (see below).

---

## Sample data

The demo project's images are the 98 real camera-trap fixtures in
[`test-fixtures/camera-trap`](../../test-fixtures/camera-trap), and their labels are in
[`demo-labels.csv`](../../test-fixtures/camera-trap/demo-labels.csv) beside them: one row per
photo, its `observation_type` (animal, human or blank) and, for an animal, its
`scientific_name` and `vernacular_name`, read from the photo by eye at the rank it supports
(`Aves` where a bird is too small to name).
[`scripts/seed_demo_media.py`](../../scripts/seed_demo_media.py) puts each photo where the
renditions are: on AWS, `renditions/demo/<deployment>/` in the environment's media bucket,
public through the renditions CloudFront distribution
([#688](https://github.com/wildlifeai/ww-website/issues/688)); on a local stack, Supabase
Storage's public `media-renditions` bucket. It attaches each as a `media` row on a deployment
in the demo project, its `file_path` the photo's public URL, dated from its EXIF
`DateTimeOriginal` as an upload dates it, and writes its label as an `observations`
row with `source_type` 'imported', `review_status` 'unreviewed' (the labels were set by eye, so
the demo shows them as needing review) and `classified_by` 'Wildlife Watcher demo labels'. No AI
runs on the demo photos.

The script is idempotent: it adds what is missing, dates a photo that has no capture time,
moves a photo an earlier run put in Supabase Storage to S3 (on AWS), rewrites a label the file
has changed, removes one the file has dropped, and never touches an
observation it did not write. To change a label, edit the CSV: the push to `dev` re-runs it.

---

## How seeding works, per environment

The demo has three pieces: the **auth user**, its **viewer role + project**, and the
**media (images) and their labels**. How they're created differs because **dev is rebuilt from scratch on
every deploy** while **staging/prod is not**.

### Dev — automatic

| Piece | How |
|-------|-----|
| Demo **user** + **viewer role** + **project** | Seeded in `ww-backend/supabase/seeds/dev/data.sql`. Dev deploys do a destructive `supabase db reset` + re-seed, so these are recreated every deploy. |
| Demo **media** and **labels** | The [`update-demo.yml`](../../.github/workflows/update-demo.yml) workflow runs `seed_demo_media.py` on any push to `dev` that touches `test-fixtures/camera-trap/**` or the seeder, and on demand (the workflow targets dev or staging by branch/input, see below). |

> ⚠️ Because the dev DB reset wipes the `media` and `observations` rows, re-run
> `update-demo.yml` after a `ww-backend` dev deploy, or it waits for the next fixtures change:
> `gh workflow run update-demo.yml --repo wildlifeai/ww-website -f environment=dev`. Nothing
> runs it from ww-backend's dev deploy; that would be a ww-backend change.

Requires `DEMO_EMAIL`, `DEMO_PASSWORD`, and `SUPABASE_SERVICE_ROLE_KEY` in the GitHub
**`dev`** environment. `DEMO_PASSWORD` must equal the dev seed's `SEED_USER_PASSWORD`. For S3
the workflow uses `deploy-aws.yml`'s `AWS_DEPLOY_ROLE_ARN` secret and `AWS_REGION` variable of
the same environment, and reads the bucket and the distribution from stack `ww-dev`; without
them, or before the stack has its distribution, the photos go to Supabase Storage.

### Staging / production — manual, one-time

Production's demo was set up on 6 Dec 2026 ([#571](https://github.com/wildlifeai/ww-website/issues/571)).
*Try the demo* had failed there since before the move to AWS, because no demo account existed:

- **The user:** `demo@wildlife.ai`, created by hand on 5 Dec through the Supabase Auth admin API
  instead of step 1's script, flagged `is_demo`, with `project_viewer` on the project "Wildlife
  Watcher demo". A new user also gets an `organisation_member` role from `handle_new_user`;
  ww-backend#434 ended the demo's, so the viewer role is its only live one. Check that again if
  the user is ever made anew.
- **The images:** the `staging` GitHub environment has the secrets and `DEMO_PROJECT_ID` of step
  2 since 5 Dec, and the 98 photos and their labels are in S3 since 6 Dec.
- **The backend:** `/ww/prod/DEMO_EMAIL` and `DEMO_PASSWORD` name `demo@wildlife.ai` since
  6 Dec. Until then they held an address copied from Azure that was not the demo account.

The steps below are how it was set up, for a rebuild.
Staging deploys are **schema-only** (`supabase db push`, no reset, no seed), so the demo
is **not** auto-created there. Nothing is wiped either, so it is set up **once**
and persists. Steps, against the staging/prod Supabase project and the `ww-prod` API:

1. **Seed the user, viewer role and project.** Run the full seeder once:
   ```bash
   SUPABASE_URL=<prod-url> SUPABASE_SERVICE_ROLE_KEY=<prod-key> \
   DEMO_EMAIL=demo@wildlife.ai DEMO_PASSWORD=<strong-password> \
   python scripts/seed_demo.py
   ```
   (or `--ensure-user-only` to just (re)create the login, then grant a viewer role on an
   existing project yourself.)
2. **Seed the images.** [`update-demo.yml`](../../.github/workflows/update-demo.yml)
   runs `seed_demo_media.py` against **staging** on any push to **`main`** that touches
   `test-fixtures/camera-trap/**`, and on demand (`workflow_dispatch` → environment `staging`). It needs the
   `staging` GitHub environment's `SUPABASE_URL` + `SUPABASE_SERVICE_ROLE_KEY` secrets and a
   `DEMO_PROJECT_ID` **var** (the staging demo project), and, for S3, the environment's
   `AWS_DEPLOY_ROLE_ARN` and `AWS_REGION`, which `deploy-aws.yml` already uses (stack
   `ww-prod`). Since staging isn't reset, the
   images persist, and the workflow keeps them in sync as the fixtures change. (You can
   also run the script directly once if you prefer.) Without `SUPABASE_SERVICE_ROLE_KEY` or
   `DEMO_PROJECT_ID` in the environment, a run logs a warning and skips.
3. **Configure the backend.** `DEMO_EMAIL` + `DEMO_PASSWORD` are SSM parameters in `/ww/prod/`,
   which `/api/auth/demo-session` signs in with. A function reads SSM when it starts, so after
   changing one, reload the `api` function, the only one that signs in as the demo
   ([AWS and the REANNZ batch](deployment-guide.md#aws-and-the-reannz-batch)).
   The demo user's password is changed only by ww-backend's
   [Rotating the demo password](https://github.com/wildlifeai/wildlife-watcher-backend/blob/dev/documentation/resources/USER-CREDENTIALS-REFERENCE.md#rotating-the-demo-password)
   step, not in the Supabase dashboard. Set `DEMO_PASSWORD` in `/ww/<env>/` to the same value
   straight after, then reload the `api` function; until then the demo button fails.
4. **CORS** is already handled: `/ww/prod/ALLOWED_ORIGINS` names the production site first, and
   any `*.ww-website.pages.dev` is allowed by regex (`backend/app/main.py`).

---

## Configuration & disabling

| Setting | Where | Purpose |
|---------|-------|---------|
| `DEMO_EMAIL`, `DEMO_PASSWORD` | SSM `/ww/dev/` and `/ww/prod/` on AWS | Credentials `/api/auth/demo-session` signs in as. **Unset either → the endpoint self-disables** (`DEMO_DISABLED`) and the button hides the error. |
| `SUPABASE_SERVICE_ROLE_KEY` | GitHub `dev`/`staging` env (for seeders only) | Lets the seed scripts create the user, role, and media. |
| `app_metadata.is_demo` | on the demo Supabase user | Drives the frontend banner and the backend `require_not_demo` / `get_verified_user` checks. |

To turn the demo off entirely, unset `DEMO_EMAIL`/`DEMO_PASSWORD` on the backend — the
button surfaces a quiet "not configured" state and no demo session can be minted.

---

## Related

- [`scripts/seed_demo.py`](../../scripts/seed_demo.py) — user + viewer role + demo project
- [`scripts/seed_demo_media.py`](../../scripts/seed_demo_media.py) — sample images
- [Testing with Seed Users](./testing-with-seed-users.md) — the dev seed personas
- [Deployment Guide](./deployment-guide.md) — environments, secrets, CORS
