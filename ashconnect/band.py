"""Seleção de faixa do hotspot (2,4 GHz para alcance/paredes x 5 GHz para velocidade).

O `WiFiDirectAdvertisementPublisher` não expõe banda/canal; quem escolhe é o
Windows + driver do adaptador físico. Para controlar a faixa de forma
determinística usamos as propriedades do driver Realtek (via NDIS/Registry):

  range (2,4 GHz — paredes/alcance):
    WifiProtocol_5g = 0              -> desabilita o rádio 5 GHz (força 2,4 GHz)
    PreferBand = 1                   -> 2.4G first
    WdiGOon5GHzBandSupported = 0     -> não anuncia Group Owner em 5 GHz
    BW40MHzFor2G = 0                 -> 20 MHz Only (menos interferência, mais alcance)
  speed (5 GHz — velocidade):
    WifiProtocol_5g = 58             -> 802.11a/n/ac/ax
    PreferBand = 2                   -> 5G first
    WdiGOon5GHzBandSupported = 1
    BW40MHzFor2G = 1                 -> Auto

No 2,4 GHz o driver escolhe um dos canais 1/6/11; no 5 GHz usa canais altos
(observado: canal 36). A banda/canal real do AP é lida da interface virtual
Wi-Fi Direct via wlanapi após o publisher subir.
"""
from __future__ import annotations

import ctypes
import json
import logging
import pathlib
import subprocess
import sys
import uuid

log = logging.getLogger("ashconnect.band")

BAND_MODES = ("range", "speed")
DEFAULT_BAND_MODE = "speed"

BAND_OPTIONS = {
    "range": {
        "value": "range",
        "label": "2,4 GHz — mais alcance e paredes",
        "detail": "20 MHz, canais 1/6/11; atravessa melhor paredes, menor velocidade",
        "band": "2.4 GHz",
    },
    "speed": {
        "value": "speed",
        "label": "5 GHz — mais velocidade",
        "detail": "canais altos (ex.: 36); mais rápido, menor alcance e pior em paredes",
        "band": "5 GHz",
    },
}

BAND_PROFILES = {
    "range": {
        "WifiProtocol_5g": "0",
        "PreferBand": "1",
        "WdiGOon5GHzBandSupported": "0",
        "BW40MHzFor2G": "0",
    },
    "speed": {
        "WifiProtocol_5g": "58",
        "PreferBand": "2",
        "WdiGOon5GHzBandSupported": "1",
        "BW40MHzFor2G": "1",
    },
}


def validate_band_mode(value) -> str:
    """Normaliza a faixa escolhida para 'range' (2,4 GHz) ou 'speed' (5 GHz)."""
    if value is None:
        raise ValueError("informe a faixa de frequência (range ou speed)")
    raw = str(value).strip().lower()
    if raw in ("range", "2.4", "2,4", "2.4ghz", "2,4ghz", "2g", "24", "parede", "paredes", "alcance"):
        return "range"
    if raw in ("speed", "5", "5ghz", "5g", "velocidade", "fast"):
        return "speed"
    raise ValueError("faixa inválida: use 'range' (2,4 GHz) ou 'speed' (5 GHz)")


def band_label(mode: str) -> str:
    return BAND_OPTIONS.get(mode, BAND_OPTIONS[DEFAULT_BAND_MODE])["band"]


def band_from_channel(channel: int | None) -> str | None:
    """Classifica o canal Wi-Fi em 2.4 GHz (1-14) ou 5 GHz (>=32)."""
    if channel is None:
        return None
    try:
        ch = int(channel)
    except (TypeError, ValueError):
        return None
    if ch <= 0:
        return None
    if ch <= 14:
        return "2.4 GHz"
    if ch >= 32:
        return "5 GHz"
    return None


def channel_frequency_mhz(channel: int | None) -> int | None:
    """Frequência central aproximada (MHz) para um canal 2.4/5 GHz."""
    if channel is None:
        return None
    ch = int(channel)
    if ch == 14:
        return 2484
    if 1 <= ch <= 13:
        return 2407 + 5 * ch
    if ch >= 32:
        return 5000 + 5 * ch
    return None


