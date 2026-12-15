# iNaturalist Integration — Design & Implementation

> **Status:** Phases 1–4 implemented (2026-06-08), behind `FF_INAT_ENABLED`, on in dev and
> production (since 2026-12-04), where people connect with a pasted token. Schema in `ww-backend`;
> the tables exist on dev (checked 25 Oct 2026) and are in its baseline, so in production too. The sync-back updates the badge and
> writes a research-grade community ID on each photo as a row of its own, never a verdict
> ([§6](#what-happens-today-checked-25-oct-2026-123)). Setup:
> [deployment guide](../resources/deployment-guide.md#inaturalist).
> **Owners:** web platform.

Lets a Wildlife Watcher user link their **personal iNaturalist account**, publish reviewed
camera-trap observations to it, see per-photo upload/ID status on thumbnails, and have the
**community identifications flow back** into the WW database.

---

## 1. End-to-end flow

```
Connect (pasted token)                     Publish                         Sync back
─────────────────────       ──────────────────────────────       ────────────────────────────
WW user ──▶ /api/inat/token  select photos in Annotations         scheduled / "↻ Sync IDs"
        ──▶ checked on iNat  ──▶ POST /api/inat/publish            ──▶ POST /api/inat/sync
        ──▶ stored encrypted  ── consolidate bursts (Δt)            ── batch-poll public iNat API
            or OAuth app, §3  ── drop by-catch (human/vehicle/blank)── quality_grade + community_taxon
                              ── create obs + proxy-upload photos    ── update inat_observations (badge)
                              ── record inat_observations(+media)    ── one 'inaturalist' row a photo (§6)
```

Every authenticated call sends a 24 h **JWT** from `/users/api_token`
(`services/inat_oauth.py::resolve_api_jwt`): the one a person pasted, or one the optional OAuth
path's access token is exchanged for. Community-ID polling uses the **public API** (no auth).

---

## 2. Data model (`ww-backend`, declarative schema)

Authored under `supabase/schemas/` (run `DB_AGENT_MODE=1 npm run db:change inat_observations` to
generate the migration + types). Non-breaking: three new tables, no existing table touched.

| Table | Purpose | Access |
|---|---|---|
| `inat_tokens` | Fernet-encrypted per-user iNaturalist tokens | **service-role only** (no `authenticated` grant) |
| `inat_observations` | One row per published burst → iNat observation; holds `inat_observation_id/uuid/uri`, `species_guess`, `geoprivacy`, and the **`sync_status`** lifecycle + `quality_grade` + `community_taxon(_id)` | `SELECT` for project members (via deployment→project); writes service-role only |
| `inat_observation_media` | Join: WW photos per iNat observation (`inat_photo_id`, `original_filename`) — drives the thumbnail badge | same as above |

`sync_status` ∈ `pending · uploaded · needs_id · research · disagreement · failed`.

A **join table** (not a column on `media`) was chosen deliberately: it keeps the core,
mobile-synced `media` table untouched (non-breaking) and avoids a forward foreign key.

---

## 3. Account linking

The normal way, decided 26 Nov 2026: the person pastes their personal API token in Toolkit
(`POST /api/inat/token`), no iNaturalist app registered; Settings, Integrations links there. OAuth2 +
PKCE through a registered app, built before this work, stays in the API as an optional second path
with no button on the website. Setup of both:
[deployment guide](../resources/deployment-guide.md#inaturalist).

- `services/inat_oauth.py`: `validate_api_token` (the pasted token), `generate_pkce_pair` (S256),
  `build_authorization_url`, `exchange_code_for_token`, `refresh_access_token`, `get_api_jwt`
  (OAuth), and **encrypted** token storage in `inat_tokens` (`encrypt_token`/`decrypt_token`,
  Fernet key from `INAT_TOKEN_KEY`; refused, with the reason, when it is missing or too short,
  `token_key_problem`).
- Routes: `GET /api/inat/auth | /callback | /status`, `POST /api/inat/disconnect | /token`.
- UI: `INaturalistPanel.tsx` (connect/disconnect), surfaced on the **Toolkit** tab (the old *Other*
  tab was retired — `/other` now redirects to `/toolkit`, and the OAuth callback returns to
  `/toolkit?inat=connected`).

---

## 4. Publish (Phase 2)

`domain/inaturalist_publish.py → publish_media_to_inat(user_id, media_ids, gap_seconds, geoprivacy)`
exposed at **`POST /api/inat/publish`**.

1. **By-catch filter**: a photo goes up under the label its card shows
   (`public_api.photo_verdict`, the grid's `photoVerdict`), so a reviewer's Empty or person outvotes
   the AI. It stays off unless that label is an `animal`, and whenever any row, a model's or a
   person's, says `human` (`_photo_label`). Unprocessed media are dropped too.
2. **Idempotency** — skip media already in `inat_observation_media`.
3. **Burst consolidation** — cluster per deployment by temporal gap (`Δt < gap_seconds`, default 60 s);
   each burst → **one iNat observation with all its photos**. Untimed images each stand alone. A
   burst holding a photo the caller already published joins that photo's observation.
4. **species_guess**: the most common scientific name across the burst's photos, each photo by its
   label from step 1, so a cluster confirmed as one species and then reassigned goes up as the new one.
5. **Transactional upload** — `create_observation` (deployment lat/lon, earliest timestamp,
   `geoprivacy='obscured'` default) → insert `inat_observations` (`sync_status='uploaded'`) → for each
   photo, resolve bytes via `media_resolver` and **proxy-upload** through `upload_observation_photo`
   (bypassing browser CORS), with `original_filename = WW media id` → insert `inat_observation_media`.
   Photo failures flip the row to `failed` with an `error_message`.

Returns a summary: `observations_created`, `photos_uploaded`, `skipped_bycatch`,
`skipped_already_published`, `errors`, a per-observation list, and `remaining_media_ids`.

6. **Rounds** (#123, #455): a request starts no burst or photo after `PUBLISH_BUDGET_SECONDS`
   (15 s, counted from the call) and hands back the photos it did not reach, with the published
   photos of a burst it stopped in, so step 3 puts the rest into the same observation. Each
   iNaturalist step, an observation or one photo's read and upload, gets
   `INAT_STEP_TIMEOUT_SECONDS` (10 s) and never runs past 25 s; a step that runs out counts as
   failed and is not handed back. So a request answers inside API Gateway's 30 s on AWS.
   `useINat().publish` sends the rest again until none are left, reports the photos reached after
   each round (the grid's notice, Cluster Review's button), and answers once
   (`lib/inatPublishRounds.ts`). Chosen over a job (`enqueue_job`): the job would need the user's
   iNaturalist token on the `cpu` function or, on Azure with `REDIS_URL` set, on the GPU worker,
   which would also cold-start a T4 for uploads. A tab closed between rounds leaves the rest
   unpublished; publishing the same selection again carries on.

> **Privacy / by-catch:** a photo showing a person, or labelled anything but an animal, is never
> uploaded; default geoprivacy is `obscured`.

---

## 5. Status badge (Phase 3)

`components/data/INatBadge.tsx` — a "dove" marker on the **top-right** of each thumbnail (the
annotation `StatusBadge` stays top-left). Colour by `inat_observations.sync_status`:

| State | Colour | Meaning |
|---|---|---|
| `uploaded` / `needs_id` | iNat green | on iNat, awaiting community ID |
| `research` | bright green | research grade — community confirmed ✓ |
| `disagreement` | amber | community taxon differs from your label |
| `failed` | red | upload failed |

The review grid (`hooks/useGridInat.ts`) loads badge state with a **graceful**
`inat_observation_media → inat_observations` lookup (if the Phase-1 tables aren't migrated yet, it
shows no badges rather than breaking). Clicking the badge opens the iNat observation.

Selection + publish live in a new **"iNaturalist" ribbon tab**: Account (connect / ✓ username),
Selection (toggle + count), Publish (⬆ Upload N), Community IDs (↻ Sync). In select mode, clicking a
thumbnail toggles selection (green ✓) instead of opening the modal.

---

## 6. Sync-back (Phase 4)

`domain/inaturalist_sync.py → sync_inat_identifications(user_id=None, limit=200)`, run for the
current user by `sync_inat_job` (`jobs/inat_sync.py`), which **`POST /api/inat/sync`** starts and
answers with `{ job_id }` (#455): 200 observations, each a Supabase update, can
outrun API Gateway's 30 s. On AWS the job runs on the `cpu` function, elsewhere in the API process
(`IN_PROCESS_JOBS`), never on the GPU worker. It reads iNaturalist's public API only, so it carries
the user's id and no token. The same function with no user filter is what a scheduled job calls
for everyone.

1. Load non-terminal `inat_observations`; **batch-poll the public iNat API**
   (`GET /v1/observations?id=…`, one request for up to 200) for `quality_grade` and the community
   taxon, reconciled via the stored mapping, so no scraping or `original_filename` is needed. v1 has
   no `community_taxon` object: it gives `community_taxon_id` beside the observation's own `taxon`
   and its `identifications`. The name is `taxon.name` when `taxon.id` is the community taxon's,
   else that of a current identification of it, else one `GET /v1/taxa/{ids}` per 30 taxa still
   unnamed, as when two species IDs settle on their genus (`domain/inaturalist.py::community_taxon_of`).
2. **Update the mapping** → `sync_status` (`_derive_status`: `research` if community confirms,
   `disagreement` if the community taxon differs from `species_guess`, else `needs_id`),
   `quality_grade`, `community_taxon` (the name), `community_taxon_id` (the local `taxa` row of that
   name, matched ignoring case, null when there is none), `last_synced_at`. This flips the badge
   colour. Runs under the service role (RLS-bypassing; the schema grants it).
3. **Write the community ID on the photos** (`write_photo_rows`, #123). Each photo of a polled
   observation (`inat_observation_media`) carries one `observations` row while the observation is
   research grade: `source_type='inaturalist'`, `review_status='unreviewed'`, no
   `classification_method`, `classified_by='iNaturalist community'`, `observation_level='media'`,
   `observation_type='animal'`, the community taxon's name and its local `taxa` id. A later sync
   changes that row in place, a row soft-deleted with its deployment included, and deletes it
   once the observation is no longer research grade; ww-backend's
   `uq_observations_inaturalist_media` allows one live row per photo, and a photo another sync
   wrote first (23505) is left to it. A database without ww-backend#435 refuses the value (23514):
   the sync logs `inat_photo_rows_refused` once, writes no more rows in that run, and finishes.

The job's `message` gives the progress (`Checked n of m observations…`) and ends with `checked`,
`updated`, `research`, `disagreement` and `community_ids` (how many have a community taxon) in a
sentence, which Settings shows (`lib/inatSync.ts`). The photo rows written, removed and refused are
in the `inat_sync_complete` log line only.

### What happens today (checked 25 Oct 2026, #123)

Since 6 Dec 2026 a research-grade identification reaches `observations` as the photo's
iNaturalist row (step 3), on a database with ww-backend#435.

- **When it runs.** `InatAutoSync` (mounted in `App.tsx`) calls `POST /api/inat/sync` once per
  browser session for a signed-in user whose `/api/inat/status` says connected, and does not follow
  the job; Settings, Integrations, *Sync now* calls it on demand and follows the job by id. The
  `inat_sync` jobs are left out of Processing history and every other `GET /api/jobs` list
  (`store.UNLISTED_KINDS`). Nothing is scheduled: no worker cron, nothing at API startup. Each
  call covers the caller's own observations only.
- **What it reads.** Up to 200 of the caller's rows in `uploaded`, `needs_id`, `research` or
  `disagreement`, in no order, so past 200 which ones are polled is arbitrary. A row marked `failed`
  (any of its photos failed to upload) is never polled again.
- **The community taxon is read since 6 Dec 2026.** Before that `batch_poll_observations` read
  `community_taxon.name`, but `GET /v1/observations` has no `community_taxon` object, only
  `community_taxon_id` and `taxon` (checked against public observations on the live API, 25 Oct and
  6 Dec 2026). So `community_taxon` was always null, `sync_status` followed `quality_grade` alone
  and `disagreement` never happened. The sync now reads the fields v1 has (step 1 above), so
  `community_taxon` and `community_taxon_id` are filled, a row can turn `disagreement`, and
  *Sync now* ends with how many observations have a community ID. The photo viewer shows a
  research-grade one under the verdict and the model opinions, as *iNaturalist community, research
  grade* (`MediaDetail.tsx`).
- **Nothing goes the other way.** A label changed in Wildlife Watcher after publishing is not sent to
  iNaturalist; `species_guess` stays what it was at publish.

The sync used to be written to put the community taxon into `observations` as a
`source_type='consensus'` row per photo, `consensus_approved` at research grade, which
`photo_verdict` and the pipeline's `without_human_verdicts` count as a human verdict. It never ran,
for the reason above, and it is gone (#123). Decided 6 Dec 2026: a research-grade community
identification is its own non-human row, which the observation card shows apart from human labels
and which never counts as a human verdict. ww-backend#435 (PR #449) added
`source_type='inaturalist'` for it and leaves it out of `gbf_report_counts`,
`insights_observation_counts`, `deployment_daily_counts`, `grid_facets`, `project_species` and the
CamtrapDP export. The website keeps it out of its own verdicts and counts: `photo_verdict` and
`photoVerdict` read past it, the grid's loaders move it off a photo's rows to
`inat_identification` (`lib/gridMedia.ts::asMediaRecords`), so the labels, grouping, training set
and every write see the photo's own rows only, the grid's species filter does not match it, and
`/api/v1/observations` and the training samples leave it out.

---

## 7. File map

| Layer | File | Role |
|---|---|---|
| Schema | `ww-backend/supabase/schemas/public/tables/51..53_*.sql` + `yyy_policies/88,89_*.sql` | tables + RLS |
| Auth | `ww-website/backend/app/services/inat_oauth.py` | Pasted-token check, optional OAuth/PKCE, encrypted token storage |
| Domain | `…/domain/inaturalist.py` | create/upload/poll helpers (pre-existing) |
| Domain | `…/domain/inaturalist_publish.py` | publish orchestrator (Phase 2) |
| Domain | `…/domain/inaturalist_sync.py` | sync-back (Phase 4) |
| Job | `…/jobs/inat_sync.py` | sync-back as a job, which `/sync` starts (#455) |
| API | `…/routers/inaturalist.py` | `/publish`, `/sync` (+ existing auth/observation routes) |
| Frontend | `…/hooks/useINat.ts` | status / connect / publish / sync |
| Frontend | `…/components/data/INatBadge.tsx` | dove badge |
| Frontend | `…/hooks/useGridInat.ts` | the review grid's badges and publish |
| Frontend | `…/components/data/MediaDetail.tsx` | the photo viewer's iNaturalist community ID |
| Frontend | `…/pages/ToolkitPage.tsx` | Connect iNaturalist card |

---

## 8. Go-live checklist

1. **Apply schema:** in `ww-backend`, `DB_AGENT_MODE=1 npm run db:change inat_observations`; review
   the generated migration; commit schema + generated artifacts; notify mobile via the type-sync guide.
   The tables exist on dev (25 Oct 2026).
2. **Register and configure:** the steps are in the
   [deployment guide](../resources/deployment-guide.md#inaturalist).
3. **(Optional) automate sync:** schedule `sync_inat_identifications()` (no user filter) on the
   ARQ/job runner (e.g. hourly). Until then the sign-in sync and Settings, *Sync now* cover it.

---

## 9. Open items / future work

- **Scheduled sync job** — currently manual (button) + endpoint; wire onto the job runner with an
  `updated_since` watermark for bandwidth efficiency.
- **Taxon registration on sync.** The sync resolves `community_taxon_id` from local `taxa` only;
  when the name is not there it stays null. Could auto-register via `search_and_fetch_inat_taxon`
  (already exists) when the community taxon isn't in `taxa`.
- **Human-scrubbing** — only *skips* by-catch today; could optionally blur/scrub human bounding boxes
  before upload (the context's MegaDetector approach) instead of dropping the frame.
- **v2 `original_filename` fallback** — we reconcile via the stored mapping; the authenticated v2 RISON
  `photos.original_filename` path is a redundant fallback if the mapping is ever lost.
- **pyinaturalist** — the hand-rolled `httpx` calls could adopt `pyinaturalist` for multipart/retry
  robustness.
