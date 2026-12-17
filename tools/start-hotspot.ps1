param(
    [switch]$NoOpen
)
# Acionado pelo atalho "Ash Connect" da area de trabalho (via Tarefa Agendada
# com privilegios de Administrador). Garante o hotspot no ar e abre o painel.
# - Se o servico ja estiver rodando, apenas abre o painel.
# - Se estiver parado, limpa estado antigo e sobe o Python em segundo plano
#   (com uma segunda tentativa caso a primeira falhe).

$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
$py = 'C:\Python\Python314\python.exe'
$stateDir = Join-Path $root 'state'
$logPath = Join-Path $stateDir 'launcher.log'
$outLog = Join-Path $stateDir 'service.out'
$errLog = Join-Path $stateDir 'service.err'
$apiUrl = 'http://127.0.0.1:8777/api/status'
$panelUrl = 'http://127.0.0.1:8777/'
$utf8 = New-Object System.Text.UTF8Encoding($false)

function Write-Log([string]$msg) {
    $line = "[{0}] {1}`r`n" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg
    try { [System.IO.File]::AppendAllText($logPath, $line, $utf8) } catch { }
}

function Test-IsAdmin {
    try {
        $id = [Security.Principal.WindowsIdentity]::GetCurrent()
        return ([Security.Principal.WindowsPrincipal]$id).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    } catch { return $false }
}

function Wait-ApiUp([int]$seconds) {
    $deadline = (Get-Date).AddSeconds($seconds)
    while ((Get-Date) -lt $deadline) {
        try {
            $st = Invoke-RestMethod -Uri $apiUrl -TimeoutSec 3
            if ($st -and $st.running) { return $st }
        } catch { }
        Start-Sleep -Seconds 1
    }
    return $null
}

function Stop-Orphans {
    foreach ($wd in @(Get-Process WfdHost -ErrorAction SilentlyContinue)) {
        Write-Log ("encerrando WfdHost orfao pid={0}" -f $wd.Id)
        & taskkill.exe /PID $wd.Id /F *> $null
    }
    foreach ($f in @('service.pid', 'service.stop', 'restart.pending', 'ap.state', 'wfd.status', 'wfd.stop')) {
        $fp = Join-Path $stateDir $f
        if (Test-Path $fp) {
            Remove-Item $fp -Force -ErrorAction SilentlyContinue
            Write-Log ("limpo state\{0}" -f $f)
        }
    }
    foreach ($conn in @(Get-NetTCPConnection -LocalPort 8777 -State Listen -ErrorAction SilentlyContinue)) {
        Write-Log ("porta 8777 ocupada por pid={0}; encerrando" -f $conn.OwningProcess)
        & taskkill.exe /PID $conn.OwningProcess /F *> $null
    }
}

function Start-Python {
    Stop-Orphans
    Remove-Item Env:\ASHCONNECT_HOME -ErrorAction SilentlyContinue
    Write-Log ("iniciando: {0} -m ashconnect start" -f $py)
    $p = Start-Process -FilePath $py -ArgumentList '-m', 'ashconnect', 'start' -WorkingDirectory $root `
        -WindowStyle Hidden -RedirectStandardOutput $outLog -RedirectStandardError $errLog -PassThru -ErrorAction Stop
    Write-Log ("python iniciado pid={0}" -f $p.Id)
    return $p
}

New-Item -ItemType Directory -Force -Path $stateDir | Out-Null
Write-Log ("atalho acionado (admin={0}, pid={1}, ps={2})" -f (Test-IsAdmin), $PID, $PSVersionTable.PSVersion)

try {
    $status = Wait-ApiUp 4
    if ($status) {
        Write-Log ("ja no ar: ssid={0} banda={1} canal={2} clientes={3}" -f $status.ssid, $status.band, $status.channel, $status.clients)
        if (-not $NoOpen) { Start-Process $panelUrl }
        exit 0
    }

    # Servico marcado como vivo mas API fora do ar: da um tempo antes de reiniciar.
    $pidFile = Join-Path $stateDir 'service.pid'
    $svcPid = 0
    if (Test-Path $pidFile) {
        [int]::TryParse((Get-Content $pidFile -Raw -ErrorAction SilentlyContinue).Trim(), [ref]$svcPid) | Out-Null
    }
    if ($svcPid -gt 0 -and (Get-Process -Id $svcPid -ErrorAction SilentlyContinue)) {
        Write-Log ("servico pid={0} vivo, aguardando API" -f $svcPid)
        $status = Wait-ApiUp 45
    }

    for ($attempt = 1; $attempt -le 2 -and -not $status; $attempt++) {
        Write-Log ("tentativa {0} de inicio" -f $attempt)
        $proc = Start-Python
        if ($proc) { $status = Wait-ApiUp 90 }
    }

    if ($status) {
        Write-Log ("no ar: ssid={0} banda={1} canal={2} gateway={3} started_at={4}" -f $status.ssid, $status.band, $status.channel, $status.gateway, $status.started_at)
        if (-not $NoOpen) { Start-Process $panelUrl }
        exit 0
    }

    Write-Log "FALHA: API nao respondeu como running=true"
    if (Test-Path $errLog) {
        $e = Get-Content $errLog -Raw -ErrorAction SilentlyContinue
        if ($e) { Write-Log ("stderr: " + $e.Trim()) }
    }
    if (Test-Path $outLog) {
        $t = Get-Content $outLog -Tail 15 -ErrorAction SilentlyContinue
        if ($t) { Write-Log ("stdout: " + ($t -join ' | ')) }
    }
    exit 1
}
catch {
    Write-Log ("ERRO: {0}: {1}" -f $_.Exception.GetType().FullName, $_.Exception.Message)
    Write-Log ("stack: " + $_.ScriptStackTrace)
    exit 1
}
