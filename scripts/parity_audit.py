#!/usr/bin/env python3
"""Dev vs prod parity audit.

Three silent parity gaps reached production in two days (26 Jul 2026):
missing media RLS predicate, missing GOOGLE_DRIVE_* config, missing
Media Registry flag + media-renditions bucket. Each was invisible
until a user hit it. This script diffs the surfaces those gaps lived on:

  1. Settings: the parameters under /ww/dev/ and /ww/prod/ in SSM, by
     name, and with --values whether their values match (never printed)
  2. Supabase Storage buckets (name + public flag)
  3. Supabase Auth external providers (public settings endpoint)
  4. SQL surface (policies / grants / functions / realtime publication),
     printed as a query to run in both SQL editors; pass the saved JSON
     outputs back in with --sql-dev/--sql-prod to have them diffed.

Requirements: Python 3.9+, AWS CLI 2 signed in with the ww-dev and ww-prod
profiles (aws sso login --sso-session wildlife; cloud-infrastructure.md,
"Signing in to AWS"), and the dev project's SUPABASE_URL and
SUPABASE_SERVICE_ROLE_KEY in the environment or the repo-root .env (from
scripts/fetch-env.sh). Production's come from /ww/prod/. No third-party
packages; keys are used only in Authorization headers, never printed.

Usage:
  python scripts/parity_audit.py                 # sections 1-3 + SQL to run
  python scripts/parity_audit.py --values        # section 1 compares values too
  python scripts/parity_audit.py --sql-dev dev.json --sql-prod prod.json

Exit code 1 when unexplained gaps exist (CI-friendly).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from pathlib import Path

import ssm_env  # scripts/ssm_env.py, beside this file

# Intentional differences, with the reason they are fine. Anything NOT in
# these lists is reported as an unexplained gap. Keep reasons honest: an
# entry here is a documented decision, not a way to silence the report.
EXPECTED_BUCKET_DIFFS: dict[str, str] = {
    "analysis-images": "legacy prod-only bucket predating the renditions design",
}
# Settings in one environment's /ww/<env>/ only.
EXPECTED_PARAM_DIFFS: dict[str, str] = {
    **{
        name: "on in dev, off in production (cloud-infrastructure.md, ww-prod)"
        for name in ("FF_BIOCLIP_ENABLED", "FF_GEMINI_PRESENCE_ENABLED", "FF_LABEL_CHECKS_ENABLED", "FF_PUBLIC_API_ENABLED")
    },
    "GEMINI_API_KEY": "Gemini is held off in production since 2026-12-04 (deployment-guide.md, Gemini row)",
    "INAT_CLIENT_SECRET": "dev only: an OAuth app secret with no INAT_CLIENT_ID; it keys nothing while INAT_TOKEN_KEY is set",
}
# Settings in both whose values differ by design (compared with --values).
EXPECTED_VALUE_DIFFS: dict[str, str] = {
    "SUPABASE_URL": "each environment's own Supabase project",
    "SUPABASE_ANON_KEY": "each environment's own Supabase project",
    "SUPABASE_SERVICE_ROLE_KEY": "each environment's own Supabase project",
    "WORKER_TOKEN_SHA256": "each environment's own lease token",
    "EXPORT_LINK_SECRET": "each environment's own signing key",
    "GPU_IMAGE": "each deploy-aws.yml run writes its own environment's image, so dev runs ahead of production",
    "ALLOWED_ORIGINS": "each environment's own site",
    "DEMO_EMAIL": "each environment's own demo account (production's is not set up, demo-account.md)",
    "DEMO_PASSWORD": "each environment's own demo account (production's is not set up, demo-account.md)",
    "INAT_TOKEN_KEY": "one key per environment (deployment-guide.md, iNaturalist step 1)",
}


def http_json(url: str, key: str | None = None, method: str = "GET"):
    req = urllib.request.Request(url, method=method)
    if key:
        req.add_header("apikey", key)
        req.add_header("Authorization", f"Bearer {key}")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def prod_supabase(profile: str, region: str) -> tuple[str, str]:
    """Production's URL and service key, from /ww/prod/."""
    vals = ssm_env.read_some("prod", ["SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY"], profile, region)
    return vals["SUPABASE_URL"].rstrip("/"), vals["SUPABASE_SERVICE_ROLE_KEY"]


