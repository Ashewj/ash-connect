"""Teste de entrada de pacote pelo AP (ifIndex do AP) ate o servico local.

Injeta um DNS query INBOUND na interface do AP com IP de origem da faixa do
hotspot (como o telefone faz) e verifica se o proxy DNS (192.168.137.1:53)
recebeu e registrou a consulta no SQLite.  Prova o caminho:

    pacote INBOUND ifIndex=AP -> NAT/WinDivert pass-through -> firewall do
    Windows -> socket 192.168.137.1:53 -> registro no banco

Uso (elevado):
    python tools\\test_ap_inbound.py [ap_ifindex] [client_ip] [qname]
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
    qname = sys.argv[3] if len(sys.argv) > 3 else "example.org"
    qid = random.randint(1, 0xFFFE)

    raw = build_ip_udp(client_ip, 40053, "192.168.137.1", 53, build_dns_query(qname, qid))
    started = time.time()

    # handle "vazio": usado apenas para injetar o pacote INBOUND na interface do AP
    inj = pydivert.WinDivert("ifIdx == 9999")
    inj.open()
    try:
        pkt = pydivert.Packet(raw, (ap_if, 0), pydivert.Direction.INBOUND)
        sent = inj.send(pkt, recalculate_checksum=False)
        print(f"injetado INBOUND ifIndex={ap_if} {client_ip}:40053 -> 192.168.137.1:53 "
              f"qname={qname} qid=0x{qid:04x} bytes={sent}")
    finally:
        inj.close()

    time.sleep(2.0)
    con = sqlite3.connect(DB)
    row = con.execute(
        "select id, datetime(ts,'unixepoch','localtime'), qname, qtype, rcode, answers "
        "from dns where ip=? order by id desc limit 1", (client_ip,)).fetchone()
    # remove a consulta sintética do IP de teste (não deixa rastro no painel)
    con.execute("delete from dns where ip=? and qname=? and ts>=?",
                (client_ip, qname, started))
    con.commit()
    con.close()
    if not row:
        print(f"FALHA: nenhuma consulta DNS de {client_ip} chegou ao proxy 192.168.137.1:53")
        print("RESULT=FAIL")
        return 1
    print(f"OK: proxy DNS recebeu de {client_ip}: id={row[0]} {row[1]} {row[2]} {row[3]} "
          f"rcode={row[4]} answers={row[5][:80]}")
    print("RESULT=OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
