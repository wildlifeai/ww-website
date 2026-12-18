# Environment, Docker, file formats and cloud access

One `.env` at the root, both compose files, the line-ending and encoding rules that a
PowerShell redirect will quietly break, and working with AWS (`infra/aws/`, SSM parameters,
deploys) and the REANNZ cluster (`cluster/reannz/`).

## Line Endings: LF everywhere

**Every file in this repository uses LF (`\n`).** Never CRLF, in any file type, on any platform.

Rules:

* Write new files with LF
* Preserve LF when editing, do not let an editor or tool convert a file to CRLF
* `.gitattributes` enforces this (`* text=auto eol=lf`); do not add per-file overrides

Windows gotchas that silently rewrite a whole file to CRLF, avoid them:

* **PowerShell `Out-File` / `Set-Content` / `>`**, these write CRLF and, in Windows PowerShell 5.1,
  also mis-decode UTF-8 on the way in. Never round-trip a file through PowerShell to edit it. Use the
  editing tools, or `python`/`sed` if scripting.
* **`sed -i` on a CRLF working-tree file** strips the CR and rewrites the file as LF, correct here, but
  it shows as a whole-file diff if the blob was CRLF. Check `git diff --numstat` after any bulk edit: a
  content change of a few lines that reports hundreds of changed lines is a line-ending rewrite, not your
  edit.

In PowerShell, the execution policy blocks `npx` (its `npx.ps1`): run `npx.cmd` (for example
`npx.cmd supabase login`) rather than changing the policy.

Verify before committing:

```bash
# any CRLF file under a path?
grep -rlU $'\r' documentation/ || echo "all LF"

# did a bulk edit rewrite whole files?
git diff --numstat
```

Note that `core.autocrlf=true` on a dev machine makes the *working tree* CRLF regardless; the
`.gitattributes` rule is what keeps the committed blobs LF. Prefer `core.autocrlf=false` locally so what
you see is what is stored.

## Encoding: UTF-8, no BOM

Docs and source contain non-ASCII characters (te reo Māori macrons, arrows, emoji status markers).
Preserve them. Mojibake such as `â€"` or `Ã©` means a tool decoded UTF-8 as ANSI, revert the file and
redo the edit with a UTF-8-safe tool rather than hand-repairing it.

---

## Environment rules

Environment configuration is centralized.

Rules:

* Root `.env` is shared by frontend and backend
* Do not create `frontend/.env.local`
* Do not commit `.env`
* Do not commit credentials
* All backend environment variables must be defined in `backend/app/config.py`

The application should fail fast when required configuration is missing.

## AWS access