def dev_supabase() -> tuple[str, str]:
    """The dev project's URL and service key: the environment first, then the repo-root .env."""
    vals = dict(os.environ)
    env_file = Path(__file__).resolve().parent.parent / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            name, sep, value = line.partition("=")
            if sep and not line.lstrip().startswith("#"):
                vals.setdefault(name.strip(), value.strip().strip('"').strip("'"))
    url, key = vals.get("SUPABASE_URL", ""), vals.get("SUPABASE_SERVICE_ROLE_KEY", "")
    if not url or not key:
        sys.exit("set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY for the dev project, or fetch the dev .env")
    return url.rstrip("/"), key


def buckets(url: str, key: str) -> dict[str, bool]:
    return {b["name"]: bool(b.get("public")) for b in http_json(f"{url}/storage/v1/bucket", key)}


def auth_providers(url: str, key: str) -> dict[str, bool]:
    s = http_json(f"{url}/auth/v1/settings", key)
    return {k: bool(v) for k, v in (s.get("external") or {}).items() if v}


SQL_QUERY = """-- Run in BOTH SQL editors, save each result as JSON, then:
--   python scripts/parity_audit.py --sql-dev dev.json --sql-prod prod.json
select 'policy' as kind, tablename as name,
       policyname || ' [' || cmd || '] ' || coalesce(qual, '') as detail
  from pg_policies where schemaname = 'public'
union all
select 'grant', table_name, grantee || ':' || string_agg(privilege_type, ',' order by privilege_type)
  from information_schema.role_table_grants
 where table_schema = 'public' and grantee in ('authenticated', 'anon')
 group by table_name, grantee
union all
select 'function', p.proname,
       -- hash the STORED body with CR stripped, plus the clauses prosrc omits.
       -- pg_get_functiondef embeds prosrc verbatim, so CRLF-applied prod vs
       -- LF-applied dev reported 18 phantom drifts (26 Jul) for byte-identical
       -- functions; translate(...,chr(13),'') makes the hash ending-neutral.
       md5(translate(p.prosrc, chr(13), '')
           || '|' || p.prosecdef::text
           || '|' || coalesce(array_to_string(p.proconfig, ','), '')
           || '|' || pg_get_function_identity_arguments(p.oid))
  from pg_proc p join pg_namespace n on n.oid = p.pronamespace
 where n.nspname = 'public'
   and p.prokind = 'f'  -- aggregates (PostGIS) have no plain body
   and not exists (      -- extension-owned functions are vendor code, not app schema
     select 1 from pg_depend d where d.objid = p.oid and d.deptype = 'e')
union all
select 'realtime', schemaname || '.' || tablename, 'in supabase_realtime publication'
  from pg_publication_tables where pubname = 'supabase_realtime'
order by 1, 2, 3;"""


def load_sql_rows(path: str) -> set[tuple[str, str, str]]:
    rows = json.load(open(path, encoding="utf-8-sig"))
    return {(r["kind"], r["name"], (r.get("detail") or "").strip()) for r in rows}


def name_gaps(dev: set[str], prod: set[str]) -> tuple[list[str], list[str]]:
    """Settings in one environment only: (gaps, expected)."""
    gaps, expected = [], []
    for name in sorted(dev ^ prod):
        line = f"{name}: only in {'dev' if name in dev else 'prod'}"
        if name in EXPECTED_PARAM_DIFFS:
            expected.append(f"{line}, {EXPECTED_PARAM_DIFFS[name]}")
        else:
            gaps.append(line)
    return gaps, expected


def value_gaps(dev: dict[str, str], prod: dict[str, str]) -> tuple[list[str], list[str]]:
    """Settings in both whose values differ, by name only: (gaps, expected)."""
    gaps, expected = [], []
    for name in sorted(set(dev) & set(prod)):
        if dev[name] == prod[name]:
            continue
        line = f"{name}: values differ"
        if name in EXPECTED_VALUE_DIFFS:
            expected.append(f"{line}, {EXPECTED_VALUE_DIFFS[name]}")
        else:
            gaps.append(line)
    return gaps, expected


