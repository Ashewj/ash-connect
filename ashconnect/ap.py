"""Controle do Access Point (Windows Wi-Fi Direct legacy AP)."""
from __future__ import annotations

import json
import logging
import os
import pathlib
import subprocess
import time

from .config import Config

log = logging.getLogger("ashconnect.ap")

HERE = pathlib.Path(__file__).resolve().parent


def _no_window() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _ps(cmd: str, timeout: int = 30) -> tuple[int, str, str]:
    p = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cmd],
        capture_output=True, text=True, timeout=timeout, creationflags=_no_window(),
    )
    return p.returncode, p.stdout.strip(), p.stderr.strip()


class AccessPoint:
    def __init__(self, cfg: Config, state_dir: pathlib.Path):
        self.cfg = cfg
        self.state_file = state_dir / "ap.state"
        self.stop_file = state_dir / "ap.stop"
        self.log_file = state_dir / "ap.log"
        self.proc: subprocess.Popen | None = None
        self.ifindex: int | None = None
        self.adapter: str | None = None

    # ---------- status ----------
    def state(self) -> dict | None:
        try:
            return json.loads(self.state_file.read_text(encoding="utf-8-sig"))
        except Exception:
            return None

    def running(self) -> bool:
        st = self.state()
        return bool(st and st.get("ifindex"))

    def channel_info(self) -> dict:
        """Canal/banda reais do AP (via wlanapi na interface virtual Wi-Fi Direct)."""
        from .band import channel_info
        st = self.state() or {}
        return channel_info(st.get("guid"))

    # ---------- start ----------
    def _kill_host(self) -> None:
        """Encerra o ap_host.ps1 desta instancia/órfãos que ainda estejam rodando."""
        try:
            if self.proc and self.proc.poll() is None:
                self.stop_file.write_text("stop", encoding="utf-8")
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
        except Exception:
            pass
        self.discover_and_stop_stale()
        self.state_file.unlink(missing_ok=True)
        self.stop_file.unlink(missing_ok=True)

    def start(self) -> dict:
        self.discover_and_stop_stale()
        self.state_file.unlink(missing_ok=True)
        self.stop_file.unlink(missing_ok=True)
        if self.log_file.exists():
            self.log_file.unlink()
        attempts = 3
        last_err: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                return self._start_once(attempt)
            except RuntimeError as e:
                last_err = e
                self._kill_host()
                if attempt >= attempts:
                    break
                first = (str(e).strip().splitlines() or [""])[0]
                log.warning("tentativa %s/%s de subir o AP falhou (%s); retentando em 3s",
                            attempt, attempts, first)
                time.sleep(3.0)
        raise last_err if last_err else RuntimeError("o AP nao subiu")

    def _start_once(self, attempt: int = 1) -> dict:
        cmd = [
            "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", str(HERE / "ap_host.ps1"),
            "-Ssid", self.cfg.ssid,
            "-Passphrase", self.cfg.passphrase,
            "-BandMode", self.cfg.band_mode,
            "-StateFile", str(self.state_file),
            "-StopFile", str(self.stop_file),
            "-LogPath", str(self.log_file),
        ]
        self.proc = subprocess.Popen(cmd, creationflags=_no_window())
        deadline = time.time() + self.cfg.ap_timeout
        while time.time() < deadline:
            st = self.state()
            if st and st.get("ifindex"):
                self.ifindex = int(st["ifindex"])
                self.adapter = st.get("name")
                self.ensure_ip(self.ifindex)
                log.info("AP no ar: SSID=%s ifIndex=%s (%s) [tentativa %s]",
                         self.cfg.ssid, self.ifindex, self.adapter, attempt)
                return st
            if self.proc.poll() is not None:
                break
            time.sleep(0.4)
        tail = ""
        try:
            tail = self.log_file.read_text(encoding="utf-8", errors="replace")[-800:]
        except Exception:
            pass
        raise RuntimeError(f"o AP nao subiu (tentativa {attempt}, timeout={self.cfg.ap_timeout}s). Log:\n{tail}")

    # ---------- stop ----------
    def stop(self) -> None:
        self.stop_file.write_text("stop", encoding="utf-8")
        if self.proc:
            try:
                self.proc.wait(timeout=12)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.state_file.unlink(missing_ok=True)
        log.info("AP encerrado")

    # ---------- rede ----------
    def ensure_ip(self, ifindex: int) -> None:
        """Garante 192.168.137.1/24 no adaptador do AP."""
        rc, out, _ = _ps(
            f"(Get-NetIPAddress -InterfaceIndex {ifindex} -AddressFamily IPv4 "
            f"-ErrorAction SilentlyContinue | Where-Object IPAddress -eq '{self.cfg.gateway}').IPAddress"
        )
        if self.cfg.gateway in out:
            return
        rc, out, err = _ps(
            f"New-NetIPAddress -InterfaceIndex {ifindex} -IPAddress {self.cfg.gateway} "
            f"-PrefixLength {self.cfg.prefix} -ErrorAction Stop | Out-Null; 'ok'"
        )
        if rc != 0:
            raise RuntimeError(f"falha configurando IP do AP: {err or out}")

    def remove_ip(self, ifindex: int) -> None:
        _ps(
            f"Remove-NetIPAddress -InterfaceIndex {ifindex} -IPAddress {self.cfg.gateway} "
            f"-Confirm:$false -ErrorAction SilentlyContinue"
        )

    # ---------- util ----------
    def discover_and_stop_stale(self) -> None:
        """Encerra ap_host.ps1 / WfdHost.exe antigos que ainda estejam rodando."""
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'WfdHost.exe' -or ($_.Name -eq 'powershell.exe' -and $_.CommandLine -match 'ap_host.ps1') } | "
                 "ForEach-Object { $_.ProcessId }"],
                capture_output=True, text=True, timeout=20, creationflags=_no_window(),
            ).stdout
            for line in out.split():
                if line.strip().isdigit():
                    subprocess.run(["taskkill", "/PID", line.strip(), "/F"],
                                   capture_output=True, creationflags=_no_window())
        except Exception:
            pass


