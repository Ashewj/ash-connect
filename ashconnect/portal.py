"""Portal HTTP minimo do gateway para validacao de conectividade.

O Android/Xiaomi sonda `http://192.168.137.1/` (e variantes como
`/generate_204`) esperando `204 No Content` para considerar que a rede tem
internet.  Sem isso o aparelho acusa "sem acesso a internet", fica tentando
validar e desconecta.  Este servidor responde 204 a qualquer requisicao e
registra a sonda na tabela `http` do historico (tambem atualiza o "visto" do
cliente, servindo como sinal de atividade).
"""
from __future__ import annotations

import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .config import Config
from .db import Store

log = logging.getLogger("ashconnect.portal")


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    store: Store = None  # type: ignore
    gateway: str = ""

    def log_message(self, fmt, *args):  # silencia access log
        pass

    def _serve(self) -> None:
        ip = self.client_address[0]
        # sondas do proprio host (ex.: navegador local) nao sao clientes
        if ip != self.gateway:
            try:
                mac = self.store.ip_in_use(ip)
                self.store.add_http(
                    mac, ip,
                    self.headers.get("Host", ""), self.path, self.command,
                    (self.headers.get("User-Agent") or "")[:300],
                )
                log.debug("portal: %s %s de %s", self.command, self.path, ip)
            except Exception as e:
                log.debug("portal: falha ao registrar requisicao: %s", e)
        try:
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
        except Exception:
            pass

    do_GET = do_HEAD = do_POST = do_CONNECT = _serve


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class PortalServer:
    def __init__(self, cfg: Config, store: Store):
        self.cfg = cfg
        self.store = store
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        handler = type("H", (_Handler,), {"store": self.store, "gateway": self.cfg.gateway})
        self.server = _Server((self.cfg.gateway, 80), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        log.info("portal HTTP em http://%s:80 (204 para sondas de conectividade)", self.cfg.gateway)

    def stop(self) -> None:
        if self.server:
            try:
                self.server.shutdown()
            finally:
                self.server.server_close()
