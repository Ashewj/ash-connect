"""NAT em espaço de usuário com WinDivert.

Fluxo:
  cliente -> AP (inbound)  : reescreve src para o IP público e src port para
                             uma porta pública, injeta como OUTBOUND (rota padrão).
  internet -> uplink (inbound): reescreve dst para o cliente e injeta como
                             OUTBOUND (rota para 192.168.137.0/24 sai pelo AP).

Toda a tradução é registrada em SQLite (fluxos + bytes por cliente), e o
conteúdo L7 inicial (SNI/HTTP) é extraído sem depender de proxy.
"""
from __future__ import annotations

import ipaddress
import logging
import socket
import struct
import subprocess
import threading
import time
from ctypes import POINTER, Structure, addressof, byref, c_void_p, create_string_buffer, windll
from ctypes import wintypes
from dataclasses import dataclass, field

import pydivert

from . import sni
from .config import Config
from .db import Store
from .dnsproxy import build_udp_reply_raw

log = logging.getLogger("ashconnect.nat")

TCP_TIMEOUT = 600.0
UDP_TIMEOUT = 120.0
ICMP_TIMEOUT = 60.0
FLUSH_INTERVAL = 3.0


class _MIB_IPADDRROW(Structure):
    _fields_ = [
        ("dwAddr", wintypes.DWORD),
        ("dwIndex", wintypes.DWORD),
        ("dwMask", wintypes.DWORD),
        ("dwBCastAddr", wintypes.DWORD),
        ("dwReasmSize", wintypes.DWORD),
        ("unused1", wintypes.USHORT),
        ("wType", wintypes.USHORT),
    ]


def local_ip_table() -> dict[str, int]:
    """IPs IPv4 do host -> ifIndex (GetIpAddrTable)."""
    size = wintypes.ULONG(0)
    iphlp = windll.iphlpapi
    iphlp.GetIpAddrTable(None, byref(size), False)
    if not size.value:
        return {}
    buf = create_string_buffer(size.value)
    if iphlp.GetIpAddrTable(buf, byref(size), False) != 0:
        return {}
    n = wintypes.DWORD.from_buffer(buf, 0).value
    rows = POINTER(_MIB_IPADDRROW)(addressof(buf) + 4)
    table: dict[str, int] = {}
    for i in range(n):
        r = rows[i]
        table[socket.inet_ntoa(struct.pack("<I", r.dwAddr))] = int(r.dwIndex)
    return table


def set_ip_forwarding(ifindex: int, enabled: bool) -> bool:
    """Liga/desliga o encaminhamento IPv4 na interface (necessario para o
    trafego de clientes entrar no layer NETWORK_FORWARD do WinDivert).

    O layer NETWORK do WinDivert so ve pacotes destinados/originados pelo
    proprio host; pacotes de clientes para a internet so aparecem no layer
    NETWORK_FORWARD quando o IP forwarding do Windows esta ativo na interface
    por onde eles chegam (a interface do AP).
    """
    state = "Enabled" if enabled else "Disabled"
    script = (
        "$ErrorActionPreference='Stop'; "
        f"Set-NetIPInterface -InterfaceIndex {int(ifindex)} -AddressFamily IPv4 "
        f"-Forwarding {state}; "
        f"(Get-NetIPInterface -InterfaceIndex {int(ifindex)} -AddressFamily IPv4).Forwarding"
    )
    try:
        p = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True, text=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = (p.stdout or "").strip().splitlines()
        if p.returncode != 0 or not out:
            log.warning("nao foi possivel %s IP forwarding na iface %s: %s",
                        "habilitar" if enabled else "desabilitar", ifindex,
                        (p.stderr or p.stdout or "").strip()[:200])
            return False
        log.info("IP forwarding IPv4 %s na iface %s (estado=%s)",
                 "habilitado" if enabled else "desabilitado", ifindex, out[-1])
        return out[-1].strip() == state
    except Exception as e:
        log.warning("erro ao ajustar IP forwarding na iface %s: %s", ifindex, e)
        return False


def _checksum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\x00"
    s = 0
    for i in range(0, len(data), 2):
        s += (data[i] << 8) | data[i + 1]
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return ~s & 0xFFFF


