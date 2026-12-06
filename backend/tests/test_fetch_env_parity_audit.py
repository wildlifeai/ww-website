# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""scripts/ssm_env.py and scripts/parity_audit.py (#466): the local .env and the audit from SSM.

The AWS CLI is stubbed: ``aws_json`` is replaced by a fake that answers as the CLI does from a
store of parameters per profile, and records the arguments. Secret values may reach the .env,
never the terminal.
"""

from __future__ import annotations

import importlib
import json
import os
import sys
from io import StringIO
from pathlib import Path
from unittest import mock

import pytest
from dotenv import dotenv_values

from app import aws_params

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def _import(name: str):
    sys.path.insert(0, str(SCRIPTS))
    try:
        return importlib.import_module(name)
    finally:
        sys.path.remove(str(SCRIPTS))


ssm_env = _import("ssm_env")
parity_audit = _import("parity_audit")  # imports ssm_env, the module patched below

SA_JSON = '{\n  "type": "service_account",\n  "private_key": "-----BEGIN KEY-----\\nMIIE\\n-----END KEY-----\\n"\n}\n'
DEV = {
    "/ww/dev/SUPABASE_URL": "https://dev-project.supabase.co/",
    "/ww/dev/SUPABASE_ANON_KEY": "eyJdev.anon-secret.sig",
    "/ww/dev/SUPABASE_SERVICE_ROLE_KEY": "eyJdev.service-secret.sig",
    "/ww/dev/DEMO_PASSWORD": "pa$s w#rd",
    "/ww/dev/GOOGLE_SERVICE_ACCOUNT_JSON": SA_JSON,
    "/ww/dev/FF_PUBLIC_API_ENABLED": "true",
    "/ww/dev/FF_BIOCLIP_ENABLED": "true",
    "/ww/dev/BATCH_CRON_INTERVAL_MINUTES": "240",
}
PROD = {
    "/ww/prod/SUPABASE_URL": "https://prod-project.supabase.co",
    "/ww/prod/SUPABASE_ANON_KEY": "eyJprod.anon-secret.sig",
    "/ww/prod/SUPABASE_SERVICE_ROLE_KEY": "eyJprod.service-secret.sig",
    "/ww/prod/DEMO_PASSWORD": "pa$s w#rd",
    "/ww/prod/GOOGLE_SERVICE_ACCOUNT_JSON": SA_JSON,
    "/ww/prod/FF_BIOCLIP_ENABLED": "true",
    "/ww/prod/BATCH_CRON_INTERVAL_MINUTES": "1140",
    "/ww/prod/ALLOWED_ORIGINS": "https://wildlifewatcher.ai",
}
SECRETS = ["dev-project", "service-secret", "anon-secret", "pa$s", "MIIE", "prod-project"]
CDN = "https://d111example.cloudfront.net"
DEV_STACK = {"ww-dev": [{"OutputKey": "BucketName", "OutputValue": "wildlifewatcher-dev-media"}, {"OutputKey": "RenditionsUrl", "OutputValue": CDN}]}


class FakeAws:
    """``ssm_env.aws_json`` as the CLI answers it, from one parameter store and one set of stack
    outputs per profile. A stack the profile cannot see fails as the CLI does."""

    def __init__(self, stores: dict[str, dict[str, str]], stacks: dict[str, dict[str, list]] | None = None):
        self.stores = stores
        self.stacks = stacks or {}
        self.calls: list[tuple[list[str], str]] = []

    def __call__(self, args: list[str], profile: str, region: str, required: bool = True):
        assert region == "ap-southeast-6"
        self.calls.append((args, profile))
        if args[:2] == ["cloudformation", "describe-stacks"]:
            assert not required and args[args.index("--query") + 1] == "Stacks[0].Outputs"
            stack = args[args.index("--stack-name") + 1]
            if stack not in self.stacks.get(profile, {}):
                raise ssm_env.AwsCallFailed(f"An error occurred (ValidationError): Stack with id {stack} does not exist")
            return self.stacks[profile][stack]
        store = self.stores.get(profile, {})
        if args[:2] == ["ssm", "get-parameters-by-path"]:
            path = args[args.index("--path") + 1]
            params = {n: v for n, v in store.items() if n.startswith(path)}
            query = args[args.index("--query") + 1]
            if query == "Parameters[].Name":
                assert "--with-decryption" not in args
                return list(params)
            assert "--with-decryption" in args and query == "Parameters[].[Name,Value]"
            return [[n, v] for n, v in params.items()]
        if args[:2] == ["ssm", "get-parameters"]:
            names = args[args.index("--names") + 1 :]
            return {
                "Parameters": [{"Name": n, "Value": store[n]} for n in names if n in store],
                "InvalidParameters": [n for n in names if n not in store],
            }
        raise AssertionError(f"unexpected aws call {args}")


@pytest.fixture
def aws(monkeypatch):
    fake = FakeAws({"ww-dev": DEV, "ww-prod": PROD}, {"ww-dev": DEV_STACK})
    monkeypatch.setattr(ssm_env, "aws_json", fake)
    return fake


def _no_secret_in(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text


# ── Names ────────────────────────────────────────────────────────────


def test_variable_names_match_the_functions_loader(monkeypatch):
    """The .env and the audit name each variable as app/aws_params.py does at cold start."""
    monkeypatch.setattr(aws_params, "_loaded", False)
    params = [{"Name": "/ww/dev/SUPABASE_URL", "Value": "u"}, {"Name": "/ww/dev/nested/WW466_NESTED", "Value": "n"}]
    client = mock.Mock()
    client.get_parameters_by_path.return_value = {"Parameters": params}
    with mock.patch.dict(os.environ, {"WW_SSM_PREFIX": "/ww/dev/"}, clear=True):
        aws_params.load_parameters_into_environ(client)
        loaded = {k: v for k, v in os.environ.items() if k != "WW_SSM_PREFIX"}
    assert ssm_env.by_env_name((p["Name"], p["Value"]) for p in params) == loaded


def test_a_name_two_parameters_share_or_no_variable_can_carry_is_refused():
    with pytest.raises(ValueError, match="/ww/dev/A and /ww/dev/x/A would both set A"):
        ssm_env.by_env_name([("/ww/dev/A", 1), ("/ww/dev/x/A", 2)])
    with pytest.raises(ValueError, match="not a variable name"):
        ssm_env.by_env_name([("/ww/dev/my-flag", 1)])


# ── The .env ─────────────────────────────────────────────────────────


def test_every_value_reads_back_unchanged_through_python_dotenv():
    values = {ssm_env.env_name(n): v for n, v in DEV.items()}
    text = ssm_env.dotenv_text(values, "/ww/dev/", "ww-dev")
    fetched = text.split("\n\n# Local overrides")[0]
    kept = {k: v for k, v in values.items() if k not in ssm_env.LOCAL_OVERRIDES}
    assert fetched.count("\n") == len(kept)  # the header and one line each: the JSON is on one line
    parsed = dotenv_values(stream=StringIO(text))
    for name, value in kept.items():
        if name == "GOOGLE_SERVICE_ACCOUNT_JSON":
            assert json.loads(parsed[name] or "") == json.loads(value)
        else:
            assert parsed[name] == value
    assert "SUPABASE_URL=https://dev-project.supabase.co/\n" in text  # plain values stay bare


@pytest.mark.parametrize("value", ["it's", "C:\\\\path", "a${HOME}b", "ends\\", "two\nlines"])
def test_a_value_no_line_can_carry_is_refused_without_showing_it(value):
    with pytest.raises(ValueError) as exc:
        ssm_env.dotenv_value("DEMO_PASSWORD", value)
    assert str(exc.value).startswith("DEMO_PASSWORD: ")
    assert value not in str(exc.value)


def test_names_only_reads_no_value_and_writes_nothing(aws, tmp_path, capsys):
    dest = tmp_path / ".env"
    assert ssm_env.fetch_env(dest, "ww-dev", "ap-southeast-6", names_only=True) == 0
    out = capsys.readouterr().out
    assert "/ww/dev/ (profile ww-dev): 8 variables, names only" in out
    assert "  GOOGLE_SERVICE_ACCOUNT_JSON\n" in out
    _no_secret_in(out)
    assert [a[:2] for a, _ in aws.calls] == [["ssm", "get-parameters-by-path"]]
    assert not dest.exists()


def test_fetch_writes_dev_settings_only_and_prints_no_value(aws, tmp_path, capsys):
    dest = tmp_path / ".env"
    assert ssm_env.fetch_env(dest, "ww-dev", "ap-southeast-6") == 0
    out, err = capsys.readouterr()
    assert (
        f"{dest} written: 7 variables from /ww/dev/ (profile ww-dev), 1 from the ww-dev stack's outputs "
        f"and {len(ssm_env.LOCAL_OVERRIDES)} local overrides"
    ) in out
    assert "  FF_BIOCLIP_ENABLED: /ww/dev/'s value replaced by the local override FF_BIOCLIP_ENABLED=false\n" in out
    _no_secret_in(out + err)
    assert "warning" not in err
    raw = dest.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf") and b"\r" not in raw
    parsed = dotenv_values(dest)
    assert parsed["SUPABASE_SERVICE_ROLE_KEY"] == "eyJdev.service-secret.sig"
    assert "ALLOWED_ORIGINS" not in parsed  # production's only
    assert (parsed["FF_BIOCLIP_ENABLED"], parsed["FF_PUBLIC_API_ENABLED"]) == ("false", "true")  # only the AI is turned off
    assert parsed["RENDITIONS_BASE_URL"] == CDN
    assert [(a[:2], profile) for a, profile in aws.calls] == [
        (["ssm", "get-parameters-by-path"], "ww-dev"),
        (["cloudformation", "describe-stacks"], "ww-dev"),
    ]
    if os.name == "posix":
        assert dest.stat().st_mode & 0o777 == 0o600


def test_fetch_keeps_an_existing_env_unless_forced(aws, tmp_path):
    dest = tmp_path / ".env"
    dest.write_text("LOCAL_ONLY=1\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="already exists"):
        ssm_env.fetch_env(dest, "ww-dev", "ap-southeast-6")
    assert aws.calls == [] and dest.read_text(encoding="utf-8") == "LOCAL_ONLY=1\n"
    ssm_env.fetch_env(dest, "ww-dev", "ap-southeast-6", force=True)
    assert "LOCAL_ONLY" not in dest.read_text(encoding="utf-8")


def test_fetch_writes_nothing_when_one_value_cannot_be_carried(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(ssm_env, "aws_json", FakeAws({"ww-dev": {**DEV, "/ww/dev/DEMO_EMAIL": "o'brien@x"}}))
    monkeypatch.setattr(ssm_env, "ROOT_ENV", tmp_path / ".env")
    with pytest.raises(SystemExit) as exc:
        ssm_env.main([])
    assert str(exc.value).startswith("DEMO_EMAIL: ") and "o'brien" not in str(exc.value)
    assert "nothing was written" in str(exc.value)
    assert not (tmp_path / ".env").exists()


def test_fetch_with_an_empty_path_says_which_profile(monkeypatch, tmp_path):
    monkeypatch.setattr(ssm_env, "aws_json", FakeAws({}))
    with pytest.raises(SystemExit, match=r"no parameters under /ww/dev/ \(profile ww-dev\)"):
        ssm_env.fetch_env(tmp_path / ".env", "ww-dev", "ap-southeast-6")


def test_local_overrides_follow_the_fetched_settings_and_win_over_one_of_the_same_name():
    values = {"SUPABASE_URL": "https://dev", "OBJECT_STORE_BACKEND": "s3", "FF_BIOCLIP_ENABLED": "true"}
    text = ssm_env.dotenv_text(values, "/ww/dev/", "my-dev")
    fetched, local = text.split("\n\n# Local overrides")
    assert "OBJECT_STORE_BACKEND" not in fetched and text.count("OBJECT_STORE_BACKEND=") == 1
    assert "FF_BIOCLIP_ENABLED" not in fetched and text.count("FF_BIOCLIP_ENABLED=") == 1
    assert "# The AI is off here: set a flag to true by hand to test it" in local
    assert "AWS_PROFILE=my-dev set in its shell" in local
    parsed = dotenv_values(stream=StringIO(text))
    assert {k: parsed[k] for k in ssm_env.LOCAL_OVERRIDES} == ssm_env.LOCAL_OVERRIDES
    assert parsed["OBJECT_STORE_BACKEND"] == "local" and parsed["FF_BIOCLIP_ENABLED"] == "false"
    assert not [k for k in parsed if k.startswith("VITE_")]  # vite.config.ts maps SUPABASE_* itself


def test_local_overrides_hold_nothing_only_lambda_sets():
    assert not {"WW_LAMBDA_ROLE", "WW_SSM_PREFIX", "CPU_FUNCTION_NAME", "WW_ENV"} & set(ssm_env.LOCAL_OVERRIDES)


def test_local_overrides_name_real_settings_and_every_pipeline_step_flag():
    """A renamed or removed setting, or a new pipeline step, shows here, not as AI running locally."""
    import inspect
    import re

    from app.config import Settings
    from app.jobs.definitions import build_pipeline_steps

    assert set(ssm_env.LOCAL_OVERRIDES) <= set(Settings.model_fields)
    step_flags = set(re.findall(r"settings\.(FF_\w+)", inspect.getsource(build_pipeline_steps)))
    assert step_flags <= set(ssm_env.LOCAL_AI_OFF)
    assert set(ssm_env.LOCAL_AI_OFF.values()) == {"false"}


def test_a_backend_reading_the_written_env_can_store_an_upload(aws, tmp_path, monkeypatch):
    """The real Settings, given the .env and nothing else, buffer locally, run jobs in-process
    and archive to the dev bucket: the upload route stores photos instead of server_disabled."""
    from app.config import Settings

    for name in [*ssm_env.LOCAL_OVERRIDES, *ssm_env.STACK_OUTPUTS]:
        monkeypatch.delenv(name, raising=False)
    dest = tmp_path / ".env"
    ssm_env.fetch_env(dest, "ww-dev", "ap-southeast-6")
    local = Settings(_env_file=dest)
    assert local.object_store_configured and local.archive_enabled and not local.gpu_offload_configured
    assert (local.OBJECT_STORE_BACKEND, local.WORKER_BACKEND) == ("local", "local")
    assert (local.S3_BUCKET, local.S3_REGION) == ("wildlifewatcher-dev-media", "ap-southeast-6")
    # Renditions go to renditions/ in that bucket, served by dev's distribution, not Supabase Storage (#688).
    assert local.RENDITIONS_BASE_URL == CDN
    assert not any(getattr(local, flag) for flag in ssm_env.LOCAL_AI_OFF)


def test_stack_outputs_follow_the_fetched_settings_and_precede_the_local_overrides():
    fetched = {"SUPABASE_URL": "https://dev", "RENDITIONS_BASE_URL": "https://old"}
    text = ssm_env.dotenv_text(fetched, "/ww/dev/", "ww-dev", {"RENDITIONS_BASE_URL": CDN})
    assert text.count("RENDITIONS_BASE_URL=") == 1
    assert text.index("SUPABASE_URL=") < text.index(f"RENDITIONS_BASE_URL={CDN}") < text.index("# Local overrides")
    assert "# From the ww-dev stack's outputs, not SSM" in text
    assert "From the ww-dev stack" not in ssm_env.dotenv_text({"SUPABASE_URL": "https://dev"}, "/ww/dev/", "ww-dev")


def test_the_stack_output_replaces_a_fetched_value_of_the_same_name(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(ssm_env, "aws_json", FakeAws({"ww-dev": {**DEV, "/ww/dev/RENDITIONS_BASE_URL": "https://old"}}, {"ww-dev": DEV_STACK}))
    ssm_env.fetch_env(tmp_path / ".env", "ww-dev", "ap-southeast-6")
    out = capsys.readouterr().out
    assert "  RENDITIONS_BASE_URL: /ww/dev/'s value replaced by the ww-dev stack's RenditionsUrl\n" in out
    assert "written: 7 variables from /ww/dev/ (profile ww-dev), 1 from the ww-dev stack's outputs" in out
    assert dotenv_values(tmp_path / ".env")["RENDITIONS_BASE_URL"] == CDN


@pytest.mark.parametrize(
    "stacks, why",
    [
        ({}, "cloudformation describe-stacks ww-dev failed: An error occurred (ValidationError)"),
        ({"ww-dev": {"ww-dev": DEV_STACK["ww-dev"][:1]}}, "stack ww-dev has no RenditionsUrl output"),
    ],
    ids=["stack unreadable", "no distribution yet"],
)
def test_without_the_stack_output_the_env_is_written_and_the_gap_named(monkeypatch, tmp_path, capsys, stacks, why):
    """A profile that cannot read the stack, or a stack before #688, still gets its .env: the
    backend then writes renditions to Supabase Storage, and the script says so."""
    monkeypatch.setattr(ssm_env, "aws_json", FakeAws({"ww-dev": DEV}, stacks))
    assert ssm_env.fetch_env(tmp_path / ".env", "ww-dev", "ap-southeast-6") == 0
    out, err = capsys.readouterr()
    assert "0 from the ww-dev stack's outputs" in out
    assert f"warning: RENDITIONS_BASE_URL left out ({why}" in err
    assert "Supabase Storage's media-renditions bucket" in err
    parsed = dotenv_values(tmp_path / ".env")
    assert "RENDITIONS_BASE_URL" not in parsed and parsed["S3_BUCKET"] == "wildlifewatcher-dev-media"


def test_fetch_warns_when_dev_lacks_a_supabase_setting(monkeypatch, tmp_path, capsys):
    dev = {k: v for k, v in DEV.items() if not k.endswith("SUPABASE_ANON_KEY")}
    monkeypatch.setattr(ssm_env, "aws_json", FakeAws({"ww-dev": dev}))
    ssm_env.fetch_env(tmp_path / ".env", "ww-dev", "ap-southeast-6")
    err = capsys.readouterr().err
    assert "warning: /ww/dev/ (profile ww-dev) has no SUPABASE_ANON_KEY" in err


# ── The parity audit ─────────────────────────────────────────────────


def test_name_gaps_report_one_sided_settings_and_honour_the_allowlist():
    gaps, expected = parity_audit.name_gaps({"A", "FF_PUBLIC_API_ENABLED"}, {"A", "ALLOWED_ORIGINS"})
    assert gaps == ["ALLOWED_ORIGINS: only in prod"]
    assert expected == ["FF_PUBLIC_API_ENABLED: only in dev, " + parity_audit.EXPECTED_PARAM_DIFFS["FF_PUBLIC_API_ENABLED"]]


def test_value_gaps_name_the_setting_and_never_the_values():
    dev = {"SUPABASE_URL": "https://dev", "BATCH_CRON_INTERVAL_MINUTES": "240", "SAME": "x", "DEV_ONLY": "1"}
    prod = {"SUPABASE_URL": "https://prod", "BATCH_CRON_INTERVAL_MINUTES": "1140", "SAME": "x"}
    gaps, expected = parity_audit.value_gaps(dev, prod)
    assert gaps == ["BATCH_CRON_INTERVAL_MINUTES: values differ"]
    assert expected == ["SUPABASE_URL: values differ, each environment's own Supabase project"]


def test_production_supabase_comes_from_ww_prod(aws):
    assert parity_audit.prod_supabase("ww-prod", "ap-southeast-6") == ("https://prod-project.supabase.co", "eyJprod.service-secret.sig")
    args, profile = aws.calls[-1]
    assert profile == "ww-prod" and "/ww/prod/SUPABASE_URL" in args and "/ww/prod/SUPABASE_SERVICE_ROLE_KEY" in args


def test_production_supabase_missing_is_named(monkeypatch):
    monkeypatch.setattr(ssm_env, "aws_json", FakeAws({"ww-prod": {"/ww/prod/SUPABASE_URL": "https://p"}}))
    with pytest.raises(SystemExit, match=r"missing or empty in /ww/prod/ \(profile ww-prod\): SUPABASE_SERVICE_ROLE_KEY"):
        parity_audit.prod_supabase("ww-prod", "ap-southeast-6")


@pytest.fixture
def no_supabase(monkeypatch):
    """The audit's Supabase checks, answered without a network: identical on both sides."""
    monkeypatch.setattr(parity_audit, "dev_supabase", lambda: ("https://dev-project.supabase.co", "k"))
    monkeypatch.setattr(parity_audit, "buckets", lambda url, key: {"media-renditions": False})
    monkeypatch.setattr(parity_audit, "auth_providers", lambda url, key: {"google": True})


def test_audit_compares_names_without_decrypting_them(aws, no_supabase, capsys):
    assert parity_audit.main([]) == 1
    out = capsys.readouterr().out
    assert "GAP ALLOWED_ORIGINS: only in prod" in out
    assert "(expected) FF_PUBLIC_API_ENABLED: only in dev" in out
    assert "values not compared: rerun with --values" in out
    _no_secret_in(out)
    by_path = [a for a, _ in aws.calls if a[1] == "get-parameters-by-path"]
    assert len(by_path) == 2 and all("--with-decryption" not in a for a in by_path)


def test_audit_with_values_names_the_differences_only(aws, no_supabase, capsys):
    assert parity_audit.main(["--values"]) == 1
    out = capsys.readouterr().out
    assert "GAP BATCH_CRON_INTERVAL_MINUTES: values differ" in out
    assert "(expected) SUPABASE_URL: values differ" in out
    assert "DEMO_PASSWORD" not in out and "GOOGLE_SERVICE_ACCOUNT_JSON" not in out  # equal on both sides
    _no_secret_in(out)