How the accounts are laid out and how a person signs in:
[cloud-infrastructure.md](../../../documentation/resources/cloud-infrastructure.md#aws).

* Use an Identity Center profile (`--profile ww-dev`, or `ww-prod`), never the root user, never
  access keys. `ww-prod` holds the live site: a `/ww/prod/` change or a function restart there
  reaches real users.
* `workflow_dispatch` and `workflow_run` see only workflows on `main`: a workflow added on `dev`
  cannot run until a release carries it.
* The maintainer signs in (`aws sso login --sso-session wildlife`). An agent may start the
  command in the maintainer's terminal, but the browser step, passwords and multi-factor
  codes are theirs.
* Read-only commands are fine. Creating, changing or deleting an AWS resource, an SSM
  parameter, an account, a quota or an Identity Center user needs the maintainer's yes first.
* This repository is public: account IDs, the access portal address and ARNs that carry an
  account ID stay out of it, and out of its Actions logs, which are public too: GitHub secrets
  (masked in logs, unlike variables) and `~/.aws/config` hold them.
* When the production database runs out of Disk IO (timeouts, sign-in 503s, failed backups),
  follow [database-disk-io.md](../../../documentation/resources/database-disk-io.md). Its first
  step in AWS, disabling the `ApiFunctionTick` schedule in `ww-prod`, is the maintainer's to take:
  it is under EventBridge **Scheduler**, not Rules. Do not add diagnostic queries to a struggling
  database.
* CI does not check `infra/aws/*.yaml`. After a change, run
  `sam validate --lint --template-file infra/aws/template.yaml --profile ww-dev --region ap-southeast-6`,
  and before adding a resource type, check Auckland offers it:
  `aws cloudformation describe-type --type RESOURCE --type-name <type> --profile ww-dev --region ap-southeast-6`.
  Function URLs (`AWS::Lambda::Url`) and `AWS::Budgets::Budget` are missing there.
* `deploy-aws.yml` deploys as the role `ww-gha-deploy` (`infra/aws/shared.yaml`), and
  CloudFormation acts with its rights, which it cannot widen itself. A new resource type in
  `template.yaml` needs its actions added to that role in `shared.yaml` first, deployed from a
  workstation, or the next `deploy-aws.yml` run fails. Every role it creates carries the permissions
  boundary `ww-<env>-function-boundary` from `shared.yaml` (#498), so an AWS action a function gains
  in `template.yaml` goes into that boundary first too, or the call is denied at run time. How to
  deploy `shared.yaml`, and its `EnforceBoundary` parameter: the deployment guide's
  [Changing `ww-shared`](../../../documentation/resources/deployment-guide.md#changing-ww-shared).
* A changed `/ww/<env>/` parameter reaches a function only at its next cold start
  (`app/aws_params.py`): restart both functions before testing it, with the configuration update in
  the deployment guide's
  [AWS and the REANNZ batch](../../../documentation/resources/deployment-guide.md#aws-and-the-reannz-batch),
  or a deploy.
  A variable the function already has wins, so a value `template.yaml` sets (its `Globals`
  environment, such as `WORKER_BACKEND` or `S3_BUCKET`, and each function's `WW_LAMBDA_ROLE`)
  overrides an SSM parameter of the same name: change the template instead.
* `/ww/dev/` is also every developer's `.env`: `scripts/fetch-env.sh` and `fetch-env.ps1` write it
  from there through `scripts/ssm_env.py`, and `scripts/parity_audit.py` compares `/ww/dev/` with
  `/ww/prod/`. Both name a variable after the parameter's last path segment, as
  `app/aws_params.py` does. Neither prints a value, and `fetch-env --names-only` reads none. A
  local-only setting goes in a developer's own `.env`, never in `/ww/dev/`. After the parameters
  come the script's `STACK_OUTPUTS`, read from the `ww-dev` stack's outputs with
  `cloudformation describe-stacks` (`RENDITIONS_BASE_URL`, its `RenditionsUrl`, so local renditions
  go to S3 as on cloud dev, #688); one it cannot read is left out with a warning, and the backend
  then writes no renditions. The `.env` ends with
  the script's `LOCAL_OVERRIDES` (local buffer, in-process jobs, the dev bucket as the archive,
  every flag that starts a model run `false`; a new such flag goes in `LOCAL_AI_OFF`, and a new
  pipeline step's flag fails a test until it does. A flag there is the local switch, so it stays
  when dev and production both have it on, as `FF_SPECIESNET_ENABLED` did in #563), so a local
  backend's uploads need
  `AWS_PROFILE` set in the shell that starts it. For a venv backend `.env` cannot set it, as
  pydantic-settings does not export to `os.environ`, where boto3 looks. The compose stack passes
  `S3_BUCKET`, `S3_REGION`, `RENDITIONS_BASE_URL` and `AWS_PROFILE` (from the shell or `.env`) and mounts `~/.aws`
  read-only at `/root/.aws`, so the container signs in with the host's cached `aws sso login`
  token and stores uploads like a venv backend; it cannot write a refreshed token, so an expired
  sign-in is renewed on the host. Either way it writes to cloud dev's database and bucket.
* Deploying from a workstation, including the Windows ECR login trap: the "Setting up step 1"
  table in the
  [migration report](../../../documentation/development%20reports/2026-10_aws-reannz-migration/README.md#setting-up-step-1-and-step-4-by-hand).

## REANNZ cluster access

What exists on the cluster and how Victor reaches it:
[cloud-infrastructure.md](../../../documentation/resources/cloud-infrastructure.md#reannz).

* An agent never logs in to the cluster: REANNZ's rules for AI agents (from 2026-11-01) allow
  supervised use only. Victor runs each command in OnDemand; the agent writes the commands and
  reads what he pastes back, or checks the results through the API and the database.
* The lease token and `HF_TOKEN` never pass through an agent. `ww_cache_models.sh` prompts for
  the Hugging Face token itself.
* `cluster/reannz/` scripts run from copies in the project's `bin/`: a change reaches the cluster
  only when Victor copies it there, so give him the copy command with the change.
* The check runs from Victor's `scrontab`, not `crontab`, which the login nodes refuse: one `#SCRON`
  entry per environment, each run a small job on a compute node, which may call `sbatch`. The Slurm
  controller keeps UTC, so 12:00 and 17:00 New Zealand daylight time are `0 4,23`; `squeue --me`
  lists each entry pending with reason `BeginTime`. The entry:
  [migration report](../../../documentation/development%20reports/2026-10_aws-reannz-migration/README.md#setting-up-step-1-and-step-4-by-hand).
* Moving the runs means changing `BATCH_CRON_UTC_TIMES` (the run times, which the website counts
  down to) and `BATCH_CRON_INTERVAL_MINUTES` (the longest gap) in `/ww/dev/` and `/ww/prod/`, and
  the stack's `QueueAlarmMinutes`, with them. A test that cannot wait submits
  `ww_infer.sl` directly.
