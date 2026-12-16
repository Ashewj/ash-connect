"""Teste offline da configuração persistente de SSID/senha (Edge headless).

Não toca no banco, no ash-connect.json nem no serviço de produção: usa
arquivo de configuração, banco SQLite e WebUI temporários. Valida:
  * padrão de fábrica internet-01 / 12345678 e prioridade do arquivo salvo;
  * validação de SSID/senha e gravação atômica (ida e volta);
  * CLI `config` (salvar, mostrar, inválido, --reset);
  * API GET/POST /api/config (salva no arquivo, ativo x salvo, restart_required);
  * browser: botão "Configurar Wi-Fi", modal, validação, salvar, persistir.

Uso: python tools\\test_wifi_config.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import sys
import tempfile
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from ashconnect import cli
from ashconnect.config import (Config, validate_passphrase, validate_ssid)
from ashconnect.db import Store
from ashconnect.web import WebUI

PORT = 8789
BASE = f"http://127.0.0.1:{PORT}"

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


def http_json(path: str, method: str = "GET", body: dict | None = None):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8") or "{}")


def run_cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli.main(argv)
    return rc, out.getvalue(), err.getvalue()


def main() -> int:
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="ash_wifi_cfg_"))
    cfg_path = tmp / "ash-connect.json"

    # --- padrão de fábrica (sem arquivo salvo) ---
    fresh = Config.load(cfg_path)
    check("sem arquivo: padrão de fábrica internet-01 / 12345678",
          fresh.ssid == "internet-01" and fresh.passphrase == "12345678" and
          pathlib.Path(fresh.config_file) == cfg_path,
          f"ssid={fresh.ssid} senha={fresh.passphrase}")

    # --- validação ---
    def bad(fn, value) -> bool:
        try:
            fn(value)
            return False
        except ValueError:
            return True

    check("validação rejeita SSID vazio / longo / controle e aceita normal",
          bad(validate_ssid, "") and bad(validate_ssid, "x" * 33) and
          bad(validate_ssid, "a\nb") and validate_ssid("  ashewj  ") == "ashewj")
    check("validação rejeita senha curta/longa/acentuada e aceita 12345678 e SenhaTeste123",
          bad(validate_passphrase, "1234567") and bad(validate_passphrase, "x" * 64) and
          bad(validate_passphrase, "senhacomç") and
          validate_passphrase("12345678") == "12345678" and
          validate_passphrase("SenhaTeste123") == "SenhaTeste123")

    # --- CLI config: salvar / mostrar / inválido / reset ---
    rc, out, err = run_cli(["--config", str(cfg_path), "config",
                            "--ssid", "ashewj", "--password", "SenhaTeste123"])
    saved_json = json.loads(cfg_path.read_text(encoding="utf-8"))
    check("CLI config salva ashewj + SenhaTeste123 em ash-connect.json",
          rc == 0 and saved_json.get("ssid") == "ashewj" and
          saved_json.get("passphrase") == "SenhaTeste123" and
          "configuração salva" in out, f"rc={rc}")
    rc, out, err = run_cli(["--config", str(cfg_path), "config"])
    check("CLI config mostra o que está salvo",
          rc == 0 and "ashewj" in out and "SenhaTeste123" in out and
          "internet-01" in out and "12345678" in out)
    rc, out, err = run_cli(["--config", str(cfg_path), "config", "--ssid", "x" * 33])
    check("CLI config rejeita SSID inválido sem alterar o arquivo",
          rc == 2 and "inválida" in err and
          json.loads(cfg_path.read_text(encoding="utf-8"))["ssid"] == "ashewj")
    rc, out, err = run_cli(["--config", str(cfg_path), "config", "--ssid", "   "])
    check("CLI config rejeita SSID vazio sem alterar o arquivo",
          rc == 2 and "inválida" in err and
          json.loads(cfg_path.read_text(encoding="utf-8"))["ssid"] == "ashewj")
    rc, out, err = run_cli(["--config", str(cfg_path), "config", "--password", "123"])
    check("CLI config rejeita senha curta sem alterar o arquivo",
          rc == 2 and "inválida" in err and
          json.loads(cfg_path.read_text(encoding="utf-8"))["passphrase"] == "SenhaTeste123")
    rc, out, err = run_cli(["--config", str(cfg_path), "config", "--reset"])
    reset_json = json.loads(cfg_path.read_text(encoding="utf-8"))
    check("CLI config --reset restaura o padrão internet-01 / 12345678",
          rc == 0 and reset_json.get("ssid") == "internet-01" and
          reset_json.get("passphrase") == "12345678")
    rc, out, err = run_cli(["--config", str(cfg_path), "config",
                            "--ssid", "ashewj", "--password", "SenhaTeste123"])
    reloaded = Config.load(cfg_path)
    check("Config.load lê o arquivo salvo (prioridade sobre o padrão)",
          rc == 0 and reloaded.ssid == "ashewj" and
          reloaded.passphrase == "SenhaTeste123" and
          reloaded.band_mode == "speed" and
          reloaded.gateway == "192.168.137.1")
    rc, out, err = run_cli(["--config", str(cfg_path), "config", "--band", "range"])
    disk_band = json.loads(cfg_path.read_text(encoding="utf-8"))
    check("CLI config --band range salva 2,4 GHz (paredes) preservando SSID/senha",
          rc == 0 and disk_band.get("band_mode") == "range" and
          disk_band.get("ssid") == "ashewj" and
          disk_band.get("passphrase") == "SenhaTeste123" and
          "2.4 GHz" in out and "faixa   : range" in out,
          f"rc={rc} band={disk_band.get('band_mode')}")
    rc, out, err = run_cli(["--config", str(cfg_path), "config"])
    check("CLI config mostra a faixa salva e o padrão",
          rc == 0 and "faixa   : range (2.4 GHz)" in out and
          "faixa=speed" in out, out.strip().splitlines()[-2] if out.strip() else "")
    rc, out, err = run_cli(["--config", str(cfg_path), "config", "--band", "speed"])
    check("CLI config --band speed volta para 5 GHz (velocidade)",
          rc == 0 and Config.load(cfg_path).band_mode == "speed" and
          "5 GHz" in out)

    # escrita atômica preserva chaves extras do arquivo
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    raw["custom_key"] = "manter"
    cfg_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    reloaded.save()
    kept = json.loads(cfg_path.read_text(encoding="utf-8"))
    check("Config.save preserva chaves extras e não grava config_file",
          kept.get("custom_key") == "manter" and "config_file" not in kept and
          not (tmp / "ash-connect.json.tmp").exists())

    # --- API + browser (WebUI local com config/banco temporários) ---
    cfg = Config.load(cfg_path)
    cfg.db_path = str(tmp / "test.db")
    cfg.web_port = PORT
    st = Store(cfg.db_path)
    st.adblock_init(True)
    active = {"running": True, "ssid": cfg.ssid, "passphrase": cfg.passphrase,
              "gateway": "192.168.137.1", "clients": 0,
              "band": "5 GHz", "channel": 36, "frequency_mhz": 5180}
    ui = WebUI(cfg, st, lambda self=None: active, None)
    ui.start()
    try:
        status_code, c = http_json("/api/config")
        check("API GET /api/config traz salvo, ativo, padrão e faixas",
              status_code == 200 and c.get("ssid") == "ashewj" and
              c.get("passphrase") == "SenhaTeste123" and
              c.get("band_mode") == "speed" and
              c.get("active") == {"ssid": "ashewj", "passphrase": "SenhaTeste123",
                                  "band_mode": "speed"} and
              c.get("restart_required") is False and
              c.get("defaults") == {"ssid": "internet-01", "passphrase": "12345678"} and
              set((c.get("bands") or {}).keys()) == {"range", "speed"} and
              c.get("live", {}).get("band") == "5 GHz" and
              c.get("live", {}).get("channel") == 36,
              f"salvo={c.get('ssid')} ativo={c.get('active')} restart={c.get('restart_required')}")

        status_code, c = http_json("/api/config", "POST",
                                   {"ssid": "internet-01", "passphrase": "12345678"})
        disk = json.loads(cfg_path.read_text(encoding="utf-8"))
        check("API POST /api/config salva internet-01 / 12345678 no arquivo",
              status_code == 200 and c.get("ok") is True and
              c.get("ssid") == "internet-01" and c.get("passphrase") == "12345678" and
              c.get("restart_required") is True and c.get("active", {}).get("ssid") == "ashewj" and
              disk.get("ssid") == "internet-01" and disk.get("passphrase") == "12345678",
              f"restart_required={c.get('restart_required')} ativo={c.get('active')}")
        check("API POST /api/config não troca o SSID ativo em memória (só após reiniciar)",
              cfg.ssid == "ashewj" and cfg.passphrase == "SenhaTeste123")
        status_code, c = http_json("/api/config")
        check("API GET /api/config seguinte mostra o novo salvo e restart_required",
              c.get("ssid") == "internet-01" and c.get("passphrase") == "12345678" and
              c.get("restart_required") is True)

        status_code, c = http_json("/api/config", "POST",
                                   {"ssid": "ashewj", "passphrase": "SenhaTeste123"})
        check("API POST /api/config voltando para ashewj / SenhaTeste123 zera restart_required",
              status_code == 200 and c.get("restart_required") is False and
              json.loads(cfg_path.read_text(encoding="utf-8")).get("ssid") == "ashewj")

        status_code, c = http_json("/api/config", "POST", {"band_mode": "range"})
        disk = json.loads(cfg_path.read_text(encoding="utf-8"))
        check("API POST /api/config muda só a faixa para range (2,4 GHz) e pede reinício",
              status_code == 200 and c.get("band_mode") == "range" and
              c.get("restart_required") is True and
              c.get("active", {}).get("band_mode") == "speed" and
              c.get("active", {}).get("ssid") == "ashewj" and
              disk.get("band_mode") == "range" and disk.get("ssid") == "ashewj" and
              disk.get("passphrase") == "SenhaTeste123",
              f"salvo={c.get('band_mode')} ativo={c.get('active')}")
        status_code, c = http_json("/api/config", "POST", {"band_mode": "speed"})
        check("API POST /api/config voltando a faixa para speed zera restart_required",
              status_code == 200 and c.get("band_mode") == "speed" and
              c.get("restart_required") is False and
              Config.load(cfg_path).band_mode == "speed")
        status_code, c = http_json("/api/config", "POST", {"band_mode": "turbo"})
        check("API POST /api/config rejeita faixa inválida (400) sem alterar o arquivo",
              status_code == 400 and "faixa" in str(c.get("error")) and
              Config.load(cfg_path).band_mode == "speed",
              str(c.get("error")))

        status_code, c = http_json("/api/config", "POST",
                                   {"ssid": "ashewj", "passphrase": "123"})
        check("API POST /api/config rejeita senha curta (400) sem alterar o arquivo",
              status_code == 400 and "8 e 63" in str(c.get("error")) and
              json.loads(cfg_path.read_text(encoding="utf-8")).get("passphrase") == "SenhaTeste123",
              str(c.get("error")))
        status_code, c = http_json("/api/config", "POST",
                                   {"ssid": "x" * 33, "passphrase": "SenhaTeste123"})
        check("API POST /api/config rejeita SSID longo (400)",
              status_code == 400 and "SSID" in str(c.get("error")), str(c.get("error")))
        evs = st.events(10)
        cfg_evs = [e for e in evs if e.get("kind") == "config"]
        check("evento de config registrado sem vazar a senha",
              any("wifi salvo ssid=ashewj" in e.get("message", "") for e in cfg_evs) and
              any("banda=range" in e.get("message", "") for e in cfg_evs) and
              all("SenhaTeste123" not in e.get("message", "") and
                  "12345678" not in e.get("message", "") for e in cfg_evs),
              f"{len(cfg_evs)} evento(s)")

        exe = browser_path()
        if not exe:
            check("navegador para teste de UI", False, "Edge/Chrome não encontrado")
        else:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True, executable_path=exe)
                page = browser.new_page(viewport={"width": 1300, "height": 820})
                errors: list[str] = []
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
                page.goto(BASE + "/", wait_until="networkidle")
                page.wait_for_timeout(400)
                check("browser: home continua com 7 cards, 1 painel e botão Configurar Wi-Fi",
                      page.locator("#homeView .card:visible").count() == 7 and
                      page.locator(".panel:visible").count() == 1 and
                      page.is_visible("#cfgbtn") and
                      "configurar wi-fi" in page.inner_text("#cfgbtn").lower() and
                      not page.is_visible("#cfgmodal"))
                page.click("#cfgbtn")
                page.wait_for_selector("#cfgmodal:not(.hidden)")
                check("browser: modal abre com os valores salvos, o ativo e a faixa",
                      page.input_value("#cfgssid") == "ashewj" and
                      page.input_value("#cfgpass") == "SenhaTeste123" and
                      page.input_value("#cfgwifiband") == "speed" and
                      "5 GHz" in page.inner_text("#cfgbandinfo") and
                      "canal 36" in page.inner_text("#cfgbandinfo") and
                      page.locator("#cfgwifiband option").count() == 2 and
                      page.inner_text("#cfgfile") == "ash-connect.json" and
                      "ashewj" in page.inner_text("#cfgactive") and
                      page.inner_text("#cfgmsg").strip() == "",
                      f"ssid={page.input_value('#cfgssid')} faixa={page.input_value('#cfgwifiband')}")
                check("browser: foco vai para o campo SSID", page.evaluate(
                    "document.activeElement && document.activeElement.id") == "cfgssid")
                page.fill("#cfgssid", "internet-01")
                page.fill("#cfgpass", "123")
                page.click("#cfgsave")
                page.wait_for_timeout(150)
                check("browser: senha curta é barrada no formulário sem gravar",
                      "8 e 63" in page.inner_text("#cfgmsg") and
                      "bad" in (page.get_attribute("#cfgmsg", "class") or "") and
                      json.loads(cfg_path.read_text(encoding="utf-8"))["passphrase"] == "SenhaTeste123")
                page.fill("#cfgssid", "internet-01")
                page.fill("#cfgpass", "12345678")
                page.select_option("#cfgwifiband", "range")
                page.click("#cfgsave")
                page.wait_for_selector("#cfgmsg.ok", timeout=5000)
                msg = page.inner_text("#cfgmsg")
                disk_browser = json.loads(cfg_path.read_text(encoding="utf-8"))
                check("browser: salvar grava SSID/senha/faixa e avisa que só vale após reiniciar",
                      "Salvo em ash-connect.json" in msg and "reinicie o serviço" in msg and
                      "SSID ashewj" in msg and
                      disk_browser["ssid"] == "internet-01" and
                      disk_browser["passphrase"] == "12345678" and
                      disk_browser["band_mode"] == "range",
                      msg)
                check("browser: card SSID da home continua mostrando o SSID ativo (ashewj)",
                      page.inner_text("#ssid").strip() == "ashewj",
                      page.inner_text("#ssid").strip())
                page.screenshot(path=str(pathlib.Path(ROOT) / "state" / "ui_config_modal.png"))
                page.keyboard.press("Escape")
                page.wait_for_timeout(150)
                check("browser: Esc fecha o modal", not page.is_visible("#cfgmodal"))
                page.reload(wait_until="networkidle")
                page.wait_for_timeout(300)
                page.click("#cfgbtn")
                page.wait_for_selector("#cfgmodal:not(.hidden)")
                check("browser: recarregar mostra config salvo (internet-01 / 12345678 / range) e aviso",
                      page.input_value("#cfgssid") == "internet-01" and
                      page.input_value("#cfgpass") == "12345678" and
                      page.input_value("#cfgwifiband") == "range" and
                      "reinício" in page.inner_text("#cfgmsg"),
                      f"ssid={page.input_value('#cfgssid')} faixa={page.input_value('#cfgwifiband')} msg={page.inner_text('#cfgmsg')}")
                page.fill("#cfgssid", "ashewj")
                page.fill("#cfgpass", "SenhaTeste123")
                page.select_option("#cfgwifiband", "speed")
                page.click("#cfgsave")
                page.wait_for_function(
                    "document.querySelector('#cfgmsg').textContent.includes('já está valendo')",
                    timeout=5000)
                check("browser: salvar ashewj / SenhaTeste123 / speed (igual ao ativo) confirma sem reinício",
                      json.loads(cfg_path.read_text(encoding="utf-8"))["ssid"] == "ashewj" and
                      json.loads(cfg_path.read_text(encoding="utf-8"))["passphrase"] == "SenhaTeste123" and
                      json.loads(cfg_path.read_text(encoding="utf-8"))["band_mode"] == "speed" and
                      "já está valendo no ar" in page.inner_text("#cfgmsg"),
                      page.inner_text("#cfgmsg"))
                page.click("#cfgcancel")
                page.wait_for_timeout(150)
                check("browser: Cancelar fecha o modal", not page.is_visible("#cfgmodal"))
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
