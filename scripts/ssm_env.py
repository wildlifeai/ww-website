#!/usr/bin/env python3
"""The dev settings in SSM Parameter Store as the local .env, for fetch-env.sh and fetch-env.ps1.

Each parameter under /ww/<env>/ becomes the variable named after its last path segment, as the
functions load them at cold start (backend/app/aws_params.py): /ww/dev/SUPABASE_URL becomes
SUPABASE_URL. The .env adds STACK_OUTPUTS, read from the ww-dev stack's outputs, and
LOCAL_OVERRIDES below the fetched settings. The frontend needs no
VITE_* copies: frontend/vite.config.ts maps SUPABASE_URL and SUPABASE_ANON_KEY itself and defaults
the API to http://localhost:8000. parity_audit.py lists and reads the parameters through the
same helpers.

Requirements: Python 3.9+ and AWS CLI 2, signed in through IAM Identity Center
(aws sso login --sso-session wildlife; the profiles are in
documentation/resources/cloud-infrastructure.md, "Signing in to AWS"). No third-party packages.
Values go from the CLI's captured output into the .env only, never to the terminal. The profile
also needs cloudformation:DescribeStacks on the ww-dev stack; without it, or before the stack has
the output, the .env is written without that variable and the script says so.

Usage (usually through scripts/fetch-env.sh or scripts/fetch-env.ps1):
  python scripts/ssm_env.py --names-only   # the variables /ww/dev/ holds; reads no value
  python scripts/ssm_env.py [--force]      # write the repo-root .env, readable by you only
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any, Iterable, Optional, TypeVar

REGION = "ap-southeast-6"
ROOT_ENV = Path(__file__).resolve().parent.parent / ".env"
# What the API refuses to start without (Settings.require_supabase), and the browser's two.
REQUIRED = ("SUPABASE_URL", "SUPABASE_ANON_KEY", "SUPABASE_SERVICE_ROLE_KEY")
# Written by this script, never fetched, after the fetched settings and replacing any of the same
# name. Storage: the dev functions get these from infra/aws/template.yaml, with Lambda values. A
# backend on this machine buffers uploads in a local directory, runs its jobs in-process, and
# archives originals to the dev bucket (S3_BUCKET) as cloud dev does, so the rows it writes to the
# shared dev database point at photos every dev environment can read.
LOCAL_STORAGE: dict[str, str] = {
    "OBJECT_STORE_BACKEND": "local",
    "WORKER_BACKEND": "local",
    "S3_BUCKET": "wildlifewatcher-dev-media",
    "S3_REGION": REGION,
}
# AI off (Victor, 1 Dec 2026): every flag that starts a model run, whatever /ww/dev/ says, as
# in-process jobs would run it on this machine. The pipeline steps (jobs/definitions.py,
# build_pipeline_steps, which the CamtrapDP import's AI run reads too) and model training. A
# developer turns one on by hand to test it. The Brain has no flag (#563): its embed skips a
# process without the ML stack or HF_TOKEN (services/dinov3.py, unavailable_reason).
LOCAL_AI_OFF: dict[str, str] = {
    name: "false"
    for name in (
        "FF_GEMINI_PRESENCE_ENABLED",
        "FF_SPECIESNET_ENABLED",
        "FF_BIOCLIP_ENABLED",
        "FF_EVIDENCE_FUSION_ENABLED",
        "FF_MODEL_TRAINING_ENABLED",
    )
}
LOCAL_OVERRIDES: dict[str, str] = {**LOCAL_STORAGE, **LOCAL_AI_OFF}
# Read from the dev stack's outputs (infra/aws/template.yaml), which the functions get from the
# template, not from SSM: variable to output key. RENDITIONS_BASE_URL sends a local backend's
# thumbnails, previews and crops to renditions/ in S3_BUCKET, served by dev's CloudFront
# distribution, as cloud dev does (#688). Without it they go to Supabase Storage's media-renditions
# bucket, which ww-backend#428 removes.
STACK = "ww-dev"
STACK_OUTPUTS: dict[str, str] = {"RENDITIONS_BASE_URL": "RenditionsUrl"}

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# Written bare: python-dotenv (the backend) and dotenv (Vite, compose) read these back unchanged.
_BARE = re.compile(r"[A-Za-z0-9_./:@,+=%~-]*")

T = TypeVar("T")


def prefix(env: str) -> str:
    return f"/ww/{env}/"


class AwsCallFailed(Exception):
    """An optional AWS CLI call failed; the message is the CLI's first error line."""