def find_uplink(match: str, exclude_network: str | None = None) -> dict:
    """Descobre o adaptador de uplink (Ethernet/Wi-Fi) com rota padrão.

    O endereço escolhido é o que o Windows usa como origem para a rota padrão
    (Find-NetRoute); endereços dentro de `exclude_network` (a rede do hotspot)
    são descartados para não confundir o IP público com um IP de cliente.
    """
    rc, out, err = _ps(
        "$r = Get-NetRoute -DestinationPrefix '0.0.0.0/0' | Sort-Object RouteMetric | Select-Object -First 1;"
        "if (-not $r) { 'SEM_ROTA'; exit 0 };"
        "$a = Get-NetAdapter -InterfaceIndex $r.InterfaceIndex;"
        "$ips = @(Get-NetIPAddress -InterfaceIndex $r.InterfaceIndex -AddressFamily IPv4 "
        "| Where-Object { $_.PrefixOrigin -ne 'WellKnown' } | ForEach-Object { $_.IPAddress });"
        "$src = (Find-NetRoute -RemoteIPAddress 8.8.8.8 "
        "| Where-Object { $_.IPAddress } | Select-Object -First 1).IPAddress;"
        "[pscustomobject]@{ifindex=$a.ifIndex;name=$a.Name;desc=$a.InterfaceDescription;"
        "mac=$a.MacAddress;ips=$ips;src=$src} | ConvertTo-Json -Compress"
    )
    if rc != 0 or not out or out == "SEM_ROTA":
        raise RuntimeError(f"nao foi possivel detectar o uplink: {err or out}")
    info = json.loads(out)
    ips = [ip for ip in (info.get("ips") or []) if ip]
    if not ips:
        raise RuntimeError("uplink sem endereco IPv4")

    skip = None
    if exclude_network:
        import ipaddress

        skip = ipaddress.IPv4Network(exclude_network, strict=False)
    usable = [ip for ip in ips if not (skip and ipaddress.IPv4Address(ip) in skip)]
    chosen = info.get("src")
    if not chosen or chosen not in ips or (skip and ipaddress.IPv4Address(chosen) in skip):
        chosen = (usable or ips)[0]
    info["ip"] = chosen
    info["ips"] = ips
    return info
