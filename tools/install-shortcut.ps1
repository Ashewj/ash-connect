param(
    [switch]$Remove
)
# Instala (ou remove) o atalho "Ash Connect" na area de trabalho e a tarefa
# agendada que ele aciona. A tarefa roda com privilegios de Administrador no
# contexto do usuario logado, entao o atalho liga o hotspot com 1 clique e sem
# pedir UAC a cada clique. Precisa ser executado como Administrador.

$ErrorActionPreference = 'Stop'
$taskName = 'AshConnect Hotspot'
$desktop = [Environment]::GetFolderPath('Desktop')
$lnkPath = Join-Path $desktop 'Ash Connect.lnk'
$launcher = Join-Path $PSScriptRoot 'start-hotspot.ps1'

function Test-IsAdmin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    return ([Security.Principal.WindowsPrincipal]$id).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

if (-not (Test-IsAdmin)) {
    $argList = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$PSCommandPath`"")
    if ($Remove) { $argList += '-Remove' }
    Start-Process powershell.exe -Verb RunAs -ArgumentList $argList
    exit 0
}

if ($Remove) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
    if (Test-Path $lnkPath) { Remove-Item $lnkPath -Force }
    Write-Output "Removidos: tarefa '$taskName' e atalho '$lnkPath'"
    exit 0
}

if (-not (Test-Path $launcher)) {
    throw "Launcher nao encontrado: $launcher"
}

$action = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument ('-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}"' -f $launcher) `
    -WorkingDirectory (Split-Path -Parent $PSScriptRoot)
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
Register-ScheduledTask -TaskName $taskName -Action $action -Principal $principal -Settings $settings `
    -Description 'Liga o hotspot ash-connect (Python) em segundo plano com 1 clique.' -Force | Out-Null

$shell = New-Object -ComObject WScript.Shell
$lnk = $shell.CreateShortcut($lnkPath)
$lnk.TargetPath = Join-Path $env:SystemRoot 'System32\schtasks.exe'
$lnk.Arguments = '/run /tn "' + $taskName + '"'
$lnk.WorkingDirectory = Split-Path -Parent $PSScriptRoot
$lnk.WindowStyle = 7
$lnk.IconLocation = 'C:\Python\Python314\python.exe,0'
$lnk.Description = 'Liga o hotspot ash-connect e abre o painel'
$lnk.Save()

$t = Get-ScheduledTask -TaskName $taskName
Write-Output ("Tarefa : {0} (Principal={1}, RunLevel={2})" -f $t.TaskName, $t.Principal.UserId, $t.Principal.RunLevel)
Write-Output ("Atalho : {0}" -f $lnkPath)
Write-Output ("Alvo   : {0} {1}" -f $lnk.TargetPath, $lnk.Arguments)
