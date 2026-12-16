"""Servidor DHCP restrito à interface do AP (via WinDivert).

Por que não um socket UDP em 0.0.0.0:67?
  Um socket assim recebe broadcasts DHCP de *todas* as interfaces (inclusive a
  Ethernet corporativa). O Connectify resolve isso com um filtro NDIS próprio
  (cnnctfy4.sys). Aqui usamos WinDivert com `ifIdx == <AP>`, o que garante que
  só falamos com clientes do nosso hotspot.
"""
from __future__ import annotations

import ipaddress
import logging
import socket
import struct
import threading
import time

import pydivert

from .config import Config
from .db import Store

log = logging.getLogger("ashconnect.dhcp")

MAGIC = b"\x63\x82\x53\x63"

OPT_PAD = 0
OPT_END = 255
OPT_SUBNET_MASK = 1
OPT_ROUTER = 3
OPT_DNS = 6
OPT_HOSTNAME = 12
OPT_DOMAIN = 15
OPT_MTU = 26
OPT_BROADCAST = 28
OPT_REQUESTED_IP = 50
OPT_LEASE_TIME = 51
OPT_MSG_TYPE = 53
OPT_SERVER_ID = 54
OPT_PARAM_LIST = 55
OPT_VENDOR = 60
OPT_CLIENT_ID = 61
OPT_T1 = 58
OPT_T2 = 59

DISCOVER, OFFER, REQUEST, DECLINE, ACK, NAK, RELEASE, INFORM = range(1, 9)


def _ip(s: str) -> bytes:
    return socket.inet_aton(s)


