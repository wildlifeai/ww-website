# E2E checks — dev website

Browser-level Playwright checks that the deployed (or local) dev stack works
end-to-end. They complement `backend/tests/` (pytest unit/domain tests): these
drive the real UI against a real database.

## What is covered

| Spec | Proves |
|---|---|
| `01-smoke` | Site + API up; public pages (`/`, `/guides`, `/faq`, `/resources`) render clean; seeded user can log in and every authed page (`/toolkit`, `/field`, `/annotations`, `/insights`, `/settings`) renders without errors or auth bounces |
| `02-demo` | "Try the demo" opens a signed-in session via `/api/auth/demo-session`; DemoGuard keeps it read-only (upload gated) |
| `03-upload-exif` | Real SD-card folder upload through `/upload-data` (webkitdirectory), AI off; the deployment UUIDs the WW500 stamps in EXIF bind exact-match to seeded deployments; a stamped UUID with **no** deployments row goes through triage and is created under that id (#92), so nothing lands unassigned and every touched deployment is one of the card's folders |
| `04-lorawan-realtime` | With the Realtime page (`/field`) open: the seed camera, given a ping and no DevEUI for the run, first says "Not registered for LoRaWAN" (#525); a synthetic `lorawan_messages`+`lorawan_parsed_messages` insert with a fault bit then appears in the Cameras table as Fault with the fault named (#427) and its temperature, and on top of the Messages tab, **without reload**, with the fault named and in the CSV that "Download log" saves, followed by a settings reply (`op_set`) shown in words (#516); with the camera picked, a synthetic `lorawan_downlinks` request shows in its check-in period panel while it waits and once answered (#521; no downlink reaches TTN). Verifies the page's subscription to the decoded row (#94, `hooks/useFieldLive.ts`), that the realtime publication SQL is applied to the dev DB, and that `deployment_latest_lorawan` gives the health state |
| `05-a11y` | The public pages (`/`, `/login`, `/signup`, `/guides`, `/faq`, `/resources`) have no serious or critical axe-core violations (WCAG 2.0 and 2.1, A and AA). No account needed |

## Running

```bash
cd e2e
npm install && npx playwright install chromium
cp .env.example .env   # fill in target + creds
npm run e2e            # or e2e:smoke / e2e:demo / e2e:upload / e2e:lorawan / e2e:a11y
```

Specs self-skip when their env is missing, so a partial `.env` still gives a
useful (smaller) run. Point `E2E_BASE_URL`/`E2E_API_URL` at either the local
stack (`docker-compose.dev.yml` + `frontend: npm run dev`) or the deployed dev
site. The upload and realtime specs **write to the target database** — run them
against dev only, never production.

## In CI

`.github/workflows/e2e.yml` runs on each Cloudflare Pages build of `dev`, on a pull request that
changes `e2e/` or the workflow, and by hand with a base URL and a suite. Checked on 26 Oct 2026:

- **Cloudflare builds.** Cloudflare reports a build as a `Cloudflare Pages` check run on the
  commit, whose summary holds the build's URL (`https://<id>.ww-website.pages.dev`). It creates
  no GitHub deployment: all 449 deployments in this repo came from Actions jobs with
  `environment:` (`deploy-backend.yml`, this workflow's smoke job, `update-demo.yml`), so the
  `deployment_status` trigger this workflow had until then fired on backend deploys and tested
  the dev preview. `e2e-preview.yml` now runs when Cloudflare's check suite completes and
  dispatches `e2e.yml` on the branch that was built, with that URL, so the jobs test that build
  with the same commit's specs and report on that commit. It skips `main` (production),
  `dependabot/*` branches (see the seed password below) and a build its branch has moved past,
  and it only fires from its copy on `main`.
- **Pull requests.** Cloudflare builds `dev` and `main` and no other branch, so no pull request
  has a preview: the a11y and Lighthouse jobs never see a pull request's frontend, and the smoke
  sees it only in E2E Full Stack, below, which builds it on the runner. A pull request that
  changes `e2e/` or the workflow runs all three jobs against the dev preview, since the specs
  are what changed. Turning on previews for other branches is a setting of the Pages project
  ([deployment guide](../documentation/resources/deployment-guide.md#preview-deployments)); once
  it is on, `e2e-preview.yml` starts a run for each push to a pull request's branch.

The jobs:

- **E2E Smoke** runs `01-smoke` and `02-demo` against the preview, signed in as
  `E2E_EMAIL` (a repository variable, `tui@ww.org` by default) with the `dev` environment's
  `E2E_PASSWORD` secret, falling back to its `DEMO_PASSWORD`: every seeded user shares
  ww-backend's seed password, which that environment already holds for the demo account. The
  job stops with a clear message when neither is set, except on a Dependabot pull request: a run Dependabot triggers sees only Dependabot secrets, and the seed password stays
  out of them because that run executes the package versions being bumped. There the sign-in
  check is skipped with a notice, the other smoke and demo checks still gate the bump, and the
  sign-in check runs on dev once the merge deploys.
- **E2E Full**, the same job with the `full` suite, adds `03` and `04`, which write to the dev
  database and storage; the LoRaWAN spec takes the `dev` environment's `SUPABASE_URL` and
  `SUPABASE_SERVICE_ROLE_KEY`. It runs against the dev preview and the AWS dev API (the
  `E2E_API_URL` repository variable) after each successful "Deploy Backend to AWS" run on `dev`
  (`deploy-aws.yml`), nightly at 14:17 UTC (03:17 NZDT, 02:17 NZST), and by hand. Both automatic triggers fire only from the copy of the
  workflow on `main`. Full runs queue rather than overlap. Each one ends with
  `cleanup.mjs`, pass or fail, and writes the test counts and what it deleted to the job
  summary. A red full run is a notification, nothing waits on it.

  The cleanup finds a run's rows by markers the run owns. LoRaWAN rows carry the run's tag
  (`e2e-ci-<run id>-<attempt>`) as their `device_eui`; marked rows over an hour old from a
  run that died go too. Its settings request is a `lorawan_downlinks` row with no requester on the
  seed deployment, which the spec itself deletes before and after. The spec gives the seed
  deployment a 240-minute ping and takes its camera's DevEUI for the run, and puts both back as it
  found them; a run that dies first leaves them changed until the next run or reset. The upload's media rows cannot carry a tag (the backend names them),
  so they are the rows created since the run started in a deployment whose id starts with one
  of the fixture SD card's folder names; their observations and events go with them, and so do
  their renditions in the `media-renditions` bucket. Renditions written since
  [#688](https://github.com/wildlifeai/ww-website/issues/688) are under `renditions/` in S3 and
  stay, keyed by media id, so they grow by one set per run (about 10 MB), a gap left open on
  6 Dec 2026. The originals stay in S3 too: the `dev` environment holds no AWS credential. The archive
  does not grow with the runs: an S3 original's key is the SHA-256 of its bytes and deployment id
  (`object_store.original_key`), so a run lands on the keys the last one wrote and
  `wildlifewatcher-dev-media` holds one copy of each fixture frame under `originals/` (the card
  has 94 JPEGs, under 2 MB, plus 73 BMP frames that are re-compressed only where
  `FF_BMP_INGEST_ENABLED` is on), a bounded leftover accepted on 26 Nov 2026
  ([#470](https://github.com/wildlifeai/ww-website/issues/470)). The script refuses any Supabase
  project but dev, and `npm run test:cleanup` unit-tests its filters (on a pull request that
  changes `e2e/`). `node cleanup.mjs --dry-run` lists what it would delete.
- **E2E Full Stack** (`.github/workflows/e2e-full-stack.yml`, #216) runs `01-smoke` and
  `02-demo` against a stack started on the runner, on every pull request (skipped, which counts
  as passing, when it changes none of `backend/`, `frontend/`, `e2e/` or the workflow): a local
  Supabase from ww-backend's `dev` migrations and seed, the pull request's backend under
  `uvicorn` on `:8000` and its frontend from
  `vite preview` on `:4173`. It is the only job that tests a pull request's backend through the
  UI before merge. The job picks a fresh seed password per run, so `tui@ww.org` and the demo
  account (`demo@wildlife.ai`, which the backend gets as `DEMO_EMAIL`) sign in with a value that
  only exists on the runner. Its one secret is `WW_BACKEND_READ_TOKEN`, for the ww-backend
  checkout. It fails on any skipped test, and on failure the `e2e-full-stack-<sha>` artifact
  holds the report, the screenshots and the backend and `vite preview` logs. To reproduce it
  locally, follow its steps in order: the workflow is the recipe.
- **A11y of public pages** runs `05-a11y` with no account and fails on a serious or critical
  violation. It was advisory until #213 cleared the colour-contrast findings (#212).
- **Lighthouse of public pages** audits `/`, `/login`, `/guides`, `/faq` and `/resources` three
  times each on the desktop preset, against the budgets in `lighthouserc.json`: performance 90,
  accessibility 95, best practices 95, SEO 90. A page meets a budget when its best run does
  (LHCI's default), so a slow first run, common on `/`, does not fail it. A page under budget
  fails the job, and the HTML reports are in the `lighthouse-<sha>` artifact. It was advisory
  until the pages met the budgets (#228), the way the a11y job went.

  The SEO score leaves out `is-crawlable`: Cloudflare preview deployments send
  `X-Robots-Tag: noindex`, which fails it whatever the page does. Production serves the same
  build, so the other SEO audits hold there too. Whether production can be indexed rests on
  `frontend/public/robots.txt` (`Allow: /`) and on production sending no `X-Robots-Tag`, which
  no job checks: after a change to the Cloudflare project,
  `curl -sI https://wildlifewatcher.ai/ | grep -i x-robots-tag` should print nothing.

The two Playwright jobs fail when the junit report holds nothing but skipped tests: the specs skip themselves
when their env is missing, so a missing secret would otherwise read as a pass. The dev API
scales to zero, so the first smoke test polls `/docs` for up to three minutes and reports how
long the cold start took.

Reading a failure: the job log. `helpers/test.ts` prints the failing test's URL, the page's
console errors and its visible text, and the `e2e-smoke-<sha>` artifact holds the screenshots
and the HTML report. Traces and videos are off in CI on purpose: a trace records every value
typed into a field, the password included, and the artifacts of a public repository are
downloadable by anyone signed in to GitHub.

Locally, `CI=true npx playwright test ...` gives the same reporter and settings.

## Manual checklist (not automatable from here)

- [ ] CF Pages build env still injects the intended Supabase anon key (no
      service-role key in the public bundle)
- [ ] The dev upload buffer, bucket `wildlifewatcher-dev-media`, reachable from the AWS dev API
- [ ] Demo account enabled on the dev backend (`/api/auth/demo-session` 200)
- [ ] After a backend-dev DB reseed: re-run `03-upload-exif` (seeds restore the
      fixture deployment UUIDs). The Realtime publication needs nothing: ww-backend's
      migration `20260711043000_lorawan_realtime_publication.sql` adds both LoRaWAN tables at
      every reset
- [ ] LoRaWAN end-to-end with real hardware: bench WW500 uplink → TTN →
      lorawan-ingest → Field page (the spec only covers DB → UI)
