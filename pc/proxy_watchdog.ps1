# Lane-Proxy Watchdog — Prozess + HTTP + steckengebliebene Connections.
# Task: lane-proxy-watchdog (alle 5 min), ExecutionPolicy Bypass.
#
# Erkennt den Fall "Prozess lauscht, antwortet aber nicht" (INFERENCE_LOCK /
# tote Relays), nicht nur abgestürzte python.exe.

$ErrorActionPreference = 'Continue'
$Dir = 'C:\Users\johan\llm'
$Log = Join-Path $Dir 'proxy_watchdog.log'
$StateFile = Join-Path $Dir 'proxy_watchdog.state.json'
$ProxyLog = Join-Path $Dir 'lane_proxy.log'

# Kurze Probes: jeder Status (auch 502/503) = Proxy-Event-Loop lebt.
$ProbePorts = @(8083, 8087, 8089)
$HttpTimeoutSec = 10
# Nach so vielen Fehlschlägen hintereinander (x 5 min) -> Restart
$FailThreshold = 3
# Established-Connection älter als das -> Restart sofort
$StuckConnMinutes = 25
# Während Modell-Start keine Restarts
$LoadingGraceMinutes = 20

Write-Warning ('proxy_watchdog.ps1 ist stillgelegt. Lokale Lane-/Proxy-' +
    'Verwaltung gehört nicht mehr in dieses Repo; Inferenz läuft über ' +
    'ModelHub, Orchestrierung über prozess.tassekaffee.com.')
exit 0

function Write-WdLog([string]$msg) {
    $line = "$(Get-Date -Format s) $msg"
    Add-Content -Path $Log -Value $line -Encoding UTF8
}

function Get-State {
    if (Test-Path $StateFile) {
        try { return Get-Content $StateFile -Raw | ConvertFrom-Json } catch {}
    }
    return [pscustomobject]@{ consecutive_fail = 0; last_action = '' }
}

function Save-State($st) {
    ($st | ConvertTo-Json) | Set-Content -Path $StateFile -Encoding UTF8
}

function Get-ProxyProcess {
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -like '*lane_proxy.py*' }
}

function Test-LoadingInProgress {
    if (-not (Test-Path $ProxyLog)) { return $false }
    $tail = Get-Content $ProxyLog -Tail 80 -ErrorAction SilentlyContinue
    if (-not $tail) { return $false }
    $startLine = $null
    foreach ($line in $tail) {
        if ($line -match 'starting llama-server') { $startLine = $line }
        # Nur Abschluss des Starts löscht den Loading-Status — nicht
        # "WARN … NOT starting" (andere Lane / RAM), sonst False-Negatives.
        if ($line -match 'backend up|backend start TIMEOUT|exited early|start_failed') {
            $startLine = $null
        }
    }
    if (-not $startLine) { return $false }
    if ($startLine -match '^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})') {
        try {
            $ts = [datetime]::ParseExact($Matches[1], 'yyyy-MM-dd HH:mm:ss', $null)
            return ((Get-Date) - $ts).TotalMinutes -lt $LoadingGraceMinutes
        } catch { return $true }
    }
    return $true
}

function Test-ProxyHttp([int]$port) {
    # TCP+HTTP: jeder HTTP-Code zählt als lebendig (Proxy hat geantwortet).
    try {
        $r = curl.exe -m $HttpTimeoutSec -s -o NUL -w '%{http_code}' "http://127.0.0.1:$port/v1/models" 2>$null
        if ($r -and $r -ne '000' -and $r -match '^\d{3}$') { return $true }
    } catch {}
    return $false
}

function Get-StuckLaneConnections {
    $ports = 8081..8121
    $cutoff = (Get-Date).AddMinutes(-$StuckConnMinutes)
    Get-NetTCPConnection -State Established -ErrorAction SilentlyContinue |
        Where-Object {
            $ports -contains $_.LocalPort -and
            $_.LocalAddress -ne '127.0.0.1' -and
            $_.CreationTime -and $_.CreationTime -lt $cutoff
        }
}

function Restart-LaneProxy([string]$reason) {
    Write-WdLog "RESTART: $reason"
    $proxies = Get-ProxyProcess
    foreach ($p in $proxies) {
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
        Write-WdLog "stopped proxy pid=$($p.ProcessId)"
    }
    # Orphans: Proxy tracked sie nach Kill nicht mehr; On-Demand startet neu.
    Get-Process llama-server -ErrorAction SilentlyContinue |
        ForEach-Object {
            Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue
            Write-WdLog "stopped orphan llama-server pid=$($_.Id)"
        }
    Start-Sleep -Seconds 2
    try {
        Start-ScheduledTask -TaskName 'lane-proxy'
        Write-WdLog 'Start-ScheduledTask lane-proxy OK'
    } catch {
        Write-WdLog "Start-ScheduledTask failed: $($_.Exception.Message) — fallback start-proxy.cmd"
        Start-Process -FilePath 'C:\Users\johan\llm\start-proxy.cmd' -WorkingDirectory $Dir -WindowStyle Hidden
    }
}

# --- main ---
$st = Get-State
$proxy = Get-ProxyProcess

if (-not $proxy) {
    Write-WdLog 'lane-proxy process missing -> start'
    try { Start-ScheduledTask -TaskName 'lane-proxy' } catch {
        Start-Process -FilePath 'C:\Users\johan\llm\start-proxy.cmd' -WorkingDirectory $Dir -WindowStyle Hidden
    }
    $st.consecutive_fail = 0
    $st.last_action = 'start_missing'
    Save-State $st
    exit 0
}

if (Test-LoadingInProgress) {
    Write-WdLog 'model loading in progress — skip health fail'
    $st.consecutive_fail = 0
    $st.last_action = 'skip_loading'
    Save-State $st
    exit 0
}

$stuck = @(Get-StuckLaneConnections)
if ($stuck.Count -gt 0) {
    $sample = ($stuck | Select-Object -First 3 | ForEach-Object { "$($_.LocalPort)/age" }) -join ', '
    Restart-LaneProxy "stuck Established connections ($($stuck.Count)): $sample"
    $st.consecutive_fail = 0
    $st.last_action = 'restart_stuck_conn'
    Save-State $st
    exit 0
}

$alive = $false
foreach ($port in $ProbePorts) {
    if (Test-ProxyHttp $port) {
        $alive = $true
        break
    }
}

if ($alive) {
    if ($st.consecutive_fail -gt 0) {
        Write-WdLog "HTTP OK — reset fail counter (was $($st.consecutive_fail))"
    }
    $st.consecutive_fail = 0
    $st.last_action = 'ok'
    Save-State $st
    exit 0
}

$st.consecutive_fail = [int]$st.consecutive_fail + 1
Write-WdLog "HTTP dead on ports $($ProbePorts -join ',') — fail=$($st.consecutive_fail)/$FailThreshold"

if ($st.consecutive_fail -ge $FailThreshold) {
    Restart-LaneProxy "HTTP unreachable $FailThreshold consecutive checks"
    $st.consecutive_fail = 0
    $st.last_action = 'restart_http'
    Save-State $st
    exit 0
}

$st.last_action = 'http_fail'
Save-State $st
exit 0
