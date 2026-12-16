"""Teste E2E do adblock DNS-level contra o serviço em produção.

Valida, de ponta a ponta (DNS real no gateway + API + painel + SQLite):

  * domínio bloqueado: A -> 0.0.0.0, AAAA -> ::, outros tipos -> NODATA;
  * subdomínio de regra bloqueada (casamento por sufixo);
  * domínios essenciais continuam resolvendo de verdade;
  * exceção (allow) manual libera e, ao remover, volta a bloquear;
  * desligar/ligar o adblock (toggle da API) tem efeito imediato;
  * histórico em dns (rcode=BLOCKED) e adblock_hits no mesmo SQLite;
  * endpoints /api/adblock*, painel HTML e CLI.

Ao final remove apenas os registros sintéticos gerados por este teste
(queries/hits/eventos do IP local do teste e a lista manual criada),
preservando o histórico real dos clientes do hotspot (ex.: o celular).
"""
from __future__ import annotations

import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from dnslib import DNSRecord, DNSQuestion, QTYPE, RCODE

GATEWAY = "192.168.137.1"
API = f"http://{GATEWAY}:8777"
DB = os.path.join(ROOT, "state", "ashconnect.db")
ALLOW_DOMAIN = "doubleclick.net"

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"{'OK  ' if ok else 'FAIL'} {name}" + (f" — {detail}" if detail else ""))
    return bool(ok)


