"""CLI do ash-connect."""
from __future__ import annotations

import argparse
import csv
import json
import os
import pathlib
import subprocess
import sys
import time

from .band import DEFAULT_BAND_MODE, band_label, channel_info, validate_band_mode
from .config import (DEFAULT_PASSPHRASE, DEFAULT_SSID, Config, STATE_DIR,
                     validate_passphrase, validate_ssid)
from .db import Store


def _fmt_bytes(n: float | int | None) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} GB"


def _fmt_ts(t: float | None) -> str:
    if not t:
        return "-"
    return time.strftime("%d/%m %H:%M:%S", time.localtime(t))


def _is_admin() -> bool:
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def cmd_start(args) -> int:
    from .service import run
    cfg = Config.load(args.config)
    if args.ssid:
        cfg.ssid = args.ssid
    if args.password:
        cfg.passphrase = args.password
    if getattr(args, "band", None):
        cfg.band_mode = args.band
    try:
        cfg.ssid = validate_ssid(cfg.ssid)
        cfg.passphrase = validate_passphrase(cfg.passphrase)
        cfg.band_mode = validate_band_mode(cfg.band_mode)
    except ValueError as e:
        print(f"ERRO: configuração de Wi-Fi inválida: {e}", file=sys.stderr)
        return 2
    if args.uplink:
        cfg.uplink_adapter_match = args.uplink
    if args.port:
        cfg.web_port = args.port
    if not _is_admin():
        print("ERRO: ash-connect precisa ser executado como Administrador.", file=sys.stderr)
        return 2
    return run(cfg)


def cmd_config(args) -> int:
    """Mostra ou altera SSID/senha persistidos em ash-connect.json."""
    cfg = Config.load(args.config)
    changed = False
    if getattr(args, "reset", False):
        cfg.ssid = DEFAULT_SSID
        cfg.passphrase = DEFAULT_PASSPHRASE
        cfg.band_mode = DEFAULT_BAND_MODE
        changed = True
    try:
        if getattr(args, "ssid", None) is not None:
            cfg.ssid = validate_ssid(args.ssid)
            changed = True
        if getattr(args, "password", None) is not None:
            cfg.passphrase = validate_passphrase(args.password)
            changed = True
        if getattr(args, "band", None) is not None:
            cfg.band_mode = validate_band_mode(args.band)
            changed = True
        cfg.ssid = validate_ssid(cfg.ssid)
        cfg.passphrase = validate_passphrase(cfg.passphrase)
        cfg.band_mode = validate_band_mode(cfg.band_mode)
    except ValueError as e:
        print(f"ERRO: configuração de Wi-Fi inválida: {e}", file=sys.stderr)
        return 2
    if changed:
        path = cfg.save()
        print(f"configuração salva em {path}")
    else:
        print(f"arquivo : {cfg.config_file}")
    print(f"SSID    : {cfg.ssid}")
    print(f"senha   : {cfg.passphrase}")
    print(f"faixa   : {cfg.band_mode} ({band_label(cfg.band_mode)})")
    print(f"padrão  : SSID={DEFAULT_SSID} senha={DEFAULT_PASSPHRASE} faixa={DEFAULT_BAND_MODE}")
    if changed:
        print("nota    : vale no ar ao reiniciar o serviço (python -m ashconnect stop + start).")
    return 0


def _request_stop() -> None:
    (STATE_DIR / "service.stop").write_text("stop", encoding="utf-8")


def _force_kill(pid: int) -> None:
    subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)


def _stop_running_service(timeout: float = 15.0) -> str:
    """Pede a parada do serviço pelo arquivo de controle; devolve o resultado."""
    ctl = STATE_DIR / "service.stop"
    pid_file = STATE_DIR / "service.pid"
    if not pid_file.exists():
        # tenta encerrar um AP órfão mesmo assim
        _request_stop()
        return "none"
    try:
        pid = int(pid_file.read_text().strip() or 0)
    except Exception:
        pid = 0
    _request_stop()
    deadline = time.time() + max(0.0, timeout)
    while time.time() < deadline:
        if not pid_file.exists():
            return "stopped"
        time.sleep(0.5)
    if not pid:
        return "failed"
    try:
        _force_kill(pid)
        pid_file.unlink(missing_ok=True)
        return "killed"
    except Exception:
        return "failed"


def cmd_stop(args) -> int:
    res = _stop_running_service(getattr(args, "timeout", 15.0))
    if res == "none":
        print("nenhum serviço em execução (arquivo de AP sinalizado).")
        return 0
    if res == "stopped":
        print("ash-connect parado.")
        return 0
    if res == "killed":
        print("processo encerrado à força.")
        return 0
    print("nao foi possivel parar o servico.", file=sys.stderr)
    return 1


