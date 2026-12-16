"""Proxy DNS com registro de consultas (o "histórico do que o aparelho acessa")."""
from __future__ import annotations

import logging
import socket
import struct
import threading
import time

import pydivert
from dnslib import DNSRecord, QTYPE, RCODE, RR, A, AAAA

from .adblock import AdblockEngine
from .config import Config
from .db import Store

log = logging.getLogger("ashconnect.dns")


def build_udp_reply_raw(src_ip: str, src_port: int, dst_ip: str, dst_port: int,
                        payload: bytes, ident: int = 0) -> bytes:
    """Monta IP+UDP IPv4 com payload DNS (checksums zerados; o WinDivert
    recalcula ao injetar com recalculate_checksum=True)."""
    udp_len = 8 + len(payload)
    total = 20 + udp_len
    iph = struct.pack(
        "!BBHHHBBH4s4s", 0x45, 0, total, ident & 0xFFFF, 0x4000, 64, 17, 0,
        socket.inet_aton(src_ip), socket.inet_aton(dst_ip),
    )
    udph = struct.pack("!HHHH", src_port, dst_port, udp_len, 0)
    return iph + udph + payload


class DnsProxy:
    def __init__(self, cfg: Config, store: Store, upstream_ifindex: int | None = None,
                 adblock: AdblockEngine | None = None, ap_ifindex: int | None = None):
        self.cfg = cfg
        self.store = store
        self.upstream_ifindex = upstream_ifindex
        self.ap_ifindex = ap_ifindex
        self.adblock = adblock
        self.upstreams = cfg.upstream_dns or []
        self._udp: socket.socket | None = None
        self._tcp: socket.socket | None = None
        self._wd: pydivert.WinDivert | None = None
        self._wd_stop = threading.Event()
        self._wd_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._mac_by_ip = {}

    def set_client_map(self, mac_by_ip: dict[str, str]) -> None:
        self._mac_by_ip = mac_by_ip

    # ---------- upstream ----------
    @staticmethod
    def detect_upstreams(ifindex: int | None = None) -> list[str]:
        """Detecta servidores DNS do adaptador de uplink (não dos túneis/VPN)."""
        import re
        import subprocess
        servers: list[str] = []
        cmd = (
            f"Get-DnsClientServerAddress -InterfaceIndex {ifindex} -AddressFamily IPv4 | "
            f"ForEach-Object {{ $_.ServerAddresses }}"
            if ifindex else
            "Get-DnsClientServerAddress -AddressFamily IPv4 | "
            "Where-Object {$_.ServerAddresses} | ForEach-Object { $_.ServerAddresses }"
        )
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command", cmd],
                capture_output=True, text=True, timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).stdout
            for line in out.splitlines():
                ip = line.strip().split()[0] if line.strip() else ""
                if re.match(r"^\d{1,3}(\.\d{1,3}){3}$", ip) and ip not in servers and ip != "127.0.0.1":
                    servers.append(ip)
        except Exception as e:
            log.warning("falha detectando DNS upstream: %s", e)
        if not servers:
            servers = ["1.1.1.1", "8.8.8.8"]
        return servers

    def _forward(self, query: bytes) -> tuple[bytes | None, float]:
        last = None
        for srv in self.upstreams:
            t0 = time.time()
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(2.5)
            try:
                s.sendto(query, (srv, 53))
                data, _ = s.recvfrom(4096)
                return data, (time.time() - t0) * 1000
            except OSError as e:
                last = e
            finally:
                s.close()
        return None, 0.0

    # ---------- ciclo ----------
    def start(self) -> None:
        if not self.upstreams:
            self.upstreams = self.detect_upstreams(self.upstream_ifindex)
        self._udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._udp.bind((self.cfg.gateway, 53))
        self._udp.settimeout(0.5)
        self._tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._tcp.bind((self.cfg.gateway, 53))
        self._tcp.listen(32)
        self._tcp.settimeout(0.5)
        for target in (self._loop_udp, self._loop_tcp):
            t = threading.Thread(target=target, daemon=True)
            t.start()
            self._threads.append(t)
        # O ICS/SharedAccess tambem usa UDP 53 no gateway (para o proxy DNS
        # dele) e rouba as consultas do socket.  Interceptamos com WinDivert
        # as consultas UDP 53 geradas pelo proprio host para o gateway e
        # respondemos diretamente (o trafego dos clientes do AP e tratado no
        # NatEngine, que tambem chama handle_wire()).
        try:
            self._wd = pydivert.WinDivert(
                f"outbound and udp and udp.DstPort == 53 and ip.DstAddr == {self.cfg.gateway}",
                layer=pydivert.Layer.NETWORK,
            )
            self._wd.open()
            self._wd_thread = threading.Thread(target=self._wd_loop, name="dns-local", daemon=True)
            self._wd_thread.start()
        except Exception as e:
            log.warning("DNS: interceptador WinDivert local nao iniciou: %s", e)
            self._wd = None
        log.info("DNS em %s:53 -> %s", self.cfg.gateway, ", ".join(self.upstreams))

    def stop(self) -> None:
        self._stop.set()
        self._wd_stop.set()
        for h in (self._udp, self._tcp, self._wd):
            if h:
                try:
                    h.close()
                except Exception:
                    pass
        if self._wd_thread:
            self._wd_thread.join(timeout=2)

    # ---------- loops ----------
    def _loop_udp(self) -> None:
        while not self._stop.is_set():
            try:
                data, addr = self._udp.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._serve_udp, args=(data, addr), daemon=True).start()

    def _serve_udp(self, data: bytes, addr) -> None:
        try:
            reply = self._handle(data, addr[0])
        except Exception as e:
            log.warning("erro DNS: %s", e)
            return
        if reply:
            try:
                self._udp.sendto(reply, addr)
            except OSError:
                pass

    def handle_wire(self, data: bytes, client_ip: str) -> bytes | None:
        """Processa uma consulta DNS capturada pelo WinDivert (cliente do AP)
        e devolve a resposta pronta para injetar de volta."""
        return self._handle(data, client_ip)

    def _wd_loop(self) -> None:
        """Responde consultas UDP 53 do proprio host para o gateway, que o
        ICS (SharedAccess) intercepta em UDP 53 antes do nosso socket."""
        while not self._wd_stop.is_set() and not self._stop.is_set():
            try:
                pkt = self._wd.recv()
            except (OSError, RuntimeError):
                break
            try:
                data = bytes(pkt.payload or b"")
                src_ip = pkt.ipv4.src_addr
                src_port = pkt.udp.src_port
                reply = self._handle(data, src_ip)
                if not reply:
                    continue
                raw = build_udp_reply_raw(self.cfg.gateway, 53, src_ip, src_port, reply)
                out = pydivert.Packet(
                    raw=raw, interface=pkt.interface,
                    direction=pydivert.Direction.INBOUND,
                    layer=pydivert.Layer.NETWORK,
                )
                self._wd.send(out, recalculate_checksum=True)
            except Exception as e:
                log.warning("erro DNS local (WinDivert): %s", e)

    def _loop_tcp(self) -> None:
        while not self._stop.is_set():
            try:
                conn, addr = self._tcp.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._serve_tcp, args=(conn, addr), daemon=True).start()

    def _serve_tcp(self, conn: socket.socket, addr) -> None:
        try:
            conn.settimeout(3)
            head = conn.recv(2)
            if len(head) < 2:
                return
            ln = int.from_bytes(head, "big")
            data = b""
            while len(data) < ln:
                chunk = conn.recv(ln - len(data))
                if not chunk:
                    return
                data += chunk
            reply = self._handle(data, addr[0])
            if reply:
                conn.sendall(len(reply).to_bytes(2, "big") + reply)
        except Exception as e:
            log.debug("erro DNS TCP: %s", e)
        finally:
            conn.close()

    # ---------- lógica ----------
    def _handle(self, data: bytes, client_ip: str) -> bytes | None:
        query = DNSRecord.parse(data)
        q = query.questions[0]
        qname = str(q.qname).rstrip(".")
        qtype = QTYPE.get(q.qtype, str(q.qtype))
        mac = self._mac_by_ip.get(client_ip)

        # Descoberta de resolvedor designado (DDR, RFC 9462): o Android
        # consulta _dns.resolver.arpa para descobrir DoT/DoH do resolvedor
        # upstream e passa a falar direto com ele, furando o adblock.  Aqui
        # respondemos NOERROR sem respostas (NODATA) para o aparelho continuar
        # usando o DNS classico do gateway.
        if qname.lower() == "_dns.resolver.arpa":
            resp = query.reply()
            resp.header.rcode = RCODE.NOERROR
            try:
                self.store.add_dns(mac, client_ip, qname, qtype, "NODATA", [], 0.0)
            except Exception as e:
                log.warning("DNS: falha registrando DDR: %s", e)
            log.info("DNS %s %s %s -> NODATA (DDR desabilitado)", client_ip, qname, qtype)
            return resp.pack()

        # Adblock DNS-level: domínio bloqueado é respondido pelo próprio
        # hotspot (sinkhole 0.0.0.0 / :: / NODATA) antes de consultar upstream.
        if self.adblock is not None:
            try:
                match = self.adblock.check(qname)
            except Exception as e:
                log.warning("adblock: erro avaliando %s: %s", qname, e)
                match = None
            if match is not None and match.action == "block":
                return self._blocked_reply(query, client_ip=client_ip, mac=mac,
                                           qname=qname, qtype=qtype, match=match)

        upstream, latency = self._forward(data)
        if upstream is None:
            # falha total: responde SERVFAIL mantendo o ID
            try:
                resp = query.reply()
                resp.header.rcode = RCODE.SERVFAIL
                self.store.add_dns(mac, client_ip, qname, qtype, "SERVFAIL", [], latency)
                return resp.pack()
            except Exception:
                return None

        answers: list[str] = []
        try:
            resp = DNSRecord.parse(upstream)
            for rr in resp.rr:
                answers.append(str(rr.rdata))
            rcode = RCODE.get(resp.header.rcode, str(resp.header.rcode))
        except Exception as e:
            log.debug("resposta DNS ilegivel: %s", e)
            rcode = "PARSE_ERROR"

        # IPv4 em respostas: associa IP -> nome para nomear fluxos depois
        self.store.add_dns(mac, client_ip, qname, qtype, rcode, answers, latency)
        if answers:
            log.info("DNS %s %s %s -> %s", client_ip, qname, qtype, ", ".join(answers[:3]))
        return upstream

    def _blocked_reply(self, query: DNSRecord, *, client_ip: str, mac: str | None,
                       qname: str, qtype: str, match) -> bytes:
        """Resposta sinkhole para domínio bloqueado (sem consultar upstream)."""
        answers: list[str] = []
        resp = query.reply()
        try:
            if qtype == "A":
                resp.add_answer(RR(query.q.qname, QTYPE.A, rdata=A("0.0.0.0"), ttl=60))
                answers.append("0.0.0.0")
            elif qtype == "AAAA":
                resp.add_answer(RR(query.q.qname, QTYPE.AAAA, rdata=AAAA("::"), ttl=60))
                answers.append("::")
            # outros tipos (HTTPS, SVCB, MX, TXT, ...): NOERROR sem resposta (NODATA)
            resp.header.rcode = RCODE.NOERROR
        except Exception as e:
            log.warning("adblock: falha montando sinkhole para %s: %s", qname, e)
        try:
            self.store.add_dns(mac, client_ip, qname, qtype, "BLOCKED", answers, 0.0)
            self.store.adblock_record_hit(mac, client_ip, qname, qtype, match.domain, match.rule_id)
        except Exception as e:
            log.warning("adblock: falha registrando bloqueio %s: %s", qname, e)
        log.info("ADBLOCK BLOCK %s %s %s rule=%s", client_ip, qname, qtype, match.domain)
        return resp.pack()
