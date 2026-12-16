"""Orquestração: AP + DHCP + DNS + NAT + painel."""
from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time

from .adblock import AdblockEngine, seed_bundled_lists
from .ap import AccessPoint, find_uplink
from .band import apply_band
from .config import Config, STATE_DIR
from .db import Store
from .dhcp import DhcpServer
from .dnsproxy import DnsProxy
from .firewall import ensure_rules
from .nat import NatEngine, set_ip_forwarding
from .portal import PortalServer
from .web import WebUI

log = logging.getLogger("ashconnect")


def setup_logging(cfg: Config) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)-18s %(message)s", "%H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if os.environ.get("ASHCONNECT_DEBUG") else logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)
    fh = logging.FileHandler(cfg.log_path, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)


class Service:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.store = Store(cfg.db_path)
        self.adblock = AdblockEngine(cfg, self.store)
        self.ap = AccessPoint(cfg, STATE_DIR)
        self.dhcp: DhcpServer | None = None
        self.dns: DnsProxy | None = None
        self.nat: NatEngine | None = None
        self.portal: PortalServer | None = None
        self.web: WebUI | None = None
        self.uplink: dict | None = None
        self.band_live: dict = {}
        self._stop = threading.Event()

    # ---------- status ----------
    def status(self) -> dict:
        clients = self.store.clients()
        return {
            "running": self._is_running(),
            "ssid": self.cfg.ssid,
            "passphrase": self.cfg.passphrase,
            "band_mode": self.cfg.band_mode,
            "band": self.band_live.get("band"),
            "channel": self.band_live.get("channel"),
            "frequency_mhz": self.band_live.get("frequency_mhz"),
            "gateway": self.cfg.gateway,
            "subnet": self.cfg.network,
            "public_ip": (self.uplink or {}).get("ip"),
            "uplink": (self.uplink or {}).get("desc"),
            "ap_ifindex": self.ap.ifindex,
            "clients": sum(1 for c in clients if c.get("online")),
            "clients_total": len(clients),
            "started_at": getattr(self, "_started_at", None),
        }

    def _is_running(self) -> bool:
        return bool(self.ap.running())

    # ---------- ciclo ----------
    def start(self) -> None:
        log.info("ash-connect iniciando (SSID=%s)", self.cfg.ssid)
        # Adblock: inicializa o estado no SQLite e, se o banco ainda não tem
        # listas, importa as listas locais de lists/ (Connectify adhosts,
        # StevenBlack, AdGuard DNS e EasyList).
        self.store.adblock_init(self.cfg.adblock_enabled)
        if self.cfg.adblock_seed and not self.store.adblock_has_lists():
            log.info("adblock: banco sem listas; importando listas locais de lists/")
            results = seed_bundled_lists(self.store)
            for r in results:
                if r.get("ok"):
                    log.info("adblock: lista %s importada (%s bloqueios, %s excecoes, %s ignoradas)",
                             r.get("name"), r.get("blocks"), r.get("allows"), r.get("skipped"))
                else:
                    log.warning("adblock: falha importando lista %s: %s",
                                r.get("name"), r.get("error"))
        snap = self.adblock.snapshot()
        log.info("adblock: %s (%s bloqueios, %s excecoes, rev %s)",
                 "ligado" if snap["enabled"] else "desligado",
                 snap["rules_block"], snap["rules_allow"], snap["revision"])
        self.uplink = find_uplink(self.cfg.uplink_adapter_match, self.cfg.network)
        log.info("uplink: %s (%s) ip=%s ifIndex=%s", self.uplink["desc"],
                 self.uplink["name"], self.uplink["ip"], self.uplink["ifindex"])

        # Ajusta o rádio físico para a faixa escolhida (2,4 GHz paredes ou 5 GHz velocidade)
        # antes de subir o publisher; só reinicia o adaptador se algo mudou.
        try:
            apply_band(self.cfg)
        except Exception as e:
            log.warning("banda: falha aplicando modo %s: %s", self.cfg.band_mode, e)

        self.ap.start()
        assert self.ap.ifindex
        self.band_live = self.ap.channel_info()
        log.info("AP banda alvo=%s -> banda real=%s canal=%s (%s MHz)",
                 self.cfg.band_mode, self.band_live.get("band") or "?",
                 self.band_live.get("channel") or "?",
                 self.band_live.get("frequency_mhz") or "?")

        # libera DNS/painel/ICMP do gateway para os clientes (o firewall
        # bloqueava o trafego INBOUND reinjetado pelo WinDivert na interface do AP)
        ensure_rules(self.cfg)
        # IP forwarding na interface do AP: faz os pacotes dos clientes para a
        # internet entrarem no layer NETWORK_FORWARD do WinDivert (o NAT os
        # intercepta e traduz; sem isso o stack descarta o trafego de transito)
        set_ip_forwarding(self.ap.ifindex, True)

        self.nat = NatEngine(self.cfg, self.store, self.ap.ifindex,
                             int(self.uplink["ifindex"]), self.uplink["ip"])
        self.nat.start()

        self.dhcp = DhcpServer(self.cfg, self.store, self.ap.ifindex)
        self.dhcp.start()

        self.dns = DnsProxy(self.cfg, self.store, int(self.uplink["ifindex"]),
                            adblock=self.adblock, ap_ifindex=self.ap.ifindex)
        self.nat.dns_udp_handler = self.dns.handle_wire
        self.dns.start()

        self.web = WebUI(self.cfg, self.store, self.status, self.adblock)
        self.web.start()

        try:
            self.portal = PortalServer(self.cfg, self.store)
            self.portal.start()
        except Exception as e:
            log.warning("portal HTTP nao iniciou em %s:80: %s", self.cfg.gateway, e)
            self.portal = None

        self._started_at = time.time()
        self.store.event("service", f"start ssid={self.cfg.ssid} uplink={self.uplink['ip']}")

        # sincroniza MAC <-> IP periodicamente para o DNS e o painel
        threading.Thread(target=self._sync_loop, daemon=True).start()

        print()
        print("=" * 62)
        print(f"  ash-connect no ar")
        print(f"  SSID      : {self.cfg.ssid}")
        print(f"  Senha     : {self.cfg.passphrase}")
        band_line = f"  Faixa     : {self.cfg.band_mode} ({self.cfg.band_info['label']})"
        if self.band_live.get("channel"):
            band_line += f" -> canal {self.band_live['channel']} ({self.band_live.get('band') or '?'})"
        print(band_line)
        print(f"  Gateway   : {self.cfg.gateway}  ({self.cfg.network})")
        print(f"  Uplink    : {self.uplink['ip']} ({self.uplink['desc']})")
        print(f"  Painel    : http://{self.cfg.gateway}:{self.cfg.web_port}")
        print(f"  Histórico : {self.cfg.db_path}")
        print("=" * 62)
        print()

        pid_file = STATE_DIR / "service.pid"
        pid_file.write_text(str(os.getpid()), encoding="utf-8")
        ctl = STATE_DIR / "service.stop"
        ctl.unlink(missing_ok=True)
        (STATE_DIR / "restart.pending").unlink(missing_ok=True)
        while not self._stop.wait(1.0):
            if ctl.exists():
                log.info("arquivo de controle de parada encontrado")
                ctl.unlink(missing_ok=True)
                break
        pid_file.unlink(missing_ok=True)
        self.shutdown()

    def _sync_loop(self) -> None:
        while not self._stop.is_set():
            try:
                mapping = {c["ip"]: c["mac"] for c in self.store.clients() if c.get("ip")}
                if self.dns:
                    self.dns.set_client_map(mapping)
                if self.nat:
                    self.nat.mac_by_ip.update(mapping)
            except Exception:
                pass
            self._stop.wait(5)

    def stop(self) -> None:
        self._stop.set()

    def shutdown(self) -> None:
        log.info("encerrando…")
        for part in (self.portal, self.web, self.dns, self.dhcp, self.nat):
            try:
                if part:
                    part.stop()
            except Exception as e:
                log.warning("erro parando %s: %s", type(part).__name__, e)
        try:
            if self.ap.ifindex:
                set_ip_forwarding(self.ap.ifindex, False)
                self.ap.remove_ip(self.ap.ifindex)
            self.ap.stop()
        except Exception as e:
            log.warning("erro parando AP: %s", e)
        self.store.event("service", "stop")
        log.info("parado")


def run(cfg: Config) -> int:
    setup_logging(cfg)
    svc = Service(cfg)

    def _sig(signum, frame):
        log.info("sinal %s recebido", signum)
        svc.stop()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    try:
        svc.start()
        return 0
    except KeyboardInterrupt:
        svc.shutdown()
        return 0
    except Exception as e:
        log.exception("falha: %s", e)
        try:
            svc.shutdown()
        except Exception:
            pass
        return 1