@dataclass
class Mapping:
    proto: str
    client_ip: str
    client_port: int
    pub_port: int
    dst_ip: str
    dst_port: int
    mac: str | None
    flow_id: int | None = None
    created: float = field(default_factory=time.time)
    last: float = field(default_factory=time.time)
    bytes_out: int = 0
    bytes_in: int = 0
    domain: str | None = None
    domain_source: str | None = None
    buf: bytes = b""
    resp_status: int | None = None
    closed: bool = False


class NatEngine:
    def __init__(self, cfg: Config, store: Store, ap_ifindex: int, uplink_ifindex: int,
                 public_ip: str, port_range: tuple[int, int] = (20000, 30000)):
        self.cfg = cfg
        self.store = store
        self.ap_ifindex = ap_ifindex
        self.uplink_ifindex = uplink_ifindex
        self.public_ip = public_ip
        self.port_range = port_range
        self._ap = pydivert.WinDivert(
            f"ifIdx == {ap_ifindex} and inbound and ip and (tcp or udp or icmp) "
            f"and ip.SrcAddr >= {self.cfg.pool_start} and ip.SrcAddr <= {self.cfg.pool_end}",
            layer=pydivert.Layer.NETWORK,
        )
        # trafego dos clientes para fora roteado pelo host: com IP forwarding
        # ativo na interface do AP ele e' encaminhado pelo stack do Windows e
        # so aparece no layer NETWORK_FORWARD (o layer NETWORK so ve pacotes
        # com destino/origem no proprio host).
        self._fw = pydivert.WinDivert(
            f"ip and (tcp or udp or icmp) "
            f"and ip.SrcAddr >= {self.cfg.pool_start} and ip.SrcAddr <= {self.cfg.pool_end}",
            layer=pydivert.Layer.NETWORK_FORWARD,
        )
        # pacotes gerados pelo proprio host com IP de cliente (ex.: testes e
        # servicos locais que usam a faixa do hotspot)
        self._co = pydivert.WinDivert(
            f"outbound and ip and (tcp or udp or icmp) "
            f"and ip.SrcAddr >= {self.cfg.pool_start} and ip.SrcAddr <= {self.cfg.pool_end}",
            layer=pydivert.Layer.NETWORK,
        )
        lo, hi = port_range
        self._up = pydivert.WinDivert(
            f"ifIdx == {uplink_ifindex} and inbound and ip and ip.DstAddr == {public_ip} and "
            f"((tcp and tcp.DstPort >= {lo} and tcp.DstPort <= {hi}) or "
            f" (udp and udp.DstPort >= {lo} and udp.DstPort <= {hi}) or "
            f" (icmp and icmp.Type == 0))",
            layer=pydivert.Layer.NETWORK,
        )
        self._lock = threading.RLock()
        self._by_client: dict[tuple, Mapping] = {}
        self._by_port: dict[tuple[str, int], Mapping] = {}
        self._icmp_by_id: dict[int, Mapping] = {}
        self._next_port = port_range[0]
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._public_net = ipaddress.IPv4Network(self.cfg.network, strict=False)
        self.mac_by_ip: dict[str, str] = {}
        # callback (payload, client_ip) -> resposta DNS; configurado pelo Service
        self.dns_udp_handler = None
        self._local_addrs: set[str] = set()
        self._local_ifindex: dict[str, int] = {}
        self._refresh_local()

    # ---------- ciclo ----------
    def start(self) -> None:
        self._ap.open()
        self._fw.open()
        self._co.open()
        self._up.open()
        for target in (self._loop_ap, self._loop_fw, self._loop_co, self._loop_up, self._flush_loop):
            t = threading.Thread(target=target, daemon=True)
            t.start()
            self._threads.append(t)
        log.info("NAT ativo: %s <-> %s (portas %s-%s; layers NETWORK + NETWORK_FORWARD)",
                 self.cfg.network, self.public_ip, *self.port_range)

    def stop(self) -> None:
        self._stop.set()
        self._flush(force=True)
        for h in (self._ap, self._fw, self._co, self._up):
            try:
                h.close()
            except Exception:
                pass

    # ---------- util ----------
    def _local(self, ip: str) -> bool:
        try:
            return ipaddress.IPv4Address(ip) in self._public_net
        except Exception:
            return False

    def _refresh_local(self) -> None:
        """Endereços IPv4 que o próprio host possui -> ifIndex."""
        try:
            table = local_ip_table()
        except Exception:
            table = {}
        self._local_addrs = set(table)
        self._local_ifindex = table

    @staticmethod
    def _is_multicast(ip: str) -> bool:
        try:
            return ipaddress.IPv4Address(ip).is_multicast or ip == "255.255.255.255"
        except Exception:
            return False

    def _mac_for(self, ip: str) -> str | None:
        mac = self.mac_by_ip.get(ip)
        if mac:
            return mac
        c = self.store.client_by_ip(ip)
        if c:
            self.mac_by_ip[ip] = c["mac"]
            return c["mac"]
        return None

    def _alloc_port(self) -> int:
        for _ in range(self.port_range[1] - self.port_range[0]):
            p = self._next_port
            self._next_port += 1
            if self._next_port >= self.port_range[1]:
                self._next_port = self.port_range[0]
            if ("tcp", p) not in self._by_port and ("udp", p) not in self._by_port:
                return p
        raise RuntimeError("portas NAT esgotadas")

    # ---------- handlers ----------
    @staticmethod
    def _pkt_desc(pkt) -> str:
        try:
            ip = pkt.ipv4
            if pkt.tcp is not None:
                return (f"tcp {ip.src_addr}:{pkt.tcp.src_port} -> "
                        f"{ip.dst_addr}:{pkt.tcp.dst_port} flags=0x{pkt.tcp.control_bits:02x}")
            if pkt.udp is not None:
                return (f"udp {ip.src_addr}:{pkt.udp.src_port} -> "
                        f"{ip.dst_addr}:{pkt.udp.dst_port}")
            if pkt.icmp is not None:
                return f"icmp {ip.src_addr} -> {ip.dst_addr} type={pkt.icmp.type}"
            return f"ip proto={ip.protocol} {ip.src_addr} -> {ip.dst_addr}"
        except Exception:
            return "?"

    def _loop_ap(self) -> None:
        while not self._stop.is_set():
            try:
                pkt = self._ap.recv()
            except (OSError, RuntimeError):
                break
            log.debug("AP RX dir=%s if=%s len=%d %s", pkt.direction, pkt.interface,
                      len(pkt.raw), self._pkt_desc(pkt))
            try:
                self._handle_client(pkt)
            except Exception as e:
                log.debug("erro NAT cliente: %s", e, exc_info=True)
                self._pass(pkt)

    def _loop_fw(self) -> None:
        """Trafego dos clientes roteado pelo host (internet)."""
        while not self._stop.is_set():
            try:
                pkt = self._fw.recv()
            except (OSError, RuntimeError):
                break
            log.debug("FW RX dir=%s if=%s len=%d %s", pkt.direction, pkt.interface,
                      len(pkt.raw), self._pkt_desc(pkt))
            try:
                self._handle_client(pkt)
            except Exception as e:
                log.debug("erro NAT forward: %s", e, exc_info=True)
                self._pass(pkt)

    def _loop_up(self) -> None:
        while not self._stop.is_set():
            try:
                pkt = self._up.recv()
            except (OSError, RuntimeError):
                break
            try:
                self._handle_public(pkt)
            except Exception as e:
                log.debug("erro NAT retorno: %s", e, exc_info=True)
                self._pass(pkt, self.uplink_ifindex)

    def _loop_co(self) -> None:
        """Tráfego gerado pelo próprio host com IP da faixa do hotspot."""
        while not self._stop.is_set():
            try:
                pkt = self._co.recv()
            except (OSError, RuntimeError):
                break
            try:
                self._handle_client(pkt)
            except Exception as e:
                log.debug("erro NAT host: %s", e, exc_info=True)
                self._pass(pkt, self.uplink_ifindex)

    def _pass(self, pkt, ifindex: int | None = None) -> None:
        """Devolve o pacote ao stack sem traducao, preservando a direcao."""
        try:
            forwarded = pkt.layer == pydivert.Layer.NETWORK_FORWARD
            pkt.layer = pydivert.Layer.NETWORK
            if forwarded:
                # pacote roteado (nao destinado ao host): segue como OUTBOUND
                # na interface de saida sem passar pelo NAT.  Se o destino e'
                # a propria rede do hotspot (cliente->cliente/multicast) a
                # saida correta e' a interface do AP, nao o uplink.
                try:
                    dst = pkt.ipv4.dst_addr
                except Exception:
                    dst = ""
                local_dst = bool(dst) and (self._local(dst) or self._is_multicast(dst))
                pkt.direction = pydivert.Direction.OUTBOUND
                pkt.interface = (self.ap_ifindex if local_dst
                                 else (ifindex or self.uplink_ifindex), 0)
                self._ap.send(pkt, recalculate_checksum=False)
                return
            if pkt.direction == pydivert.Direction.OUTBOUND:
                self._ap.send(pkt, recalculate_checksum=False)
                return
            pkt.direction = pydivert.Direction.INBOUND
            if ifindex is not None:
                pkt.interface = (ifindex, 0)
            self._ap.send(pkt, recalculate_checksum=False)
        except Exception:
            pass

    # ---------- ICMP ----------
    @staticmethod
    def _icmp_off(pkt) -> int:
        return (pkt.raw[0] & 0x0F) * 4

    def _icmp_id(self, pkt) -> int:
        return struct.unpack_from("!H", pkt.raw, self._icmp_off(pkt) + 4)[0]

    def _set_icmp_id(self, pkt, ident: int) -> None:
        off = self._icmp_off(pkt)
        raw = bytearray(pkt.raw)
        struct.pack_into("!H", raw, off + 4, ident)
        raw[off + 2:off + 4] = b"\x00\x00"
        struct.pack_into("!H", raw, off + 2, _checksum(bytes(raw[off:])))
        pkt.raw = raw

    def _handle_client(self, pkt) -> None:
        ip = pkt.ipv4
        src, dst = ip.src_addr, ip.dst_addr
        # DNS UDP para o gateway: respondido pelo DnsProxy em memoria.  O
        # ICS/SharedAccess tambem escuta UDP 53 no gateway e roubaria as
        # consultas do socket; entregar direto pelo WinDivert garante que o
        # DNS classico do ash-connect (com adblock) responda.
        if (pkt.udp is not None and dst == self.cfg.gateway
                and pkt.udp.dst_port == 53 and pkt.udp.src_port != 53):
            self._handle_gateway_dns(pkt)
            return
        # tráfego para a própria rede/roteador não é NATeado
        if self._local(dst) or self._is_multicast(dst):
            self._pass(pkt)
            return
        # fragmentos: deixa passar (não reescrevemos offset > 0)
        if ip.frag_offset:
            self._pass(pkt)
            return

        if pkt.tcp is not None:
            self._nat_out(pkt, "tcp", src, pkt.tcp.src_port, dst, pkt.tcp.dst_port)
        elif pkt.udp is not None:
            self._nat_out(pkt, "udp", src, pkt.udp.src_port, dst, pkt.udp.dst_port)
        elif pkt.icmp is not None:
            ic = pkt.icmp
            if ic.type in (8, 0):  # echo request/reply
                cid = self._icmp_id(pkt)
                key = ("icmp", src, cid, dst, 0)
                m = self._mapping(key, src, cid, dst, 0, "icmp", 0)
                self._set_icmp_id(pkt, m.pub_port)
                pkt.ipv4.src_addr = self.public_ip
                m.bytes_out += pkt.ipv4.packet_len
                m.last = time.time()
                self._emit(pkt, self.uplink_ifindex)
            else:
                self._pass(pkt)
        else:
            self._pass(pkt)

    def _handle_gateway_dns(self, pkt) -> None:
        handler = self.dns_udp_handler
        if handler is None:
            self._pass(pkt)
            return
        data = bytes(pkt.payload or b"")
        client_ip = pkt.ipv4.src_addr
        client_port = pkt.udp.src_port

        def work() -> None:
            try:
                reply = handler(data, client_ip)
            except Exception as e:
                log.debug("erro DNS do cliente %s: %s", client_ip, e)
                return
            if not reply:
                return
            try:
                raw = build_udp_reply_raw(self.cfg.gateway, 53, client_ip,
                                          client_port, reply)
                out = pydivert.Packet(
                    raw=raw, interface=(self.ap_ifindex, 0),
                    direction=pydivert.Direction.OUTBOUND,
                    layer=pydivert.Layer.NETWORK,
                )
                self._ap.send(out, recalculate_checksum=True)
            except Exception as e:
                log.warning("erro enviando resposta DNS para %s: %s", client_ip, e)

        threading.Thread(target=work, daemon=True).start()

    def _nat_out(self, pkt, proto: str, src: str, sport: int, dst: str, dport: int) -> None:
        key = (proto, src, sport, dst, dport)
        m = self._mapping(key, src, sport, dst, dport, proto, dport)
        # L7: SNI / HTTP (acumula o começo do stream TCP até identificar)
        payload = bytes(pkt.payload or b"")
        if payload and m.domain is None and proto == "tcp":
            if dport in (443, 8443) or dport in (80, 8080, 8000):
                if len(m.buf) < 4096:
                    m.buf = (m.buf + payload)[:4096]
                if dport in (443, 8443):
                    name = sni.parse_tls_sni(m.buf)
                    if name:
                        self._set_domain(m, name, "sni")
                        m.buf = b""
                else:
                    req = sni.parse_http_request(m.buf)
                    if req:
                        self._set_domain(m, req["host"], "http")
                        self.store.add_http(m.mac, m.client_ip, req["host"], req["path"],
                                            req["method"], req["ua"])
                        m.buf = b""
        if m.domain is None:
            name = self.store.recent_dns_ip_map(dst)
            if name:
                self._set_domain(m, name, "dns")
        # tradução
        if proto == "tcp":
            pkt.tcp.src_port = m.pub_port
        elif proto == "udp":
            pkt.udp.src_port = m.pub_port
        pkt.ipv4.src_addr = self.public_ip
        m.bytes_out += pkt.ipv4.packet_len
        m.last = time.time()
        self._emit(pkt, self.uplink_ifindex)

    def _handle_public(self, pkt) -> None:
        ip = pkt.ipv4
        if ip.frag_offset:
            self._pass(pkt, self.uplink_ifindex)
            return
        if pkt.tcp is not None:
            m = self._by_port.get(("tcp", pkt.tcp.dst_port))
            if not m:
                self._pass(pkt, self.uplink_ifindex)
                return
            pkt.tcp.dst_port = m.client_port
        elif pkt.udp is not None:
            m = self._by_port.get(("udp", pkt.udp.dst_port))
            if not m:
                self._pass(pkt, self.uplink_ifindex)
                return
            pkt.udp.dst_port = m.client_port
        elif pkt.icmp is not None:
            m = self._icmp_by_id.get(self._icmp_id(pkt))
            if not m:
                self._pass(pkt, self.uplink_ifindex)
                return
            self._set_icmp_id(pkt, m.client_port)
        else:
            self._pass(pkt, self.uplink_ifindex)
            return
        if m.proto == "tcp" and m.dst_port in (80, 8080, 8000) and m.resp_status is None:
            self._log_http_response(m, pkt)
        pkt.ipv4.dst_addr = m.client_ip
        m.bytes_in += pkt.ipv4.packet_len
        m.last = time.time()
        if pkt.tcp is not None and (pkt.tcp.rst or pkt.tcp.fin):
            m.closed = True
        if m.client_ip in self._local_addrs:
            # cliente é o próprio host (ex.: app local usando a faixa do AP):
            # entrega como inbound na interface que possui o endereço
            self._emit_in(pkt, self._local_ifindex.get(m.client_ip, self.ap_ifindex))
        else:
            self._emit(pkt, self.ap_ifindex)

    def _emit(self, pkt, ifindex: int) -> None:
        # a injecao e' sempre feita pelo handle NETWORK (_ap): pacotes vindos
        # do layer NETWORK_FORWARD precisam voltar ao layer NETWORK antes.
        pkt.layer = pydivert.Layer.NETWORK
        pkt.direction = pydivert.Direction.OUTBOUND
        pkt.interface = (ifindex, 0)
        self._ap.send(pkt, recalculate_checksum=True)

    def _emit_in(self, pkt, ifindex: int) -> None:
        pkt.layer = pydivert.Layer.NETWORK
        pkt.direction = pydivert.Direction.INBOUND
        pkt.interface = (ifindex, 0)
        self._ap.send(pkt, recalculate_checksum=True)

    def _log_http_response(self, m: Mapping, pkt) -> None:
        """Registra a linha de status HTTP devolvida ao cliente (evidencia de
        conectividade real; ex.: 204 do generate_204 do Android)."""
        try:
            payload = bytes(pkt.payload or b"")
            if not payload.startswith(b"HTTP/"):
                return
            first = payload.split(b"\r\n", 1)[0].decode("latin-1", "replace")
            parts = first.split(" ", 2)
            if len(parts) < 2:
                return
            status = int(parts[1])
        except Exception:
            return
        m.resp_status = status
        name = m.domain or f"{m.dst_ip}:{m.dst_port}"
        log.info("HTTP RESP %s %s (cliente %s)", status, name, m.client_ip)

    def _set_domain(self, m: Mapping, name: str, source: str) -> None:
        m.domain = name
        m.domain_source = source
        if m.flow_id:
            self.store.update_flow(m.flow_id, domain=name, source=source)

    # ---------- tabela ----------
    def _mapping(self, key, client_ip, client_port, dst_ip, dst_port,
                 proto, pub_hint) -> Mapping:
        with self._lock:
            m = self._by_client.get(key)
            if m:
                return m
            pub_port = self._alloc_port() if proto != "icmp" else self._alloc_icmp_id()
            mac = self._mac_for(client_ip)
            flow_id = self.store.add_flow(mac, client_ip, proto, dst_ip, dst_port, None, None)
            m = Mapping(proto=proto, client_ip=client_ip, client_port=client_port,
                        pub_port=pub_port, dst_ip=dst_ip, dst_port=dst_port,
                        mac=mac, flow_id=flow_id)
            self._by_client[key] = m
            self._by_port[(proto, pub_port)] = m
            if proto == "icmp":
                self._icmp_by_id[pub_port] = m
            log.info("NAT %s %s:%s -> %s:%s (porta %s)", proto, client_ip, client_port,
                     dst_ip, dst_port, pub_port)
            return m

    def _alloc_icmp_id(self) -> int:
        for _ in range(65535):
            p = self._next_port & 0xFFFF
            self._next_port += 1
            if p not in self._icmp_by_id and p != 0:
                return p
        return 12345

    # ---------- persistência ----------
    def _flush_loop(self) -> None:
        while not self._stop.wait(FLUSH_INTERVAL):
            self._refresh_local()
            self._flush()

    def _flush(self, force: bool = False) -> None:
        now = time.time()
        expired = []
        with self._lock:
            for key, m in list(self._by_client.items()):
                timeout = {"tcp": TCP_TIMEOUT, "udp": UDP_TIMEOUT, "icmp": ICMP_TIMEOUT}[m.proto]
                if m.closed or now - m.last > timeout:
                    expired.append((key, m))
        for key, m in expired:
            self.store.update_flow(m.flow_id, m.bytes_out, m.bytes_in,
                                   domain=m.domain, source=m.domain_source, closed=True)
            self.store.add_client_bytes(m.mac, m.client_ip, m.bytes_out, m.bytes_in)
            if m.mac:
                self.mac_by_ip[m.client_ip] = m.mac
            with self._lock:
                self._by_client.pop(key, None)
                self._by_port.pop((m.proto, m.pub_port), None)
                self._icmp_by_id.pop(m.pub_port, None)
        # atualiza os que continuam ativos
        with self._lock:
            active = list(self._by_client.values())
        for m in active:
            self.store.update_flow(m.flow_id, m.bytes_out, m.bytes_in,
                                   domain=m.domain, source=m.domain_source)
            m.bytes_out = 0
            m.bytes_in = 0
