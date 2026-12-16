"""Teste offline da visão por aparelho (banco temporário + WebUI local + Edge headless).

Não toca no banco nem no serviço de produção. Valida:
  * Store: filtro por MAC/IP em dns_log, flows, http_log e adblock_hits;
  * API/HTML: /api/dns, /api/flows, /api/http e /api/adblock/hits com ?mac=/?ip=;
  * browser: tela inicial (7 cards + painel Dispositivos), clique abre a visão do
    aparelho com dados só dele, deep link direto, colapsar/expandir e voltar.

Uso: python tools\\test_device_ui_local.py
"""
from __future__ import annotations

import io
import os
import pathlib
import re
import sys
import tempfile
import urllib.parse
import urllib.request
import json

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from ashconnect.config import Config
from ashconnect.db import Store
from ashconnect.web import WebUI

MAC_A = "12:34:23:C5:5A:3B"
IP_A = "192.168.137.101"
MAC_B = "AA:BB:CC:DD:EE:FF"
IP_B = "192.168.137.102"
PORT = 8788

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"{'OK  ' if ok else 'FAIL'} {name}" + (f" — {detail}" if detail else ""))
    return bool(ok)


def browser_path() -> str | None:
    for p in (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ):
        if os.path.isfile(p):
            return p
    return None


