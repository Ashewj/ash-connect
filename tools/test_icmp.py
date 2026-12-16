"""Teste end-to-end do NAT de ICMP do ash-connect com pacotes REAIS.

Dá ao host o endereço 192.168.137.100 (mesma faixa do pool do hotspot), abre um
socket ICMP cru com esse source e envia echo requests para um destino público.
O NAT do ash-connect precisa:

  * traduzir o identificador ICMP para um id público (faixa própria);
  * reescrever o IP de origem para o IP do uplink;
  * na volta, traduzir o id de volta e entregar o echo reply ao cliente;
  * registrar o fluxo (proto=icmp) no SQLite com bytes de ida/volta.

Uso (elevado):  python tools\\test_icmp.py [ap_ifindex] [uplink_ifindex]

O IP de teste 192.168.137.100 e os fluxos sintéticos são removidos ao final.
"""
from __future__ import annotations

import socket
import struct
import sys
import time

AP_IFINDEX = int(sys.argv[1]) if len(sys.argv) > 1 else 15
UP_IFINDEX = int(sys.argv[2]) if len(sys.argv) > 2 else 4
CLIENT_IP = "192.168.137.100"
TARGET = "1.1.1.1"
ICMP_ID = 0x4141


def cleanup_client_ip() -> None:
    import subprocess

    ps = (
        f"Get-NetIPAddress -IPAddress {CLIENT_IP} -ErrorAction SilentlyContinue | "
        f"Remove-NetIPAddress -Confirm:$false -ErrorAction SilentlyContinue"
    )
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
        capture_output=True, text=True, timeout=60,
    )
    try:
        import sqlite3

        con = sqlite3.connect(r"C:\dev\internet\ash-connect\state\ashconnect.db", timeout=10)
        con.execute("delete from flows where ip=? and mac is null", (CLIENT_IP,))
        con.commit()
        con.close()
    except Exception as e:
        print(f"   (aviso: limpeza do banco: {e})")
    print(f"limpeza: IP {CLIENT_IP} removido do host e fluxos sintéticos apagados")


def _local_ips() -> set[str]:
    import psutil

    addrs = set()
    for snics in psutil.net_if_addrs().values():
        for sn in snics:
            if sn.family == socket.AF_INET and sn.address:
                addrs.add(sn.address)
    return addrs


def ensure_client_ip() -> bool:
    """Garante CLIENT_IP no uplink (mesma lógica de tools/test_nat.py)."""
    import subprocess

    ps = (
        f"Get-NetIPAddress -IPAddress {CLIENT_IP} -ErrorAction SilentlyContinue | "
        f"Where-Object {{ $_.InterfaceIndex -ne {UP_IFINDEX} }} | "
        f"Remove-NetIPAddress -Confirm:$false -ErrorAction SilentlyContinue;"
        f"$a = Get-NetIPAddress -IPAddress {CLIENT_IP} -InterfaceIndex {UP_IFINDEX} "
        f"-ErrorAction SilentlyContinue;"
        f"if (-not $a) {{ New-NetIPAddress -InterfaceIndex {UP_IFINDEX} "
        f"-IPAddress {CLIENT_IP} -PrefixLength 32 | Out-Null; 'ADDED' }} else {{ 'EXISTS' }}"
    )
    out = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
        capture_output=True, text=True, timeout=60,
    )
    txt = (out.stdout or "").strip()
    print(f"  ip {CLIENT_IP}: {txt or out.stderr.strip()}")
    if out.returncode != 0:
        return False
    for _ in range(40):
        if CLIENT_IP in _local_ips():
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                probe.bind((CLIENT_IP, 0))
                probe.close()
                return True
            except OSError:
                probe.close()
        time.sleep(0.25)
    return False


def _checksum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\x00"
    s = sum(struct.unpack("!%dH" % (len(data) // 2), data))
    s = (s >> 16) + (s & 0xFFFF)
    s += s >> 16
    return (~s) & 0xFFFF


def echo_request(seq: int, payload: bytes = b"ash-connect-icmp") -> bytes:
    header = struct.pack("!BBHHH", 8, 0, 0, ICMP_ID, seq)
    body = header + payload
    csum = _checksum(body)
    return struct.pack("!BBHHH", 8, 0, csum, ICMP_ID, seq) + payload


def main() -> int:
    print(f"AP ifIndex {AP_IFINDEX} | uplink ifIndex {UP_IFINDEX} | cliente {CLIENT_IP}")
    if not ensure_client_ip():
        print("FALHA: não foi possível dar o IP de cliente ao host")
        return 1

    print(f"1) ICMP echo real ({TARGET})")
    s = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP)
    s.settimeout(5.0)
    s.bind((CLIENT_IP, 0))
    replies = 0
    rtts = []
    for seq in (1, 2, 3):
        pkt = echo_request(seq)
        t0 = time.perf_counter()
        try:
            s.sendto(pkt, (TARGET, 0))
        except OSError as e:
            print(f"   FALHA ao enviar: {type(e).__name__}: {e}")
            s.close()
            return 1
        try:
            data, src = s.recvfrom(65535)
        except socket.timeout:
            print(f"   seq={seq}: sem resposta (NAT não entregou o echo reply)")
            continue
        ihl = (data[0] & 0x0F) * 4
        icmp = data[ihl:]
        if len(icmp) < 8:
            print(f"   seq={seq}: resposta curta ({len(data)} bytes)")
            continue
        rtype, rcode, _, rid, rseq = struct.unpack("!BBHHH", icmp[:8])
        rtt = (time.perf_counter() - t0) * 1000
        print(f"   seq={seq}: reply de {src[0]} type={rtype} code={rcode} "
              f"id=0x{rid:04x} seq={rseq} len={len(icmp)} rtt={rtt:.1f}ms")
        if rtype == 0 and rid == ICMP_ID and rseq == seq:
            replies += 1
            rtts.append(rtt)
    s.close()
    print(f"   replies={replies}/3" + (f" rtt médio={sum(rtts)/len(rtts):.1f}ms" if rtts else ""))

    import sqlite3

    time.sleep(4.5)  # espera o flush do NAT
    db = r"C:\dev\internet\ash-connect\state\ashconnect.db"
    try:
        con = sqlite3.connect(db)
        rows = con.execute(
            "select proto, dst_ip, dst_port, domain, source, bytes_out, bytes_in "
            "from flows where proto='icmp' order by id desc limit 5"
        ).fetchall()
        print("--- flows icmp no SQLite (últimos 5) ---")
        for r in rows:
            print("   ", r)
        con.close()
    except Exception as e:
        print(f"   (erro ao ler sqlite: {e})")

    cleanup_client_ip()
    ok = replies >= 1
    print("--- resultado ---")
    print(f"   icmp: {'OK' if ok else 'FALHA'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
