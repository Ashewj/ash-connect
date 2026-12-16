"""Extração de domínios de pacotes: SNI (TLS) e Host (HTTP)."""
from __future__ import annotations

import struct


def parse_tls_sni(data: bytes) -> str | None:
    """Extrai o SNI de um ClientHello TLS (registro 0x16, handshake 0x01)."""
    try:
        if len(data) < 6 or data[0] != 0x16:
            return None
        # record header
        if data[1] != 0x03:
            return None
        pos = 5  # version(2) + length(2) -> 5
        if len(data) < pos + 4 or data[pos] != 0x01:
            return None
        # handshake length (3 bytes)
        hs_len = int.from_bytes(data[pos + 1:pos + 4], "big")
        end = min(len(data), pos + 4 + hs_len)
        p = pos + 4 + 2 + 32  # client_version + random
        if p >= end:
            return None
        sid_len = data[p]
        p += 1 + sid_len
        if p + 2 > end:
            return None
        cs_len = int.from_bytes(data[p:p + 2], "big")
        p += 2 + cs_len
        if p >= end:
            return None
        comp_len = data[p]
        p += 1 + comp_len
        if p + 2 > end:
            return None
        ext_len = int.from_bytes(data[p:p + 2], "big")
        p += 2
        ext_end = min(end, p + ext_len)
        while p + 4 <= ext_end:
            etype, elen = struct.unpack("!HH", data[p:p + 4])
            p += 4
            if p + elen > ext_end:
                break
            if etype == 0x0000:  # server_name
                body = data[p:p + elen]
                if len(body) >= 3:
                    q = 2  # server_name_list length
                    while q + 3 <= len(body):
                        name_type = body[q]
                        nlen = int.from_bytes(body[q + 1:q + 3], "big")
                        q += 3
                        if q + nlen > len(body):
                            break
                        if name_type == 0:
                            name = body[q:q + nlen].decode("ascii", "replace")
                            return name.rstrip(".")
                        q += nlen
            p += elen
    except Exception:
        return None
    return None


def parse_http_request(data: bytes) -> dict | None:
    """Extrai método, host, caminho e user-agent de uma requisição HTTP/1.x."""
    if not data:
        return None
    try:
        head = data.split(b"\r\n\r\n", 1)[0]
        if b" " not in head:
            return None
        lines = head.split(b"\r\n")
        first = lines[0].decode("latin-1", "replace")
        parts = first.split(" ")
        if len(parts) < 2:
            return None
        method, path = parts[0], parts[1]
        if method not in ("GET", "POST", "HEAD", "PUT", "DELETE", "OPTIONS", "PATCH", "CONNECT"):
            return None
        if not path.startswith("/") and method != "CONNECT":
            return None
        host = None
        ua = None
        for line in lines[1:]:
            try:
                k, _, v = line.decode("latin-1", "replace").partition(":")
            except Exception:
                continue
            k = k.strip().lower()
            if k == "host":
                host = v.strip()
            elif k == "user-agent":
                ua = v.strip()
        if not host:
            return None
        return {"method": method, "path": path[:512], "host": host[:253], "ua": (ua or "")[:300] or None}
    except Exception:
        return None
