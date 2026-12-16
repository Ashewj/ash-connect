param(
    [string]$Ssid = "internet-01",
    [string]$Passphrase = "12345678",
    [string]$BandMode = "speed",
    [string]$StateFile = "$env:TEMP\ashconnect_ap.state",
    [string]$StopFile = "$env:TEMP\ashconnect_ap.stop",
    [string]$LogPath = "$env:TEMP\ashconnect_ap.log"
)

# ash-connect AP host - Wi-Fi Direct legacy/autonomous GO.
# O publisher e o listener WinRT rodam no WfdHost.exe (processo dedicado, thread
# STA principal com bomba WinForms). Este script sobe o host, espera o adaptador
# virtual ficar Up, registra ap.state e coordenado a parada pelo StopFile.
$ErrorActionPreference = "Stop"

function Log($m) {
    $line = "[{0}] {1}" -f (Get-Date -Format "HH:mm:ss.fff"), $m
    Add-Content -Path $LogPath -Value $line -Encoding UTF8
}

# Compila ashconnect/WfdHost.cs -> WfdHost.exe se o binario nao existir/estiver velho.
function Ensure-WfdHostExe {
    $cs = Join-Path $PSScriptRoot "WfdHost.cs"
    $exe = Join-Path $PSScriptRoot "WfdHost.exe"
    if ((Test-Path $exe) -and ((Get-Item $exe).LastWriteTimeUtc -ge (Get-Item $cs).LastWriteTimeUtc)) {
        return $exe
    }
    Log "compilando WfdHost.exe"
    $csc = Join-Path $env:WINDIR "Microsoft.NET\Framework64\v4.0.30319\csc.exe"
    if (-not (Test-Path $csc)) { throw "csc.exe nao encontrado em $csc" }
    $facRoot = "C:\Program Files (x86)\Reference Assemblies\Microsoft\Framework\.NETFramework"
    $fac = Get-ChildItem $facRoot -Directory -ErrorAction SilentlyContinue |
        Sort-Object { try { [version]$_.Name } catch { [version]"0.0" } } -Descending |
        ForEach-Object { Join-Path $_.FullName "Facades" } |
        Where-Object { Test-Path (Join-Path $_ "System.Runtime.dll") } |
        Select-Object -First 1
    if (-not $fac) { throw "Facades .NET Framework nao encontradas em $facRoot" }
    $winmdRoot = "C:\Program Files (x86)\Windows Kits\10\UnionMetadata"
    $winmd = Get-ChildItem $winmdRoot -Directory -ErrorAction SilentlyContinue |
        Sort-Object { try { [version]$_.Name } catch { [version]"0.0" } } -Descending |
        ForEach-Object { Join-Path $_.FullName "Windows.winmd" } |
        Where-Object { Test-Path $_ } |
        Select-Object -First 1
    if (-not $winmd) { throw "Windows.winmd nao encontrado em $winmdRoot" }
    & $csc /nologo /target:exe "/out:$exe" "/r:$fac\System.Runtime.dll" `
        "/r:$fac\System.Runtime.InteropServices.WindowsRuntime.dll" `
        "/r:$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\System.Runtime.WindowsRuntime.dll" `
        "/r:$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\System.Windows.Forms.dll" `
        "/r:$winmd" $cs 2>&1 | ForEach-Object { Log ("csc: " + $_) }
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $exe)) {
        throw "falha compilando WfdHost.cs (exit=$LASTEXITCODE)"
    }
    return $exe
}

$stateDir = Split-Path -Parent $LogPath
$WfdLog = Join-Path $stateDir "wfd.log"
$WfdStatus = Join-Path $stateDir "wfd.status"

