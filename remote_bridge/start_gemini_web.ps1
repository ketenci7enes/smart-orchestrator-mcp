[CmdletBinding()]
param(
    [ValidateSet("cloudflared", "none")]
    [string]$Tunnel = "cloudflared",
    [string]$PublicBaseUrl = "",
    [int]$ProxyPort = 8765,
    [int]$UpstreamPort = 8766
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$ServerScript = Join-Path $RepoRoot "server.py"
$ProxyScript = Join-Path $PSScriptRoot "oauth_proxy.py"

if (-not (Test-Path $PythonExe)) {
    throw "Virtual environment Python not found at: $PythonExe"
}
if (-not (Test-Path $ServerScript)) {
    throw "Upstream MCP server script not found at: $ServerScript"
}
if (-not (Test-Path $ProxyScript)) {
    throw "OAuth proxy script not found at: $ProxyScript"
}

$BridgeDir = Join-Path $env:USERPROFILE ".config"
$BridgeDir = Join-Path $BridgeDir "smart-orchestrator-bridge"
$OwnerCodePath = Join-Path $BridgeDir "owner_code"
$LogDir = Join-Path $BridgeDir "logs"
if (-not (Test-Path $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
}

$UpstreamOutLog = Join-Path $LogDir "upstream.stdout.log"
$UpstreamErrLog = Join-Path $LogDir "upstream.stderr.log"
$ProxyOutLog = Join-Path $LogDir "proxy.stdout.log"
$ProxyErrLog = Join-Path $LogDir "proxy.stderr.log"
$TunnelOutLog = Join-Path $LogDir "cloudflared.stdout.log"
$TunnelErrLog = Join-Path $LogDir "cloudflared.stderr.log"

$ChildProcesses = @()
$PrevProxyPort = $env:PROXY_PORT
$PrevUpstreamPort = $env:UPSTREAM_PORT
$PrevPublicBaseUrl = $env:PUBLIC_BASE_URL

function Find-Cloudflared {
    $cmd = Get-Command "cloudflared" -ErrorAction SilentlyContinue
    if ($null -ne $cmd -and -not [string]::IsNullOrWhiteSpace($cmd.Source)) {
        return $cmd.Source
    }
    $fallbackX86 = "C:\Program Files (x86)\cloudflared\cloudflared.exe"
    if (Test-Path $fallbackX86) {
        return $fallbackX86
    }
    $fallbackX64 = "C:\Program Files\cloudflared\cloudflared.exe"
    if (Test-Path $fallbackX64) {
        return $fallbackX64
    }
    return $null
}

try {
    Write-Host "Starting upstream HTTP MCP server on 127.0.0.1:$UpstreamPort ..." -ForegroundColor Cyan
    $UpstreamArgs = @(
        $ServerScript,
        "--mode", "http",
        "--host", "127.0.0.1",
        "--port", "$UpstreamPort"
    )
    $UpstreamProc = Start-Process -FilePath $PythonExe `
        -ArgumentList $UpstreamArgs `
        -WorkingDirectory $RepoRoot `
        -RedirectStandardOutput $UpstreamOutLog `
        -RedirectStandardError $UpstreamErrLog `
        -NoNewWindow `
        -PassThru
    $ChildProcesses += $UpstreamProc

    Start-Sleep -Seconds 2
    if ($UpstreamProc.HasExited) {
        $errTail = ""
        if (Test-Path $UpstreamErrLog) {
            $errTail = Get-Content -Path $UpstreamErrLog -Tail 20 -ErrorAction SilentlyContinue | Out-String
        }
        throw "Upstream server exited prematurely (code $($UpstreamProc.ExitCode)).`n$errTail"
    }

    $env:PROXY_PORT = "$ProxyPort"
    $env:UPSTREAM_PORT = "$UpstreamPort"
    if (-not [string]::IsNullOrWhiteSpace($PublicBaseUrl)) {
        $env:PUBLIC_BASE_URL = $PublicBaseUrl.TrimEnd("/")
    }
    else {
        Remove-Item -Path "Env:PUBLIC_BASE_URL" -ErrorAction SilentlyContinue
    }

    Write-Host "Starting OAuth proxy on 127.0.0.1:$ProxyPort -> 127.0.0.1:$UpstreamPort ..." -ForegroundColor Cyan
    $ProxyProc = Start-Process -FilePath $PythonExe `
        -ArgumentList @($ProxyScript) `
        -WorkingDirectory $RepoRoot `
        -RedirectStandardOutput $ProxyOutLog `
        -RedirectStandardError $ProxyErrLog `
        -NoNewWindow `
        -PassThru
    $ChildProcesses += $ProxyProc

    $OwnerCode = $null
    $OwnerDeadline = (Get-Date).AddSeconds(5)
    while ((Get-Date) -lt $OwnerDeadline) {
        if ($ProxyProc.HasExited) {
            $proxyErrTail = ""
            if (Test-Path $ProxyErrLog) {
                $proxyErrTail = Get-Content -Path $ProxyErrLog -Tail 20 -ErrorAction SilentlyContinue | Out-String
            }
            throw "OAuth proxy exited prematurely (code $($ProxyProc.ExitCode)).`n$proxyErrTail"
        }
        if (Test-Path $OwnerCodePath) {
            $rawCode = Get-Content -Path $OwnerCodePath -Raw -ErrorAction SilentlyContinue
            if (-not [string]::IsNullOrWhiteSpace($rawCode)) {
                $OwnerCode = $rawCode.Trim()
                break
            }
        }
        Start-Sleep -Milliseconds 250
    }

    Write-Host ""
    Write-Host "============================================================" -ForegroundColor Green
    if (-not [string]::IsNullOrWhiteSpace($OwnerCode)) {
        Write-Host "  OWNER CODE: $OwnerCode" -ForegroundColor Yellow
    }
    else {
        Write-Host "  OWNER CODE: (not yet created at $OwnerCodePath)" -ForegroundColor Red
    }
    Write-Host "============================================================" -ForegroundColor Green
    Write-Host ""

    $TunnelProc = $null

    if ($Tunnel -eq "cloudflared") {
        $CloudflaredExe = Find-Cloudflared
        if ($null -eq $CloudflaredExe) {
            throw "cloudflared not found in PATH or 'C:\Program Files (x86)\cloudflared\cloudflared.exe'. Install it (e.g. winget install Cloudflare.cloudflared) or run with -Tunnel none."
        }

        if (Test-Path $TunnelOutLog) { Remove-Item $TunnelOutLog -Force -ErrorAction SilentlyContinue }
        if (Test-Path $TunnelErrLog) { Remove-Item $TunnelErrLog -Force -ErrorAction SilentlyContinue }

        Write-Host "Starting Cloudflare Quick Tunnel for http://127.0.0.1:$ProxyPort ..." -ForegroundColor Cyan
        $TunnelArgs = @(
            "tunnel",
            "--url", "http://127.0.0.1:$ProxyPort"
        )
        $TunnelProc = Start-Process -FilePath $CloudflaredExe `
            -ArgumentList $TunnelArgs `
            -WorkingDirectory $RepoRoot `
            -RedirectStandardOutput $TunnelOutLog `
            -RedirectStandardError $TunnelErrLog `
            -NoNewWindow `
            -PassThru
        $ChildProcesses += $TunnelProc

        $TunnelBaseUrl = $null
        $TunnelDeadline = (Get-Date).AddSeconds(30)
        while ((Get-Date) -lt $TunnelDeadline) {
            if ($TunnelProc.HasExited) {
                $cfErrTail = ""
                if (Test-Path $TunnelErrLog) {
                    $cfErrTail = Get-Content -Path $TunnelErrLog -Tail 20 -ErrorAction SilentlyContinue | Out-String
                }
                throw "cloudflared exited prematurely (code $($TunnelProc.ExitCode)).`n$cfErrTail"
            }

            foreach ($logFile in @($TunnelErrLog, $TunnelOutLog)) {
                if (Test-Path $logFile) {
                    $content = Get-Content -Path $logFile -Raw -ErrorAction SilentlyContinue
                    if ($content -match "(https://[a-zA-Z0-9-]+\.trycloudflare\.com)") {
                        $TunnelBaseUrl = $Matches[1]
                        break
                    }
                }
            }
            if ($null -ne $TunnelBaseUrl) {
                break
            }
            Start-Sleep -Milliseconds 300
        }

        if ($null -ne $TunnelBaseUrl) {
            $McpUrl = "$TunnelBaseUrl/mcp"
            Write-Host "  PUBLIC MCP URL : $McpUrl" -ForegroundColor Green
            Write-Host "  LOCAL PROXY    : http://127.0.0.1:$ProxyPort" -ForegroundColor Gray
            Write-Host ""
            Write-Host "Connect '$McpUrl' in gemini.google.com and authorize with OWNER CODE above." -ForegroundColor White
        }
        else {
            Write-Warning "Timed out waiting for trycloudflare.com URL. Check log: $TunnelErrLog"
        }
    }
    else {
        Write-Host "  LOCAL PROXY URL : http://127.0.0.1:$ProxyPort" -ForegroundColor Green
        if (-not [string]::IsNullOrWhiteSpace($PublicBaseUrl)) {
            $NormalizedBase = $PublicBaseUrl.TrimEnd("/")
            Write-Host "  PUBLIC MCP URL  : $NormalizedBase/mcp" -ForegroundColor Green
        }
        else {
            Write-Host "  PUBLIC MCP URL  : Expose port $ProxyPort with Tailscale Funnel ('tailscale funnel $ProxyPort') or Cloudflare Named Tunnel, then use https://<your-host>/mcp" -ForegroundColor Yellow
        }
    }

    Write-Host ""
    Write-Host "Bridge is running. Logs: $LogDir" -ForegroundColor DarkGray
    Write-Host "Press Ctrl+C to stop all processes." -ForegroundColor Cyan

    while ($true) {
        if ($UpstreamProc.HasExited) {
            Write-Warning "Upstream MCP server exited unexpectedly (code $($UpstreamProc.ExitCode)). See $UpstreamErrLog"
            break
        }
        if ($ProxyProc.HasExited) {
            Write-Warning "OAuth proxy exited unexpectedly (code $($ProxyProc.ExitCode)). See $ProxyErrLog"
            break
        }
        if ($null -ne $TunnelProc -and $TunnelProc.HasExited) {
            Write-Warning "cloudflared exited unexpectedly (code $($TunnelProc.ExitCode)). See $TunnelErrLog"
            break
        }
        Start-Sleep -Seconds 1
    }
}
finally {
    Write-Host ""
    Write-Host "Stopping bridge processes..." -ForegroundColor Yellow

    foreach ($proc in $ChildProcesses) {
        if ($null -ne $proc) {
            try {
                if (-not $proc.HasExited) {
                    Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
                }
            }
            catch {
                # Process may already be terminated
            }
        }
    }

    if ($null -eq $PrevProxyPort) {
        Remove-Item -Path "Env:PROXY_PORT" -ErrorAction SilentlyContinue
    }
    else {
        $env:PROXY_PORT = $PrevProxyPort
    }

    if ($null -eq $PrevUpstreamPort) {
        Remove-Item -Path "Env:UPSTREAM_PORT" -ErrorAction SilentlyContinue
    }
    else {
        $env:UPSTREAM_PORT = $PrevUpstreamPort
    }

    if ($null -eq $PrevPublicBaseUrl) {
        Remove-Item -Path "Env:PUBLIC_BASE_URL" -ErrorAction SilentlyContinue
    }
    else {
        $env:PUBLIC_BASE_URL = $PrevPublicBaseUrl
    }

    Write-Host "Cleanup complete." -ForegroundColor Green
}
