param(
    [string]$Ssid = "internet-01",
    [string]$Passphrase = "12345678",
    [string]$LogPath = "$env:TEMP\ashconnect_ap.log"
)

# ash-connect: Access Point host via WinRT WiFiDirectAdvertisementPublisher (legacy/autonomous GO)
# Mirrors Connectify's OneAPNative.dll approach:
#   WiFiDirectAdvertisementPublisher -> Advertisement.IsAutonomousGroupOwnerEnabled = true
#   Advertisement.LegacySettings.{IsEnabled, Ssid, Passphrase} -> Start()
$ErrorActionPreference = "Stop"

function Log($m) {
    $line = "[{0}] {1}" -f (Get-Date -Format "HH:mm:ss.fff"), $m
    Add-Content -Path $LogPath -Value $line -Encoding UTF8
    Write-Host $line
}

try {
    Log "loading WinRT types"
    [Windows.Devices.WiFiDirect.WiFiDirectAdvertisementPublisher, Windows.Devices.WiFiDirect, ContentType = WindowsRuntime] | Out-Null
    [Windows.Devices.WiFiDirect.WiFiDirectAdvertisement, Windows.Devices.WiFiDirect, ContentType = WindowsRuntime] | Out-Null
    [Windows.Devices.WiFiDirect.WiFiDirectLegacySettings, Windows.Devices.WiFiDirect, ContentType = WindowsRuntime] | Out-Null
    [Windows.Security.Credentials.PasswordCredential, Windows.Security.Credentials, ContentType = WindowsRuntime] | Out-Null
    [Windows.Devices.WiFiDirect.WiFiDirectConnectionListener, Windows.Devices.WiFiDirect, ContentType = WindowsRuntime] | Out-Null

    $pub = New-Object Windows.Devices.WiFiDirect.WiFiDirectAdvertisementPublisher
    $adv = $pub.Advertisement
    Log ("publisher created, status=" + $pub.Status)

    $adv.IsAutonomousGroupOwnerEnabled = $true
    $legacy = $adv.LegacySettings
    $legacy.IsEnabled = $true
    $legacy.Ssid = $Ssid

    # SecureString sem depender do modulo Microsoft.PowerShell.Security
    $ss = New-Object System.Security.SecureString
    foreach ($ch in $Passphrase.ToCharArray()) { $ss.AppendChar($ch) }
    $ss.MakeReadOnly()

    $pc = New-Object Windows.Security.Credentials.PasswordCredential
    $pc.Password = $ss
    $legacy.Passphrase = $pc

    # (sem assinatura de eventos WinRT: o Windows PowerShell nao suporta; status e lido por polling)

    $pub.Start()
    Start-Sleep -Milliseconds 500
    Log ("STARTED status=" + $pub.Status + " ssid=" + $legacy.Ssid + " autonomous=" + $adv.IsAutonomousGroupOwnerEnabled)

    # keep alive
    while ($true) { Start-Sleep -Seconds 5 }

} catch {
    Log ("ERROR: " + $_.Exception.Message)
    Log ($_.ScriptStackTrace)
    exit 1
}
