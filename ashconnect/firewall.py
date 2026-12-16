"""Regras de firewall do Windows para o hotspot.

Pacotes dos clientes Wi-Fi destinados ao proprio gateway (DNS 53, painel web e
ping) sao interceptados pelo WinDivert e reinjetados como INBOUND na interface
do AP.  O Firewall do Windows bloqueia esse trafego de entrada por padrao (foi
o que impedia o celular de resolver DNS e dizia "sem acesso a internet"), pois
a interface do AP nao tem perfil de rede confiavel.  Estas regras liberam
apenas o gateway, somente a partir da sub-rede do hotspot.
"""
from __future__ import annotations

import logging
import subprocess

from .config import Config

log = logging.getLogger("ashconnect.firewall")

PREFIX = "ash-connect-hotspot"


def _ps(script: str, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True, text=True, timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def ensure_rules(cfg: Config) -> bool:
    """(Re)cria as regras de entrada do hotspot. Requer elevacao."""
    gw = cfg.gateway
    net = cfg.network
    port = cfg.web_port
    script = (
        "$ErrorActionPreference = 'Stop'; "
        f"Get-NetFirewallRule -DisplayName '{PREFIX}*' -ErrorAction SilentlyContinue | "
        "Remove-NetFirewallRule; "
        f"New-NetFirewallRule -DisplayName '{PREFIX}-dns-udp' -Direction Inbound -Action Allow "
        f"-Profile Any -Protocol UDP -LocalPort 53 -LocalAddress {gw} -RemoteAddress {net} | Out-Null; "
        f"New-NetFirewallRule -DisplayName '{PREFIX}-dns-tcp' -Direction Inbound -Action Allow "
        f"-Profile Any -Protocol TCP -LocalPort 53 -LocalAddress {gw} -RemoteAddress {net} | Out-Null; "
        f"New-NetFirewallRule -DisplayName '{PREFIX}-panel' -Direction Inbound -Action Allow "
        f"-Profile Any -Protocol TCP -LocalPort {port} -LocalAddress {gw} -RemoteAddress {net} | Out-Null; "
        f"New-NetFirewallRule -DisplayName '{PREFIX}-portal' -Direction Inbound -Action Allow "
        f"-Profile Any -Protocol TCP -LocalPort 80 -LocalAddress {gw} -RemoteAddress {net} | Out-Null; "
        f"New-NetFirewallRule -DisplayName '{PREFIX}-dot-probe' -Direction Inbound -Action Allow "
        f"-Profile Any -Protocol TCP -LocalPort 853 -LocalAddress {gw} -RemoteAddress {net} | Out-Null; "
        f"New-NetFirewallRule -DisplayName '{PREFIX}-icmp' -Direction Inbound -Action Allow "
        f"-Profile Any -Protocol ICMPv4 -IcmpType 8 -LocalAddress {gw} -RemoteAddress {net} | Out-Null; "
        f"@(Get-NetFirewallRule -DisplayName '{PREFIX}*' -ErrorAction SilentlyContinue).Count"
    )
    try:
        p = _ps(script)
    except Exception as e:
        log.warning("firewall: falha ao executar PowerShell: %s", e)
        return False
    if p.returncode != 0:
        msg = (p.stderr or p.stdout or "").strip().splitlines()
        log.warning("firewall: nao foi possivel criar as regras: %s", msg[-1] if msg else p.returncode)
        return False
    try:
        count = int((p.stdout or "0").strip().splitlines()[-1])
    except Exception:
        count = 0
    log.info("firewall: %d regras de entrada para %s (de %s) "
             "[DNS UDP/TCP, painel TCP %s, portal TCP 80, DoT probe TCP 853, ICMP]",
             count, gw, net, port)
    return count >= 6
