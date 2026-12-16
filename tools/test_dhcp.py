"""Teste end-to-end do DHCP do ash-connect sem precisar de um cliente real.

Injeta um DISCOVER/REQUEST na interface do AP via WinDivert exatamente como um
cliente faria, captura o OFFER/ACK e valida os campos. Evidência real de que o
servidor responde no fio.
"""
from __future__ import annotations

import socket
import struct
import sys
import time

import pydivert

AP_IFINDEX = int(sys.argv[1]) if len(sys.argv) > 1 else 15
MAC = "02:11:22:33:44:55"
XID = 0xA5C0FFEE

MAGIC = b"\x63\x82\x53\x63"
DISCOVER, OFFER, REQUEST, ACK = 1, 2, 3, 5


def csum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\x00"
    s = sum(struct.unpack("!%dH" % (len(data) // 2), data))
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return (~s) & 0xFFFF


def dhcp(msg_type: int, requested: str | None = None, hostname: str = "test-client") -> bytes:
    chaddr = bytes.fromhex(MAC.replace(":", "")) + b"\x00" * 10
    bootp = struct.pack(
        "!BBBBIHH4s4s4s4s16s64s128s",
        1, 1, 6, 0, XID, 0, 0x8000,
        b"\x00" * 4, b"\x00" * 4, b"\x00" * 4, b"\x00" * 4,
        chaddr, b"\x00" * 64, b"\x00" * 128,
    )
    opts = bytearray()
    opts += bytes([53, 1, msg_type])
    opts += bytes([61, 7, 1]) + bytes.fromhex(MAC.replace(":", ""))
    if requested:
        opts += bytes([50, 4]) + socket.inet_aton(requested)
    h = hostname.encode()
    opts += bytes([12, len(h)]) + h
    opts += bytes([55, 4, 1, 3, 6, 15])
    opts += bytes([255])
    return bootp + MAGIC + bytes(opts)


def frame(payload: bytes, dst_ip: str = "255.255.255.255") -> bytes:
    udp = struct.pack("!HHHH", 68, 67, 8 + len(payload), 0) + payload
    total = 20 + len(udp)
    iph = struct.pack("!BBHHHBBH4s4s", 0x45, 0, total, 0, 0, 64, 17, 0,
                      socket.inet_aton("0.0.0.0"), socket.inet_aton(dst_ip))
    iph = iph[:10] + struct.pack("!H", csum(iph)) + iph[12:]
    return iph + udp


def parse_reply(pkt) -> dict:
    data = bytes(pkt.payload or b"")
    yiaddr = socket.inet_ntoa(data[16:20])
    opts: dict[int, bytes] = {}
    i = 240
    while i < len(data):
        c = data[i]
        if c == 0:
            i += 1
            continue
        if c == 255:
            break
        ln = data[i + 1]
        opts[c] = data[i + 2:i + 2 + ln]
        i += 2 + ln
    return {
        "src": pkt.ipv4.src_addr, "dst": pkt.ipv4.dst_addr,
        "sport": pkt.udp.src_port, "dport": pkt.udp.dst_port,
        "yiaddr": yiaddr,
        "type": opts.get(53, b"\x00")[0],
        "router": socket.inet_ntoa(opts[3]) if 3 in opts else None,
        "dns": socket.inet_ntoa(opts[6]) if 6 in opts else None,
        "mask": socket.inet_ntoa(opts[1]) if 1 in opts else None,
        "lease": struct.unpack("!I", opts[51])[0] if 51 in opts else None,
        "domain": opts.get(15, b"").decode() or None,
        "server_id": socket.inet_ntoa(opts[54]) if 54 in opts else None,
    }


def main() -> int:
    tx = pydivert.WinDivert("false")
    tx.open()
    cap = pydivert.WinDivert(
        f"ifIdx == {AP_IFINDEX} and outbound and udp and udp.SrcPort == 67 and udp.DstPort == 68",
        priority=1000,
    )
    cap.open()
    try:
        def send(payload):
            pkt = pydivert.Packet(frame(payload), direction=pydivert.Direction.INBOUND,
                                  interface=(AP_IFINDEX, 0))
            tx.send(pkt, recalculate_checksum=True)

        def exchange(payload, expect: int):
            send(payload)
            deadline = time.time() + 6.0
            seen = []
            while time.time() < deadline:
                try:
                    pkt = cap.recv(timeout=max(0.2, deadline - time.time()))
                except Exception:
                    break
                data = bytes(pkt.payload or b"")
                info = parse_reply(pkt)
                seen.append(info["type"])
                print(f"   [wire] {pkt.ipv4.src_addr}:{pkt.udp.src_port} -> "
                      f"{pkt.ipv4.dst_addr}:{pkt.udp.dst_port} len={len(data)} "
                      f"tipo={info['type']} yiaddr={info['yiaddr']}")
                if info["type"] == expect:
                    info["seen_types"] = seen
                    return info
            return None

        print(f"AP ifIndex {AP_IFINDEX} | MAC {MAC}")
        print("1) enviando DISCOVER ...")
        off = exchange(dhcp(DISCOVER), OFFER)
        if not off:
            print("FALHA: nenhum OFFER recebido")
            return 1
        print(f"   OFFER type={off['type']} yiaddr={off['yiaddr']} "
              f"router={off['router']} dns={off['dns']} mask={off['mask']} "
              f"lease={off['lease']} dominio={off['domain']}")
        assert off["type"] == OFFER, "nao e OFFER"
        assert off["router"] == "192.168.137.1"
        assert off["dns"] == "192.168.137.1"

        print("2) enviando REQUEST do IP ofertado ...")
        ack = exchange(dhcp(REQUEST, requested=off["yiaddr"]), ACK)
        if not ack:
            print("FALHA: nenhum ACK recebido")
            return 1
        print(f"   ACK   type={ack['type']} yiaddr={ack['yiaddr']} server={ack['server_id']}")
        assert ack["type"] == ACK, "nao e ACK"
        assert ack["yiaddr"] == off["yiaddr"]

        print("OK: DHCP respondeu OFFER+ACK na interface do AP")
        print(f"RESULT_IP={ack['yiaddr']}")
        return 0
    finally:
        for h in (cap, tx):
            try:
                h.close()
            except Exception:
                pass
        # nao deixa o cliente falso no historico do painel
        try:
            from pathlib import Path
            root = Path(__file__).resolve().parent.parent
            if str(root) not in sys.path:
                sys.path.insert(0, str(root))
            from ashconnect.config import Config
            from ashconnect.db import Store
            stats = Store(Config.load().db_path).delete_client(MAC)
            print(f"limpeza: cliente de teste {MAC} removido do historico "
                  f"(clientes={stats.get('clients', 0)})")
        except Exception as e:
            print(f"aviso: nao foi possivel limpar {MAC}: {e}")


if __name__ == "__main__":
    raise SystemExit(main())

