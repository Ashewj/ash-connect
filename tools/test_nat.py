"""Teste end-to-end do NAT do ash-connect com tráfego REAL.

Dá ao host o endereço 192.168.137.100 (mesma faixa que o DHCP entrega aos
clientes do hotspot) e abre sockets reais com esse source. Todo o tráfego
passa pelo NAT do ash-connect (WinDivert), que traduz para o IP público do
uplink. Assim é possível provar, com pacotes reais:

  * UDP/DNS   -> consulta a 1.1.1.1:53 respondida de verdade;
  * TCP/HTTP  -> GET em 1.1.1.1:80 com Host registrado em `http`;
  * TLS/SNI   -> handshake real com one.one.one.one, SNI em `flows`;
  * SQLite    -> flows e bytes por cliente.

Uso (elevado):  python tools\\test_nat.py [ap_ifindex] [uplink_ifindex]

O IP de teste 192.168.137.100 e os fluxos/registros sintéticos são removidos
ao final (o painel não mostra clientes de teste).
"""
from __future__ import annotations

import socket
import ssl
import struct
import sys
import time

AP_IFINDEX = int(sys.argv[1]) if len(sys.argv) > 1 else 15
UP_IFINDEX = int(sys.argv[2]) if len(sys.argv) > 2 else 4
CLIENT_IP = "192.168.137.100"
DNS_SERVER = "1.1.1.1"


def ensure_client_ip() -> bool:
    """Garante que o host possui CLIENT_IP no uplink (adiciona /32 se faltar).

    O endereço fica na interface do uplink para que o stack escolha a rota
    padrão ao enviar com esse source (a seleção de rota do Windows considera
    a interface dona do endereço de origem).
    """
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
    # o stack precisa aceitar o endereço antes de bindar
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


def cleanup_client_ip() -> None:
    """Remove o IP de teste do host e os registros sintéticos do banco."""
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
        con.execute("delete from http where ip=? and mac is null", (CLIENT_IP,))
        con.execute("delete from dns where ip=? and mac is null", (CLIENT_IP,))
        con.commit()
        con.close()
    except Exception as e:
        print(f"   (aviso: limpeza do banco: {e})")
    print(f"limpeza: IP {CLIENT_IP} removido do host e registros sintéticos apagados")


def _local_ips() -> set[str]:
    import psutil

    addrs = set()
    for snics in psutil.net_if_addrs().values():
        for sn in snics:
            if sn.family == socket.AF_INET and sn.address:
                addrs.add(sn.address)
    return addrs


def dns_query(name: str = "example.com") -> tuple[bytes, int]:
    qid = 0x4242
    q = bytearray()
    q += struct.pack("!HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    for label in name.split("."):
        q += bytes([len(label)]) + label.encode()
    q += b"\x00" + struct.pack("!HH", 1, 1)
    return bytes(q), qid


def test_udp_dns() -> bool:
    print("1) UDP/DNS real (1.1.1.1:53)")
    payload, qid = dns_query()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(8.0)
    s.bind((CLIENT_IP, 0))
    local = s.getsockname()
    print(f"   socket cliente em {local[0]}:{local[1]}")
    s.sendto(payload, (DNS_SERVER, 53))
    try:
        data, src = s.recvfrom(4096)
    except socket.timeout:
        print("   FALHA: sem resposta (NAT não entregou o retorno)")
        s.close()
        return False
    s.close()
    rid, flags, qd, an = struct.unpack("!HHHH", data[:8])
    print(f"   resposta de {src[0]}:{src[1]} len={len(data)} id=0x{rid:04x} "
          f"answers={an}")
    return rid == qid and an >= 1


def test_tcp_http() -> bool:
    print("2) TCP/HTTP real (1.1.1.1:80)")
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(10.0)
    s.bind((CLIENT_IP, 0))
    local = s.getsockname()
    print(f"   conectando de {local[0]}:{local[1]}")
    try:
        s.connect(("1.1.1.1", 80))
    except OSError as e:
        print(f"   FALHA: {type(e).__name__}: {e}")
        s.close()
        return False
    s.sendall(b"GET / HTTP/1.1\r\nHost: one.one.one.one\r\nUser-Agent: ash-connect-test\r\n"
              b"Connection: close\r\n\r\n")
    chunks = []
    try:
        while True:
            b = s.recv(65535)
            if not b:
                break
            chunks.append(b)
            if sum(map(len, chunks)) > 4096:
                break
    except (OSError, socket.timeout) as e:
        print(f"   AVISO: recv {type(e).__name__}: {e}")
    s.close()
    data = b"".join(chunks)
    head = data.split(b"\r\n", 1)[0].decode("latin-1", "replace")
    print(f"   recebido {len(data)} bytes | {head}")
    return data.startswith(b"HTTP/")


def test_tls_sni() -> bool:
    print("3) TLS/SNI real (one.one.one.one:443)")
    raw = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    raw.settimeout(15.0)
    raw.bind((CLIENT_IP, 0))
    local = raw.getsockname()
    print(f"   conectando de {local[0]}:{local[1]}")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        raw.connect(("1.1.1.1", 443))
        tls = ctx.wrap_socket(raw, server_hostname="one.one.one.one")
    except OSError as e:
        print(f"   FALHA: {type(e).__name__}: {e}")
        raw.close()
        return False
    print(f"   handshake OK: {tls.version()} cipher={tls.cipher()[0]}")
    try:
        tls.sendall(b"GET / HTTP/1.1\r\nHost: one.one.one.one\r\nConnection: close\r\n\r\n")
        data = tls.recv(512)
        print(f"   resposta TLS: {data.split(bytes([13, 10]), 1)[0][:40].decode('latin-1')}")
    except OSError as e:
        print(f"   AVISO: {type(e).__name__}: {e}")
    tls.close()
    return True


def main() -> int:
    print(f"AP ifIndex {AP_IFINDEX} | uplink ifIndex {UP_IFINDEX} | cliente {CLIENT_IP}")
    if not ensure_client_ip():
        print("FALHA: não foi possível dar o IP de cliente ao host")
        return 1

    ok = {"dns": test_udp_dns(), "http": test_tcp_http(), "tls": test_tls_sni()}
    print("--- resultado ---")
    for k, v in ok.items():
        print(f"   {k}: {'OK' if v else 'FALHA'}")

    import sqlite3

    time.sleep(4.5)  # deixa o flush do NAT gravar bytes/fluxos
    db = r"C:\dev\internet\ash-connect\state\ashconnect.db"
    try:
        con = sqlite3.connect(db)
        rows = con.execute(
            "select proto, dst_ip, dst_port, domain, source, bytes_out, bytes_in "
            "from flows order by id desc limit 8"
        ).fetchall()
        print("--- flows no SQLite (últimos 8) ---")
        for r in rows:
            print("   ", r)
        http = con.execute(
            "select host, path, method, ua from http order by id desc limit 5"
        ).fetchall()
        print("--- http no SQLite ---")
        for r in http:
            print("   ", r)
        con.close()
    except Exception as e:
        print(f"   (erro ao ler sqlite: {e})")

    cleanup_client_ip()
    return 0 if all(ok.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