def report(title: str, gaps: list[str], expected: list[str]) -> int:
    print(f"\n== {title} ==")
    for line in expected:
        print(f"   (expected) {line}")
    if not gaps:
        print("   OK, no unexplained differences")
        return 0
    for line in gaps:
        print(f"   GAP {line}")
    return len(gaps)


def main(argv: list[str] | None = None) -> int:
    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":  # Windows consoles default to cp1252
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    ap = argparse.ArgumentParser()
    ap.add_argument("--dev-profile", default="ww-dev")
    ap.add_argument("--prod-profile", default="ww-prod")
    ap.add_argument("--region", default=ssm_env.REGION)
    ap.add_argument("--values", action="store_true", help="also compare the settings' values (decrypted, never printed)")
    ap.add_argument("--sql-dev")
    ap.add_argument("--sql-prod")
    args = ap.parse_args(argv)
    problems = 0

    # ── 1. Settings in SSM ──
    try:
        if args.values:
            dev_vals = ssm_env.read_all("dev", args.dev_profile, args.region)
            prod_vals = ssm_env.read_all("prod", args.prod_profile, args.region)
        else:
            dev_vals = ssm_env.list_names("dev", args.dev_profile, args.region)
            prod_vals = ssm_env.list_names("prod", args.prod_profile, args.region)
    except ValueError as exc:  # a parameter name no variable can carry; the message holds no value
        sys.exit(str(exc))
    if not dev_vals or not prod_vals:
        sys.exit(f"no parameters under {'/ww/dev/' if not dev_vals else '/ww/prod/'}: check --dev-profile and --prod-profile")
    gaps, expected = name_gaps(set(dev_vals), set(prod_vals))
    problems += report("Settings in SSM, /ww/dev/ against /ww/prod/, names", gaps, expected)
    if args.values:
        gaps, expected = value_gaps(dev_vals, prod_vals)
        problems += report("Settings in SSM, values (not printed)", gaps, expected)
    else:
        print("   values not compared: rerun with --values")

    dev_url, dev_key = dev_supabase()
    prod_url, prod_key = prod_supabase(args.prod_profile, args.region)
    if dev_url == prod_url:
        sys.exit("the dev SUPABASE_URL is the prod project's: check the environment and .env")

    # ── 2. Storage buckets ──
    db, pb = buckets(dev_url, dev_key), buckets(prod_url, prod_key)
    gaps, expected = [], []
    for name in sorted(set(db) | set(pb)):
        if (name in db) != (name in pb):
            side = "prod" if name in db else "dev"
            line = f"{name}: missing in {side}"
            (expected.append(f"{line}, {EXPECTED_BUCKET_DIFFS[name]}")
             if name in EXPECTED_BUCKET_DIFFS else gaps.append(line))
        elif db[name] != pb[name]:
            gaps.append(f"{name}: public flag differs (dev={db[name]} prod={pb[name]})")
    problems += report("Storage buckets", gaps, expected)

    # ── 3. Auth providers ──
    try:
        dp, pp = auth_providers(dev_url, dev_key), auth_providers(prod_url, prod_key)
        gaps = [f"{name}: enabled only in {'dev' if name in dp else 'prod'}"
                for name in sorted(set(dp) ^ set(pp))]
        problems += report("Auth external providers", gaps, [])
    except Exception as exc:  # settings endpoint shape varies across gotrue versions
        print(f"\n== Auth external providers ==\n   skipped ({exc})")

    # ── 4. SQL surface ──
    if args.sql_dev and args.sql_prod:
        dev_rows, prod_rows = load_sql_rows(args.sql_dev), load_sql_rows(args.sql_prod)
        gaps = []
        for kind, name, detail in sorted(dev_rows - prod_rows):
            gaps.append(f"{kind} {name}: only in dev: {detail[:110]}")
        for kind, name, detail in sorted(prod_rows - dev_rows):
            gaps.append(f"{kind} {name}: only in prod: {detail[:110]}")
        problems += report("SQL surface (policies/grants/functions/realtime)", gaps, [])
    else:
        print("\n== SQL surface ==\n   run this in BOTH SQL editors, then re-run with --sql-dev/--sql-prod:\n")
        print(SQL_QUERY)

    print(f"\n{'PARITY GAPS FOUND: ' + str(problems) if problems else 'No unexplained gaps.'}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
