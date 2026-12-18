# Production database: running out of Disk IO

> **Last updated:** 17 Dec 2026, after the 16 and 17 Dec incident.

The production website uses ww-backend's staging Supabase project. It is on the Free plan, which
gives it the smallest compute: 0.5 GB RAM, a disk baseline of 250 IOPS and 5 MB/s with a burst
budget on top, and a recommended database size of 500 MB. The database was 523 MB on 17 Dec.
Extra disk IO cannot be bought on this plan. Pro (US$25 a month) moves it to Micro: 1 GB RAM,
500 IOPS, 10 GB recommended size.

When the burst budget runs out the disk drops to the baseline and nearly everything times out.
On 16 Dec a 25k-photo upload used it up, and the 5-minute tick kept it down for about 19 hours
after the upload stopped.

## Symptoms

- Requests from the website and the app time out; sign-in can fail with HTTP 503.
- The Supabase dashboard shows a banner about the Disk IO budget.
- ww-backend's staging backup fails with a connection timeout (16 and 17 Dec). That is a symptom,
  not a cause.
- A backend deploy or promotion to the project times out partway through. Hold promotions until
  the budget has recovered.

## Checking

Supabase dashboard, the project, **Observability**, **Database**: the Disk IO budget (balance),
CPU, slow queries and the error rate. On 17 Dec, with no upload running, the balance sat at 9%,
CPU at 89% and 60% of requests failed.

Do not run heavy diagnostic or analysis queries while the budget is low (for example
`count(distinct file_hash)` on `media`, or aggregates over `api_jobs.job_data`): they took 25 to
116 s each and add to the load. The 17 Dec diagnosis used `pg_stat_statements`,
`pg_stat_user_tables` and the API logs, read once the database answered again.

## What to do now

1. **Stop the load from uploads.** Upload in small rounds with gaps between them, with the AI step
   off, and run the AI ingest separately afterwards. Keep the review grid and the upload dock
   closed while an upload runs.
2. **Turn off the tick if the database stays down with no upload running.** In the AWS console,
   signed in through Identity Center to the `ww-prod` account (never the root user), region
   Asia Pacific (New Zealand) `ap-southeast-6`: **Amazon EventBridge**, **Scheduler**,
   **Schedules**, the schedule whose name contains `ApiFunctionTick` (rate 5 minutes, target
   `ww-prod-api`), **Disable**. It is an EventBridge Scheduler schedule (SAM `ScheduleV2`,
   `infra/aws/template.yaml`), so it is not listed under **Rules**.
3. **Wait.** Supabase does not document how fast the budget refills. On 16 Dec the database
   recovered by itself about 20 hours after the load stopped. If the balance is not climbing an
   hour after the tick is off, the next steps are a project restart, then the upgrade.

### What stops while the tick is off

`run_tick` (`backend/app/lambda_events.py`): the stale-job reaper and the daily cleanup of finished
jobs, the nightly label checks and grouping fill-in, camera alert emails, the GPS rewrites of
corrected deployments, and the batch queue's age metric and alarm. Uploads, sign-in and camera
uplinks do not depend on it.

### Turning the tick back on

Once the code fixes below are in production and the Disk IO balance has recovered, **Enable** the
same schedule. Check it after each production deploy as well: a deploy that changes the schedule
resource puts it back to the template's state, which is enabled.

## The fixes (Dec 2026)

| Change | Where | What it removed |
|---|---|---|
| A running job's `api_jobs` row is written at most every 5 s and keeps its newest 100 events | ww-website #752, `backend/app/jobs/store.py` | About 84 full-row rewrites per 10-photo upload job, the largest write source |
| Finished jobs are deleted once a day, finished upload jobs after 7 days; a deployment's photos are read page by page by id for the GPU claim | ww-website #753 | A full-table delete every 5 minutes; reading every photo of a deployment on each cluster poll |
| Partial index on `api_jobs (updated_at)` for finished jobs | ww-backend #488 | The cleanup's whole-table scan |
| Indexes for the review grid, the upload duplicate check, the page-by-page photo read and two job lookups | ww-backend #490 | Whole-table reads of `media` and `api_jobs` |

The index migrations use a plain `CREATE INDEX`, which blocks writes to the table while it builds,
so promote them when no upload is running. The analysis behind these, with the measured numbers,
is in the website's backend skill ([backend.md](../../.agents/skills/references/backend.md)) and
ww-backend's `DATABASE_REFERENCE.md`.

## Still open

- The database is over the plan's recommended size. Embeddings for every photo would add about
  370 MB, which the plan cannot hold: decide before the next full AI run.
- Whether the plan can hold a 37k-photo upload round even with the fixes is untested.
