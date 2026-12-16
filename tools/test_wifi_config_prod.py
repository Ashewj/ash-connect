"""Teste (somente leitura) da configuração persistente em produção.

Valida que o painel/serviço em http://192.168.137.1:8777 está lendo o
`ash-connect.json` salvo (lido do arquivo, que não é versionado), que o padrão
de fábrica é internet-01 / 12345678 e que o modal "Configurar Wi-Fi" mostra os valores sem
alterar nada (nenhum POST é feito).

Uso: python tools\\test_wifi_config_prod.py
"""
from __future__ import annotations

import io
import json
import os
import pathlib
import sys
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

GATEWAY = "192.168.137.1"
API = f"http://{GATEWAY}:8777"


def _expected():
    path = pathlib.Path(ROOT) / "ash-connect.json"
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        saved = {}
    band = saved.get("band_mode") or os.environ.get("ASHCONNECT_BAND") or "speed"
    band = "range" if str(band).strip().lower() in ("range", "2.4", "2,4", "2.4ghz", "2g", "24") else "speed"
    return (saved.get("ssid") or os.environ.get("ASHCONNECT_SSID") or "internet-01",
            saved.get("passphrase") or os.environ.get("ASHCONNECT_PASSPHRASE") or "12345678",
            band)


EXP_SSID, EXP_PASS, EXP_BAND = _expected()
EXP_BAND_LABEL = "2.4 GHz" if EXP_BAND == "range" else "5 GHz"

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"{'OK  ' if ok else 'FAIL'} {name}" + (f" — {detail}" if detail else ""))
    return bool(ok)


def http(path: str):
    with urllib.request.urlopen(API + path, timeout=15) as r:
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
    st_code, c = http("/api/config")
    check("API /api/config responde", st_code == 200 and isinstance(c, dict),
          f"{len(c)} campos")
    check("config salvo em produção: SSID e senha batem com o ash-connect.json",
          c.get("ssid") == EXP_SSID and c.get("passphrase") == EXP_PASS,
          f"ssid={c.get('ssid')!r} senha={'ok' if c.get('passphrase') == EXP_PASS else 'diferente'}")
    check("config ativo é o mesmo do salvo (sem reinício pendente)",
          c.get("active") == {"ssid": c.get("ssid"), "passphrase": c.get("passphrase"),
                              "band_mode": c.get("band_mode")} and
          c.get("band_mode") == EXP_BAND and c.get("restart_required") is False,
          f"active={c.get('active')} band={c.get('band_mode')} restart_required={c.get('restart_required')}")
    bands = c.get("bands") or {}
    check("faixas disponíveis no painel: range (2,4 GHz paredes) e speed (5 GHz velocidade)",
          set(bands.keys()) == {"range", "speed"} and
          "2,4 GHz" in bands.get("range", {}).get("label", "") and
          "paredes" in (bands.get("range", {}).get("label", "") +
                        bands.get("range", {}).get("detail", "")).lower() and
          "5 GHz" in bands.get("speed", {}).get("label", "") and
          "velocidade" in (bands.get("speed", {}).get("label", "") +
                           bands.get("speed", {}).get("detail", "")).lower(),
          f"bandas={sorted(bands)}")
    check("padrão de fábrica exposto: internet-01 / 12345678",
          c.get("defaults") == {"ssid": "internet-01", "passphrase": "12345678"},
          str(c.get("defaults")))
    path = pathlib.Path(str(c.get("config_file") or ""))
    on_disk = {}
    if path.is_file():
        try:
            on_disk = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            on_disk = {}
    check("ash-connect.json existe no disco com o SSID/senha esperados",
          path.name == "ash-connect.json" and on_disk.get("ssid") == EXP_SSID and
          on_disk.get("passphrase") == EXP_PASS and
          (on_disk.get("band_mode") or "speed") == EXP_BAND,
          f"{path} band_mode={on_disk.get('band_mode')}")
    st_code, status = http("/api/status")
    check("serviço no ar com o SSID/senha ativos e interface do AP",
          st_code == 200 and status.get("running") is True and
          status.get("ssid") == EXP_SSID and status.get("passphrase") == EXP_PASS and
          isinstance(status.get("ap_ifindex"), int),
          f"ssid={status.get('ssid')} ifIndex={status.get('ap_ifindex')}")
    ch = status.get("channel")
    ch_ok = isinstance(ch, int) and ((1 <= ch <= 14) if EXP_BAND == "range" else ch >= 32)
    check("faixa real do AP no ar bate com a faixa salva (canal e frequência)",
          status.get("band_mode") == EXP_BAND and
          status.get("band") == EXP_BAND_LABEL and ch_ok and
          isinstance(status.get("frequency_mhz"), int),
          f"faixa={status.get('band')} canal={ch} freq={status.get('frequency_mhz')} "
          f"(salvo={EXP_BAND}, esperado={EXP_BAND_LABEL})")

    exe = browser_path()
    if not exe:
        check("navegador para teste de UI", False, "Edge/Chrome não encontrado")
    else:
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True, executable_path=exe)
                page = browser.new_page(viewport={"width": 1300, "height": 820})
                errors: list[str] = []
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
                page.goto(API + "/", wait_until="networkidle")
                page.wait_for_timeout(500)
                check("browser: home continua com 7 cards, 1 painel e botão Configurar Wi-Fi",
                      page.locator("#homeView .card:visible").count() == 7 and
                      page.locator(".panel:visible").count() == 1 and
                      page.is_visible("#cfgbtn") and
                      page.inner_text("#ssid").strip() == EXP_SSID,
                      f"ssid_card={page.inner_text('#ssid').strip()}")
                page.click("#cfgbtn")
                page.wait_for_selector("#cfgmodal:not(.hidden)")
                check("browser: modal abre com o SSID/senha salvos e a faixa salva",
                      page.input_value("#cfgssid") == EXP_SSID and
                      page.input_value("#cfgpass") == EXP_PASS and
                      page.input_value("#cfgwifiband") == EXP_BAND and
                      "No ar agora" in page.inner_text("#cfgbandinfo") and
                      page.inner_text("#cfgfile") == "ash-connect.json" and
                      EXP_SSID in page.inner_text("#cfgactive"),
                      f"ssid={page.input_value('#cfgssid')} faixa={page.input_value('#cfgwifiband')} arquivo={page.inner_text('#cfgfile')}")
                check("browser: sem aviso de reinício (salvo = ativo)",
                      page.inner_text("#cfgmsg").strip() == "",
                      repr(page.inner_text("#cfgmsg")))
                page.screenshot(path=str(pathlib.Path(ROOT) / "state" / "ui_config_prod.png"))
                page.keyboard.press("Escape")
                page.wait_for_timeout(150)
                check("browser: Esc fecha o modal", not page.is_visible("#cfgmodal"))
                check("browser: sem erros no console", not errors, str(errors))
                browser.close()
        except Exception as e:
            check("browser: execução do teste do modal", False, f"{type(e).__name__}: {e}")

    ok = sum(1 for r in results if r[1])
    print(f"TOTAL: {len(results)} testes, {ok} OK, {len(results) - ok} falhas")
    print("RESULT=" + ("OK" if ok == len(results) else "FAIL"))
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