# ---------------------------------------------------------------------------
# Aplicação da faixa no driver (Windows, requer Administrador)
# ---------------------------------------------------------------------------
_APPLY_PS = r"""
$ErrorActionPreference = 'Stop'
$mode = '__MODE__'
$profiles = @{
  range = @{ WifiProtocol_5g = '0'; PreferBand = '1'; WdiGOon5GHzBandSupported = '0'; BW40MHzFor2G = '0' }
  speed = @{ WifiProtocol_5g = '58'; PreferBand = '2'; WdiGOon5GHzBandSupported = '1'; BW40MHzFor2G = '1' }
}
$target = $profiles[$mode]
if (-not $target) { throw "modo de banda desconhecido: $mode" }
$adapter = Get-NetAdapter -Physical -ErrorAction Stop | Where-Object {
    $_.InterfaceDescription -match 'Wi-Fi|Wireless|WLAN|802\.11' -or
    $_.PhysicalMediaType -match '802\.11' -or $_.NdisPhysicalMedium -in 9,10
} | Sort-Object ifIndex | Select-Object -First 1
if (-not $adapter) { throw 'adaptador Wi-Fi fisico nao encontrado' }
$guid = $adapter.InterfaceGuid
$classKey = 'HKLM:\SYSTEM\CurrentControlSet\Control\Class\{4d36e972-e325-11ce-bfc1-08002be10318}'
$devKey = Get-ChildItem $classKey -ErrorAction SilentlyContinue | Where-Object {
    $_.PSChildName -match '^\d{4}$' -and
    (Get-ItemProperty $_.PSPath -ErrorAction SilentlyContinue).NetCfgInstanceId -eq $guid
} | Select-Object -First 1
if (-not $devKey) { throw "chave do driver nao encontrada para $guid" }
$rk = Get-Item $devKey.PSPath
$changes = @()
foreach ($n in $target.Keys) {
    $cur = ''
    try { $cur = [string]$rk.GetValue($n, '', 'DoNotExpandEnvironmentNames') } catch {}
    if ($cur -ne [string]$target[$n]) { $changes += $n }
}
if ($changes -contains 'WifiProtocol_5g') {
    Set-NetAdapterAdvancedProperty -Name $adapter.Name -RegistryKeyword 'WifiProtocol_5g' -RegistryValue ([int]$target.WifiProtocol_5g) -NoRestart -ErrorAction Stop
}
if ($changes -contains 'PreferBand') {
    Set-NetAdapterAdvancedProperty -Name $adapter.Name -RegistryKeyword 'PreferBand' -RegistryValue ([int]$target.PreferBand) -NoRestart -ErrorAction Stop
}
foreach ($n in @('WdiGOon5GHzBandSupported','BW40MHzFor2G')) {
    if ($changes -contains $n) {
        try {
            New-ItemProperty -Path $devKey.PSPath -Name $n -Value ([string]$target[$n]) -PropertyType String -Force -ErrorAction Stop | Out-Null
        } catch { }
    }
}
if ($changes.Count -gt 0) {
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    Restart-NetAdapter -Name $adapter.Name -Confirm:$false -ErrorAction Stop
    # Restart-NetAdapter retorna antes do miniport/WLAN terminar de reabilitar
    # (evidencia 13:53: publisher ficou Aborted e o AP nao subiu). Espera o
    # adaptador fisico voltar a aparecer Up/Disconnected + folga de settle.
    $recovered = $false
    for ($i = 0; $i -lt 80; $i++) {
        Start-Sleep -Milliseconds 500
        $cur = Get-NetAdapter -Name $adapter.Name -ErrorAction SilentlyContinue
        if ($cur -and $cur.Status -in @('Up', 'Disconnected')) {
            $recovered = $true
            break
        }
    }
    Start-Sleep -Milliseconds 2500
    $waitedMs = [int]$sw.ElapsedMilliseconds
    $adapterStatus = [string](Get-NetAdapter -Name $adapter.Name -ErrorAction SilentlyContinue).Status
    $rk = Get-Item $devKey.PSPath
} else {
    $waitedMs = 0
    $adapterStatus = [string]$adapter.Status
}
$vals = @{}
foreach ($n in $target.Keys) {
    try { $vals[$n] = [string]$rk.GetValue($n, '', 'DoNotExpandEnvironmentNames') } catch { $vals[$n] = $null }
}
[pscustomobject]@{
    ok = $true
    mode = $mode
    adapter = $adapter.Name
    changed = @($changes)
    adapter_status = $adapterStatus
    waited_ms = $waitedMs
    values = $vals
} | ConvertTo-Json -Compress
"""