def cmd_restart(args) -> int:
    """Para o serviço (se estiver rodando), espera e sobe de novo."""
    from .restart import PENDING_FILE, log_restart, pid_alive
    wait_pid = int(getattr(args, "wait_pid", 0) or 0)
    delay = getattr(args, "delay", None)
    delay = 12.0 if delay is None else max(0.0, float(delay))
    timeout = float(getattr(args, "stop_timeout", 15.0) or 15.0)
    log_restart(f"restart iniciado wait_pid={wait_pid or '-'} delay={delay:g}s")
    if wait_pid:
        if pid_alive(wait_pid):
            _request_stop()
            deadline = time.time() + timeout
            while time.time() < deadline and pid_alive(wait_pid):
                time.sleep(0.3)
            if pid_alive(wait_pid):
                log_restart(f"pid {wait_pid} nao saiu em {timeout:g}s; encerrando a forca")
                try:
                    _force_kill(wait_pid)
                except Exception:
                    pass
                for _ in range(20):
                    if not pid_alive(wait_pid):
                        break
                    time.sleep(0.25)
        log_restart(f"pid antigo {wait_pid} encerrado={not pid_alive(wait_pid)}")
    else:
        res = _stop_running_service(timeout)
        log_restart(f"parada: {res}")
        if res == "failed":
            print("nao foi possivel parar o servico.", file=sys.stderr)
            return 1
    (STATE_DIR / "service.stop").unlink(missing_ok=True)
    (STATE_DIR / "service.pid").unlink(missing_ok=True)
    PENDING_FILE.unlink(missing_ok=True)
    if delay > 0:
        log_restart(f"aguardando {delay:g}s antes de subir de novo")
        time.sleep(delay)
    if not _is_admin():
        log_restart("falha: sem privilegio de administrador")
        print("ERRO: reiniciar precisa ser executado como Administrador.", file=sys.stderr)
        return 2
    log_restart("subindo novo servico")
    ns = argparse.Namespace(config=getattr(args, "config", None), ssid=None,
                            password=None, uplink=None, port=None, band=None)
    rc = cmd_start(ns)
    log_restart(f"servico anterior terminou com codigo {rc}")
    return rc


def cmd_status(args) -> int:
    cfg = Config.load(args.config)
    store = Store(cfg.db_path)
    pid_file = STATE_DIR / "service.pid"
    running = pid_file.exists()
    ap_state = None
    try:
        ap_state = json.loads((STATE_DIR / "ap.state").read_text(encoding="utf-8-sig"))
    except Exception:
        pass
    clients = store.clients()
    online = sum(1 for c in clients if c.get("online"))
    print(f"servico   : {'ATIVO' if running else 'parado'}")
    if ap_state:
        print(f"AP        : SSID={ap_state.get('ssid')} ifIndex={ap_state.get('ifindex')} ({ap_state.get('name')})")
        ch = channel_info(ap_state.get("guid"))
        print(f"faixa     : salvo={cfg.band_mode} ({band_label(cfg.band_mode)})"
              + (f"  no ar={ch.get('band')} canal={ch.get('channel')}" if ch.get("channel") else ""))
    print(f"gateway   : {cfg.gateway}  rede {cfg.network}")
    print(f"clientes  : {online} online agora, {len(clients)} no histórico")
    print(f"dns       : {len(store.dns_log(500))} consultas registradas (ultimas 500)")
    print(f"banco     : {cfg.db_path}")
    if clients:
        print()
        print(f"{'STATUS':8} {'MAC':18} {'IP':16} {'NOME':20} {'recb':>10} {'env':>10}  visto")
        for c in clients:
            status = "online" if c.get("online") else "offline"
            print(f"{status:8} {c['mac']:18} {c['ip'] or '-':16} {(c['hostname'] or '-')[:20]:20} "
                  f"{_fmt_bytes(c['bytes_in']):>10} {_fmt_bytes(c['bytes_out']):>10}  {_fmt_ts(c['last_seen'])}")
    return 0


def cmd_remove(args) -> int:
    cfg = Config.load(args.config)
    store = Store(cfg.db_path)
    stats = store.delete_client(args.ident)
    if not stats.get("clients"):
        print(f"nada encontrado para {args.ident!r} (use MAC ou IP de um cliente do banco).")
        return 1
    print(f"removido {args.ident}: " + ", ".join(f"{k}={v}" for k, v in stats.items()))
    return 0


def cmd_clients(args) -> int:
    cfg = Config.load(args.config)
    store = Store(cfg.db_path)
    for c in store.clients():
        print(json.dumps(c, ensure_ascii=False))
    return 0


