"""Prova, pelo histórico do ash-connect, que um cliente do hotspot está com
internet de verdade.

Verifica no SQLite e na API do serviço:

  * o cliente está online agora (atividade recente);
  * recebeu DHCP ACK;
  * resolveu nomes via DNS do gateway (NOERROR);
  * tem fluxos externos (fora das redes privadas) com bytes nos dois sentidos;
  * a validação de conectividade do Android/iOS (connectivitycheck.gstatic.com)
    completou um fluxo HTTP/HTTPS com resposta do servidor;
  * o portal do gateway respondeu ao próprio aparelho.

Uso:
    python tools\\verify_internet.py [MAC] [IP]
"""
from __future__ import annotations

import ipaddress
import json
import re
import sqlite3
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "state" / "ashconnect.db"
API = "http://192.168.137.1:8777"

MAC = sys.argv[1] if len(sys.argv) > 1 else "12:34:23:C5:5A:3B"
IP = sys.argv[2] if len(sys.argv) > 2 else "192.168.137.101"
VALIDATION_HOSTS = (
    "connectivitycheck.gstatic.com",
    "clients3.google.com",
    "connect.msftconnecttest.com",
    "captive.apple.com",
    "connect.rom.miui.com",
)


def _api(path: str) -> dict:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(API + path, timeout=5) as r:
        return json.loads(r.read().decode("utf-8"))


def _external(ip: str) -> bool:
    try:
        a = ipaddress.IPv4Address(ip)
    except Exception:
        return False
    return not (a.is_private or a.is_loopback or a.is_link_local or a.is_multicast
                or a.is_reserved or a.is_unspecified)


def main() -> int:
    results: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str) -> None:
        results.append((name, bool(ok), detail))

    now = time.time()
    print(f"ash-connect | prova de internet do cliente {MAC} ({IP})")
    print(f"horário: {time.strftime('%Y-%m-%d %H:%M:%S')}")

    # --- API / presença ---
    try:
        status = _api("/api/status")
        clients = _api("/api/clients")
        me = next((c for c in clients if c.get("mac", "").upper() == MAC.upper()
                   or c.get("ip") == IP), None)
        check("servico no ar", bool(status.get("running")),
              f"SSID={status.get('ssid')} uplink={status.get('public_ip')} "
              f"ap_ifIndex={status.get('ap_ifindex')}")
        check("cliente cadastrado", me is not None,
              f"{me.get('hostname') if me else '?'} mac={me.get('mac') if me else '?'} "
              f"ip={me.get('ip') if me else '?'}")
        check("cliente online agora", bool(me and me.get("online")),
              f"online={bool(me and me.get('online'))} "
              f"ultimo_visto={time.strftime('%H:%M:%S', time.localtime(me['last_seen'])) if me else '-'}")
    except Exception as e:
        check("API do painel", False, f"erro: {e}")
        status, clients, me = {}, [], None

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    # --- DHCP ---
    ev = con.execute(
        "select ts, message from events where kind='dhcp' and message like ? "
        "order by id desc limit 1", (f"%{MAC}%",)).fetchone()
    if ev:
        ev_ts = ev["ts"]
    else:
        ev_ts = 0.0
    check("DHCP lease", bool(ev),
          f"{time.strftime('%H:%M:%S', time.localtime(ev_ts))} {ev['message']}" if ev else "nenhum")

    # --- DNS do próprio aparelho ---
    dns_total = con.execute("select count(*) from dns where ip=?", (IP,)).fetchone()[0]
    dns_ok = con.execute(
        "select count(*) from dns where ip=? and rcode='NOERROR'", (IP,)).fetchone()[0]
    dns_last = con.execute(
        "select ts, qname, answers from dns where ip=? order by id desc limit 1", (IP,)).fetchone()
    check("DNS do cliente", dns_total > 0 and dns_ok > 0,
          f"{dns_ok}/{dns_total} NOERROR"
          + (f" | ultima: {time.strftime('%H:%M:%S', time.localtime(dns_last['ts']))} "
             f"{dns_last['qname']} -> {dns_last['answers']}" if dns_last else ""))

    # --- Fluxos externos com resposta real ---
    flows = con.execute(
        "select * from flows where ip=? and bytes_in>0 and bytes_out>0 order by last_ts desc",
        (IP,)).fetchall()
    ext_flows = [f for f in flows if _external(f["dst_ip"])]
    total_out = sum(f["bytes_out"] for f in ext_flows)
    total_in = sum(f["bytes_in"] for f in ext_flows)
    with_domain = [f for f in ext_flows if f["domain"]]
    check("fluxos externos com ida e volta", bool(ext_flows),
          f"{len(ext_flows)} fluxos | enviado={total_out} B recebido={total_in} B")
    check("bytes recebidos da internet", total_in > 0,
          f"{total_in} B em {len(ext_flows)} fluxos externos")
    check("dominios identificados (SNI/DNS)", bool(with_domain),
          f"{len(with_domain)} fluxos com dominio; exemplos: "
          + ", ".join(f"{f['domain']} ({f['proto']}:{f['dst_port']}, "
                      f"in={f['bytes_in']})" for f in with_domain[:6]))

    # --- Validação de conectividade do Android/iOS ---
    marks = ",".join("?" for _ in VALIDATION_HOSTS)
    val_rows = con.execute(
        f"select * from flows where ip=? and domain in ({marks}) and bytes_in>0 "
        "order by id desc", (IP, *VALIDATION_HOSTS)).fetchall()
    check("validacao de internet do aparelho", bool(val_rows),
          "; ".join(f"{f['domain']} {f['proto']}:{f['dst_port']} "
                    f"out={f['bytes_out']} in={f['bytes_in']} closed={f['closed']}"
                    for f in val_rows[:6]) if val_rows else "nenhum fluxo de validação com resposta")

    # --- Portal do gateway (- HTTP 204) ---
    http_rows = con.execute(
        "select * from http where ip=? or mac=? order by id desc limit 5",
        (IP, MAC)).fetchall()
    check("requisicoes HTTP do aparelho", bool(http_rows),
          "; ".join(f"{time.strftime('%H:%M:%S', time.localtime(h['ts']))} "
                    f"{h['method']} {h['host']}{h['path']} ({h['ua'][:40] if h['ua'] else '?'})"
                    for h in http_rows[:3]) if http_rows else "nenhuma")

    # --- linha de status HTTP devolvida na validação (log do serviço) ---
    resp_hits: list[str] = []
    try:
        log_path = ROOT / "state" / "ashconnect.log"
        with open(log_path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 4_000_000))
            text = f.read().decode("utf-8", "replace")
        pat = re.compile(r"HTTP RESP (\d{3}) (\S+) \(cliente " + re.escape(IP) + r"\)")
        resp_hits = [m.group(0) for m in pat.finditer(text)]
    except Exception:
        resp_hits = []
    ok_resp = [h for h in resp_hits if re.match(r"HTTP RESP (200|204) ", h)]
    check("resposta HTTP 200/204 da validacao (log)", bool(ok_resp),
          "; ".join(ok_resp[-4:]) if ok_resp else "nenhuma linha HTTP RESP no log")

    con.close()

    print("--- verificacoes ---")
    failed = 0
    for name, ok, detail in results:
        print(f"[{'OK' if ok else 'FALHA'}] {name}: {detail}")
        if not ok:
            failed += 1
    print("RESULT=" + ("OK" if failed == 0 else f"FAIL ({failed})"))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