$wfdProc = $null
try {
    $wfdExe = Ensure-WfdHostExe
    Remove-Item $StopFile, $WfdStatus -ErrorAction SilentlyContinue
    Log "ap_host start ssid=$Ssid band=$BandMode"
    $argList = @(
        "`"$WfdLog`"", "`"$StopFile`"", "`"$WfdStatus`"",
        "`"$Ssid`"", "`"$Passphrase`"", "`"$BandMode`""
    )
    $wfdProc = Start-Process -FilePath $wfdExe -ArgumentList $argList -WindowStyle Hidden -PassThru
    Log ("wfd host iniciado pid=" + $wfdProc.Id)

    $startDeadline = (Get-Date).AddSeconds(10)
    $st = ""
    while ((Get-Date) -lt $startDeadline) {
        if (Test-Path $WfdStatus) {
            try { $st = (Get-Content -Path $WfdStatus -Raw -ErrorAction Stop).Trim() } catch { $st = "" }
        }
        if ($st -eq "Started" -or $st -eq "Aborted") { break }
        if ($wfdProc.HasExited) { break }
        Start-Sleep -Milliseconds 100
    }
    if ($st -ne "Started") {
        Log ("publisher falhou ao iniciar (status=" + $st + " exited=" + $wfdProc.HasExited + "); provavel radio ainda reiniciando")
        if (-not $wfdProc.HasExited) { try { $wfdProc.Kill() } catch { } }
        exit 2
    }
    Log ("publisher status=" + $st)

    # localiza o adaptador virtual que subiu
    $deadline = (Get-Date).AddSeconds(20)
    $adapter = $null
    while ((Get-Date) -lt $deadline) {
        if ($wfdProc.HasExited) { break }
        if (Test-Path $WfdStatus) {
            try { $st = (Get-Content -Path $WfdStatus -Raw -ErrorAction Stop).Trim() } catch { }
        }
        if ($st -eq "Aborted") {
            Log ("ERROR: publisher abortou (status=" + $st + ")")
            break
        }
        $adapter = Get-NetAdapter -IncludeHidden -ErrorAction SilentlyContinue |
            Where-Object { $_.InterfaceDescription -match 'Wi-Fi Direct Virtual Adapter' -and $_.Status -eq 'Up' } |
            Select-Object -First 1
        if ($adapter) { break }
        Start-Sleep -Milliseconds 500
    }
    if (-not $adapter) {
        Log "ERROR: adaptador virtual nao subiu"
        if (-not $wfdProc.HasExited) {
            try { Set-Content -Path $StopFile -Value 'stop' -Encoding ascii } catch { }
            Start-Sleep -Milliseconds 800
            if (-not $wfdProc.HasExited) { try { $wfdProc.Kill() } catch { } }
        }
        exit 2
    }

    $state = @{
        ssid       = $Ssid
        band_mode  = $BandMode
        ifindex    = $adapter.ifIndex
        name       = $adapter.Name
        mac        = $adapter.MacAddress
        guid       = "$($adapter.InterfaceGuid)"
        status     = "Started"
        started_at = (Get-Date).ToString("o")
        pid        = $wfdProc.Id
    } | ConvertTo-Json
    Set-Content -Path $StateFile -Value $state -Encoding UTF8
    Log ("READY ifindex=" + $adapter.ifIndex + " if=" + $adapter.Name + " mac=" + $adapter.MacAddress)

    while ($true) {
        Start-Sleep -Milliseconds 500
        if (Test-Path $StopFile) {
            Log "stop file detected"
            break
        }
        if ($wfdProc.HasExited) {
            Log ("wfd host terminou exit=" + $wfdProc.ExitCode)
            break
        }
        $st = "Started"
        if (Test-Path $WfdStatus) {
            try { $st = (Get-Content -Path $WfdStatus -Raw -ErrorAction Stop).Trim() } catch { }
        }
        if ($st -ne "Started") {
            Log ("status changed to " + $st)
        }
    }

    Log "parando publisher"
    if (-not $wfdProc.HasExited) {
        try { Set-Content -Path $StopFile -Value 'stop' -Encoding ascii } catch { }
        $deadline = (Get-Date).AddSeconds(6)
        while ((Get-Date) -lt $deadline -and -not $wfdProc.HasExited) { Start-Sleep -Milliseconds 150 }
        if (-not $wfdProc.HasExited) { try { $wfdProc.Kill() } catch { } }
    }
    Log "stopped"
    Remove-Item $StateFile, $WfdStatus -ErrorAction SilentlyContinue
    exit 0
} catch {
    Log ("ERROR: " + $_.Exception.Message)
    Log ($_.ScriptStackTrace)
    if ($wfdProc -and -not $wfdProc.HasExited) { try { $wfdProc.Kill() } catch { } }
    Remove-Item $StateFile, $WfdStatus -ErrorAction SilentlyContinue
    exit 1
}
