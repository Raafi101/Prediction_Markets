param(
    [ValidateRange(1, 65535)][int]$Port = 8787,
    [switch]$SetupOnly,
    [switch]$NoBrowser
)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
if (-not (Test-Path -LiteralPath 'keys.txt')) { throw 'Place the recovered keys.txt in this folder first.' }
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    throw 'Install uv from https://docs.astral.sh/uv/getting-started/installation/ and run this file again.'
}
if (-not $env:LOCALAPPDATA) { throw 'Windows LOCALAPPDATA is unavailable. Launch from your Windows user account.' }

# Never install Windows executables into the Linux/SSHFS project environment.
$runtimeDir = Join-Path $env:LOCALAPPDATA 'Prediction_Markets\windows'
$venvDir = Join-Path $runtimeDir '.venv'
$pythonExe = Join-Path $venvDir 'Scripts\python.exe'
$sourceDrive = (Get-Item -LiteralPath $PSScriptRoot).PSDrive
$networkSource = $PSScriptRoot.StartsWith('\\') -or [bool]$sourceDrive.DisplayRoot
# SQLite WAL must stay on local storage; preserve existing local-checkout data.
$dataDir = if ($networkSource) { Join-Path $runtimeDir 'data' } else { Join-Path $PSScriptRoot 'data' }
$previousEnvironment = $env:UV_PROJECT_ENVIRONMENT
try {
    $env:UV_PROJECT_ENVIRONMENT = $venvDir
    Write-Host "Windows dependencies: $venvDir"
    uv --system-certs sync --frozen --project $PSScriptRoot
    if ($LASTEXITCODE -ne 0) { throw "Dependency setup failed. Windows environment: $venvDir" }
    if (-not (Test-Path -LiteralPath $pythonExe)) { throw "Python was not installed at $pythonExe" }
    Write-Host "Windows data: $dataDir"
    if ($SetupOnly) { return }

    # Capture the token without printing it; this also honors PM_DASHBOARD_TOKEN.
    $deskToken = & $pythonExe -c 'import sys; from pathlib import Path; from engine.app import dashboard_token; print(dashboard_token(Path(sys.argv[1])))' $dataDir
    if ($LASTEXITCODE -ne 0) { throw 'Dashboard access token setup failed.' }
    try {
        Set-Clipboard -Value $deskToken.Trim()
        Write-Host 'Dashboard token copied to your clipboard. Paste it into Configure connection.'
    } catch {
        Write-Warning "Clipboard unavailable. Use PM_DASHBOARD_TOKEN if configured, otherwise $dataDir\dashboard.token."
    }
    Write-Host "Dashboard: http://127.0.0.1:$Port"
    Write-Host 'Paper mode. Use the dashboard to control simulated entries.'
    $launchArguments = @('scripts/launch_windows.py', '--port', "$Port", '--mode', 'paper', '--data-dir', $dataDir)
    if ($NoBrowser) { $launchArguments += '--no-browser' }
    & $pythonExe @launchArguments
    if ($LASTEXITCODE -ne 0) { throw "Engine exited with code $LASTEXITCODE." }
} finally {
    $env:UV_PROJECT_ENVIRONMENT = $previousEnvironment
}