def _run_ps(script: str, timeout: int = 60) -> tuple[int, str, str]:
    encoded = __import__("base64").b64encode(script.encode("utf-16le")).decode("ascii")
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    p = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
        capture_output=True, text=True, timeout=timeout, creationflags=creationflags,
    )
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def apply_band(cfg_or_mode) -> dict:
    """Ajusta o adaptador físico para a faixa escolhida (idempotente).

    Só reinicia o adaptador quando algum valor do driver precisa mudar.
    Retorna o JSON do helper PowerShell (ok, adapter, changed, values).
    """
    mode = getattr(cfg_or_mode, "band_mode", cfg_or_mode)
    mode = validate_band_mode(mode)
    if sys.platform != "win32":
        return {"ok": False, "mode": mode, "changed": [], "error": "somente Windows"}
    script = _APPLY_PS.replace("__MODE__", mode)
    rc, out, err = _run_ps(script, timeout=90)
    if rc != 0:
        detail = (err or out or f"exit={rc}").strip()
        raise RuntimeError(f"falha aplicando faixa {mode}: {detail[-600:]}")
    line = out.splitlines()[-1] if out else "{}"
    try:
        info = json.loads(line)
    except Exception:
        info = {"ok": True, "mode": mode, "raw": out}
    changed = info.get("changed") or []
    log.info("banda %s aplicada no adaptador %s (mudancas=%s espera=%sms status=%s)",
             mode, info.get("adapter"), ",".join(changed) if changed else "nenhuma",
             info.get("waited_ms", 0), info.get("adapter_status", "?"))
    return info


# ---------------------------------------------------------------------------
# Leitura da banda/canal reais do AP (wlanapi)
# ---------------------------------------------------------------------------
class _GUID(ctypes.Structure):
    _fields_ = [("Data", ctypes.c_ubyte * 16)]


def query_ap_channel(interface_guid: str | None) -> int | None:
    """Lê o canal atual da interface Wi-Fi Direct via WlanQueryInterface."""
    if sys.platform != "win32" or not interface_guid:
        return None
    try:
        raw = str(interface_guid).strip().strip("{}")
        g = _GUID()
        g.Data[:] = uuid.UUID(raw).bytes_le
        wlanapi = ctypes.windll.wlanapi
        negotiated = ctypes.c_ulong()
        handle = ctypes.c_void_p()
        rc = wlanapi.WlanOpenHandle(2, None, ctypes.byref(negotiated), ctypes.byref(handle))
        if rc != 0:
            return None
        try:
            size = ctypes.c_ulong(0)
            data = ctypes.c_void_p()
            opcode_type = ctypes.c_ulong(0)
            # wlan_intf_opcode_channel_number = 8
            rc = wlanapi.WlanQueryInterface(handle, ctypes.byref(g), 8, None,
                                            ctypes.byref(size), ctypes.byref(data),
                                            ctypes.byref(opcode_type))
            if rc != 0 or not data.value:
                return None
            try:
                return int(ctypes.cast(data, ctypes.POINTER(ctypes.c_ulong)).contents.value)
            finally:
                wlanapi.WlanFreeMemory(data)
        finally:
            wlanapi.WlanCloseHandle(handle, None)
    except Exception:
        return None


def channel_info(interface_guid: str | None) -> dict:
    """Retorna canal, frequência e banda do AP (ou campos nulos se indisponível)."""
    ch = query_ap_channel(interface_guid)
    return {
        "channel": ch,
        "frequency_mhz": channel_frequency_mhz(ch),
        "band": band_from_channel(ch),
    }