def dns_query(name: str, qtype: int = QTYPE.A, tcp: bool = False, timeout: float = 5.0) -> tuple[int, list[str], str]:
    q = DNSRecord(q=DNSQuestion(name, qtype))
    data = q.pack()
    if tcp:
        with socket.create_connection((GATEWAY, 53), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall(len(data).to_bytes(2, "big") + data)
            ln = int.from_bytes(s.recv(2), "big")
            buf = b""
            while len(buf) < ln:
                chunk = s.recv(ln - len(buf))
                if not chunk:
                    break
                buf += chunk
        resp = DNSRecord.parse(buf)
    else:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(timeout)
            s.sendto(data, (GATEWAY, 53))
            buf, _ = s.recvfrom(4096)
        resp = DNSRecord.parse(buf)
    answers = [str(rr.rdata) for rr in resp.rr]
    return resp.header.rcode, answers, RCODE.get(resp.header.rcode, str(resp.header.rcode))


def http(path: str, method: str = "GET", body: dict | None = None, timeout: float = 15.0):
    url = API + path
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        ctype = r.headers.get("Content-Type", "")
        return r.status, (json.loads(raw) if "json" in ctype else raw.decode("utf-8", "replace"))


def is_real_answer(rcode: int, answers: list[str]) -> bool:
    return rcode == 0 and any(a not in ("0.0.0.0", "::", "::0") for a in answers)


def main() -> int:
    started = time.time()
    conn = sqlite3.connect(DB, timeout=15)
    pre_events = conn.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0]
    real_ips = {r[0] for r in conn.execute("SELECT ip FROM clients WHERE ip IS NOT NULL").fetchall()}
    print("DB:", DB, "| clientes reais (IPs):", sorted(real_ips))

    try:
        st, status = http("/api/status")
        check("servico no ar", st == 200 and bool(status.get("running")), f"running={status.get('running')} clients={status.get('clients')}")
        st, ab = http("/api/adblock")
        check("api /api/adblock", st == 200 and ab.get("enabled") is True and ab.get("rules_block", 0) > 0,
              f"enabled={ab.get('enabled')} regras={ab.get('rules_block')}/{ab.get('rules_allow')} listas={ab.get('lists')} rev={ab.get('revision')}")
        check("engine carregada", isinstance(ab.get("engine"), dict) and ab["engine"].get("rules_block", 0) > 0,
              json.dumps(ab.get("engine")))
        st, html = http("/")
        check("painel HTML com secao adblock", st == 200 and "Adblock (DNS-level" in html and "/api/adblock" in html,
              f"{len(html)} bytes")
        check("painel tem card de bloqueios + checkpill",
              all(x in html for x in ('id="abtotal"', 'id="abpill"', 'type="checkbox"', 'role="switch"', 'id="abpillwrap"')),
              "card Anúncios bloqueados com switch checkbox estilizado (pill)")
        check("painel HTML tem tela inicial e visao do aparelho",
              all(x in html for x in ('id="homeView"', 'id="deviceView"', 'id="backbtn"')),
              "tela inicial (cards + dispositivos) e visao por aparelho")
        check("paineis tem chevron para recolher/expandir",
              html.count('class="chev"') == 9 and ".panel.collapsed" in html and "setAttribute('aria-expanded'" in html,
              f"{html.count('class=\"chev\"')} chevrons (1 Dispositivos + 4 do aparelho + 4 adblock global)")

        # --- bloqueio DNS ---
        rc, ans, rn = dns_query("googleads.g.doubleclick.net", QTYPE.A)
        check("bloqueado A -> 0.0.0.0", rc == 0 and ans == ["0.0.0.0"], f"rcode={rn} answers={ans}")
        rc, ans, rn = dns_query("googleads.g.doubleclick.net", QTYPE.AAAA)
        check("bloqueado AAAA -> ::", rc == 0 and ans == ["::"], f"rcode={rn} answers={ans}")
        rc, ans, rn = dns_query("googleads.g.doubleclick.net", QTYPE.MX)
        check("bloqueado MX -> NODATA", rc == 0 and ans == [], f"rcode={rn} answers={ans}")
        rc, ans, rn = dns_query("googleads.g.doubleclick.net", QTYPE.A, tcp=True)
        check("bloqueado via TCP -> 0.0.0.0", rc == 0 and ans == ["0.0.0.0"], f"rcode={rn} answers={ans}")
        rc, ans, rn = dns_query("foo.doubleclick.net", QTYPE.A)
        check("subdominio bloqueado por sufixo", rc == 0 and ans == ["0.0.0.0"], f"foo.doubleclick.net -> {ans}")

        # --- domínios essenciais continuam normais ---
        for name in ("connectivitycheck.gstatic.com", "www.google.com", "github.com", "api.whatsapp.com"):
            rc, ans, rn = dns_query(name, QTYPE.A)
            check(f"normal {name}", is_real_answer(rc, ans), f"rcode={rn} answers={ans[:3]}")

        # --- histórico no SQLite ---
        time.sleep(0.5)
        blocked_rows = conn.execute(
            "SELECT qname, qtype, answers FROM dns WHERE ts>=? AND rcode='BLOCKED' ORDER BY id",
            (started,)).fetchall()
        check("dns registrou BLOCKED", len(blocked_rows) >= 4,
              f"{len(blocked_rows)} linhas; ex.: {blocked_rows[-1] if blocked_rows else None}")
        hit_rows = conn.execute(
            "SELECT qname, qtype, rule, ip, mac FROM adblock_hits WHERE ts>=? ORDER BY id", (started,)).fetchall()
        check("adblock_hits registrou bloqueios", len(hit_rows) >= 4,
              f"{len(hit_rows)} linhas; ex.: {hit_rows[-1] if hit_rows else None}")
        check("acerto A gravado com 0.0.0.0",
              any(r[0] == "googleads.g.doubleclick.net" and r[1] == "A" and "0.0.0.0" in (r[2] or "")
                  for r in blocked_rows),
              str([r for r in blocked_rows if r[1] == "A"][:1]))

        # --- exceção (allow) ---
        st, add = http("/api/adblock/add", "POST", {"domain": ALLOW_DOMAIN, "kind": "allow"})
        check("API adiciona excecao allow manual", st == 200 and add.get("added") is True,
              json.dumps(add, ensure_ascii=False))
        st, lk = http("/api/adblock/lookup?q=" + urllib.parse.quote("stats.g.doubleclick.net"))
        check("lookup mostra excecao allow", lk.get("decision") == "allow" and lk.get("effective") == "allow",
              f"decision={lk.get('decision')} allow={[x['domain'] for x in lk.get('allow', [])]}")
        rc, ans, rn = dns_query("stats.g.doubleclick.net", QTYPE.A)
        check("excecao libera DNS (resolve de verdade)", is_real_answer(rc, ans), f"rcode={rn} answers={ans[:3]}")
        rc, ans, rn = dns_query("googleads.g.doubleclick.net", QTYPE.A)
        check("excecao cobre subdominios", is_real_answer(rc, ans), f"googleads.g.doubleclick.net answers={ans[:3]}")
        st, rem = http("/api/adblock/remove", "POST", {"domain": ALLOW_DOMAIN, "kind": "allow"})
        check("API remove excecao allow", st == 200 and rem.get("removed") is True,
              json.dumps(rem, ensure_ascii=False))
        rc, ans, rn = dns_query("stats.g.doubleclick.net", QTYPE.A)
        check("apos remover excecao volta a bloquear", rc == 0 and ans == ["0.0.0.0"], f"answers={ans}")

        # --- toggle liga/desliga ---
        st, off = http("/api/adblock/toggle", "POST", {"enabled": False})
        check("API desliga adblock", st == 200 and off.get("enabled") is False and off.get("engine", {}).get("enabled") is False,
              json.dumps({k: off.get(k) for k in ("enabled", "revision", "engine")}))
        rc, ans, rn = dns_query("googleads.g.doubleclick.net", QTYPE.A)
        check("com adblock desligado resolve de verdade", is_real_answer(rc, ans), f"rcode={rn} answers={ans[:3]}")
        st, on = http("/api/adblock/toggle", "POST", {"enabled": True})
        check("API liga adblock", st == 200 and on.get("enabled") is True and on.get("engine", {}).get("enabled") is True,
              json.dumps({k: on.get(k) for k in ("enabled", "revision", "engine")}))
        rc, ans, rn = dns_query("googleads.g.doubleclick.net", QTYPE.A)
        check("com adblock religado volta a bloquear", rc == 0 and ans == ["0.0.0.0"], f"answers={ans}")

        # --- API listas/regras/hits ---
        st, lists = http("/api/adblock/lists")
        names = sorted(x["name"] for x in lists)
        check("API lista as 4 listas conhecidas", st == 200 and
              {"connectify-adhosts", "stevenblack", "adguard-dns", "easylist"} <= set(names), str(names))
        st, rules = http("/api/adblock/rules?q=doubleclick&limit=5")
        check("API /api/adblock/rules busca por dominio", st == 200 and len(rules) > 0 and
              any("doubleclick" in r["domain"] for r in rules), f"{len(rules)} regras; ex.: {rules[0]['domain'] if rules else None}")
        st, hits = http("/api/adblock/hits?limit=5")
        check("API /api/adblock/hits", st == 200 and len(hits) > 0 and "qname" in hits[0],
              f"{len(hits)} hits; topo: {hits[0]['qname'] if hits else None}")

        # --- CLI (processo separado lendo o mesmo SQLite) ---
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        cp = subprocess.run([sys.executable, "-m", "ashconnect", "adblock", "blocked", "--limit", "3"],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                            timeout=30, env=env)
        check("CLI adblock blocked", cp.returncode == 0 and "googleads.g.doubleclick.net" in cp.stdout,
              cp.stdout.strip().splitlines()[0] if cp.stdout.strip() else cp.stderr[:200])
        cp = subprocess.run([sys.executable, "-m", "ashconnect", "adblock", "check", "googleads.g.doubleclick.net"],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                            timeout=30, env=env)
        check("CLI adblock check", cp.returncode == 0 and "decisao=block" in cp.stdout,
              cp.stdout.strip().splitlines()[0] if cp.stdout.strip() else cp.stderr[:200])
    finally:
        # restaura estado (adblock ligado e sem exceção manual)
        try:
            http("/api/adblock/toggle", "POST", {"enabled": True})
        except Exception as e:
            print("aviso: falha ao religar adblock:", e)
        try:
            http("/api/adblock/remove", "POST", {"domain": ALLOW_DOMAIN, "kind": "allow"})
        except Exception:
            pass
        try:
            st, lists = http("/api/adblock/lists")
            if any(x["name"] == "manual" for x in lists):
                http("/api/adblock/lists/remove", "POST", {"name": "manual"})
        except Exception as e:
            print("aviso: falha ao remover lista manual:", e)

        # limpa somente registros sintéticos deste teste (IPs que não são de clientes reais)
        for attempt in range(6):
            try:
                placeholders = ",".join("?" for _ in real_ips)
                if real_ips:
                    cond = f"ts>=? AND (ip IS NULL OR ip NOT IN ({placeholders}))"
                    args = [started, *sorted(real_ips)]
                else:
                    cond = "ts>=?"
                    args = [started]
                conn.execute("BEGIN IMMEDIATE")
                n_dns = conn.execute(f"DELETE FROM dns WHERE {cond}", args).rowcount
                n_hits = conn.execute(f"DELETE FROM adblock_hits WHERE {cond}", args).rowcount
                n_ev = conn.execute(
                    "DELETE FROM events WHERE id>? AND kind='adblock' AND ("
                    "message LIKE 'adblock %' OR message LIKE 'regra manual %' OR message LIKE 'lista manual%')",
                    (pre_events,)).rowcount
                conn.execute(
                    "UPDATE adblock_rules SET hits=(SELECT COUNT(*) FROM adblock_hits h WHERE h.rule_id=adblock_rules.id)")
                conn.execute("COMMIT")
                print(f"cleanup: {n_dns} dns, {n_hits} adblock_hits, {n_ev} events sinteticos removidos")
                break
            except sqlite3.OperationalError as e:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                if attempt == 5:
                    print("aviso: cleanup falhou:", e)
                time.sleep(0.5)

        conn.close()

    failed = [r for r in results if not r[1]]
    print(f"TOTAL: {len(results)} testes, {len(results) - len(failed)} OK, {len(failed)} falhas")
    print("RESULT=" + ("OK" if not failed else "FAIL"))
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
