param(
    [ValidateRange(1, 65535)][int]$Port = 8788,
    [string]$Server = $env:PM_SSH_SERVER,
    [string]$ProjectDir = $env:PM_SSH_PROJECT_DIR,
    [string]$IdentityFile = $env:PM_SSH_IDENTITY_FILE,
    [switch]$NoBrowser
)
$ErrorActionPreference = 'Stop'
# Restrict both values because SSH passes the token-file path to a remote shell.
if ($Server -cnotmatch '\A[a-zA-Z0-9_][a-zA-Z0-9_.-]*@[a-zA-Z0-9][a-zA-Z0-9.-]*\z' -or
    $ProjectDir -cnotmatch '\A/[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)*\z') {
    throw 'Set PM_SSH_SERVER to user@hostname and PM_SSH_PROJECT_DIR to the absolute Linux project path without spaces. See the README.'
}
if (-not $IdentityFile) {
    $IdentityFile = Join-Path $env:USERPROFILE '.ssh\prediction_markets_server_ed25519'
}
if (-not (Test-Path -LiteralPath $IdentityFile -PathType Leaf)) {
    throw 'Configure an SSH key for the Linux server and set PM_SSH_IDENTITY_FILE to its private key path on Windows.'
}
$sshCommand = Get-Command ssh.exe -ErrorAction SilentlyContinue
if (-not $sshCommand) { throw 'Install the Windows OpenSSH Client optional feature, then launch again.' }

# Test the exact loopback address used by the tunnel without touching another listener.
$listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $Port)
try {
    $listener.ExclusiveAddressUse = $true
    $listener.Start()
} catch {
    throw "Local port $Port is unavailable. Close the existing dashboard tunnel or run this launcher with -Port 8789."
} finally {
    $listener.Stop()
}

$sshArguments = @(
    '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes', '-i', $IdentityFile,
    '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=10',
    '-o', 'ServerAliveInterval=30', '-o', 'ServerAliveCountMax=3'
)
# Capture stdout privately; the token never appears in this window or command arguments.
$tokenLines = & $sshCommand.Source @sshArguments $Server "cat -- $ProjectDir/data/dashboard.token"
if ($LASTEXITCODE -ne 0) {
    throw 'Could not read the Linux dashboard token. Check server connectivity, the configured SSH key and trusted host key, and that the Linux service has started.'
}
$deskToken = ($tokenLines -join "`n").Trim()
if ($deskToken.Length -lt 32 -or $deskToken -match '\s') {
    throw 'The Linux dashboard token is missing or invalid. Check the Linux service before connecting.'
}
try {
    Set-Clipboard -Value $deskToken
    Write-Host 'Linux dashboard token copied to your clipboard. Paste it into Configure connection.'
} catch {
    Write-Warning 'Clipboard unavailable. Retrieve data/dashboard.token privately from the Linux project folder.'
} finally {
    $deskToken = $null
    $tokenLines = $null
}

$dashboardUrl = "http://127.0.0.1:$Port"
Write-Host "Linux dashboard: $dashboardUrl"
Write-Host 'Keep this window open. Press Ctrl+C to disconnect the tunnel.'
Write-Host 'Disconnecting the tunnel does not stop the Linux engine or change its trading controls.'
$browserJob = $null
try {
    if (-not $NoBrowser) {
        $browserJob = Start-Job -ArgumentList $dashboardUrl -ScriptBlock {
            param($url)
            for ($attempt = 0; $attempt -lt 120; $attempt++) {
                try {
                    $health = Invoke-RestMethod -Uri "$url/health" -TimeoutSec 2 -ErrorAction Stop
                    if ($health.service -eq 'eth-hourly') {
                        Start-Process $url -ErrorAction Stop
                        return
                    }
                } catch {
                    # The tunnel or service may still be starting; the URL is also printed above.
                }
                Start-Sleep -Milliseconds 250
            }
            Write-Warning 'The dashboard did not become ready automatically. Check the Linux service and open the printed address when it is ready.'
        }
    }
    # Foreground SSH keeps the tunnel tied to this window and Ctrl+C.
    & $sshCommand.Source @sshArguments '-o' 'ExitOnForwardFailure=yes' '-N' '-T' '-L' "127.0.0.1:${Port}:127.0.0.1:8787" $Server
    if ($LASTEXITCODE -ne 0) { throw "The Linux dashboard tunnel exited with code $LASTEXITCODE." }
} finally {
    if ($browserJob) {
        Stop-Job -Job $browserJob -ErrorAction SilentlyContinue
        Receive-Job -Job $browserJob -ErrorAction SilentlyContinue
        Remove-Job -Job $browserJob -Force -ErrorAction SilentlyContinue
    }
}
