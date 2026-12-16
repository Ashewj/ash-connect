"""Teste da UI/API por aparelho (somente leitura, contra o serviço em produção).

Valida:
  * tela inicial: apenas os 7 cards de resumo + painel Dispositivos (chevron);
  * clique no dispositivo: visão do aparelho com cards e painéis filtrados por MAC/IP;
  * endpoints /api/dns, /api/flows, /api/http e /api/adblock/hits aceitam ?mac=;
  * adblock continua global (toggle no card e painéis globais na visão do aparelho).

Uso: python tools\\test_device_ui.py
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

GATEWAY = "192.168.137.1"
API = f"http://{GATEWAY}:8777"

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"{'OK  ' if ok else 'FAIL'} {name}" + (f" — {detail}" if detail else ""))
    return bool(ok)


def http(path: str, timeout: float = 15.0):
    req = urllib.request.Request(API + path)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        ctype = r.headers.get("Content-Type", "")
        return r.status, (json.loads(raw) if "json" in ctype else raw.decode("utf-8", "replace"))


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


def main() -> int:
    st, html = http("/")
    check("painel HTML responde", st == 200 and 'id="homeView"' in html and 'id="deviceView"' in html,
          f"{len(html)} bytes")
    home = re.search(r'<section id="homeView">(.*?)</section>', html, re.S)
    home_html = home.group(1) if home else ""
    n_cards = home_html.count('<div class="card">')
    n_panels = home_html.count('<div class="panel">')
    check("tela inicial tem 7 cards", n_cards == 7, f"{n_cards} cards")
    check("tela inicial tem apenas o painel Dispositivos",
          n_panels == 1 and "Dispositivos (online e histórico)" in home_html,
          f"{n_panels} painel(is) na home")
    check("total de 9 painéis (1 home + 8 visão do aparelho, 4 globais de adblock)",
          html.count('class="chev"') == 9,
          f"{html.count('class=\"chev\"')} chevrons")
    check("visão do aparelho tem botão voltar e cards do aparelho",
          all(x in html for x in ('id="backbtn"', 'id="d_ndns"', 'id="d_nflow"', 'id="d_in"', 'id="d_out"', 'id="d_abhits"')))
    check("botão voltar tem texto Voltar com seta SVG",
          'id="backbtn"' in html and '>Voltar</button>' in html and
          re.search(r'<button id="backbtn".*?<svg.*?</svg>Voltar</button>', html, re.S) is not None)
    check("8 painéis da visão do aparelho vêm recolhidos no HTML",
          html.count('<div class="panel collapsed">') == 8 and
          html.count('<div class="panel collapsed"><h2 aria-expanded="false">') == 8,
          f"{html.count('<div class=\"panel collapsed\">')} recolhidos")
    check("adblock global na visão do aparelho",
          "Adblock (DNS-level — global" in html and 'id="abpill"' in html and
          'id="d_abstate"' in html)

    st, clients = http("/api/clients")
    check("API /api/clients", st == 200 and isinstance(clients, list) and len(clients) > 0,
          f"{len(clients)} cliente(s): {[(c.get('mac'), c.get('hostname')) for c in clients]}")
    if not clients:
        print("TOTAL:", len(results), "testes,", sum(1 for r in results if r[1]), "OK")
        print("RESULT=FAIL")
        return 1
    dev = clients[0]
    mac = str(dev["mac"])
    qs = "mac=" + urllib.parse.quote(mac)

    for path, label, limit in (
        ("/api/dns", "dns", 60),
        ("/api/flows", "flows", 40),
        ("/api/http", "http", 30),
        ("/api/adblock/hits", "hits", 25),
    ):
        st, rows = http(f"{path}?limit={limit}&{qs}")
        ok = st == 200 and isinstance(rows, list)
        if ok:
            for r in rows:
                if r.get("mac") and str(r["mac"]).upper() != mac.upper() and r.get("ip") != dev.get("ip"):
                    ok = False
                    break
                if not r.get("mac") and r.get("ip") and r.get("ip") != dev.get("ip"):
                    ok = False
                    break
        check(f"API {path}?{qs} filtrado pelo aparelho", ok,
              f"{len(rows) if isinstance(rows, list) else '?'} registro(s); cliente={mac} ip={dev.get('ip')}")

    st, ab = http("/api/adblock")
    check("API /api/adblock continua global", st == 200 and isinstance(ab.get("rules_block"), int) and
          isinstance(ab.get("hits_total"), int),
          f"enabled={ab.get('enabled')} regras={ab.get('rules_block')} hits={ab.get('hits_total')}")

    exe = browser_path()
    if not exe:
        check("navegador para teste de UI", False, "Edge/Chrome não encontrado")
    else:
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True, executable_path=exe)
                page = browser.new_page(viewport={"width": 1300, "height": 900})
                errors: list[str] = []
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
                page.goto(API + "/", wait_until="networkidle")
                page.wait_for_selector("#clients tr.devrow", timeout=15000)
                check("browser: home visível, visão do aparelho oculta",
                      page.is_visible("#homeView") and not page.is_visible("#deviceView"))
                check("browser: home mostra 7 cards e 1 painel (Dispositivos)",
                      page.locator("#homeView .card:visible").count() == 7 and
                      page.locator(".panel:visible").count() == 1 and
                      "dispositivos" in page.locator(".panel:visible h2").inner_text().lower(),
                      page.locator(".panel:visible h2").inner_text())
                check("browser: card de anúncios tem toggle global",
                      page.is_visible("#abpill") and page.get_attribute("#abpill", "role") == "switch")
                page.locator("#clients tr.devrow").first.click()
                page.wait_for_function("location.hash.startsWith('#/device/')")
                page.wait_for_selector("#deviceView:not(.hidden)", timeout=10000)
                page.wait_for_timeout(700)
                check("browser: clique abre a visão do aparelho",
                      page.is_visible("#deviceView") and not page.is_visible("#homeView") and
                      page.inner_text("#dname").strip() not in ("", "—"),
                      f"hash={page.evaluate('location.hash')} aparelho={page.inner_text('#dname')}")
                check("browser: visão do aparelho tem 5 cards + 8 painéis",
                      page.locator("#deviceView .card:visible").count() == 5 and
                      page.locator("#deviceView .panel:visible").count() == 8,
                      f"cards={page.locator('#deviceView .card:visible').count()} "
                      f"painéis={page.locator('#deviceView .panel:visible').count()}")
                check("browser: todos os painéis da visão do aparelho abrem recolhidos",
                      page.locator("#deviceView .panel.collapsed").count() == 8 and
                      page.locator('#deviceView .panel > h2[aria-expanded="false"]').count() == 8 and
                      page.locator("#deviceView .panel table:visible").count() == 0,
                      f"colapsados={page.locator('#deviceView .panel.collapsed').count()} "
                      f"tabelas_visiveis={page.locator('#deviceView .panel table:visible').count()}")
                geo = page.evaluate("""() => {
                  const b = document.querySelector('#backbtn').getBoundingClientRect();
                  const h = document.querySelector('.devhead').getBoundingClientRect();
                  const bar = document.querySelector('.devbar').getBoundingClientRect();
                  return {btn: (b.left+b.right)/2, btnL: b.left, btnY: b.top+b.height/2,
                          headY: h.top+h.height/2, headCx: (h.left+h.right)/2,
                          barCx: (bar.left+bar.right)/2, btnText: document.querySelector('#backbtn').innerText.trim()};
                }""")
                check("browser: cabeçalho centralizado (sem o botão) e botão alinhado à esquerda",
                      geo["btnText"].lower() == "voltar" and
                      abs(geo["headCx"] - geo["barCx"]) <= 2 and
                      abs(geo["btnY"] - geo["headY"]) <= 2 and
                      geo["btnL"] < geo["headCx"] - 100,
                      f"btn={geo['btnText']!r} centro_titulo={geo['headCx']:.1f} "
                      f"centro_barra={geo['barCx']:.1f} dy={abs(geo['btnY']-geo['headY']):.1f}")
                # expande os 8 painéis para conferir os dados filtrados
                for i in range(page.locator("#deviceView .panel").count()):
                    if "collapsed" in (page.locator("#deviceView .panel").nth(i).get_attribute("class") or ""):
                        page.locator("#deviceView .panel > h2").nth(i).click()
                page.wait_for_timeout(150)
                check("browser: expandir painel mostra a tabela",
                      page.locator("#deviceView .panel table:visible").count() == 7 and
                      page.locator("#deviceView .panel.collapsed").count() == 0,
                      f"tabelas_visiveis={page.locator('#deviceView .panel table:visible').count()}")
                check("browser: painéis do aparelho mostram só dados dele",
                      all(ip == dev.get("ip") for ip in page.locator("#ddns tr td:nth-child(2)").all_inner_texts()) and
                      all(ip == dev.get("ip") for ip in page.locator("#dflows tr td:nth-child(2)").all_inner_texts()) and
                      all(ip == dev.get("ip") for ip in page.locator("#dhttp tr td:nth-child(2)").all_inner_texts()),
                      f"dns={page.locator('#ddns tr').count()} fluxos={page.locator('#dflows tr').count()} "
                      f"http={page.locator('#dhttp tr').count()} ip={dev.get('ip')}")
                check("browser: adblock global permanece na visão do aparelho",
                      "global" in page.locator("#deviceView .panel h2").filter(has_text="Adblock").inner_text().lower())
                page.click("#backbtn")
                page.wait_for_selector("#homeView:not(.hidden)", timeout=10000)
                check("browser: botão voltar retorna à tela inicial",
                      page.is_visible("#homeView") and not page.is_visible("#deviceView") and
                      page.evaluate("location.hash") in ("#/", "#"))
                check("browser: sem erros no console", not errors, str(errors))
                browser.close()
        except Exception as e:
            check("browser: execução do teste de UI", False, f"{type(e).__name__}: {e}")

    ok = sum(1 for r in results if r[1])
    print(f"TOTAL: {len(results)} testes, {ok} OK, {len(results) - ok} falhas")
    print("RESULT=" + ("OK" if ok == len(results) else "FAIL"))
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
