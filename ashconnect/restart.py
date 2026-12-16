"""Reinício do serviço em segundo plano (botão do painel e CLI `restart`).

O helper roda desanexado do serviço atual: pede a parada pelo arquivo de
controle, espera o processo antigo terminar de verdade, aguarda alguns
segundos (evita o bug conhecido de reconexão imediata do WiFiDirect) e sobe
um novo serviço em primeiro plano, herdando os privilégios de administrador
do processo que o criou.
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time

from .config import Config, PROJECT_DIR, STATE_DIR

CREATE_NEW_PROCESS_GROUP = 0x00000200
DETACHED_PROCESS = 0x00000008
DEFAULT_DELAY = 12.0
PENDING_FILE = STATE_DIR / "restart.pending"


def log_restart(msg: str) -> None:
    """Registra uma linha em state/restart.log (best-effort)."""
    try:
        STATE_DIR.mkdir(exist_ok=True)
        stamp = time.strftime("%d/%m %H:%M:%S")
        with open(STATE_DIR / "restart.log", "a", encoding="utf-8") as f:
            f.write(f"[{stamp}] {msg}\n")
    except Exception:
        pass


def pid_alive(pid: int) -> bool:
    """True se o processo com esse PID ainda está rodando."""
    if not pid or int(pid) <= 0:
        return False
    pid = int(pid)
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            if not k32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            k32.CloseHandle(ctypes.c_void_p(handle))
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def spawn_restart(cfg: Config, wait_pid: int | None = None,
                  delay: float = DEFAULT_DELAY) -> int:
    """Dispara `python -m ashconnect restart` desanexado; devolve o PID do helper."""
    cmd = [sys.executable, "-m", "ashconnect"]
    if cfg.config_file:
        cmd += ["--config", str(cfg.config_file)]
    cmd += ["restart", "--delay", str(float(delay))]
    if wait_pid:
        cmd += ["--wait-pid", str(int(wait_pid))]
    STATE_DIR.mkdir(exist_ok=True)
    # Nunca usar state/service.out: o launcher em segundo plano mantém esse
    # arquivo aberto com exclusividade e a abertura falharia com PermissionError.
    out_path = STATE_DIR / "restart_helper.out"
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    flags = 0
    if os.name == "nt":
        flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    out = None
    try:
        try:
            out = open(out_path, "ab")
            out.write(f"\n=== restart solicitado {time.strftime('%d/%m/%Y %H:%M:%S')} ===\n".encode("utf-8"))
            out.flush()
        except Exception:
            out = None
        kwargs = dict(cwd=str(PROJECT_DIR), stdin=subprocess.DEVNULL,
                      creationflags=flags, close_fds=True, env=env)
        if out is not None:
            kwargs.update(stdout=out, stderr=subprocess.STDOUT)
        else:
            kwargs.update(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        proc = subprocess.Popen(cmd, **kwargs)
    finally:
        if out is not None:
            try:
                out.close()
            except Exception:
                pass
    log_restart(f"helper disparado pid={proc.pid} wait_pid={wait_pid or '-'} delay={delay:g}s")
    return proc.pid


def request_restart(cfg: Config, wait_pid: int | None = None,
                    delay: float = DEFAULT_DELAY) -> dict:
    """Agenda um reinício a pedido do painel; recusa se já houver um em curso."""
    STATE_DIR.mkdir(exist_ok=True)
    if PENDING_FILE.exists():
        try:
            age = time.time() - PENDING_FILE.stat().st_mtime
        except OSError:
            age = 999.0
        if age < 180:
            raise RuntimeError("já existe um reinício em andamento; aguarde o painel voltar")
        PENDING_FILE.unlink(missing_ok=True)
    helper_pid = spawn_restart(cfg, wait_pid=wait_pid, delay=delay)
    PENDING_FILE.write_text(f"{helper_pid} {time.time():.3f}\n", encoding="utf-8")
    return {"helper_pid": helper_pid, "delay": delay}
