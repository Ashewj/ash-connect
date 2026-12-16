param(
    [switch]$Stop,
    [string]$Ssid,
    [string]$Password
)
# Launcher do ash-connect (eleva e roda em segundo plano, log em state\service.out)
$root = Split-Path -Parent $PSScriptRoot
$py = 'C:\Python\Python314\python.exe'
$out = Join-Path $root 'state\service.out'
New-Item -ItemType Directory -Force -Path (Join-Path $root 'state') | Out-Null

function Is-Admin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    (New-Object Security.Principal.WindowsPrincipal($id)).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)
}

if (-not (Is-Admin)) {
    $argList = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$PSCommandPath`"")
    if ($Stop) { $argList += '-Stop' }
    if ($Ssid) { $argList += @('-Ssid', $Ssid) }
    if ($Password) { $argList += @('-Password', $Password) }
    Start-Process powershell.exe -Verb RunAs -ArgumentList $argList
    return
}

Set-Location $root
if ($Stop) {
    & $py -m ashconnect stop
    exit $LASTEXITCODE
}

$argsPy = @('-m', 'ashconnect', 'start')
if ($Ssid) { $argsPy += @('--ssid', $Ssid) }
if ($Password) { $argsPy += @('--password', $Password) }

"=== ash-connect $(Get-Date -Format o) ===" | Out-File $out -Encoding UTF8
& $py @argsPy *>> $out
exit $LASTEXITCODE
