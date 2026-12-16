"""Teste do caminho completo de um cliente Wi-Fi pelo AP (ifIndex do AP).

Injeta um pacote INBOUND na interface do AP com IP de origem da faixa do
hotspot (igual ao trafego que chega do telefone) para um destino externo
(1.1.1.1:53), e verifica no SQLite se o NAT traduziu, enviou pelo uplink,
recebeu a resposta real e devolveu ao cliente (bytes_in > 0).

Uso (elevado):
    python tools\\test_ap_nat.py [ap_ifindex] [client_ip] [dst_ip] [dst_port]
"""
from __future__ import annotations

import random
import socket
import sqlite3
import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pydivert  # noqa: E402

DB = ROOT / "state" / "ashconnect.db"


def checksum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\x00"
    s = 0
    for i in range(0, len(data), 2):
        s += (data[i] << 8) | data[i + 1]
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return (~s) & 0xFFFF


def build_dns_query(qname: str, qid: int) -> bytes:
    q = b"".join(bytes([len(p)]) + p.encode() for p in qname.split(".")) + b"\x00"
    return struct.pack("!HHHHHH", qid, 0x0100, 1, 0, 0, 0) + q + struct.pack("!HH", 1, 1)


def build_ip_udp(src: str, sport: int, dst: str, dport: int, payload: bytes) -> bytes:
    udp = struct.pack("!HHHH", sport, dport, 8 + len(payload), 0) + payload
    total = 20 + len(udp)
    ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, total, random.randint(1, 60000), 0, 64, 17, 0,
                     socket.inet_aton(src), socket.inet_aton(dst))
    ip = ip[:10] + struct.pack("!H", checksum(ip)) + ip[12:]
    return ip + udp


def main() -> int:
    ap_if = int(sys.argv[1]) if len(sys.argv) > 1 else 15
    client_ip = sys.argv[2] if len(sys.argv) > 2 else "192.168.137.150"
    dst_ip = sys.argv[3] if len(sys.argv) > 3 else "1.1.1.1"
    dst_port = int(sys.argv[4]) if len(sys.argv) > 4 else 53
    qid = random.randint(1, 0xFFFE)

    payload = build_dns_query("example.org", qid) if dst_port == 53 else b"ash-connect-ap-nat"
    raw = build_ip_udp(client_ip, 40053, dst_ip, dst_port, payload)

    inj = pydivert.WinDivert("ifIdx == 9999")
    inj.open()
    try:
        pkt = pydivert.Packet(raw, (ap_if, 0), pydivert.Direction.INBOUND)
        inj.send(pkt, recalculate_checksum=False)
        print(f"injetado INBOUND ifIndex={ap_if} UDP {client_ip}:40053 -> {dst_ip}:{dst_port} "
              f"len={len(raw)}")
    finally:
        inj.close()

    deadline = time.time() + 5
    row = None
    while time.time() < deadline:
        con = sqlite3.connect(DB)
        row = con.execute(
            "select id, proto, dst_ip, dst_port, bytes_out, bytes_in, domain "
            "from flows where ip=? and dst_ip=? and dst_port=? order by id desc limit 1",
            (client_ip, dst_ip, dst_port)).fetchone()
        con.close()
        if row and row[5] > 0:
            break
        time.sleep(0.3)

    if not row:
        print(f"FALHA: nenhum fluxo NAT criado para {client_ip} -> {dst_ip}:{dst_port}")
        print("RESULT=FAIL")
        return 1
    print(f"fluxo NAT: id={row[0]} proto={row[1]} dst={row[2]}:{row[3]} "
          f"bytes_out={row[4]} bytes_in={row[5]} domain={row[6]}")
    # limpa o fluxo sintético do IP de teste (não deixa rastro no painel)
    con = sqlite3.connect(DB)
    con.execute("delete from flows where ip=? and mac is null", (client_ip,))
    con.commit()
    con.close()
    if row[5] > 0:
        print(f"OK: resposta real de {dst_ip}:{dst_port} voltou pelo uplink e foi entregue a {client_ip}")
        print("RESULT=OK")
        return 0
    print("FALHA: pacote saiu mas nenhuma resposta retornou ao cliente")
    print("RESULT=FAIL")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
