"""Teste offline da seleção de faixa do AP (2,4 GHz paredes x 5 GHz velocidade).

Não toca no registro/adaptador nem no serviço: valida normalização dos modos,
perfis do driver, classificação de canal/frequência, integração com Config
(arquivo + variável de ambiente), chamada mockada do helper PowerShell,
payload/HTML/JS do painel e API /api/config com WebUI temporária.

Uso: python tools\\test_band.py
"""
from __future__ import annotations

import io
import json
import os
import pathlib
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from ashconnect import band
from ashconnect.band import (BAND_OPTIONS, BAND_PROFILES, apply_band,
                             band_from_channel, channel_frequency_mhz,
                             channel_info, validate_band_mode)
from ashconnect.config import Config
from ashconnect.db import Store
from ashconnect.web import PAGE, WebUI

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"{'OK  ' if ok else 'FAIL'} {name}" + (f" - {detail}" if detail else ""))
    return bool(ok)


def main() -> int:
    # --- normalização dos modos ---
    aliases_ok = all(validate_band_mode(v) == "range" for v in
                     ("range", "RANGE", "2.4", "2,4", "2.4ghz", "2g", "24",
                      "paredes", "parede", "alcance"))
    aliases_ok = aliases_ok and all(validate_band_mode(v) == "speed" for v in
                                    ("speed", "5", "5G", "5ghz", "5g", "velocidade", "fast"))
    check("validate_band_mode aceita apelidos de 2,4 GHz (range) e 5 GHz (speed)",
          aliases_ok)
    bad = 0
    for value in (None, "", " ", "turbo", "6ghz", "range speed"):
        try:
            validate_band_mode(value)
        except ValueError:
            bad += 1
    check("validate_band_mode rejeita valores inválidos", bad == 6, f"{bad}/6 rejeitados")
    check("opções e perfis cobrem range/speed com os valores do driver",
          set(BAND_OPTIONS) == {"range", "speed"} and
          "2,4 GHz" in BAND_OPTIONS["range"]["label"] and
          "5 GHz" in BAND_OPTIONS["speed"]["label"] and
          BAND_PROFILES["range"] == {"WifiProtocol_5g": "0", "PreferBand": "1",
                                     "WdiGOon5GHzBandSupported": "0", "BW40MHzFor2G": "0"} and
          BAND_PROFILES["speed"] == {"WifiProtocol_5g": "58", "PreferBand": "2",
                                     "WdiGOon5GHzBandSupported": "1", "BW40MHzFor2G": "1"},
          str(BAND_PROFILES))

    # --- classificação de canal e frequência ---
    check("band_from_channel classifica 2,4 GHz (1-14) e 5 GHz (>=32)",
          band_from_channel(1) == "2.4 GHz" and band_from_channel(6) == "2.4 GHz" and
          band_from_channel(11) == "2.4 GHz" and band_from_channel(13) == "2.4 GHz" and
          band_from_channel(14) == "2.4 GHz" and band_from_channel(36) == "5 GHz" and
          band_from_channel(149) == "5 GHz" and band_from_channel(165) == "5 GHz" and
          band_from_channel(0) is None and band_from_channel(None) is None and
          band_from_channel(15) is None and band_from_channel(20) is None and
          band_from_channel("x") is None)
    check("channel_frequency_mhz converte canais 2,4 GHz e 5 GHz",
          channel_frequency_mhz(1) == 2412 and channel_frequency_mhz(6) == 2437 and
          channel_frequency_mhz(11) == 2462 and channel_frequency_mhz(14) == 2484 and
          channel_frequency_mhz(36) == 5180 and channel_frequency_mhz(149) == 5745 and
          channel_frequency_mhz(None) is None and channel_frequency_mhz(0) is None)
    ci = channel_info(None)
    check("channel_info sem interface/guid informado devolve campos nulos",
          ci == {"channel": None, "frequency_mhz": None, "band": None}, str(ci))

    # --- Config: padrão, arquivo, env e round-trip ---
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="ash_band_"))
    cfg_path = tmp / "ash-connect.json"
    cfg = Config.load(cfg_path)
    check("Config padrão usa faixa speed (5 GHz) e expõe metadados",
          cfg.band_mode == "speed" and cfg.band_info["band"] == "5 GHz" and
          cfg.to_dict().get("band_mode") == "speed")
    cfg_path.write_text(json.dumps({"ssid": "ashewj", "passphrase": "SenhaTeste123",
                                    "band_mode": "range"}), encoding="utf-8")
    cfg = Config.load(cfg_path)
    check("Config.load lê band_mode=range do arquivo",
          cfg.band_mode == "range" and cfg.band_info["band"] == "2.4 GHz")
    cfg_path.write_text(json.dumps({"ssid": "ashewj", "passphrase": "SenhaTeste123",
                                    "band_mode": "5G"}), encoding="utf-8")
    check("Config.load normaliza apelido salvo (5G -> speed)",
          Config.load(cfg_path).band_mode == "speed")
    cfg_path.write_text(json.dumps({"ssid": "ashewj", "passphrase": "SenhaTeste123",
                                    "band_mode": "turbo"}), encoding="utf-8")
    check("Config.load cai no padrão speed se o arquivo tiver faixa inválida",
          Config.load(cfg_path).band_mode == "speed")
    old_env = os.environ.get("ASHCONNECT_BAND")
    try:
        os.environ["ASHCONNECT_BAND"] = "range"
        check("ASHCONNECT_BAND=range sobrescreve o arquivo (speed)",
              Config.load(cfg_path).band_mode == "range")
        os.environ["ASHCONNECT_BAND"] = "inválido"
        check("ASHCONNECT_BAND inválido é ignorado sem quebrar",
              Config.load(cfg_path).band_mode == "speed")
    finally:
        if old_env is None:
            os.environ.pop("ASHCONNECT_BAND", None)
        else:
            os.environ["ASHCONNECT_BAND"] = old_env
    cfg = Config.load(cfg_path)
    cfg.band_mode = "range"
    cfg.save()
    check("Config.save persiste band_mode=range (round-trip)",
          Config.load(cfg_path).band_mode == "range" and
          json.loads(cfg_path.read_text(encoding="utf-8"))["band_mode"] == "range")

    # --- apply_band com helper PowerShell mockado (sem tocar no adaptador real) ---
    calls: list[tuple[str, int]] = []
    orig_run_ps = band._run_ps
    orig_platform = sys.platform

    def fake_ok(script: str, timeout: int = 60):
        calls.append((script, timeout))
        return 0, json.dumps({"ok": True, "mode": "range", "adapter": "Wi-Fi",
                               "changed": ["PreferBand"], "values": {}}), ""

    try:
        band._run_ps = fake_ok
        res = apply_band(cfg)
        script = calls[0][0] if calls else ""
        check("apply_band('range') envia o perfil 2,4 GHz ao helper e lê o JSON",
              res.get("ok") is True and res.get("adapter") == "Wi-Fi" and
              "$mode = 'range'" in script and
              "WifiProtocol_5g = '0'" in script and
              "PreferBand = '1'" in script and
              "WdiGOon5GHzBandSupported = '0'" in script and
              "BW40MHzFor2G = '0'" in script and
              "Set-NetAdapterAdvancedProperty" in script and
              "Restart-NetAdapter" in script,
              f"calls={len(calls)}")
        cfg.band_mode = "speed"
        res = apply_band(cfg)
        script = calls[-1][0] if calls else ""
        check("apply_band('speed') envia o perfil 5 GHz (58/2/1/1)",
              res.get("ok") is True and res.get("mode") == "range" and
              "$mode = 'speed'" in script and
              "WifiProtocol_5g = '58'" in script and
              "PreferBand = '2'" in script and
              "WdiGOon5GHzBandSupported = '1'" in script and
              "BW40MHzFor2G = '1'" in script)
        res = apply_band("speed")
        check("apply_band aceita tanto Config quanto string de modo",
              res.get("ok") is True and len(calls) == 3)

        band._run_ps = lambda script, timeout=60: (1, "", "sem permissão")
        failed = ""
        try:
            apply_band("range")
        except RuntimeError as e:
            failed = str(e)
        check("apply_band propaga erro do helper com mensagem clara",
              "falha aplicando faixa range" in failed and "sem permissão" in failed,
              failed)
        try:
            apply_band("turbo")
        except ValueError as e:
            check("apply_band valida o modo antes de chamar o PowerShell",
                  "faixa inválida" in str(e))
        else:
            check("apply_band valida o modo antes de chamar o PowerShell", False)
        band._run_ps = orig_run_ps
        band.sys.platform = "linux"
        res = apply_band("range")
        check("apply_band fora do Windows devolve ok=False sem erro",
              res.get("ok") is False and "somente Windows" in res.get("error", ""),
              str(res))
    finally:
        band._run_ps = orig_run_ps
        band.sys.platform = orig_platform

    # --- HTML/JS do painel e API /api/config ---
    check("HTML do modal tem select de faixa (speed/range), info e envia band_mode",
          PAGE.count('id="cfgwifiband"') == 1 and
          PAGE.count('<option value="speed">') == 1 and
          PAGE.count('<option value="range">') == 1 and
          'id="cfgbandinfo"' in PAGE and
          "band_mode:$('#cfgwifiband').value" in PAGE and
          "Faixa de frequ" in PAGE)
    cfg2 = Config.load(cfg_path)
    cfg2.db_path = str(tmp / "t.db")
    cfg2.web_port = 8791
    st = Store(cfg2.db_path)
    st.adblock_init(True)
    live = {"running": True, "ssid": cfg2.ssid, "passphrase": cfg2.passphrase,
            "band_mode": "range", "band": "2.4 GHz", "channel": 11,
            "frequency_mhz": 2462}
    ui = WebUI(cfg2, st, lambda self=None: live, None)
    ui.start()
    try:
        import urllib.request
        with urllib.request.urlopen("http://127.0.0.1:8791/api/config", timeout=10) as r:
            payload = json.loads(r.read().decode("utf-8"))
        check("API /api/config expõe faixa salva/ativa, opções e canal real ao vivo",
              payload.get("band_mode") == "range" and
              payload.get("active", {}).get("band_mode") == "range" and
              payload.get("live", {}).get("band") == "2.4 GHz" and
              payload.get("live", {}).get("channel") == 11 and
              payload.get("bands", {}).get("range", {}).get("band") == "2.4 GHz" and
              payload.get("restart_required") is False,
              f"salvo={payload.get('band_mode')} live={payload.get('live')}")
    finally:
        ui.stop()

    ok = sum(1 for r in results if r[1])
    print(f"TOTAL: {len(results)} testes, {ok} OK, {len(results) - ok} falhas")
    print("RESULT=" + ("OK" if ok == len(results) else "FAIL"))
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