def cmd_dns(args) -> int:
    cfg = Config.load(args.config)
    store = Store(cfg.db_path)
    since = time.time() - args.minutes * 60 if args.minutes else None
    rows = store.dns_log(args.limit, since)
    for r in rows:
        answers = json.loads(r["answers"] or "[]")
        print(f"{_fmt_ts(r['ts'])}  {r['ip'] or '-':15}  {r['qname']:45} {r['qtype']:6} "
              f"{r['rcode']:9} {', '.join(answers[:2])}")
    return 0


def cmd_flows(args) -> int:
    cfg = Config.load(args.config)
    store = Store(cfg.db_path)
    since = time.time() - args.minutes * 60 if args.minutes else None
    for f in store.flows(args.limit, since, args.mac):
        print(f"{_fmt_ts(f['last_ts'])}  {f['ip'] or '-':15} {f['proto']:4} "
              f"{f['dst_ip']}:{f['dst_port']:<6} {(f['domain'] or '-')[:38]:38} "
              f"{_fmt_bytes(f['bytes_in']):>9} {_fmt_bytes(f['bytes_out']):>9}")
    return 0


def cmd_http(args) -> int:
    cfg = Config.load(args.config)
    store = Store(cfg.db_path)
    for h in store.http_log(args.limit):
        print(f"{_fmt_ts(h['ts'])}  {h['ip'] or '-':15} {h['method']:6} {h['host']}{h['path'][:80]}")
    return 0


def cmd_events(args) -> int:
    cfg = Config.load(args.config)
    store = Store(cfg.db_path)
    for e in store.events(args.limit):
        print(f"{_fmt_ts(e['ts'])}  {e['kind']:10} {e['message']}")
    return 0


def cmd_export(args) -> int:
    cfg = Config.load(args.config)
    store = Store(cfg.db_path)
    out = pathlib.Path(args.out)
    data = {
        "exported_at": time.time(),
        "clients": store.clients(),
        "dns": store.dns_log(args.limit),
        "flows": store.flows(args.limit),
        "http": store.http_log(args.limit),
        "events": store.events(args.limit),
    }
    out.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"exportado: {out} ({out.stat().st_size} bytes)")
    return 0


