"""Teste E2E real do botão "Reiniciar" em produção (ATENÇÃO: reinicia o serviço).

Clica em "Reiniciar" → "Reiniciar agora" no painel real, aguarda o painel
recarregar sozinho e confere: novo PID, novo started_at, SSID/senha ativos
(do ash-connect.json), trilha em state/restart.log e home intacta.

Uso: python tools\\test_restart_prod.py
"""
from __future__ import annotations

import io
import json
import os
import pathlib
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

STATE = pathlib.Path(ROOT) / "state"
API = "http://192.168.137.1:8777"
results: list[tuple[str, bool, str]] = []


def _expected():
    path = pathlib.Path(ROOT) / "ash-connect.json"
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        saved = {}
    return (saved.get("ssid") or os.environ.get("ASHCONNECT_SSID") or "internet-01",
            saved.get("passphrase") or os.environ.get("ASHCONNECT_PASSPHRASE") or "12345678")


EXP_SSID, EXP_PASS = _expected()


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"{'OK  ' if ok else 'FAIL'} {name}" + (f" — {detail}" if detail else ""))
    return bool(ok)


def get_json(path: str) -> dict:
    with urllib.request.urlopen(API + path, timeout=10) as r:
        import json
        return json.loads(r.read().decode("utf-8"))


def read_pid() -> int:
    try:
        return int((STATE / "service.pid").read_text().strip())
    except Exception:
        return 0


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
    old_pid = read_pid()
    before = get_json("/api/status")
    old_started = before.get("started_at")
    check("serviço no ar antes do teste (SSID/senha do ash-connect.json)",
          before.get("running") is True and before.get("ssid") == EXP_SSID and
          before.get("passphrase") == EXP_PASS and old_pid > 0,
          f"pid={old_pid} started_at={old_started}")
    exe = browser_path()
    if not exe:
        check("navegador disponível", False, "Edge/Chrome não encontrado")
        return 1

    from playwright.sync_api import sync_playwright
    t_click = time.time()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, executable_path=exe)
        page = browser.new_page(viewport={"width": 1300, "height": 820})
        page.goto(API + "/", wait_until="networkidle")
        page.wait_for_timeout(400)
        check("painel real: 7 cards, 1 painel, botão Configurar Wi-Fi e Reiniciar ao lado",
              page.locator("#homeView .card:visible").count() == 7 and
              page.locator(".panel:visible").count() == 1 and
              page.is_visible("#cfgbtn") and page.is_visible("#restartbtn") and
              page.inner_text("#restartbtn").strip().lower() == "reiniciar")
        page.click("#restartbtn")
        page.wait_for_selector("#rstmodal:not(.hidden)")
        page.screenshot(path=str(STATE / "ui_restart_prod_modal.png"))
        check("painel real: confirmação abre com aviso e botão Reiniciar agora",
              "20 a 40 segundos" in page.inner_text("#rstnote") and
              page.is_visible("#rstgo"))
        t_click = time.time()
        with page.expect_navigation(wait_until="load", timeout=150000):
            page.click("#rstgo")
        t_reload = time.time()
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(800)
        check("browser: página recarregou sozinha após o serviço voltar",
              page.locator("#homeView .card:visible").count() == 7 and
              page.locator(".panel:visible").count() == 1 and
              page.is_visible("#cfgbtn") and page.is_visible("#restartbtn") and
              page.inner_text("#ssid").strip() == EXP_SSID and
              "NO AR" in page.inner_text("#pill"),
              f"reload em {t_reload - t_click:.1f}s após o clique")
        page.screenshot(path=str(STATE / "ui_restart_prod_after.png"))
        browser.close()

    after = get_json("/api/status")
    new_pid = read_pid()
    check("novo processo no ar (PID mudou) com o mesmo SSID/senha",
          new_pid > 0 and new_pid != old_pid and after.get("running") is True and
          after.get("ssid") == EXP_SSID and after.get("passphrase") == EXP_PASS and
          after.get("started_at") not in (None, old_started),
          f"pid {old_pid} -> {new_pid}; started_at {old_started} -> {after.get('started_at')} (reload {t_reload - t_click:.1f}s)")
    rlog = (STATE / "restart.log").read_text(encoding="utf-8") if (STATE / "restart.log").exists() else ""
    check("trilha em state/restart.log: helper, parada do pid antigo, espera e subida",
          "helper disparado" in rlog and f"pid antigo {old_pid} encerrado=True" in rlog and
          "aguardando 12s antes de subir de novo" in rlog and "subindo novo servico" in rlog,
          f"últimas linhas: {' | '.join(rlog.strip().splitlines()[-4:])}")
    cfg = get_json("/api/config")
    check("config em produção: salvo = ativo (ash-connect.json), padrão internet-01 / 12345678",
          cfg.get("ssid") == EXP_SSID and cfg.get("passphrase") == EXP_PASS and
          cfg.get("active") == {"ssid": EXP_SSID, "passphrase": EXP_PASS} and
          cfg.get("restart_required") is False and
          cfg.get("defaults") == {"ssid": "internet-01", "passphrase": "12345678"})

    ok = sum(1 for r in results if r[1])
    print(f"TOTAL: {len(results)} testes, {ok} OK, {len(results) - ok} falhas")
    print("RESULT=" + ("OK" if ok == len(results) else "FAIL"))
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
