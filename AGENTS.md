# Agent guide, Wildlife Watcher website

The Wildlife Watcher web platform: a **React + Vite** SPA and a **FastAPI** backend over a
**shared Supabase** database, plus the AI pipeline that annotates camera-trap images
(SpeciesNet / BioCLIP / DINOv3) and the tooling that builds camera SD-card manifests.

**Before changing code, infrastructure or docs, read
[`.agents/skills/SKILL.md`](.agents/skills/SKILL.md)**: a map to the reference files that carry
the detail (the database and cross-repo boundaries, backend, frontend, environment and cloud
access, gotchas, documentation). This file holds the quickstart, the gates and the
non-negotiables, which the skill and the references do not repeat.

## Run it

Both services share **one `.env` at the repo root** (`frontend/vite.config.ts` loads `../`;
the backend reads `../.env` before `backend/.env`). Node 22+, Python 3.11+.

```bash
cd backend  && python -m venv venv && source venv/bin/activate   # Windows: venv\Scripts\activate
pip install -r requirements.txt && uvicorn app.main:app --reload --port 8000
cd frontend && npm install && npm run dev                        # :5173, API on :8000
```

Full-stack in Docker, **always pass both compose files**, or the Drive credential mount is
missing and uploads fail to authenticate:

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d
```

Setup detail, env reference and a verification checklist:
[`documentation/onboarding/00-GETTING-STARTED.md`](documentation/onboarding/00-GETTING-STARTED.md).

## Validate before committing

```bash
cd backend  && ruff check . && ruff format --check . && pyright && python -m pytest
cd frontend && npm run lint && npm test && npx tsc -b --noEmit && npm run build && npm run size
cd frontend && npx -y react-doctor@0.9.12 . --scope changed --base origin/dev --verbose --yes
node scripts/validate-docs.js
```

`tsc -b`, not `tsc`: the root `tsconfig.json` is references-only, so plain `tsc --noEmit`
checks nothing and exits 0 with errors present.

`python -m pytest`, not `pytest`, as `ci.yml` runs it: the `pytest` command leaves `backend/`
off the import path, so every test that imports `app` fails to collect.

React Doctor passes on its "No issues found" line; its score is not the gate. It scans only
files git tracks, so `git add` a new file first, or it passes here and fails on the pull request.

`pyright` (from `requirements-dev.txt`) type-checks the backend with the `[tool.pyright]`
settings in `backend/pyproject.toml` and must report no errors. It resolves imports from the Python on `PATH`, so activate the venv
first: dozens of unresolved imports (`structlog`, `supabase`) mean it is reading another
interpreter, and its count is wrong.

`react-doctor.yml` runs React Doctor on every pull request and fails one that introduces any
warning. `ci.yml` runs the other gates, the unit tests (`npm test`, vitest) inside the required
Frontend Lint (ESLint) check, and adds three that only run there: pytest
with a statement-coverage floor, builds of the backend's `lambda` (arm64, what AWS runs) and `api` (the
Azure rollback, until #564) Docker stages, each started and asked for `/docs`, and a check that `backend/openapi.json` matches the app (regenerate it with
`python scripts/export_openapi.py` in `backend/` when a route or a model changes). The coverage
floor and the `size-limit` budgets in `frontend/package.json` are ratchets set just under today's
figures: raising one is a deliberate change in the pull request that needs it. The comment above
each job in `ci.yml` says what it proves. `codeql.yml` scans JavaScript, TypeScript and Python on
pull requests, on pushes to dev and weekly; its findings are code scanning alerts in the Security
tab, and it is advisory, not a required check on dev (26 Nov 2026). `dependency-audit.yml` runs
`npm audit` on the frontend and `e2e/` and `pip-audit` on the backend, advisory on a pull request
that changes a lockfile or a requirements file and blocking on its Monday run; Dependabot opens
the grouped bump PRs. The lint toolchain and `size-limit` each come as one group, majors included,
because their packages peer-depend on each other's version and cannot install one at a time.
The backend's model packages come as a group of their own (`ml-models`): they are `==` pins, and
a bump needs a run on the labelled set before it merges (header of `backend/requirements-ml.txt`).
`commitlint.yml` checks every commit message in a pull request against Conventional Commits,
as the `frontend/.husky/commit-msg` hook does locally; the rules and what trips them are in
[`references/documentation.md`](.agents/skills/references/documentation.md#commit-messages).

The browser flows in `e2e/` run in CI against each Cloudflare Pages build of `dev`
(`.github/workflows/e2e.yml`, started by `e2e-preview.yml`; Cloudflare builds no pull request
branch), the smoke and demo also run against a whole stack started on
the runner from the pull request's own backend and frontend (`e2e-full-stack.yml`), and the
full suite, which writes to dev and cleans up after itself, runs nightly and after each
`deploy-aws.yml` run on dev; what they prove and how to read a failure is in
[`e2e/README.md`](e2e/README.md). They need a running site, so they are not part of the
local gates above.

Frontend `*.integration.test.ts` files skip under `npm test`. They run in CI
(`backend-integration.yml`) against a local stack built from ww-backend's `dev`, and
ww-backend runs them against its own schema PRs, so a red run can come from either side. To
run one locally, follow the instructions in its header. The backend has four such tests,
`backend/tests/test_api_keys_local_stack.py`, `backend/tests/test_public_api_local_stack.py`,
`backend/tests/test_soft_delete_local_stack.py` and `backend/tests/test_gbf_report_local_stack.py`:
they skip without `WW_TEST_API_URL` and `WW_TEST_SERVICE_ROLE_KEY` (the last two also need
`WW_TEST_ANON_KEY`) and CI does not run them, so run them by hand when API key, `/api/v1`,
deployment and project delete, or GBF report code changes.

## Non-negotiables

- **Ask the maintainer before committing or pushing** to any shared branch.
- **Check the agent layer before each commit.** Ask whether the change makes anything in this
  file, the skill or its reference files wrong, missing or redundant, then add, edit or delete
  in the same commit. The three questions are in
  [`.agents/skills/references/documentation.md`](.agents/skills/references/documentation.md).
- **No em dashes** in documents or anything else that gets pasted elsewhere. Commas, or a new
  sentence.
- **This repo does not own the database.** Schema, RLS policies **and** table GRANTs live in
  [`ww-backend`](https://github.com/wildlifeai/wildlife-watcher-backend) under
  `supabase/schemas/`. Never create or alter tables, columns or functions from here, and never
  edit `ww-backend` from website work: file an issue there with the exact change, then consume
  it once merged. No live database is changed by hand, not even to repair drift. Verify column
  names against that repo rather than guessing. How to ask for a change:
  [`references/database-and-cross-repo.md`](.agents/skills/references/database-and-cross-repo.md).
- **Backend layering is `routers → domain → services`.** No FastAPI or HTTP imports in
  `domain/`; no business logic in `routers/`.
- **The service-role key is backend-only.** Never expose it to frontend code, never commit
  secrets, never bypass the auth dependencies.
- **Gate unfinished work behind a feature flag** in `backend/app/config.py`, and set AI flags
  wherever the pipeline runs, or it silently no-ops: on AWS (dev and production) both functions
  read the same `/ww/<env>/` parameters in SSM; on Azure, production's rollback, the
  **ARQ worker** as well as the API.
- **Every file is LF, UTF-8, no BOM.** `.gitattributes` enforces it; PowerShell's
  `Out-File`/`Set-Content` will quietly rewrite a whole file to CRLF, so don't edit through them.
- **Update the docs with the change.** Route changes update the codebase guide; API changes
  update the API reference. Prefer editing an existing doc over adding a new one.
- **Docs are the record, GitHub issues are the tracker.** Substantive findings go in
  [`documentation/development reports/`](documentation/development%20reports/README.md); anything
  still open becomes an issue on the
  [project board](https://github.com/orgs/wildlifeai/projects/3).
- **Shared contracts are cross-repo.** EXIF fields, op-parameters, LoRaWAN payloads and
  `CONFIG.TXT` belong to the two firmware repos and `ww-backend`, which owns which is in
  [`references/database-and-cross-repo.md`](.agents/skills/references/database-and-cross-repo.md);
  the mobile app shares this database. Never change one unilaterally.

## Where things are

| | |
|---|---|
| Start here, in order | the six guides in [`documentation/onboarding/`](documentation/onboarding/), numbered 00 to 05 |
| Doc index, what's living vs frozen | [`documentation/README.md`](documentation/README.md) |
| Agent reference files, by task | [`.agents/skills/SKILL.md`](.agents/skills/SKILL.md) |
| UI design system | [`.agents/DESIGN.md`](.agents/DESIGN.md) |
| What actually exists in Azure, AWS, REANNZ, Supabase and Cloudflare, and signing in to AWS | [`documentation/resources/cloud-infrastructure.md`](documentation/resources/cloud-infrastructure.md) |
| API endpoints | [`documentation/resources/api-reference.md`](documentation/resources/api-reference.md) (authoritative: `/docs`) |
| Deploys, previews and the deploy pipeline | [`documentation/resources/deployment-guide.md`](documentation/resources/deployment-guide.md) |
| How the code got this way | [`documentation/development reports/`](documentation/development%20reports/README.md) |
| Frozen history, read for *why*, never as current behaviour | `documentation/development reports/_archive/` |