def cmd_adblock(args) -> int:
    from .adblock import AdblockEngine, import_file, normalize_domain, update_known_lists
    cfg = Config.load(args.config)
    store = Store(cfg.db_path)
    store.adblock_init(cfg.adblock_enabled)
    act = getattr(args, "ab_action", None) or "status"
    if act == "status":
        st = store.adblock_stats()
        snap = AdblockEngine(cfg, store).snapshot()
        print(f"adblock   : {'LIGADO' if st['enabled'] else 'DESLIGADO'} (rev {st['revision']})")
        print(f"regras    : {st['rules_block']} bloqueios, {st['rules_allow']} excecoes "
              f"(engine: {snap['rules_block']} / {snap['rules_allow']}, rev {snap['revision']})")
        print(f"listas    : {st['lists']}")
        print(f"bloqueios : {st['hits_total']} total, {st['hits_24h']} nas ultimas 24h")
        if st.get("last_hit"):
            print("ultimo    :", json.dumps(st["last_hit"], ensure_ascii=False))
        for t in st.get("top_blocked", [])[:5]:
            print(f"  top {t['hits']:>6}  {t['rule']}")
        return 0
    if act == "on":
        rev = store.adblock_set_enabled(True)
        print(f"adblock ligado (rev {rev})")
        return 0
    if act == "off":
        rev = store.adblock_set_enabled(False)
        print(f"adblock desligado (rev {rev})")
        return 0
    if act == "stats":
        print(json.dumps(store.adblock_stats(), ensure_ascii=False, indent=2))
        return 0
    if act == "lists":
        rows = store.adblock_lists()
        if not rows:
            print("nenhuma lista importada (use: ash-connect adblock update)")
            return 0
        print(f"{'NOME':22} {'FORMATO':10} {'BLOQ':>8} {'EXC':>5} {'IGN':>8} {'ATIVA':5} IMPORTADA  TITULO")
        for r in rows:
            print(f"{r['name']:22} {(r.get('format') or '-'):10} {r['blocks']:>8} {r['allows']:>5} "
                  f"{(r.get('skipped_count') or 0):>8} {'sim' if r['enabled'] else 'nao':5} "
                  f"{_fmt_ts(r.get('imported_at')):16} {r.get('title') or ''}")
        return 0
    if act == "import":
        res = import_file(store, args.name, args.path, args.format,
                          title=args.title, url=args.url)
        print(json.dumps({**res, "ok": True}, ensure_ascii=False))
        return 0
    if act == "update":
        results = update_known_lists(store, offline=args.offline, only=args.names or None)
        all_ok = True
        for r in results:
            if r.get("ok"):
                print(f"OK   {r['name']:20} {r['blocks']:>8} bloqueios {r['allows']:>5} excecoes "
                      f"{r['skipped']:>8} ignoradas ({r.get('source')})")
            else:
                all_ok = False
                print(f"ERRO {r.get('name')}: {r.get('error')}", file=sys.stderr)
        return 0 if all_ok else 1
    if act == "add":
        d = normalize_domain(args.domain)
        if not d:
            print(f"dominio invalido: {args.domain!r}", file=sys.stderr)
            return 1
        kind = "allow" if args.allow else "block"
        res = store.adblock_add_rule(d, kind)
        state = "adicionada" if res["added"] else "ja existia na lista manual"
        print(f"regra {kind} {d}: {state} (rev {res['revision']})")
        return 0
    if act == "remove":
        d = normalize_domain(args.domain) or args.domain.strip().lower().rstrip(".")
        kind = "allow" if args.allow else "block"
        res = store.adblock_remove_rule(d, kind)
        if not res["removed"]:
            print(f"regra {kind} {d} nao esta na lista manual", file=sys.stderr)
            return 1
        extra = f"; ainda presente em: {', '.join(res['remaining'])}" if res["remaining"] else ""
        print(f"regra {kind} {d} removida (rev {res['revision']}){extra}")
        return 0
    if act == "remove-list":
        res = store.adblock_remove_list(args.name)
        if not res["removed"]:
            print(f"lista nao encontrada: {args.name}", file=sys.stderr)
            return 1
        print(f"lista {args.name} removida (rev {res['revision']})")
        return 0
    if act == "check":
        d = normalize_domain(args.domain) or args.domain.strip().lower().rstrip(".")
        info = store.adblock_lookup(d)
        print(f"{d}: decisao={info['decision']} efetivo={info['effective']} "
              f"(adblock {'ligado' if info['enabled'] else 'desligado'})")
        for kind in ("allow", "block"):
            for r in info[kind]:
                print(f"  {kind:5} regra={r['domain']} listas={','.join(r['lists']) or 'manual'} hits={r['hits']}")
        return 0
    if act == "rules":
        for r in store.adblock_rules(args.limit, search=args.search, kind=args.kind):
            print(f"{r['kind']:5} {r['hits']:>8}  {r['domain']:55} {r.get('lists') or ''}")
        return 0
    if act in ("blocked", "hits"):
        for h in store.adblock_hits(args.limit):
            print(f"{_fmt_ts(h['ts'])}  {h['ip'] or '-':15} {h['qname']:48} {h['qtype'] or '':5} "
                  f"regra={h['rule']} ({h['kind']})")
        return 0
    return 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ash-connect",
                                description="Hotspot Wi-Fi com histórico de acesso por dispositivo")
    p.add_argument("--config", help="arquivo ash-connect.json")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("start", help="inicia AP + DHCP + DNS + NAT + painel")
    s.add_argument("--ssid")
    s.add_argument("--password")
    s.add_argument("--band", choices=["range", "speed"],
                   help="faixa do AP: range=2,4 GHz (paredes) ou speed=5 GHz (velocidade)")
    s.add_argument("--uplink", help="substring do adaptador de uplink")
    s.add_argument("--port", type=int, help="porta do painel web")
    s.set_defaults(func=cmd_start)

    s = sub.add_parser("stop", help="para o serviço")
    s.add_argument("--timeout", type=float, default=15.0,
                   help="segundos de espera antes de encerrar à força (padrão: 15)")
    s.set_defaults(func=cmd_stop)

    s = sub.add_parser("restart", help="reinicia o serviço (aplica SSID/senha salvos)")
    s.add_argument("--delay", type=float, default=12.0,
                   help="segundos entre a parada e a subida (padrão: 12)")
    s.add_argument("--stop-timeout", type=float, default=15.0,
                   help="segundos de espera pela parada antes de encerrar à força")
    s.add_argument("--wait-pid", type=int, default=0,
                   help=argparse.SUPPRESS)
    s.set_defaults(func=cmd_restart)

    s = sub.add_parser("config", help="mostra/altera SSID, senha e faixa salvos em ash-connect.json")
    s.add_argument("--ssid", help=f"nome da rede (padrão: {DEFAULT_SSID})")
    s.add_argument("--password", help=f"senha do Wi-Fi, 8 a 63 caracteres (padrão: {DEFAULT_PASSPHRASE})")
    s.add_argument("--band", choices=["range", "speed"],
                   help="faixa: range=2,4 GHz (mais alcance/paredes) ou speed=5 GHz (mais velocidade)")
    s.add_argument("--reset", action="store_true",
                   help=f"restaura o padrão ({DEFAULT_SSID} / {DEFAULT_PASSPHRASE} / faixa speed)")
    s.set_defaults(func=cmd_config)

    s = sub.add_parser("status", help="estado atual")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("clients", help="lista dispositivos (JSON)")
    s.set_defaults(func=cmd_clients)

    s = sub.add_parser("remove", help="remove um dispositivo e todo o histórico dele (MAC ou IP)")
    s.add_argument("ident", help="MAC (aa:bb:cc:dd:ee:ff) ou IP do cliente")
    s.set_defaults(func=cmd_remove)

    s = sub.add_parser("dns", help="consultas DNS registradas")
    s.add_argument("--limit", type=int, default=50)
    s.add_argument("--minutes", type=int, default=0)
    s.set_defaults(func=cmd_dns)

    s = sub.add_parser("flows", help="fluxos de rede registrados")
    s.add_argument("--limit", type=int, default=50)
    s.add_argument("--minutes", type=int, default=0)
    s.add_argument("--mac")
    s.set_defaults(func=cmd_flows)

    s = sub.add_parser("http", help="requisições HTTP capturadas")
    s.add_argument("--limit", type=int, default=50)
    s.set_defaults(func=cmd_http)

    s = sub.add_parser("events", help="log de eventos")
    s.add_argument("--limit", type=int, default=50)
    s.set_defaults(func=cmd_events)

    s = sub.add_parser("export", help="exporta histórico em JSON")
    s.add_argument("--out", required=True)
    s.add_argument("--limit", type=int, default=100000)
    s.set_defaults(func=cmd_export)

    s = sub.add_parser("adblock", help="adblock DNS-level (listas/regras/bloqueios no SQLite)")
    s.set_defaults(func=cmd_adblock)
    ab = s.add_subparsers(dest="ab_action")
    sp = ab.add_parser("status", help="estado e estatísticas")
    sp.set_defaults(func=cmd_adblock)
    sp = ab.add_parser("on", help="liga o adblock")
    sp.set_defaults(func=cmd_adblock)
    sp = ab.add_parser("off", help="desliga o adblock")
    sp.set_defaults(func=cmd_adblock)
    sp = ab.add_parser("lists", help="listas importadas")
    sp.set_defaults(func=cmd_adblock)
    sp = ab.add_parser("stats", help="estatísticas em JSON")
    sp.set_defaults(func=cmd_adblock)
    sp = ab.add_parser("import", help="importa lista de arquivo local")
    sp.add_argument("name")
    sp.add_argument("path")
    sp.add_argument("--format", default="auto",
                    choices=["auto", "connectify", "hosts", "adblock", "easylist",
                             "adguard", "abp", "domains"])
    sp.add_argument("--title")
    sp.add_argument("--url")
    sp.set_defaults(func=cmd_adblock)
    sp = ab.add_parser("update", help="baixa/atualiza as listas conhecidas (offline usa lists/)")
    sp.add_argument("names", nargs="*")
    sp.add_argument("--offline", action="store_true")
    sp.set_defaults(func=cmd_adblock)
    sp = ab.add_parser("add", help="adiciona regra manual (bloqueio, ou exceção com --allow)")
    sp.add_argument("domain")
    sp.add_argument("--allow", action="store_true")
    sp.set_defaults(func=cmd_adblock)
    sp = ab.add_parser("remove", help="remove regra manual")
    sp.add_argument("domain")
    sp.add_argument("--allow", action="store_true")
    sp.set_defaults(func=cmd_adblock)
    sp = ab.add_parser("remove-list", help="remove uma lista importada")
    sp.add_argument("name")
    sp.set_defaults(func=cmd_adblock)
    sp = ab.add_parser("check", help="explica a decisão para um domínio")
    sp.add_argument("domain")
    sp.set_defaults(func=cmd_adblock)
    sp = ab.add_parser("rules", help="lista regras (busca/tipo)")
    sp.add_argument("--limit", type=int, default=50)
    sp.add_argument("--search")
    sp.add_argument("--kind", choices=["block", "allow"])
    sp.set_defaults(func=cmd_adblock)
    sp = ab.add_parser("blocked", aliases=["hits"], help="bloqueios registrados")
    sp.add_argument("--limit", type=int, default=50)
    sp.set_defaults(func=cmd_adblock)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
