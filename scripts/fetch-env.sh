#!/usr/bin/env bash
# Write the repo-root .env from the dev settings in SSM Parameter Store (/ww/dev/, account ww-dev).
# Usage: bash scripts/fetch-env.sh [--names-only] [--force] [--profile ww-dev]
# Requires: Python 3.9+ and AWS CLI 2, signed in with: aws sso login --sso-session wildlife
# The work is in scripts/ssm_env.py, which fetch-env.ps1 runs too.
set -euo pipefail
script="$(dirname "$0")/ssm_env.py"
# python3 first; on Windows it can be the Microsoft Store stub, which fails the version check.
for py in python3 python; do
  if command -v "$py" >/dev/null 2>&1 && "$py" -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then
    exec "$py" "$script" "$@"
  fi
done
echo "Python 3.9 or later not found on PATH (a prerequisite, see readme.md)" >&2
exit 1
