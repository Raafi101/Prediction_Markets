param([int]$Port = 8787)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
if (-not (Test-Path -LiteralPath 'keys.txt')) { throw 'Place the recovered keys.txt in this folder first.' }
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    throw 'Install uv from https://docs.astral.sh/uv/getting-started/installation/ and run this file again.'
}
uv --system-certs sync --frozen
if ($LASTEXITCODE -ne 0) { throw 'Dependency setup failed.' }
& '.venv/Scripts/python.exe' -c 'from pathlib import Path; from engine.app import dashboard_token; dashboard_token(Path("data"))'
$deskToken = (Get-Content -LiteralPath 'data/dashboard.token' -Raw).Trim()
Set-Clipboard -Value $deskToken
Write-Host 'Dashboard token copied to your clipboard. Paste it into Configure connection.'
Write-Host "Dashboard: http://127.0.0.1:$Port"
Write-Host 'Paper mode. Entries start only when you press Start paper trading.'
& '.venv/Scripts/python.exe' scripts/launch_windows.py --port $Port