def get(path: str):
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}{path}", timeout=10) as r:
        raw = r.read()
        if "json" in r.headers.get("Content-Type", ""):
            return json.loads(raw)
        return raw.decode("utf-8", "replace")


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="ash_dev_ui_")
    cfg = Config.load()
    cfg.db_path = os.path.join(tmp, "test.db")
    cfg.web_port = PORT
    st = Store(cfg.db_path)
    st.adblock_init(True)

    # dados sintéticos SOMENTE no banco temporário
    st.upsert_client(MAC_A, IP_A, "POCO-X7-Pro")
    st.upsert_client(MAC_B, IP_B, "Outro-Aparelho")
    st.add_client_bytes(MAC_A, IP_A, 1200, 5000000)
    st.add_dns(MAC_A, IP_A, "v45.tiktokcdn.com", "A", "NOERROR", ["71.18.122.243"], 5)
    st.add_dns(MAC_A, IP_A, "ads.tiktok.com", "A", "BLOCKED", ["0.0.0.0"], 4)
    st.add_dns(MAC_B, IP_B, "outro.example.com", "A", "NOERROR", ["9.9.9.9"], 6)
    f = st.add_flow(MAC_A, IP_A, "tcp", "71.18.122.243", 443, "v45.tiktokcdn.com", "dns")
    st.update_flow(f, sent=1200, received=5000000, closed=False)
    f2 = st.add_flow(MAC_B, IP_B, "tcp", "9.9.9.9", 443, "outro.example.com", "dns")
    st.update_flow(f2, sent=10, received=20, closed=False)
    st.add_http(MAC_A, IP_A, "connectivitycheck.gstatic.com", "/generate_204", "GET", "Dalvik")
    st.add_http(MAC_B, IP_B, "outro.example.com", "/x", "GET", "UA")
    st.adblock_record_hit(MAC_A, IP_A, "ads.tiktok.com", "A", "ads.tiktok.com", None)
    st.adblock_record_hit(MAC_B, IP_B, "ads.outro.test", "A", "ads.outro.test", None)

    # --- Store: filtro por MAC/IP (case-insensitive) + fallback só IP ---
    mlow = MAC_A.lower()
    check("Store dns_log filtra por MAC minúsculo",
          [r["qname"] for r in st.dns_log(10, mac=mlow, ip=IP_A)] == ["ads.tiktok.com", "v45.tiktokcdn.com"])
    check("Store flows filtra pelo aparelho",
          [r["domain"] for r in st.flows(10, mac=MAC_A, ip=IP_A)] == ["v45.tiktokcdn.com"])
    check("Store http_log filtra pelo aparelho",
          [r["host"] for r in st.http_log(10, mac=MAC_A, ip=IP_A)] == ["connectivitycheck.gstatic.com"])
    check("Store adblock_hits filtra pelo aparelho",
          [r["qname"] for r in st.adblock_hits(10, mac=MAC_A, ip=IP_A)] == ["ads.tiktok.com"])
    st.add_dns(None, IP_A, "semmac.example", "A", "NOERROR", ["9.9.9.9"], 1)
    check("Store inclui registro só com IP (sem MAC) e não vaza outros",
          [r["qname"] for r in st.dns_log(10, mac=MAC_A, ip=IP_A)] ==
          ["semmac.example", "ads.tiktok.com", "v45.tiktokcdn.com"] and
          len(st.dns_log(10)) == 4 and st.dns_log(10, mac="00:00:00:00:00:00") == [])

    state = {"running": True, "ssid": "ashewj", "gateway": "192.168.137.1",
             "public_ip": "172.16.10.58", "clients": 2}
    ui = WebUI(cfg, st, lambda self=None: state, None)
    ui.start()
    base = f"http://127.0.0.1:{PORT}"
    try:
        # --- API filtrada via HTTP ---
        qs = "mac=" + urllib.parse.quote(MAC_A)
        check("API /api/dns?mac= só traz o aparelho",
              [r["qname"] for r in get(f"/api/dns?limit=10&{qs}")] ==
              ["semmac.example", "ads.tiktok.com", "v45.tiktokcdn.com"])
        check("API /api/flows?mac= só traz o aparelho",
              [r["domain"] for r in get(f"/api/flows?limit=10&{qs}")] == ["v45.tiktokcdn.com"])
        check("API /api/http?mac= só traz o aparelho",
              [r["host"] for r in get(f"/api/http?limit=10&{qs}")] == ["connectivitycheck.gstatic.com"])
        check("API /api/adblock/hits?mac= só traz o aparelho",
              [r["qname"] for r in get(f"/api/adblock/hits?limit=10&{qs}")] == ["ads.tiktok.com"])
        qip = "ip=" + urllib.parse.quote(IP_B)
        check("API aceita filtro ?ip= (resolve MAC pelo banco)",
              [r["qname"] for r in get(f"/api/dns?limit=10&{qip}")] == ["outro.example.com"])

        exe = browser_path()
        if not exe:
            check("navegador para teste de UI", False, "Edge/Chrome não encontrado")
        else:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True, executable_path=exe)
                page = browser.new_page(viewport={"width": 1300, "height": 850})
                errors: list[str] = []
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
                page.goto(base + "/", wait_until="networkidle")
                page.wait_for_selector("#clients tr.devrow")
                check("browser: home mostra 7 cards e só o painel Dispositivos",
                      page.locator("#homeView .card:visible").count() == 7 and
                      page.locator(".panel:visible").count() == 1 and
                      "dispositivos" in page.locator(".panel:visible h2").inner_text().lower(),
                      f"cards={page.locator('#homeView .card:visible').count()} "
                      f"paineis={page.locator('.panel:visible').count()}")
                check("browser: tela inicial não tem os painéis de detalhe",
                      page.locator("#homeView #ddns, #homeView #dflows, #homeView #dhttp, "
                                   "#homeView #abhits").count() == 0)
                page.locator("#clients tr.devrow", has_text="POCO-X7-Pro").click()
                page.wait_for_selector("#deviceView:not(.hidden)", timeout=10000)
                page.wait_for_timeout(600)
                check("browser: clique abre a visão do aparelho certo",
                      page.evaluate("location.hash").upper().endswith("12%3A34%3A23%3AC5%3A5A%3A3B") and
                      page.inner_text("#dname") == "POCO-X7-Pro" and
                      not page.is_visible("#homeView"))
                check("browser: 5 cards + 8 painéis na visão do aparelho",
                      page.locator("#deviceView .card:visible").count() == 5 and
                      page.locator("#deviceView .panel:visible").count() == 8)
                check("browser: todos os painéis da visão do aparelho abrem recolhidos",
                      page.locator("#deviceView .panel.collapsed").count() == 8 and
                      page.locator('#deviceView .panel > h2[aria-expanded="false"]').count() == 8 and
                      page.locator("#deviceView .panel table:visible").count() == 0,
                      f"colapsados={page.locator('#deviceView .panel.collapsed').count()}")
                check("browser: botão Voltar com seta SVG, centralizado sem o botão e alinhado",
                      page.inner_text("#backbtn").strip().lower() == "voltar" and
                      page.locator("#backbtn svg").count() == 1 and
                      page.evaluate("""() => {
                        const b=document.querySelector('#backbtn').getBoundingClientRect();
                        const h=document.querySelector('.devhead').getBoundingClientRect();
                        const bar=document.querySelector('.devbar').getBoundingClientRect();
                        return Math.abs((h.left+h.right)/2-(bar.left+bar.right)/2)<=2 &&
                               Math.abs((b.top+b.height/2)-(h.top+h.height/2))<=2 &&
                               b.left < (h.left+h.right)/2-100;
                      }"""))
                h = page.locator("#deviceView .panel > h2").first
                h.click()
                col1 = page.locator("#deviceView .panel").first.get_attribute("class") or ""
                aria1 = h.get_attribute("aria-expanded")
                h.click()
                col2 = page.locator("#deviceView .panel").first.get_attribute("class") or ""
                aria2 = h.get_attribute("aria-expanded")
                check("browser: chevron expande/recolhe painel do aparelho",
                      "collapsed" not in col1 and aria1 == "true" and "collapsed" in col2 and aria2 == "false")
                # expande os 8 painéis para conferir os dados
                for i in range(page.locator("#deviceView .panel").count()):
                    if "collapsed" in (page.locator("#deviceView .panel").nth(i).get_attribute("class") or ""):
                        page.locator("#deviceView .panel > h2").nth(i).click()
                page.wait_for_timeout(150)
                check("browser: expandir todos os painéis mostra 7 tabelas",
                      page.locator("#deviceView .panel table:visible").count() == 7 and
                      page.locator("#deviceView .panel.collapsed").count() == 0)
                ddns = page.inner_text("#ddns")
                dflows = page.inner_text("#dflows")
                dhttp = page.inner_text("#dhttp")
                dabhits = page.inner_text("#dabhits")
                check("browser: dados do aparelho sem vazar o outro",
                      "tiktok" in ddns and "outro.example.com" not in ddns and
                      "outro.example.com" not in dflows and
                      "outro.example.com" not in dhttp and
                      "ads.tiktok.com" in dabhits and "ads.outro.test" not in dabhits and
                      page.inner_text("#d_ndns") == "3" and page.inner_text("#d_nflow") == "1" and
                      page.inner_text("#d_abhits") == "1",
                      f"dns={page.inner_text('#d_ndns')} fluxos={page.inner_text('#d_nflow')} "
                      f"hits={page.inner_text('#d_abhits')}")
                # filtro de domínio dentro da visão do aparelho
                page.fill("#dq", "ads")
                check("browser: filtro de domínio funciona na visão do aparelho",
                      "ads.tiktok.com" in page.inner_text("#ddns") and
                      "tiktokcdn" not in page.inner_text("#ddns"))
                page.fill("#dq", "")
                # deep link direto para o outro aparelho
                page.goto(base + "/#/device/" + urllib.parse.quote(MAC_B), wait_until="networkidle")
                page.wait_for_selector("#deviceView:not(.hidden)", timeout=10000)
                page.wait_for_timeout(600)
                check("browser: deep link abre o outro aparelho isolado com painéis recolhidos",
                      page.inner_text("#dname") == "Outro-Aparelho" and
                      page.locator("#deviceView .panel.collapsed").count() == 8)
                page.locator("#deviceView .panel > h2").first.click()
                page.wait_for_timeout(150)
                check("browser: deep link mostra só os dados do outro aparelho",
                      "outro.example.com" in page.inner_text("#ddns") and
                      "tiktok" not in page.inner_text("#ddns"))
                page.click("#backbtn")
                page.wait_for_selector("#homeView:not(.hidden)", timeout=10000)
                check("browser: voltar retorna à tela inicial",
                      page.is_visible("#homeView") and not page.is_visible("#deviceView") and
                      page.evaluate("location.hash") in ("#/", "#"))
                check("browser: sem erros no console", not errors, str(errors))
                browser.close()
    finally:
        ui.stop()

    ok = sum(1 for r in results if r[1])
    print(f"TOTAL: {len(results)} testes, {ok} OK, {len(results) - ok} falhas")
    print("RESULT=" + ("OK" if ok == len(results) else "FAIL"))
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