def aws_json(args: list[str], profile: str, region: str, required: bool = True) -> Any:
    """Run the AWS CLI and parse its JSON. The output can hold secrets, so it is never printed.

    A failed call exits, naming the profile, or with ``required=False`` raises ``AwsCallFailed``.
    """
    exe = shutil.which("aws")
    if not exe:
        sys.exit("aws CLI not found on PATH: install AWS CLI 2 (cloud-infrastructure.md, Signing in to AWS)")
    res = subprocess.run(
        [exe, *args, "--profile", profile, "--region", region, "--output", "json", "--no-cli-pager"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
    )
    if res.returncode != 0:
        if not required:
            raise AwsCallFailed((res.stderr.strip().splitlines() or ["no error text"])[0][:200])
        sys.exit(
            f"aws {' '.join(args[:2])} failed for profile {profile}:\n{res.stderr.strip()[:400]}\n"
            "If the session expired: aws sso login --sso-session wildlife"
        )
    return json.loads(res.stdout or "null")


def env_name(parameter: str) -> str:
    """The variable a parameter becomes: its last path segment, as app/aws_params.py names it."""
    return parameter.rsplit("/", 1)[-1]


def by_env_name(pairs: Iterable[tuple[str, T]]) -> dict[str, T]:
    """Key ``(parameter, item)`` pairs by variable name. Raises, naming the parameters, for a
    name that is not a variable name or that two parameters would both set."""
    out: dict[str, T] = {}
    source: dict[str, str] = {}
    for parameter, item in pairs:
        name = env_name(parameter)
        if not _ENV_NAME.fullmatch(name):
            raise ValueError(f"{parameter}: {name!r} is not a variable name")
        if name in out:
            raise ValueError(f"{source[name]} and {parameter} would both set {name}")
        out[name], source[name] = item, parameter
    return out


def list_names(env: str, profile: str, region: str) -> dict[str, str]:
    """Variable name to parameter name under /ww/<env>/, without reading a value."""
    names = aws_json(
        ["ssm", "get-parameters-by-path", "--path", prefix(env), "--recursive", "--query", "Parameters[].Name"],
        profile,
        region,
    )
    return by_env_name((str(p), str(p)) for p in names or [])


def read_all(env: str, profile: str, region: str) -> dict[str, str]:
    """Variable name to decrypted value, for every parameter under /ww/<env>/."""
    rows = aws_json(
        ["ssm", "get-parameters-by-path", "--path", prefix(env), "--recursive", "--with-decryption", "--query", "Parameters[].[Name,Value]"],
        profile,
        region,
    )
    return by_env_name((str(p), str(v)) for p, v in rows or [])


def read_some(env: str, names: list[str], profile: str, region: str) -> dict[str, str]:
    """Variable name to decrypted value for the named parameters of /ww/<env>/; exits if one is missing."""
    res = aws_json(["ssm", "get-parameters", "--with-decryption", "--names", *[prefix(env) + n for n in names]], profile, region)
    found = {env_name(str(p["Name"])): str(p.get("Value", "")) for p in (res or {}).get("Parameters") or []}
    missing = [n for n in names if not found.get(n)]
    if missing:
        sys.exit(f"missing or empty in {prefix(env)} (profile {profile}): {', '.join(missing)}")
    return found


def read_stack_outputs(stack: str, profile: str, region: str) -> tuple[dict[str, str], dict[str, str]]:
    """``(values, missing)`` for STACK_OUTPUTS: variable to output value, and variable to why it
    was not read. Never exits: the .env is still written without a variable that is missing."""
    try:
        args = ["cloudformation", "describe-stacks", "--stack-name", stack, "--query", "Stacks[0].Outputs"]
        outputs = aws_json(args, profile, region, required=False)
    except AwsCallFailed as exc:
        return {}, {name: f"cloudformation describe-stacks {stack} failed: {exc}" for name in STACK_OUTPUTS}
    found = {str(o.get("OutputKey")): str(o.get("OutputValue") or "") for o in outputs or []}
    values = {name: found[key] for name, key in STACK_OUTPUTS.items() if found.get(key)}
    missing = {name: f"stack {stack} has no {key} output" for name, key in STACK_OUTPUTS.items() if name not in values}
    return values, missing


def dotenv_value(name: str, value: str) -> str:
    """``value`` written so python-dotenv and dotenv both read it back unchanged.

    Bare when it is plain, otherwise in single quotes, inside which neither parser unescapes or
    expands anything but python-dotenv's backslash-backslash, backslash-quote and ``${...}``.
    JSON over several lines (a service account key file) is written on one line. Raises, naming
    the variable and never the value, for anything a single line cannot carry.
    """
    if "\n" in value or "\r" in value:
        try:
            value = json.dumps(json.loads(value), separators=(",", ":"))
        except ValueError:
            raise ValueError(f"{name}: the value spans lines and is not JSON") from None
    if _BARE.fullmatch(value):
        return value
    if "'" in value or "\\\\" in value or "${" in value or value.endswith("\\"):
        raise ValueError(f"{name}: the value holds a quote, a double backslash, ${{ or a final backslash")
    return f"'{value}'"


def dotenv_text(values: dict[str, str], source: str, profile: str, stack: Optional[dict[str, str]] = None) -> str:
    """The .env file: a header, one sorted line per fetched variable, then the stack's outputs, then
    LOCAL_OVERRIDES. Each replaces a fetched variable of the same name, so each name has one line."""
    stack = stack or {}
    lines = [f"# Written from {source} by scripts/fetch-env on {date.today().isoformat()}; --force replaces this file"]
    lines += [f"{name}={dotenv_value(name, values[name])}" for name in sorted(values) if name not in LOCAL_OVERRIDES and name not in stack]
    if stack:
        lines += ["", f"# From the {STACK} stack's outputs, not SSM: renditions go to renditions/ in S3_BUCKET, as on cloud dev."]
        lines += [f"{name}={dotenv_value(name, value)}" for name, value in stack.items()]
    lines += [
        "",
        "# Local overrides, written by scripts/fetch-env, not fetched: uploads buffer in a local directory",
        f"# and archive to the dev bucket. Start the backend with AWS_PROFILE={profile} set in its shell.",
    ]
    lines += [f"{name}={value}" for name, value in LOCAL_STORAGE.items()]
    lines += ["# The AI is off here: set a flag to true by hand to test it; a --force rerun turns it off again."]
    lines += [f"{name}={value}" for name, value in LOCAL_AI_OFF.items()]
    return "\n".join(lines) + "\n"


def _owner_only(path: Path) -> str:
    """Make ``path`` readable by its owner only, where the OS allows; returns what was done."""
    if os.name != "nt":
        os.chmod(path, 0o600)
        return "mode 600"
    # chmod on Windows sets only the read-only bit: replace the inherited ACL with one entry for
    # the current user. System32 by full path, as Git Bash puts its own whoami first on PATH.
    sys32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    who = subprocess.run([str(sys32 / "whoami.exe"), "/user", "/fo", "csv", "/nh"], capture_output=True, text=True, errors="replace")
    sid = who.stdout.strip().rsplit(",", 1)[-1].strip('"')
    if who.returncode == 0 and sid.startswith("S-1-"):
        acl = subprocess.run([str(sys32 / "icacls.exe"), str(path), "/inheritance:r", "/grant:r", f"*{sid}:F"], capture_output=True, text=True)
        if acl.returncode == 0:
            return "readable by you only"
    return "permissions left as the folder sets them (whoami or icacls failed)"


def write_private(path: Path, text: str) -> str:
    """Write ``text`` as UTF-8 with LF endings, narrowing the permissions before it goes in."""
    path.touch(mode=0o600, exist_ok=True)
    how = _owner_only(path)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return how


def fetch_env(dest: Path, profile: str, region: str, names_only: bool = False, force: bool = False) -> int:
    source = f"{prefix('dev')} (profile {profile})"
    if names_only:
        names = list_names("dev", profile, region)
        if not names:
            sys.exit(f"no parameters under {source}: is the profile signed in to ww-dev?")
        print(f"{source}: {len(names)} variables, names only")
        for name in sorted(names):
            nested = names[name] != prefix("dev") + name
            print(f"  {name}" + (f"  (from {names[name]})" if nested else ""))
        return 0
    if dest.exists() and not force:
        sys.exit(f"{dest} already exists: rerun with --force (PowerShell: -Force) to replace it")
    values = read_all("dev", profile, region)
    if not values:
        sys.exit(f"no parameters under {source}: is the profile signed in to ww-dev?")
    stack, stack_missing = read_stack_outputs(STACK, profile, region)
    how = write_private(dest, dotenv_text(values, prefix("dev"), profile, stack))
    replaced = sorted(set(values) & set(LOCAL_OVERRIDES))
    from_stack = sorted(set(values) & set(stack))
    kept = len(values) - len(replaced) - len(from_stack)
    counts = f"{kept} variables from {source}, {len(stack)} from the {STACK} stack's outputs and {len(LOCAL_OVERRIDES)} local overrides"
    print(f"{dest} written: {counts}, {how}")
    for name in replaced:
        print(f"  {name}: /ww/dev/'s value replaced by the local override {name}={LOCAL_OVERRIDES[name]}")
    for name in from_stack:
        print(f"  {name}: /ww/dev/'s value replaced by the {STACK} stack's {STACK_OUTPUTS[name]}")
    for name, why in stack_missing.items():
        print(
            f"warning: {name} left out ({why}). A backend on this machine then writes thumbnails, previews and crops "
            "to Supabase Storage's media-renditions bucket, not S3; rerun with --force once the profile can read the stack",
            file=sys.stderr,
        )
    missing = [name for name in REQUIRED if not values.get(name)]
    if missing:
        print(f"warning: {source} has no {', '.join(missing)}, which the backend and the frontend need", file=sys.stderr)
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="fetch-env", description="Write the repo-root .env from the dev settings in SSM (/ww/dev/).")
    ap.add_argument("--profile", default="ww-dev", help="AWS CLI profile of the ww-dev account (default: ww-dev)")
    ap.add_argument("--region", default=REGION, help=f"default: {REGION}")
    ap.add_argument("--names-only", action="store_true", help="list the variables /ww/dev/ holds; read no value, write nothing")
    ap.add_argument("--force", action="store_true", help="replace an existing .env")
    args = ap.parse_args(argv)
    try:
        return fetch_env(ROOT_ENV, args.profile, args.region, names_only=args.names_only, force=args.force)
    except ValueError as exc:  # by_env_name and dotenv_value: the message names the parameter, never its value
        sys.exit(f"{exc}; nothing was written")


if __name__ == "__main__":
    sys.exit(main())
