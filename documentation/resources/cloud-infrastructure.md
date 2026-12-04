# Cloud Infrastructure — Inventory & Maintenance

> **Status:** 🟢 Living — the authoritative map of every cloud resource the platform uses, what it's
> for, and how to keep it from drifting into sprawl. Pairs with [deployment-guide](deployment-guide.md)
> (*how to deploy*); this doc is *what exists and how to maintain it*. **Re-audit quarterly** (see the
> [review checklist](#periodic-review-checklist)). Last updated: **2026-12-05**.

> **AWS and REANNZ:** what exists there is in [AWS](#aws) and [REANNZ](#reannz) below. The dev site calls the AWS dev API since 2026-11-26, and the production site the AWS production API since 2026-11-29. Azure is production's rollback until step 8 ([Azure](#azure)). The move's status: [2026-10_aws-reannz-migration](../development%20reports/2026-10_aws-reannz-migration/README.md).

The platform spans six providers. Keep this list complete: an unlisted resource is either undocumented
or orphaned, and both are bugs.

| Provider | What it hosts |
|----------|---------------|
| **Azure** | Production's rollback until step 8, switched off ([Azure](#azure)) |
| **Supabase** | Postgres + RLS, Auth, Storage (renditions), the system of record — **two projects** (dev / prod) |
| **Cloudflare** | Frontend (Pages, builds of `main` and `dev` only), DNS for `wildlifewatcher.ai`, CDN |
| **Google Drive** | Originals uploaded before the move to AWS (`gdrive://`), read by every environment; new originals go to S3 ([Google Drive](#google-drive)) |
| **AWS** | Dev and production: the `ww-dev` stacks, which the dev site calls since 2026-11-26, and the `ww-prod` stacks, which the production site calls since 2026-11-29 ([AWS](#aws)) |
| **REANNZ** | GPU batches, dev's since 2026-11-26 and production's since 2026-11-29, under Wildlife Watcher's own project `wildlife04955`, approved 2026-11-30; before it, under Spyfish's `wildlife03546` ([REANNZ](#reannz)) |

---

## Azure

> **Production's rollback until
> [step 8](../development%20reports/2026-10_aws-reannz-migration/README.md#migration-steps), about
> 13 Dec 2026, which deletes it.** Production moved to [AWS](#aws) on 2026-11-29. Nothing builds or
> deploys to Azure any more ([#564](https://github.com/wildlifeai/ww-website/issues/564)): a rollback
> switches the deactivated revisions below back on with the images they hold, which still run the
> ARQ worker and its Redis queue. The steps are in the
> [production checklist](../development%20reports/2026-10_aws-reannz-migration/README.md#production-checklist-steps-5-and-6);
> before any of them, read
> [why Azure stays inactive while AWS production runs jobs](../../.agents/skills/references/backend.md#async-job-system).
> What to check before deleting `WW-AE` is in #564.

Everything is in one resource group, `WW-AE`, in Australia East:

| Resource | What it is |
|---|---|
| `ww-env` | The Container Apps environment of the three apps below, with the serverless T4 profile `gpu-t4` |
| `ww-backend` | The rollback API, deactivated since 2026-11-29, over the prod Supabase project |
| `ww-embedding-worker` | The rollback's GPU worker, deactivated since 2026-11-29, scaled by a KEDA rule on the prod `api_jobs` table, whose secret `pg-conn` holds the prod Supabase pooler password |
| `ww-redis` | The rollback's ARQ queue, deactivated since 2026-12-04 |
| `wwregistry` | The container registry holding the images those revisions run |
| `wwuploadsae` | Storage: the rollback's upload buffer `wildlife-watcher-uploads`, the old local-dev buffer `wildlife-watcher-uploads-dev`, and `camtrapdp-exports`, the rollback's CamtrapDP export ZIPs |
| `ww-kv-dev-ae` | Key Vault with the old shared dev `.env`; nothing reads it since [#466](https://github.com/wildlifeai/ww-website/issues/466) |
| `workspace-g5jt` | The Log Analytics workspace of `ww-env` |

How the worker was built: the archived
[runbook](../development%20reports/_archive/prod-worker-provisioning-runbook.md).

---

## AWS

> **Dev and production run here.** The accounts, sign-in and stacks exist for the move in
> [2026-10_aws-reannz-migration](../development%20reports/2026-10_aws-reannz-migration/README.md).
> The dev site (`dev.ww-website.pages.dev`) calls the `ww-dev` stack's `ApiUrl` output since
> 2026-11-26, and the production site (`wildlifewatcher.ai`, `www.wildlifewatcher.ai` and
> `ww-website.pages.dev`) the `ww-prod` stack's since 2026-11-29. [Azure](#azure) is production's
> rollback until step 8.

| Piece | Setting | Why |
|---|---|---|
| Organization | wildlife.ai's own, all features on | The wildlife.ai account left an outside organization on 2026-11-19, so it pays its own bills and receives its own credits |
| Management account (`Wildlife.ai`) | Billing, the organization and IAM Identity Center, no workloads | Organization policies cannot restrict the management account |
| `ww-dev` | Member account for the dev stack | A dev mistake cannot reach prod data, and closing the account removes everything in it |
| In `ww-dev` (2026-11-26) | Stack `ww-shared`: ECR repository `ww-backend`, deploy role `ww-gha-deploy`. Stack `ww-dev`: functions `ww-dev-api` and `ww-dev-cpu`, an HTTP API (its address is the stack's `ApiUrl` output), bucket `wildlifewatcher-dev-media`, queue `ww-dev-dlq`, the 15-minute tick, alarms to the maintainer. SSM under `/ww/dev/`: the three `SUPABASE_*` values, the `FF_*` flags the code reads that dev has on (`FF_SPECIESNET_ENABLED`, `FF_BIOCLIP_ENABLED`, `FF_PER_CROP_CLASSIFY_ENABLED`, `FF_LABEL_CHECKS_ENABLED`, `FF_GEMINI_PRESENCE_ENABLED`, `FF_INAT_ENABLED`, `FF_PUBLIC_API_ENABLED`; the rest were deleted on 2026-12-03 with their code, [#563](https://github.com/wildlifeai/ww-website/issues/563)), `WORKER_TOKEN_SHA256`, `GPU_IMAGE`, `DEMO_EMAIL`, `DEMO_PASSWORD`, `GENERAL_ORG_ID`, `GOOGLE_SERVICE_ACCOUNT_JSON`. Lambda concurrency quota 1,000 | Deployed from a workstation or with `deploy-aws.yml` ([deployment guide](deployment-guide.md#aws-deploy-awsyml)); `infra/aws/` holds both templates |
| `ww-prod` | Member account for production, created 2026-11-29 like `ww-dev`: Auckland on, the Lambda quota of 1,000 (approved the same day), stack `ww-shared` (`Env=prod`; its deploy role trusts the GitHub environment `staging`). Stack `ww-prod`, created 2026-11-29 from a workstation with the image `prod-c5f003c`, which the production site calls: functions `ww-prod-api` and `ww-prod-cpu`, an HTTP API whose `ApiUrl` is `https://6k42gdoatf.execute-api.ap-southeast-6.amazonaws.com`, bucket `wildlifewatcher-prod-media`, queue `ww-prod-dlq`, the 5-minute tick, alarms to the maintainer (`ww-prod-batch-queue-stuck` at `QueueAlarmMinutes` 1260). SSM under `/ww/prod/`: `FF_SPECIESNET_ENABLED`, the one flag left of those Azure production had on (the rest were deleted on 2026-12-03 with their code, [#563](https://github.com/wildlifeai/ww-website/issues/563)), `FF_PER_CROP_CLASSIFY_ENABLED` and `FF_INAT_ENABLED` with its own `INAT_TOKEN_KEY` (2026-12-04), `ALLOWED_ORIGINS` with the production site first, `GPU_IMAGE` (each `deploy-aws.yml` run writes it), `BATCH_MAX_WAIT_MINUTES` 0, `BATCH_CRON_INTERVAL_MINUTES` 1140, `BATCH_MAX_QUEUE_HOURS` 48, `EXPORT_LINK_SECRET`, `WORKER_TOKEN_SHA256`, and from Azure production by Victor's script the three `SUPABASE_*` values, `GOOGLE_SERVICE_ACCOUNT_JSON`, `DEMO_EMAIL`, `DEMO_PASSWORD`, `GENERAL_ORG_ID`. Off in production, on in dev: Gemini (held 2026-12-04, [deployment guide](deployment-guide.md#full-pipeline-config-checklist-per-subsystem)), BioCLIP, label checks and the public API; the GBF report is off in both | Deployed with `deploy-aws.yml` from `main` since run [46501760332](https://github.com/wildlifeai/ww-website/actions/runs/46501760332) on 2026-12-01 ([#468](https://github.com/wildlifeai/ww-website/issues/468)) |
| Region | Asia Pacific (New Zealand), `ap-southeast-6`, in every account | An opt-in region: a new account starts with it off ([Adding an account](#adding-an-aws-account)). It has no Lambda Function URLs and no CloudFormation budget resource (checked 2026-11-20), so the API sits behind an API Gateway HTTP API and the budget is set by hand |
| IAM Identity Center | Single-Region instance in Auckland, its own user directory | Multi-Region would copy users to US West (Oregon) and needs a KMS key |
| Permission set | `AdministratorAccess`, 8-hour sessions, assigned on `ww-dev` and `ww-prod` | |
| Deploy role `ww-gha-deploy` | In `ww-shared`, deployed with `Env=<env>`. Any job of this repository that runs in the account's GitHub environment (`dev`, or `staging` for `ww-prod`) can assume it; only `deploy-aws.yml` does. `staging` deploys only from `main` (a branch policy), `dev` from any branch, and neither has reviewer rules (2026-12-01). It pushes to `ww-backend`, writes `/ww/<env>/GPU_IMAGE`, and runs `sam deploy` on stack `ww-<env>`: functions, roles, log groups, queue, topic and alarms named `ww-<env>-*`, the settings of bucket `wildlifewatcher-<env>-media` but not its objects, the region's HTTP APIs and default-group schedules. It cannot change itself or `ww-shared`, delete the stack or the bucket, or touch any other SSM parameter | Least privilege, reviewed on 2026-11-26 against CloudTrail of the workstation deploys ([#468](https://github.com/wildlifeai/ww-website/issues/468)). `sam deploy` passes no service role, so CloudFormation acts with this role's rights: a new resource type in `template.yaml` needs its actions in `shared.yaml` first, and a change to `ww-shared` is deployed from a workstation |
| Buckets | `wildlifewatcher-dev-media`, `wildlifewatcher-prod-media` | Each environment's stack creates its own; both names were free on 2026-11-19 |

Account IDs and the access portal address are not written in this repository, which is public.
They are in the access portal and the Identity Center dashboard, and GitHub keeps the ones CI
needs as environment variables.

### Signing in to AWS

People sign in to the member accounts through IAM Identity Center, never with access keys.

1. An administrator creates your Identity Center user and assigns a permission set on each
   account you need. A user created through the API or the CLI gets no welcome email, so the
   administrator then uses **Reset password** on the user to email you a link.
2. Set your password, sign in to the access portal and register a multi-factor device.
3. Install AWS CLI 2.32 or later (on Windows, `winget install --id Amazon.AWSCLI -e`).
4. Add the session and one profile per account to `~/.aws/config`, with the portal address and
   the account ID from the access portal:

   ```ini
   [sso-session wildlife]
   sso_start_url = <AWS access portal URL>
   sso_region = ap-southeast-6
   sso_registration_scopes = sso:account:access

   [profile ww-dev]
   sso_session = wildlife
   sso_account_id = <ww-dev account ID>
   sso_role_name = AdministratorAccess
   region = ap-southeast-6

   [profile ww-prod]
   sso_session = wildlife
   sso_account_id = <ww-prod account ID>
   sso_role_name = AdministratorAccess
   region = ap-southeast-6
   ```

5. Sign in once per 8 hours, and name the profile on each command:

   ```bash
   aws sso login --sso-session wildlife
   aws sts get-caller-identity --profile ww-dev
   ```

In Windows PowerShell a quoted path to the CLI needs the call operator,
`& 'C:\Program Files\Amazon\AWSCLIV2\aws.exe' sso login --sso-session wildlife`; without `&` it
is a parse error. A shell started after the install finds `aws` on its PATH.

Root of the management account keeps its multi-factor device. Until a permission set is
assigned on the management account, its organization and billing tasks are done as root.
Member accounts have no root password; leave it that way.

GitHub Actions uses neither: `deploy-aws.yml` assumes the `ww-gha-deploy` role from
`infra/aws/shared.yaml` through GitHub's OIDC provider, one role per account
([what it can change](#aws)).

### Adding an AWS account

From the management account:

```bash
aws organizations create-account --email <an address no other AWS account uses> --account-name ww-prod
aws organizations describe-create-account-status --create-account-request-id <id from the line above>
aws account enable-region --account-id <new account ID> --region-name ap-southeast-6
```

Then request 1,000 concurrent Lambda executions for the new account in Service Quotas (quota
`L-B99A9384`): a new account can start at 10, the environment stack reserves 15, and AWS always
keeps 100 unreserved, so the stack cannot deploy until the increase lands; `ww-dev` started
at 10. The organization's budget already covers a new account; raise it if the new account
adds steady spend. Last, assign the permission set on the new account in Identity Center and
add a profile for it like `ww-dev`'s. `enable-region` for another account works because the
organization's trusted access for AWS Account Management is on (since 2026-11-19).

### How to keep AWS clean
- **Audit:** every resource in a member account belongs to a CloudFormation stack, `ww-shared` or
  `ww-<env>`; anything else is sprawl. The management account holds no workloads.
- **Cost:** one AWS Budget for the whole organization, `wildlife-ai-monthly` (all services,
  US$20 a month, an email at 80% of actual spend), set in the management account's console on
  2026-11-20. It is not in a stack: CloudFormation in `ap-southeast-6` has no budget resource,
  and a member account cannot create one. A per-account budget filters by Linked account, which
  the console lists only after a day of that account's cost data. Check Billing and Cost
  Management monthly.
- **Access:** every Identity Center user is someone who still needs access.

---

## REANNZ

> **Dev since 2026-11-26, production since 2026-11-29 (REANNZ approved production use that day).** The GPU half of the move in
> [2026-10_aws-reannz-migration](../development%20reports/2026-10_aws-reannz-migration/README.md):
> batches on the cluster that lease work from each AWS API. How to set it up is in that report.

| Piece | Setting | Why |
|---|---|---|
| Project | `wildlife04955`, Wildlife Watcher's own, approved 2026-11-30: a preliminary allocation of 1,000 RSUs on Mahuika from the Commercial pool, 2026-11-30 to 2027-02-28, with 200 GB of project storage and 2,048 GB of scratch | A preliminary allocation tests whether the workflow suits the cluster; a sizing allocation of two to five months can follow, then a full one of up to 12 months. More time or disk is a request to support. Until the move ([#469](https://github.com/wildlifeai/ww-website/issues/469)), dev's batches ran under Spyfish's `wildlife03546`, and production's from 2026-11-29, which REANNZ approved that day |
| Access | Victor's login, `victorav`, through OnDemand at https://ondemand.nesi.org.nz (Apps, then Mahuika Shell Access; Files to upload). SSH would be `login.hpc.nesi.org.nz` through the jump host `lander.hpc.nesi.org.nz` | REANNZ's rules for AI agents (from 2026-11-01): an agent never logs in on its own, so Victor runs every command |
| Layout | `/nesi/project/wildlife04955/ww/`: `bin` (the scripts in `cluster/reannz/`), `sif`, `models`, `slurm_logs`, `logs`. Job scratch and the Apptainer cache under `/nesi/nobackup/wildlife04955/ww/` | nobackup deletes files untouched for 90 days |
| Image | `ghcr.io/wildlifeai/ww-backend-gpu:tree-<12 hex>`, public, tagged by the git tree of `backend/` (`git rev-parse <commit>:backend`), with the layer cache under the tag `buildcache`. The organization allows public packages since 2026-11-21, and `ww-website` has Write on the package | The cluster pulls with no credential. A deploy that leaves `backend/` unchanged builds nothing and names the image the cluster has; a code change sends only the app layer, the cluster's cache holding the rest ([#624](https://github.com/wildlifeai/ww-website/issues/624)) |
| Credentials | Only the lease token, `~/.config/ww/<env>.token`, mode 600; the API keeps its SHA-256 | No database or AWS key reaches the cluster |

The cluster holds the cached weights (`hf` 7.3 GB, `kaggle` 0.5 GB), the SIFs `ww_pull.sl` keeps (the two
newest; each environment runs the image its `/ww/<env>/GPU_IMAGE` names, which every `deploy-aws.yml` run sets to the build of that commit's `backend/` and the next cron run pulls when it is new), and each environment's token and API
address (`~/.config/ww/dev.token` and `dev.api`, `prod.token` and `prod.api`). Since 2026-11-29 Victor's
scrontab has one entry per environment, `ww-dev-cron` and `ww-prod-cron`, each at 12:00 and 17:00 New
Zealand daylight time (`0 4,23` UTC); the login nodes allow no crontab ([setup](../development%20reports/2026-10_aws-reannz-migration/README.md#setting-up-step-1-and-step-4-by-hand)).
The first production GPU run, 2026-11-29: 42 photos, SpeciesNet and crops, about 0.3 s a photo in
ingest. The grouping (Wildlife Brain embed) that an AI run queues waited for the following run
until [#572](https://github.com/wildlifeai/ww-website/issues/572): the GPU job now asks again until it is
queued and runs it too, as long as it can still run before the job's deadline ([#629](https://github.com/wildlifeai/ww-website/issues/629), [contract](../development%20reports/2026-10_aws-reannz-migration/README.md#contracts)).

### How to keep REANNZ clean
- `ww_pull.sl` keeps the two newest SIFs and deletes older ones, and empties the Apptainer cache
  (`/nesi/nobackup/wildlife04955/ww/apptainer-cache`) when it passes its cap.
- Weights are cached once per model version with `ww_cache_models.sh`; re-run it after a model
  change and delete the old version's folder by hand.

---

## Supabase

**Two projects**, one per environment; never point one environment at the other's project:

| Project ref | Environment | Used by |
|-------------|-------------|---------|
| `qegeovogqxiouqbrxmnh` | **dev**, Mumbai (`ap-south-1`) | The AWS `ww-dev` stack (`/ww/dev/SUPABASE_*` in SSM), local dev (the shared `.env`) |
| `nuhwmubvygxyddkycmpa` | **prod / staging**, Sydney (`ap-southeast-2`) | The AWS `ww-prod` stack (`/ww/prod/SUPABASE_*` in SSM), and the [Azure](#azure) rollback until step 8 |

Regions read 2026-11-28: a timing measured against the dev database overstates production's.

Each holds Postgres (+ RLS, the access model), Auth (GoTrue), and Storage (public `media-renditions`
bucket). Schema is owned by [`ww-backend`](https://github.com/wildlifeai/ww-backend)
(`db:change` workflow). **Dev DB resets every deploy; staging/prod persists.** The chosen cloud vector
store is **pgvector in these projects** (see deployment-guide → Vector Store).

**Connection strings:** a tool that connects to Postgres directly uses the **shared Session pooler**
(`...pooler.supabase.com:5432`), which accepts IPv4 without the Pro add-on; the direct
`db.<ref>.supabase.co` host and the dedicated pooler are IPv6-only. The DB password is a secret,
never in chat.

---

## Cloudflare

- **Pages** project hosts the React frontend: `main` is production and `dev` the only preview
  branch (`dev.ww-website.pages.dev`; each build also gets `<id>.ww-website.pages.dev`). Branch
  control and what a build reports to GitHub: the deployment guide's
  [Preview Deployments](deployment-guide.md#preview-deployments).
- **Google Search Console**: `ww-website.pages.dev` and `dev.ww-website.pages.dev` are URL-prefix
  properties in Victor's Google account, verified by `frontend/public/google7ef0d6982d1e1c8c.html`
  (deleting the file loses the verification). Safe Browsing flagged both as deceptive on 2026-11-28,
  the custom domains not; its Security issues report is where a review is requested.
- **DNS** for `wildlifewatcher.ai`; CDN + anonymous web analytics.
- Maintenance: deploys are git-driven (Pages build on push); no servers to patch. The frontend's
  `VITE_API_BASE_URL` and the API's `ALLOWED_ORIGINS` must name each other: when an API moves, change both.

## Google Drive

Originals uploaded before the move to AWS (production's before 2026-11-29) stay in Drive as
`gdrive://` paths, and every environment reads them with one service account,
**`ww-drive-uploader@ww-drive-upload-photos.iam.gserviceaccount.com`** (GCP project
`ww-drive-upload-photos`), until the copy to S3 ([#465](https://github.com/wildlifeai/ww-website/issues/465)).
New originals go to S3, `originals/<project>/<deployment>/` in the bucket named by `S3_BUCKET`;
a backend without it archives nothing. No code on `dev` writes to Drive since
[#564](https://github.com/wildlifeai/ww-website/issues/564); the Azure rollback, which holds older
code, still would.

**Folder layout.** Each environment that wrote to Drive has its own subfolder of a shared `Data`
folder, with the project/deployment tree beneath it:

```
Data/          1jIWV3OjSEnBK4Z64syHd2ugoRuXdVrK5   ← shared parent; NOT an upload target
├── dev/       1-F6cQc5lpYOJNSPKRs7i79Gh539N5hUT   ← local dev before #564 (AWS dev archives to S3)
├── Production/ 1apf13KX075Fv4K0A2nbaTqOmCwZ9vJzr  ← production before 2026-11-29 (the Azure rollback)
└── (ad-hoc human folders — AE_photos_charles, temp_Tommy_WW_footage)
```

**Where the credential comes from, four different mechanisms, which is the usual source of
confusion:**

| Environment | Credential source |
|---|---|
| `ww-backend` (Azure rollback) | ACA secret **`google-sa-json`** on the container app, injected as a `secretref`. It does not touch Key Vault. |
| AWS | The SSM parameter `/ww/<env>/GOOGLE_SERVICE_ACCOUNT_JSON` (dev, and prod since 2026-11-29), used to read `gdrive://` originals. |
| Local dev | The **inline JSON** from `/ww/dev/GOOGLE_SERVICE_ACCOUNT_JSON`, on one line in the `.env` that `bash scripts/fetch-env.sh` writes. Nothing else to set. |
| Docker (dev compose) | `docker-compose.dev.yml` mounts a `service-account.json` at `/app/service-account.json`; the env var is a path in that case. |

`GOOGLE_SERVICE_ACCOUNT_JSON` accepts **either** inline JSON (starts with `{`) or a filesystem path
(`services/google_drive.py::_load_credentials`).

> Rotating the account means updating **three** places: the `google-sa-json` ACA secret on
> `ww-backend` and the SSM parameters `/ww/dev/` and `/ww/prod/GOOGLE_SERVICE_ACCOUNT_JSON`; each
> developer then reruns `fetch-env` with `--force`.

---

## Periodic review checklist

Run quarterly (or before a cost review):

- [ ] AWS Billing has no surprise line items.
- [ ] `python scripts/parity_audit.py` reports **no unexplained gaps** (see below).
- [ ] AWS: member accounts hold only the `ww-shared` and `ww-<env>` stacks, the management account
      holds no workloads, and every Identity Center user still needs access.

## Dev → prod parity audit

Three silent parity gaps reached production in two days (26 Jul 2026): a stale `media` RLS
predicate, missing `GOOGLE_DRIVE_*` config, and the missing Media Registry flag +
`media-renditions` bucket. Each one made a feature fail invisibly — green ticks over empty tables.

**[`scripts/parity_audit.py`](../../scripts/parity_audit.py)** diffs **storage buckets**, **auth
providers** and, via a printed SQL query whose JSON outputs you feed back with
`--sql-dev`/`--sql-prod`, **RLS policies, grants, function bodies (md5) and the realtime
publication**, and first the **settings**: the parameter names under `/ww/dev/` and `/ww/prod/`,
and with `--values` whether their values match, printing names only. It needs AWS CLI 2 signed in
with the `ww-dev` and `ww-prod` profiles ([Signing in to AWS](#signing-in-to-aws); `--dev-profile`
and `--prod-profile` name others) and reads production's Supabase URL and service key from
`/ww/prod/`; the dev side reads `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY` from the environment
or the repo-root `.env` (from `scripts/fetch-env.sh`). Exit code 1 on unexplained gaps.

Rules of use:

- **Run it before testing any feature on production**, after prod config changes, and as part of
  this checklist.
- Intentional differences go in the `EXPECTED_*` allowlists **in the script, with the reason**
  (e.g. the `analysis-images` bucket, legacy and prod-only). An allowlist entry is a documented
  decision, not a mute button.
- A gap means one of two actions: apply the config to prod, or add it to the allowlist with a
  reason. Leaving it in the report is the only wrong option.

## Naming conventions

- AWS: accounts `ww-<env>`; stacks `ww-shared` (one per account) and `ww-<env>`; functions `ww-<env>-api` and `ww-<env>-cpu`; bucket `wildlifewatcher-<env>-media`; SSM parameters under `/ww/<env>/`; deploy role `ww-gha-deploy`. `<env>` is `dev` or `prod`; the GitHub environment for `prod` is `staging`.
