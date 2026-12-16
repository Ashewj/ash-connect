"""Teste offline do botão "Reiniciar" e do endpoint /api/restart (Edge headless).

Não reinicia o serviço nem toca no ash-connect.json / banco / state de produção:
  * estado (config, banco, WebUI e STATE_DIR) em diretório temporário;
  * protocolo de parada (service.stop/service.pid) validado com processos dummy;
  * fluxo do cmd_restart com cmd_start e _is_admin simulados;
  * POST /api/restart com request_restart simulado (inclui 409 "já em curso");
  * browser: botão ao lado de "Configurar Wi-Fi", modal de confirmação, cancelar,
    Esc, confirmar → mensagem de reinício → espera started_at mudar → reload.

Uso: python tools\\test_restart_button.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from ashconnect import cli, restart
from ashconnect.config import Config
from ashconnect.db import Store
from ashconnect.web import PAGE, WebUI

PORT = 8790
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


def main() -> int:
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="ash_restart_test_"))
    tmp_state = tmp / "state"
    tmp_state.mkdir()
    cfg_path = tmp / "ash-connect.json"
    cfg_path.write_text(json.dumps({"ssid": "ashewj", "passphrase": "SenhaTeste123"}), encoding="utf-8")
    cfg = Config.load(cfg_path)

    # ---------- 1. HTML/estrutura ----------
    check("HTML tem botão Reiniciar ao lado de Configurar Wi-Fi no header",
          PAGE.count('id="cfgbtn"') == 1 and PAGE.count('id="restartbtn"') == 1 and
          PAGE.index('id="cfgbtn"') < PAGE.index('id="restartbtn"') < PAGE.index('id="pill"') and
          ">Reiniciar</button>" in PAGE and "#restartbtn" in PAGE,
          "cfgbtn -> restartbtn -> pill")
    check("estrutura do painel preservada (9 chevrons, 8 painéis recolhidos, 7 cards na home)",
          PAGE.count('class="chev"') == 9 and PAGE.count('class="panel collapsed"') == 8 and
          PAGE.count('class="card"') == 12 and 'id="rstmodal"' in PAGE and 'id="rstgo"' in PAGE,
          f"cards={PAGE.count('class=\"card\"')}")

    # ---------- 2. protocolo de parada/restart (STATE_DIR temporário) ----------
    orig = (cli.STATE_DIR, restart.STATE_DIR, restart.PENDING_FILE,
            cli._is_admin, cli.cmd_start)
    dummy_procs: list[subprocess.Popen] = []
    try:
        cli.STATE_DIR = tmp_state
        restart.STATE_DIR = tmp_state
        restart.PENDING_FILE = tmp_state / "restart.pending"

        dummy_script = (
            "import os, sys, time, pathlib\n"
            "sd = pathlib.Path(sys.argv[1])\n"
            "(sd / 'service.pid').write_text(str(os.getpid()))\n"
            "while not (sd / 'service.stop').exists():\n"
            "    time.sleep(0.1)\n"
            "(sd / 'service.stop').unlink(missing_ok=True)\n"
            "(sd / 'service.pid').unlink(missing_ok=True)\n"
        )
        d1 = subprocess.Popen([sys.executable, "-c", dummy_script, str(tmp_state)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        dummy_procs.append(d1)
        for _ in range(50):
            if (tmp_state / "service.pid").exists():
                break
            time.sleep(0.1)
        res = cli._stop_running_service(timeout=6.0)
        d1.wait(timeout=5)
        check("parada coordenada: service.stop faz o serviço sair e limpar o pid",
              res == "stopped" and not (tmp_state / "service.pid").exists() and
              not (tmp_state / "service.stop").exists(), f"res={res} rc={d1.returncode}")

        d2 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        dummy_procs.append(d2)
        (tmp_state / "service.pid").write_text(str(d2.pid))
        t0 = time.time()
        res = cli._stop_running_service(timeout=0.7)
        d2.wait(timeout=5)
        check("parada forçada (taskkill) quando o serviço não sai no prazo",
              res == "killed" and not (tmp_state / "service.pid").exists() and
              time.time() - t0 < 8, f"res={res} em {time.time() - t0:.1f}s")

        # spawn_restart: comando correto e saída em restart_helper.out (nunca service.out)
        captured: dict = {}
        orig_popen = restart.subprocess.Popen

        class FakeProc:
            pid = 4321

        def fake_popen(cmd, **kw):
            captured["cmd"] = cmd
            captured["kw"] = kw
            return FakeProc()

        # trava o service.out como o launcher em segundo plano faz
        locked = open(tmp_state / "service.out", "wb")
        restart.subprocess.Popen = fake_popen
        try:
            pid = restart.spawn_restart(cfg, wait_pid=987, delay=12.0)
        finally:
            restart.subprocess.Popen = orig_popen
            locked.close()
        cmd = captured.get("cmd") or []
        kw = captured.get("kw") or {}
        out_name = getattr(kw.get("stdout"), "name", str(kw.get("stdout")))
        rlog = (tmp_state / "restart.log").read_text(encoding="utf-8") if (tmp_state / "restart.log").exists() else ""
        check("spawn_restart usa restart_helper.out (não service.out travado) e monta o comando",
              pid == 4321 and cmd[1:4] == ["-m", "ashconnect", "--config"] and
              cmd[4] == str(cfg_path) and cmd[5:] == ["restart", "--delay", "12.0", "--wait-pid", "987"] and
              "restart_helper.out" in out_name and "helper disparado pid=4321" in rlog,
              f"out={out_name}")
        (tmp_state / "restart.log").unlink(missing_ok=True)

        # request_restart: guarda de reinício em andamento + chamada ao spawn
        calls: list[tuple] = []
        orig_spawn = restart.spawn_restart
        restart.spawn_restart = lambda c, wait_pid=None, delay=12.0: (calls.append((c, wait_pid, delay)) or 777)
        try:
            info = restart.request_restart(cfg, wait_pid=123, delay=12.0)
            busy_ok = False
            try:
                restart.request_restart(cfg, wait_pid=123, delay=12.0)
            except RuntimeError as e:
                busy_ok = "andamento" in str(e)
            pending = restart.PENDING_FILE.exists()
            # marcador antigo (>180 s) é descartado
            old = time.time() - 400
            os.utime(restart.PENDING_FILE, (old, old))
            info2 = restart.request_restart(cfg, wait_pid=456, delay=5.0)
            check("request_restart dispara helper, cria marcador e recusa duplicado (stale expira)",
                  info.get("helper_pid") == 777 and busy_ok and pending and
                  info2.get("helper_pid") == 777 and len(calls) == 2 and
                  calls[0][1] == 123 and calls[1][2] == 5.0,
                  f"calls={len(calls)} busy={busy_ok}")
            restart.PENDING_FILE.unlink(missing_ok=True)
        finally:
            restart.spawn_restart = orig_spawn

        # cmd_restart: espera pid antigo, mata se preciso, aguarda delay e chama cmd_start
        d3 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        dummy_procs.append(d3)
        (tmp_state / "service.pid").write_text(str(d3.pid))
        restart.PENDING_FILE.write_text("999 0\n", encoding="utf-8")
        started: list = []
        cli._is_admin = lambda: True
        cli.cmd_start = lambda ns: (started.append(ns) or 0)
        rc = cli.cmd_restart(SimpleNamespace(wait_pid=d3.pid, delay=0.0,
                                             stop_timeout=0.7, config=str(cfg_path)))
        d3.wait(timeout=5)
        rlog = (tmp_state / "restart.log").read_text(encoding="utf-8") if (tmp_state / "restart.log").exists() else ""
        check("cmd_restart: encerra pid antigo, limpa marcadores e sobe com o mesmo --config",
              rc == 0 and not restart.pid_alive(d3.pid) and len(started) == 1 and
              started[0].config == str(cfg_path) and
              not (tmp_state / "service.pid").exists() and
              not (tmp_state / "service.stop").exists() and
              not restart.PENDING_FILE.exists() and "subindo novo servico" in rlog,
              f"rc={rc} started={len(started)}")
        # sem admin: não sobe, retorna 2
        cli._is_admin = lambda: False
        (tmp_state / "restart.log").unlink(missing_ok=True)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.cmd_restart(SimpleNamespace(wait_pid=0, delay=0.0,
                                                 stop_timeout=1.0, config=str(cfg_path)))
        check("cmd_restart sem administrador retorna 2 com mensagem clara",
              rc == 2 and "Administrador" in err.getvalue() and len(started) == 1,
              err.getvalue().strip())
    finally:
        cli.STATE_DIR, restart.STATE_DIR, restart.PENDING_FILE, cli._is_admin, cli.cmd_start = orig
        for p in dummy_procs:
            try:
                if p.poll() is None:
                    p.kill()
            except Exception:
                pass

    # ---------- 3. API + browser (WebUI local, request_restart simulado) ----------
    cfg = Config.load(cfg_path)
    cfg.db_path = str(tmp / "test.db")
    cfg.web_port = PORT
    st = Store(cfg.db_path)
    st.adblock_init(True)
    active = {"running": True, "ssid": "ashewj", "passphrase": "SenhaTeste123",
              "gateway": "192.168.137.1", "clients": 0, "started_at": 1000.0}
    fake = {"mode": "ok", "calls": 0, "updated": False}
    orig_req = restart.request_restart

    def fake_request_restart(c, wait_pid=None, delay=12.0):
        if fake["mode"] == "busy":
            raise RuntimeError("já existe um reinício em andamento; aguarde o painel voltar")
        fake["calls"] += 1
        fake["last"] = (str(c.config_file), wait_pid, delay)

        def later():
            time.sleep(1.0)
            active["started_at"] = active["started_at"] + 50.0
            fake["updated"] = True
        threading.Thread(target=later, daemon=True).start()
        return {"helper_pid": 4242, "delay": delay}

    restart.request_restart = fake_request_restart
    ui = WebUI(cfg, st, lambda self=None: dict(active), None)
    exe = browser_path()
    try:
        ui.start()
        code, c = http_json("/api/restart", "POST", {})
        check("POST /api/restart responde 200 com helper/delay e registra evento",
              code == 200 and c.get("ok") is True and c.get("restarting") is True and
              c.get("helper_pid") == 4242 and c.get("delay") == 12.0 and
              fake["last"] == (str(cfg_path), os.getpid(), 12.0) and
              any(e.get("kind") == "service" and "restart solicitado pelo painel" in e.get("message", "")
                  for e in st.events(5)),
              f"code={code} calls={fake['calls']}")

        fake["mode"] = "busy"
        code, c = http_json("/api/restart", "POST", {})
        fake["mode"] = "ok"
        check("POST /api/restart durante reinício em curso devolve 409 em português",
              code == 409 and "andamento" in str(c.get("error")), f"code={code}")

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
                box_cfg = page.locator("#cfgbtn").bounding_box()
                box_rst = page.locator("#restartbtn").bounding_box()
                box_pill = page.locator("#pill").bounding_box()
                same_line = abs(box_cfg["y"] - box_rst["y"]) < 2 and abs(box_rst["y"] - box_pill["y"]) < 2
                adjacent = 0 < box_rst["x"] - (box_cfg["x"] + box_cfg["width"]) <= 30
                check("browser: home com 7 cards, 1 painel e botão Reiniciar à direita de Configurar Wi-Fi na mesma linha",
                      page.locator("#homeView .card:visible").count() == 7 and
                      page.locator(".panel:visible").count() == 1 and
                      page.is_visible("#restartbtn") and
                      page.inner_text("#restartbtn").strip().lower() == "reiniciar" and
                      same_line and adjacent,
                      f"dy={box_rst['y'] - box_cfg['y']:.1f} gap={box_rst['x'] - (box_cfg['x'] + box_cfg['width']):.1f}")

                page.click("#restartbtn")
                page.wait_for_selector("#rstmodal:not(.hidden)")
                check("browser: Reiniciar abre confirmação com aviso de indisponibilidade e botões",
                      "reiniciar o serviço" in page.inner_text("#rsttitle").lower() and
                      "20 a 40 segundos" in page.inner_text("#rstnote") and
                      "Reiniciar agora" in page.inner_text("#rstgo") and
                      page.is_visible("#rstcancel") and
                      not page.is_visible("#rstwait") and
                      page.evaluate("document.activeElement && document.activeElement.id") == "rstgo")
                page.screenshot(path=str(pathlib.Path(ROOT) / "state" / "ui_restart_modal.png"))
                page.click("#rstcancel")
                page.wait_for_timeout(150)
                check("browser: Cancelar fecha a confirmação sem chamar /api/restart",
                      not page.is_visible("#rstmodal") and fake["calls"] == 1,
                      f"calls={fake['calls']}")
                page.click("#restartbtn")
                page.wait_for_selector("#rstmodal:not(.hidden)")
                page.keyboard.press("Escape")
                page.wait_for_timeout(150)
                check("browser: Esc fecha a confirmação sem reiniciar",
                      not page.is_visible("#rstmodal") and fake["calls"] == 1)
                page.click("#restartbtn")
                page.wait_for_selector("#rstmodal:not(.hidden)")
                with page.expect_navigation(wait_until="load", timeout=20000):
                    page.click("#rstgo")
                page.wait_for_load_state("networkidle")
                page.wait_for_timeout(600)
                check("browser: confirmar chama /api/restart, aguarda o serviço novo e recarrega a página",
                      fake["calls"] == 2 and fake["updated"] is True and
                      page.locator("#rstmodal").get_attribute("class").endswith("hidden") and
                      page.locator("#cfgmodal").get_attribute("class").endswith("hidden"),
                      f"calls={fake['calls']} started_at={active['started_at']}")
                check("browser: após recarregar, home segue com 7 cards/1 painel e SSID ativo ashewj",
                      page.locator("#homeView .card:visible").count() == 7 and
                      page.locator(".panel:visible").count() == 1 and
                      page.is_visible("#cfgbtn") and page.is_visible("#restartbtn") and
                      page.inner_text("#ssid").strip() == "ashewj" and
                      "NO AR" in page.inner_text("#pill"))
                check("browser: sem erros no console", not errors, str(errors))
                browser.close()
    finally:
        restart.request_restart = orig_req
        ui.stop()

    ok = sum(1 for r in results if r[1])
    print(f"TOTAL: {len(results)} testes, {ok} OK, {len(results) - ok} falhas")
    print("RESULT=" + ("OK" if ok == len(results) else "FAIL"))
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
