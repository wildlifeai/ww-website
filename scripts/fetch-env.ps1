# Write the repo-root .env from the dev settings in SSM Parameter Store (/ww/dev/, account ww-dev).
# Usage: .\scripts\fetch-env.ps1 [-NamesOnly] [-Force] [-AwsProfile ww-dev]
# Requires: Python 3.9+ and AWS CLI 2, signed in with: aws sso login --sso-session wildlife
# The work is in scripts\ssm_env.py, which fetch-env.sh runs too. Windows PowerShell 5.1 compatible.
param([switch]$NamesOnly, [switch]$Force, [string]$AwsProfile = 'ww-dev')
$script = Join-Path $PSScriptRoot 'ssm_env.py'
$pyArgs = @('--profile', $AwsProfile)
if ($NamesOnly) { $pyArgs += '--names-only' }
if ($Force) { $pyArgs += '--force' }
$py = @('python', 'py') | Where-Object { Get-Command $_ -ErrorAction SilentlyContinue } | Select-Object -First 1
if (-not $py) {
    Write-Error 'Python 3.9 or later not found on PATH (a prerequisite, see readme.md)'
    exit 1
}
& $py $script @pyArgs
exit $LASTEXITCODE
