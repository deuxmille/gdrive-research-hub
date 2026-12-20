<#
.SYNOPSIS
    Launch an isolated Chrome or Edge instance with CDP remote debugging enabled.
.DESCRIPTION
    Uses a dedicated --user-data-dir so existing daily browser sessions do not swallow the
    --remote-debugging-port flag. If the requested port (default 9222) is already bound by
    another listener without a valid CDP /json/version endpoint, automatically shifts upward
    to an available port (e.g., 9223).
#>

[CmdletBinding()]
param(
    [int]$Port = 9222,
    [string]$ProfileDir = $(if ($env:CDP_PROFILE_DIR) { $env:CDP_PROFILE_DIR } else { Join-Path $env:LOCALAPPDATA "grh-cdp-profile" }),
    [string]$StartUrl = "https://x.com/home",
    [ValidateSet("auto", "chrome", "edge")]
    [string]$Browser = "auto"
)

$ErrorActionPreference = "Stop"

function Test-CdpEndpoint {
    param([int]$TargetPort)
    try {
        $resp = Invoke-RestMethod -Uri "http://127.0.0.1:$TargetPort/json/version" -NoProxy -TimeoutSec 2
        if ($resp -and $resp.webSocketDebuggerUrl) {
            return $resp
        }
        return $null
    } catch {
        return $null
    }
}

function Test-PortInUse {
    param([int]$TargetPort)
    $listeners = Get-NetTCPConnection -LocalPort $TargetPort -State Listen -ErrorAction SilentlyContinue
    return ($null -ne $listeners -and @($listeners).Count -gt 0)
}

$requestedPort = $Port
$existing = Test-CdpEndpoint -TargetPort $Port
if ($null -ne $existing) {
    Write-Host "[grh] CDP already active on http://127.0.0.1:$Port" -ForegroundColor Green
    Write-Host "  Browser : $($existing.Browser)"
    Write-Host "  WS URL  : $($existing.webSocketDebuggerUrl)"
    Write-Host "  Env Tip : `$env:CDP_ENDPOINT = `"http://127.0.0.1:$Port`""
    exit 0
}

if (Test-PortInUse -TargetPort $Port) {
    Write-Host "[grh] Port $Port is occupied (without CDP /json/version); scanning $Port+1..$($Port+10)..." -ForegroundColor Yellow
    $chosenPort = $null
    for ($candidate = $Port + 1; $candidate -le ($Port + 10); $candidate++) {
        $reuse = Test-CdpEndpoint -TargetPort $candidate
        if ($null -ne $reuse) {
            Write-Host "[grh] Reusing active isolated CDP on http://127.0.0.1:$candidate" -ForegroundColor Green
            Write-Host "  Browser : $($reuse.Browser)"
            Write-Host "  WS URL  : $($reuse.webSocketDebuggerUrl)"
            Write-Host "  Env Tip : `$env:CDP_ENDPOINT = `"http://127.0.0.1:$candidate`""
            exit 0
        }
        if (-not (Test-PortInUse -TargetPort $candidate)) {
            $chosenPort = $candidate
            break
        }
    }
    if ($null -eq $chosenPort) {
        Write-Error "Ports $requestedPort..$($requestedPort + 10) are all occupied. Pass -Port with a free port."
        exit 1
    }
    $Port = $chosenPort
    Write-Host "[grh] Selected free port $Port (shifted from $requestedPort)." -ForegroundColor Cyan
}

$chromeCandidates = @(
    "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
    "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
    "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe"
)

$edgeCandidates = @(
    "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
    "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe",
    "$env:LOCALAPPDATA\Microsoft\Edge\Application\msedge.exe"
)

$candidates = switch ($Browser) {
    "chrome" { $chromeCandidates }
    "edge"   { $edgeCandidates }
    default  { $chromeCandidates + $edgeCandidates }
}

$browserExe = $candidates | Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -First 1
if (-not $browserExe) {
    Write-Error "Could not locate Chrome or Edge executable. Pass -Browser or install Chrome/Edge."
    exit 1
}

if (-not (Test-Path -LiteralPath $ProfileDir)) {
    New-Item -ItemType Directory -Path $ProfileDir -Force | Out-Null
}

$argsList = @(
    "--remote-debugging-port=$Port",
    "--user-data-dir=$ProfileDir",
    "--no-first-run",
    "--no-default-browser-check",
    $StartUrl
)

Write-Host "[grh] Launching browser with isolated CDP profile..." -ForegroundColor Cyan
Write-Host "  Executable : $browserExe"
Write-Host "  ProfileDir : $ProfileDir"
Write-Host "  Port       : $Port"

Start-Process -FilePath $browserExe -ArgumentList $argsList | Out-Null

$ready = $null
for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Milliseconds 500
    $ready = Test-CdpEndpoint -TargetPort $Port
    if ($null -ne $ready) {
        break
    }
}

if ($null -eq $ready) {
    Write-Error "Timed out waiting for CDP endpoint http://127.0.0.1:$Port/json/version"
    exit 1
}

Write-Host "[grh] CDP ready on http://127.0.0.1:$Port" -ForegroundColor Green
Write-Host "  Browser : $($ready.Browser)"
Write-Host "  WS URL  : $($ready.webSocketDebuggerUrl)"
Write-Host "  Env Tip : `$env:CDP_ENDPOINT = `"http://127.0.0.1:$Port`""
Write-Host "  Note    : On first run, sign in inside the opened browser window; session persists in ProfileDir."
