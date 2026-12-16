param(
    [string]$Ssid = "internet-01",
    [string]$Passphrase = "12345678",
    [string]$StateFile = "$env:TEMP\ashconnect_ap.state",
    [string]$StopFile = "$env:TEMP\ashconnect_ap.stop",
    [string]$LogPath = "$env:TEMP\ashconnect_ap.log"
)

# ash-connect AP host — WinRT WiFiDirectAdvertisementPublisher (legacy/autonomous GO)
# Equivalente ao OneAPNative.dll do Connectify:
#   Advertisement.IsAutonomousGroupOwnerEnabled = true
#   Advertisement.LegacySettings.{IsEnabled,Ssid,Passphrase} -> Publisher.Start()
$ErrorActionPreference = "Stop"

function Log($m) {
    $line = "[{0}] {1}" -f (Get-Date -Format "HH:mm:ss.fff"), $m
    Add-Content -Path $LogPath -Value $line -Encoding UTF8
}

# Compila ashconnect/WfdKeeper.cs se a DLL ainda nao existir/estiver desatualizada.
# A DLL guarda o WiFiDirectDevice criado no ConnectionRequested; sem isso o
# Windows desassocia clientes legados 120 s depois da associacao.
function Ensure-WfdKeeperDll {
    $cs = Join-Path $PSScriptRoot "WfdKeeper.cs"
    $dll = Join-Path $PSScriptRoot "WfdKeeper.dll"
    if ((Test-Path $dll) -and ((Get-Item $dll).LastWriteTimeUtc -ge (Get-Item $cs).LastWriteTimeUtc)) {
        return $dll
    }
    Log "compilando WfdKeeper.dll"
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
    # System.Windows.Forms.dll (bomba de mensagens da thread STA do keeper) ja vem
    # no csc.rsp padrao do csc.exe; referencia-la de novo gera CS1703 duplicado.
    & $csc /nologo /target:library "/out:$dll" "/r:$fac\System.Runtime.dll" `
        "/r:$fac\System.Runtime.InteropServices.WindowsRuntime.dll" `
        "/r:$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\System.Runtime.WindowsRuntime.dll" `
        "/r:$winmd" $cs 2>&1 | ForEach-Object { Log ("csc: " + $_) }
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $dll)) {
        throw "falha compilando WfdKeeper.cs (exit=$LASTEXITCODE)"
    }
    return $dll
}

$WfdLog = Join-Path (Split-Path -Parent $LogPath) "wfd.log"

Remove-Item $StopFile -ErrorAction SilentlyContinue
Log "ap_host start ssid=$Ssid"

try {
    [Windows.Devices.WiFiDirect.WiFiDirectAdvertisementPublisher, Windows.Devices.WiFiDirect, ContentType = WindowsRuntime] | Out-Null
    [Windows.Devices.WiFiDirect.WiFiDirectAdvertisement, Windows.Devices.WiFiDirect, ContentType = WindowsRuntime] | Out-Null
    [Windows.Devices.WiFiDirect.WiFiDirectLegacySettings, Windows.Devices.WiFiDirect, ContentType = WindowsRuntime] | Out-Null
    [Windows.Security.Credentials.PasswordCredential, Windows.Security.Credentials, ContentType = WindowsRuntime] | Out-Null

    $pub = New-Object Windows.Devices.WiFiDirect.WiFiDirectAdvertisementPublisher
    $adv = $pub.Advertisement
    $adv.IsAutonomousGroupOwnerEnabled = $true
    $legacy = $adv.LegacySettings
    $legacy.IsEnabled = $true
    $legacy.Ssid = $Ssid

    # PasswordCredential.Password e' System.String; SecureString virava a string
    # literal "System.Security.SecureString" (handshake WPA2 falhava com 0x48005).
    $pc = New-Object Windows.Security.Credentials.PasswordCredential
    $pc.Password = [string]$Passphrase
    $legacy.Passphrase = $pc
    if ($legacy.Passphrase.Password -ne [string]$Passphrase) {
        throw "passphrase nao foi aplicada corretamente"
    }
    Log ("passphrase aplicada (len=" + $Passphrase.Length + ")")

    $pub.Start()
    $startDeadline = (Get-Date).AddSeconds(8)
    while ((Get-Date) -lt $startDeadline -and "$($pub.Status)" -ne "Started") {
        Start-Sleep -Milliseconds 100
    }

    # Liga o listener no mesmo processo do publisher, como no sample oficial
    # WiFiDirectLegacyAP: ConnectionRequested -> WiFiDirectDevice.FromIdAsync.
    try {
        $wfdDll = Ensure-WfdKeeperDll
        Add-Type -Path $wfdDll
        [WfdKeeper]::Start($WfdLog)
        Log "wfd keeper iniciado (log=$WfdLog)"
    } catch {
        Log ("ERROR wfd keeper: " + $_.Exception.Message)
    }
    Start-Sleep -Milliseconds 500
    Log ("publisher status=" + $pub.Status)

    # localiza o adaptador virtual que subiu
    $deadline = (Get-Date).AddSeconds(20)
    $adapter = $null
    while ((Get-Date) -lt $deadline) {
        $adapter = Get-NetAdapter -IncludeHidden -ErrorAction SilentlyContinue |
            Where-Object { $_.InterfaceDescription -match 'Wi-Fi Direct Virtual Adapter' -and $_.Status -eq 'Up' } |
            Select-Object -First 1
        if ($adapter) { break }
        Start-Sleep -Milliseconds 500
    }
    if (-not $adapter) {
        Log "ERROR: adaptador virtual nao subiu"
        exit 2
    }

    $state = @{
        ssid       = $Ssid
        ifindex    = $adapter.ifIndex
        name       = $adapter.Name
        mac        = $adapter.MacAddress
        status     = "$($pub.Status)"
        started_at = (Get-Date).ToString("o")
        pid        = $PID
    } | ConvertTo-Json
    Set-Content -Path $StateFile -Value $state -Encoding UTF8
    Log ("READY ifindex=" + $adapter.ifIndex + " if=" + $adapter.Name + " mac=" + $adapter.MacAddress)

    while ($true) {
        Start-Sleep -Milliseconds 500
        if (Test-Path $StopFile) {
            Log "stop file detected"
            break
        }
        if ($pub.Status -ne 'Started') {
            Log ("status changed to " + $pub.Status)
        }
    }

    try {
        if ('WfdKeeper' -as [type]) { [WfdKeeper]::Shutdown() }
    } catch { Log ("aviso wfd shutdown: " + $_.Exception.Message) }
    Log "parando publisher"
    try { $pub.Stop() } catch { Log ("stop error: " + $_.Exception.Message) }
    Log "stopped"
    Remove-Item $StateFile -ErrorAction SilentlyContinue
    exit 0
} catch {
    Log ("ERROR: " + $_.Exception.Message)
    Log ($_.ScriptStackTrace)
    exit 1
}