def _checksum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\x00"
    s = sum(struct.unpack("!%dH" % (len(data) // 2), data))
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return (~s) & 0xFFFF


class DhcpServer:
    def __init__(self, cfg: Config, store: Store, ap_ifindex: int):
        self.cfg = cfg
        self.store = store
        self.ap_ifindex = ap_ifindex
        self._filter = (
            f"ifIdx == {ap_ifindex} and inbound and udp and "
            f"udp.SrcPort == 68 and udp.DstPort == 67"
        )
        # Respostas DHCP que saem do AP (servidor -> cliente). O Windows/ICS
        # tambem responde ao DISCOVER/REQUEST reinjetado, mas sem a opcao DNS.
        # Descartamos as respostas sem DNS para o cliente ficar somente com a
        # nossa (que aponta DNS = gateway, necessario para o adblock).
        self._filter_guard = (
            f"ifIdx == {ap_ifindex} and outbound and udp and "
            f"udp.SrcPort == 67 and udp.DstPort == 68"
        )
        self._rx: pydivert.WinDivert | None = None
        self._tx: pydivert.WinDivert | None = None
        self._guard: pydivert.WinDivert | None = None
        self._stop = threading.Event()
        self._guard_stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._guard_thread: threading.Thread | None = None
        self.leases: dict[str, str] = {}
        self.lease_expiry: dict[str, float] = {}
        self._lock = threading.RLock()
        self._pool = self._build_pool()

    # ---------- pool ----------
    def _build_pool(self) -> list[str]:
        start = int(ipaddress.IPv4Address(self.cfg.pool_start))
        end = int(ipaddress.IPv4Address(self.cfg.pool_end))
        return [str(ipaddress.IPv4Address(i)) for i in range(start, end + 1)]

    def _free_ip(self, mac: str, requested: str | None = None) -> str:
        with self._lock:
            if mac in self.leases:
                return self.leases[mac]
            if requested and self._ip_available(requested, mac):
                return requested
            used = {ip for m, ip in self.leases.items() if m != mac}
            for ip in self._pool:
                if ip not in used and self._ip_available(ip, mac):
                    return ip
        raise RuntimeError("pool de DHCP esgotado")

    def _ip_available(self, ip: str, mac: str) -> bool:
        owner = self.store.ip_in_use(ip)
        return owner is None or owner == mac

    # ---------- ciclo ----------
    def start(self) -> None:
        self._rx = pydivert.WinDivert(self._filter)
        self._rx.open()
        self._guard = pydivert.WinDivert(self._filter_guard)
        self._guard.open()
        # TX por socket UDP: o Windows envia o broadcast pela interface dona do IP
        # de origem (o AP), e assim o pacote entra no fio como um pacote normal.
        self._tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._tx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._tx.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self._tx.bind((self.cfg.gateway, 67))
        self._guard_thread = threading.Thread(target=self._guard_loop, name="dhcp-guard", daemon=True)
        self._guard_thread.start()
        self._thread = threading.Thread(target=self._run, name="dhcp", daemon=True)
        self._thread.start()
        log.info("DHCP no AP (ifIndex=%s, pool %s-%s, respostas sem DNS do ICS descartadas)",
                 self.ap_ifindex, self.cfg.pool_start, self.cfg.pool_end)

    def stop(self) -> None:
        self._stop.set()
        self._guard_stop.set()
        if self._thread:
            self._thread.join(timeout=3)
        if self._guard_thread:
            self._guard_thread.join(timeout=3)
        for h in (self._rx, self._guard, self._tx):
            if h:
                try:
                    h.close()
                except Exception:
                    pass

    # ---------- transmissão ----------
    def _send(self, payload: bytes, dst_ip: str = "255.255.255.255") -> None:
        # o socket monta IP+UDP; aqui só vai a carga DHCP
        self._tx.sendto(payload, (dst_ip, 68))

    # ---------- construção ----------
    def _reply(self, msg_type: int, req: dict, yiaddr: str, server_id: str) -> bytes:
        bootp = struct.pack(
            "!BBBBIHH4s4s4s4s16s64s128s",
            2, req["htype"], req["hlen"], 0,
            req["xid"], 0, req["flags"],
            req.get("ciaddr_b", b"\x00" * 4), _ip(yiaddr), _ip(server_id), b"\x00" * 4,
            req["chaddr"], b"\x00" * 64, b"\x00" * 128,
        )
        opts = bytearray()
        opts += bytes([OPT_MSG_TYPE, 1, msg_type])
        opts += bytes([OPT_SERVER_ID, 4]) + _ip(server_id)
        opts += bytes([OPT_LEASE_TIME, 4]) + struct.pack("!I", self.cfg.lease_seconds)
        opts += bytes([OPT_T1, 4]) + struct.pack("!I", self.cfg.lease_seconds // 2)
        opts += bytes([OPT_T2, 4]) + struct.pack("!I", int(self.cfg.lease_seconds * 0.875))
        opts += bytes([OPT_SUBNET_MASK, 4]) + _ip(self.cfg.subnet_mask)
        opts += bytes([OPT_ROUTER, 4]) + _ip(self.cfg.gateway)
        opts += bytes([OPT_DNS, 4]) + _ip(self.cfg.gateway)
        bcast = f"{self.cfg.subnet.rsplit('.', 1)[0]}.255"
        opts += bytes([OPT_BROADCAST, 4]) + _ip(bcast)
        opts += bytes([OPT_MTU, 2]) + struct.pack("!H", 1500)
        dom = self.cfg.domain.encode()
        opts += bytes([OPT_DOMAIN, len(dom)]) + dom
        opts += bytes([OPT_END])
        return bootp + MAGIC + bytes(opts)

    def _nak(self, req: dict) -> bytes:
        bootp = struct.pack(
            "!BBBBIHH4s4s4s4s16s64s128s", 2, req["htype"], req["hlen"], 0,
            req["xid"], 0, req["flags"], req.get("ciaddr_b", b"\x00" * 4), b"\x00" * 4,
            _ip(self.cfg.gateway), b"\x00" * 4, req["chaddr"], b"\x00" * 64, b"\x00" * 128,
        )
        opts = (bytes([OPT_MSG_TYPE, 1, NAK]) + bytes([OPT_SERVER_ID, 4])
                + _ip(self.cfg.gateway) + bytes([OPT_END]))
        return bootp + MAGIC + opts

    # ---------- parsing ----------
    @staticmethod
    def _parse(data: bytes) -> dict | None:
        if len(data) < 240 or data[236:240] != MAGIC:
            return None
        op, htype, hlen, hops, xid, secs, flags = struct.unpack("!BBBBIHH", data[:12])
        ciaddr_b = data[12:16]
        ciaddr = socket.inet_ntoa(ciaddr_b)
        chaddr = data[28:44]
        mac = ":".join(f"{b:02X}" for b in chaddr[:6])
        opts: dict[int, bytes] = {}
        i = 240
        while i < len(data):
            code = data[i]
            if code == 0:
                i += 1
                continue
            if code == 255:
                break
            if i + 1 >= len(data):
                break
            ln = data[i + 1]
            opts[code] = data[i + 2:i + 2 + ln]
            i += 2 + ln
        msg_type = opts.get(OPT_MSG_TYPE, b"\x00")[0]
        return {
            "op": op, "htype": htype, "hlen": hlen, "xid": xid, "flags": flags,
            "ciaddr": ciaddr, "ciaddr_b": ciaddr_b, "chaddr": chaddr, "mac": mac,
            "options": opts, "msg_type": msg_type,
            "hostname": opts.get(OPT_HOSTNAME, b"").decode("utf-8", "replace") or None,
            "vendor": opts.get(OPT_VENDOR, b"").decode("utf-8", "replace") or None,
            "requested": socket.inet_ntoa(opts[OPT_REQUESTED_IP]) if OPT_REQUESTED_IP in opts else None,
        }

    # ---------- guarda das respostas do DHCP do Windows ----------
    def _has_our_dns(self, data: bytes) -> bool:
        """True se o payload DHCP contem a opcao DNS apontando para o gateway."""
        if len(data) < 240 or data[236:240] != MAGIC:
            return False
        i = 240
        while i < len(data):
            code = data[i]
            if code == 0:
                i += 1
                continue
            if code == 255 or i + 1 >= len(data):
                break
            ln = data[i + 1]
            val = data[i + 2:i + 2 + ln]
            if code == OPT_DNS and val == _ip(self.cfg.gateway):
                return True
            i += 2 + ln
        return False

    def _guard_loop(self) -> None:
        dropped = 0
        while not self._stop.is_set() and not self._guard_stop.is_set():
            try:
                pkt = self._guard.recv()
            except (OSError, RuntimeError):
                break
            try:
                payload = bytes(pkt.payload or b"")
                if self._has_our_dns(payload):
                    # nossa resposta (com DNS = gateway): segue para o cliente
                    self._guard.send(pkt, recalculate_checksum=True)
                else:
                    # resposta do ICS/WFD sem DNS: descarta; o ICS ja processou
                    # o pedido (foi reinjetado) e o FromIdAsync conclui, mas o
                    # cliente so recebe a resposta com DNS do ash-connect.
                    dropped += 1
                    if dropped <= 5 or dropped % 20 == 0:
                        log.info("DHCP: resposta do ICS sem DNS descartada (total=%d)", dropped)
            except Exception as e:
                log.warning("erro na guarda DHCP: %s", e)
                try:
                    self._guard.send(pkt, recalculate_checksum=True)
                except Exception:
                    pass

    # ---------- loop ----------
    def _run(self) -> None:
        # O WinDivert em modo intercept retem o pacote ate ser reinjetado.
        # O Windows (SharedAccess/ICS) tambem tem um servidor DHCP no AP e o
        # WiFiDirectDevice.FromIdAsync so conclui depois que ESSE servidor ve o
        # DISCOVER/REQUEST do cliente. Por isso respondemos primeiro (com DNS =
        # gateway, para o adblock) e logo em seguida reinjetamos o pacote
        # original no stack para o DHCP do Windows processar e concluir o
        # handshake do Wi-Fi Direct. Sem a reinjecao o FromIdAsync expira em
        # 30 s (0x800705B4) e o cliente cai.
        while not self._stop.is_set():
            try:
                pkt = self._rx.recv()
            except (OSError, RuntimeError):
                break
            try:
                req = self._parse(bytes(pkt.payload or b""))
                if req:
                    self._handle(req)
            except Exception as e:
                log.warning("erro processando DHCP: %s", e)
            finally:
                try:
                    # pequena espera para nossa resposta (via socket) sair
                    # antes da resposta do DHCP do Windows
                    time.sleep(0.002)
                    self._rx.send(pkt, recalculate_checksum=True)
                except Exception as e:
                    log.warning("erro reinjetando DHCP no stack: %s", e)

    def _handle(self, req: dict) -> None:
        mac = req["mac"]
        mt = req["msg_type"]
        server_id = self.cfg.gateway
        if mt == DISCOVER:
            ip = self._free_ip(mac, req["requested"])
            self._commit(mac, ip, req.get("hostname"))
            self._send(self._reply(OFFER, req, ip, server_id))
            log.info("DHCP OFFER %s -> %s (%s)", mac, ip, req.get("hostname") or "-")
        elif mt == REQUEST:
            requested = req["requested"] or (req["ciaddr"] if req["ciaddr"] != "0.0.0.0" else None)
            with self._lock:
                owner_ip = self.leases.get(mac)
            if requested and owner_ip and requested != owner_ip:
                self._send(self._nak(req))
                log.info("DHCP NAK %s pediu %s, lease=%s", mac, requested, owner_ip)
                return
            ok = requested if (requested and self._ip_available(requested, mac)) else None
            if ok is None:
                ok = self._free_ip(mac, requested)
            self._commit(mac, ok, req.get("hostname"))
            self._send(self._reply(ACK, req, ok, server_id))
            log.info("DHCP ACK %s -> %s (%s)", mac, ok, req.get("hostname") or "-")
        elif mt == RELEASE:
            with self._lock:
                self.leases.pop(mac, None)
            self.store.event("dhcp", f"release {mac}")
        elif mt == DECLINE:
            with self._lock:
                self.leases.pop(mac, None)
            self.store.event("dhcp", f"decline {mac} {req['requested']}")
        elif mt == INFORM:
            self._send(self._reply(ACK, req, req["ciaddr"] or self.cfg.gateway, server_id))

    def _commit(self, mac: str, ip: str, hostname: str | None) -> None:
        with self._lock:
            self.leases[mac] = ip
            self.lease_expiry[mac] = time.time() + self.cfg.lease_seconds
        self.store.upsert_client(mac, ip, hostname)
        self.store.event("dhcp", f"lease {mac} {ip} {hostname or ''}".strip())
