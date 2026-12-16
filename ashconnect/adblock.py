"""Adblock DNS-level do ash-connect (modelo do Connectify).

O Connectify bloqueia anúncios no nível de DNS: carrega uma lista de domínios
de anúncios (`adhosts.txt`, formato `dominio=0.0.0.0`) e, quando o cliente
consulta um nome bloqueado, o próprio hotspot responde antes de consultar o
DNS upstream.  Aqui as regras ficam no mesmo SQLite do histórico
(`adblock_lists`, `adblock_rules`, `adblock_rule_sources`, `adblock_hits`,
`adblock_meta`) e aceitamos também formatos conhecidos:

* hosts (StevenBlack e afins): ``0.0.0.0 dominio`` / ``127.0.0.1 dominio``;
* Connectify adhosts: ``dominio=0.0.0.0``;
* EasyList / AdGuard (ABP): ``||dominio^`` (bloqueio), ``@@||dominio^``
  (exceção/allowlist), com modificadores de domínio e ``$badfilter``;
* lista simples de domínios (um por linha, aceita ``*.dominio``).

Regras são por domínio e cobrem subdomínios (sufixo).  Exceções (allow)
sempre prevalecem sobre bloqueios.  Regras com path/URL específico, regex,
wildcards parciais ou modificadores dependentes de contexto ($domain=,
$client=, $dnstype= etc.) são ignoradas e contabilizadas em `skipped`.
"""
from __future__ import annotations

import hashlib
import logging
import pathlib
import re
import threading
import time
import urllib.request
from dataclasses import dataclass, field

from .config import Config, PROJECT_DIR

log = logging.getLogger("ashconnect.adblock")

LISTS_DIR = PROJECT_DIR / "lists"

# Listas conhecidas usadas por `adblock update` / seed automático.
# `connectify-adhosts` é o adhosts.txt extraído da instalação do Connectify
# 27.1 (mesmo arquivo/lista que o produto usava); as demais são listas
# públicas conhecidas de bloqueio de anúncios, baixadas para lists/.
KNOWN_LISTS = [
    {
        "name": "connectify-adhosts",
        "title": "Connectify adhosts (instalação 27.1)",
        "file": "adhosts.txt",
        "url": None,
        "format": "connectify",
    },
    {
        "name": "stevenblack",
        "title": "StevenBlack/hosts (unified)",
        "file": "stevenblack-hosts.txt",
        "url": "https://raw.githubusercontent.com/StevenBlack/hosts/master/hosts",
        "format": "hosts",
    },
    {
        "name": "adguard-dns",
        "title": "AdGuard DNS filter",
        "file": "adguard-dns.txt",
        "url": "https://adguardteam.github.io/AdGuardSDNSFilter/Filters/filter.txt",
        "format": "adblock",
    },
    {
        "name": "easylist",
        "title": "EasyList",
        "file": "easylist.txt",
        "url": "https://easylist.to/easylist/easylist.txt",
        "format": "adblock",
    },
]

SINKHOLE_IPS = {"0.0.0.0", "127.0.0.1", "::", "::0", "0:0:0:0:0:0:0:0"}
NON_AD_NAMES = {
    "localhost", "localhost.localdomain", "localhost4", "localhost4.localdomain4",
    "localhost6", "localhost6.localdomain6", "ip6-localhost", "ip6-loopback",
    "ip6-localnet", "ip6-mcastprefix", "ip6-allnodes", "ip6-allrouters",
    "ip6-allhosts", "broadcasthost", "local", "localdomain",
}

_LABEL_RE = re.compile(r"^[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?$")
_TLD_RE = re.compile(r"^(?:[a-z]{2,63}|xn--[a-z0-9-]{2,59})$")
_IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")

# Modificadores ABP/AdGuard que dependem de URL, cliente ou tipo de consulta:
# não dá para decidir no nível de domínio/DNS -> regra é ignorada.
CONTEXT_MODS = {
    "domain", "denyallow", "client", "ctag", "dnstype", "dnsrewrite", "dnsquery",
    "app", "from", "to", "method", "header", "cookie", "referrer", "ipaddress",
    "proxy", "redirect", "redirect-rule", "removeparam", "csp", "permissions",
    "replace", "urltransform", "jsonprune", "hls", "xmlprune", "stealth", "url",
    "path",
}
# Exceções que só desligam filtros cosméticos não liberam rede/DNS.
COSMETIC_ONLY_MODS = {
    "generichide", "elemhide", "elemhideemulation", "specifichide", "content", "jsinject",
}


def normalize_domain(raw: str | None) -> str | None:
    """Normaliza e valida um domínio (minúsculo, sem ponto final)."""
    if not raw:
        return None
    d = raw.strip().lower().strip(".")
    if not d or len(d) > 253:
        return None
    if any(ch in d for ch in "*/@:?= \t|^$"):
        return None
    labels = d.split(".")
    if len(labels) < 2:
        return None
    for lab in labels[:-1]:
        if not _LABEL_RE.match(lab):
            return None
    if not _TLD_RE.match(labels[-1]):
        return None
    if d in NON_AD_NAMES:
        return None
    return d


@dataclass
class ParseResult:
    blocks: set[str] = field(default_factory=set)
    allows: set[str] = field(default_factory=set)
    skipped: int = 0
    reasons: dict[str, int] = field(default_factory=dict)
    format: str = "auto"

    def skip(self, reason: str, n: int = 1) -> None:
        self.skipped += n
        self.reasons[reason] = self.reasons.get(reason, 0) + n


def detect_format(text: str) -> str:
    """Detecta hosts x Connectify x EasyList/AdGuard x lista simples."""
    samples: list[str] = []
    for line in text.splitlines():
        s = line.strip().lstrip("\ufeff")
        if not s:
            continue
        if s.startswith("[Adblock"):
            return "adblock"
        if s.startswith(("!", "#")):
            continue
        samples.append(s)
        if len(samples) >= 80:
            break
    if not samples:
        return "domains"
    adblockish = sum(1 for s in samples if s.startswith(("||", "@@")) or "$" in s or "##" in s)
    connish = sum(1 for s in samples if "=" in s and not s.startswith(("=", "#")) and " " not in s)
    hostsish = 0
    for s in samples:
        first = s.split()[0]
        if first in SINKHOLE_IPS or _IPV4_RE.match(first) or first in ("::1",):
            hostsish += 1
    if adblockish >= max(2, len(samples) // 4):
        return "adblock"
    if connish > len(samples) // 2:
        return "connectify"
    if hostsish > len(samples) // 2:
        return "hosts"
    return "domains"


def _parse_connectify(text: str, res: ParseResult) -> None:
    for raw in text.splitlines():
        s = raw.strip().lstrip("\ufeff")
        if not s or s.startswith(("#", "!")):
            continue
        if "=" in s:
            name, value = s.split("=", 1)
            name, value = name.strip(), value.strip()
        else:
            parts = s.split()
            if len(parts) >= 2 and (parts[0] in SINKHOLE_IPS or _IPV4_RE.match(parts[0])):
                value, name = parts[0], parts[1]
            else:
                res.skip("formato")
                continue
        if value not in SINKHOLE_IPS:
            # aliases locais do hosts (ip6-localhost=::1 etc.) não são anúncios
            if name.startswith("ip6-") or value.startswith("::") or value.startswith("fe80:"):
                res.skip("alias_local")
            else:
                res.skip("ip_nao_sinkhole")
            continue
        d = normalize_domain(name)
        if d:
            res.blocks.add(d)
        else:
            res.skip("dominio_invalido")


def _parse_hosts(text: str, res: ParseResult) -> None:
    for raw in text.splitlines():
        s = raw.strip().lstrip("\ufeff")
        if not s or s.startswith(("#", "!")):
            continue
        s = s.split("#", 1)[0].strip()
        if not s:
            continue
        parts = s.split()
        first = parts[0]
        if first in SINKHOLE_IPS or _IPV4_RE.match(first) or ":" in first:
            if first not in SINKHOLE_IPS:
                res.skip("ip_nao_sinkhole")
                continue
            if len(parts) < 2:
                res.skip("sem_dominio")
                continue
            for name in parts[1:]:
                low = name.strip().lower().strip(".")
                if low in NON_AD_NAMES:
                    continue
                d = normalize_domain(name)
                if d:
                    res.blocks.add(d)
                else:
                    res.skip("dominio_invalido")
        else:
            d = normalize_domain(first)
            if d:
                res.blocks.add(d)
            else:
                res.skip("formato")


def _extract_adblock_domain(body: str) -> tuple[str | None, str]:
    """Extrai um domínio de uma regra ABP/AdGuard se ela for domain-level."""
    if not body:
        return None, "vazia"
    if body.startswith("||"):
        rest = body[2:]
        if rest.endswith("^"):
            rest = rest[:-1]
        d = normalize_domain(rest)
        return (d, "") if d else (None, "wildcard_ou_path")
    if body.startswith("|") or re.match(r"^https?://", body, re.I):
        rest = body[1:] if body.startswith("|") else body
        m = re.match(r"^(?:https?://)?([^/^?*|$]+)(.*)$", rest, re.I)
        if not m:
            return None, "url_nao_suportada"
        host, tail = m.group(1), m.group(2)
        if ":" in host:
            host = host.split(":", 1)[0]
        if tail not in ("", "/", "^", "/*", "/^"):
            return None, "path_especifico"
        d = normalize_domain(host)
        return (d, "") if d else (None, "url_nao_suportada")
    body2 = body[:-1] if body.endswith("^") else body
    if body2.startswith("."):
        body2 = body2[1:]
    if any(ch in body2 for ch in "/?*|^$ \t"):
        return None, "wildcard_ou_path"
    d = normalize_domain(body2)
    if d:
        return d, ""
    return None, "regra_generica"


def _parse_adblock(text: str, res: ParseResult) -> None:
    cancel_blocks: set[str] = set()
    cancel_allows: set[str] = set()
    for raw in text.splitlines():
        s = raw.strip().lstrip("\ufeff")
        if not s or s.startswith(("!", "[", "#")):
            continue
        if ("#@#" in s or "##" in s or "#?#" in s or "#$#" in s
                or "#%#" in s or "#@?#" in s or "#@$#" in s):
            res.skip("cosmetica")
            continue
        allow = s.startswith("@@")
        body = s[2:] if allow else s
        mods_raw = ""
        if "$" in body:
            body, mods_raw = body.split("$", 1)
        mod_names: set[str] = set()
        if mods_raw:
            for tok in mods_raw.split(","):
                tok = tok.strip().lower()
                if not tok:
                    continue
                name = tok.split("=", 1)[0].strip()
                if name.startswith("~"):
                    name = name[1:]
                mod_names.add(name)
        domain, reason = _extract_adblock_domain(body)
        if not domain:
            res.skip(reason or "regra_generica")
            continue
        if "badfilter" in mod_names:
            (cancel_allows if allow else cancel_blocks).add(domain)
            continue
        if mod_names & CONTEXT_MODS:
            res.skip("modificador_contexto")
            continue
        if allow:
            if mod_names and mod_names <= COSMETIC_ONLY_MODS:
                res.skip("excecao_cosmetica")
                continue
            res.allows.add(domain)
        else:
            res.blocks.add(domain)
    if cancel_blocks:
        res.blocks -= cancel_blocks
    if cancel_allows:
        res.allows -= cancel_allows


def _parse_domains(text: str, res: ParseResult) -> None:
    for raw in text.splitlines():
        s = raw.strip().lstrip("\ufeff")
        if not s or s.startswith(("#", "!", "[")):
            continue
        s = s.split("#", 1)[0].strip()
        if not s:
            continue
        token = s.split()[0].lstrip("|").rstrip("^")
        if token.startswith("||"):
            token = token[2:]
        if token.startswith("*."):
            token = token[2:]
        if token.startswith("."):
            token = token[1:]
        d = normalize_domain(token)
        if d:
            res.blocks.add(d)
        else:
            res.skip("formato")


def parse_rules(text: str, fmt: str = "auto") -> ParseResult:
    if fmt in (None, "", "auto"):
        fmt = detect_format(text)
    res = ParseResult(format=fmt)
    if fmt == "connectify":
        _parse_connectify(text, res)
    elif fmt == "hosts":
        _parse_hosts(text, res)
    elif fmt in ("adblock", "easylist", "adguard", "abp"):
        res.format = "adblock"
        _parse_adblock(text, res)
    elif fmt == "domains":
        _parse_domains(text, res)
    else:
        raise ValueError(f"formato de lista desconhecido: {fmt!r}")
    # exceção da mesma lista prevalece sobre bloqueio
    res.blocks -= res.allows
    return res


# ---------- importação / atualização ----------
def download_bytes(url: str, timeout: float = 60.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "ash-connect/1.0 (adblock)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
    if not data:
        raise ValueError("resposta vazia")
    return data


def _import_bytes(store, name: str, data: bytes, fmt: str = "auto", *,
                  title: str | None = None, url: str | None = None,
                  path: str | None = None, enabled: bool = True) -> dict:
    text = data.decode("utf-8", "replace")
    res = parse_rules(text, fmt)
    stats = store.adblock_import_list(
        name, res.blocks, res.allows, title=title, url=url, path=path,
        format=res.format, skipped=res.skipped, sha256=hashlib.sha256(data).hexdigest(),
        enabled=enabled,
    )
    stats["skipped_reasons"] = dict(res.reasons)
    return stats


def import_file(store, name: str, path: str | pathlib.Path, fmt: str = "auto",
                title: str | None = None, url: str | None = None) -> dict:
    p = pathlib.Path(path)
    data = p.read_bytes()
    return _import_bytes(store, name, data, fmt, title=title, url=url, path=str(p))


def import_url(store, name: str, url: str, fmt: str = "auto",
               title: str | None = None, save_path: str | pathlib.Path | None = None) -> dict:
    data = download_bytes(url)
    saved: str | None = None
    if save_path:
        p = pathlib.Path(save_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        saved = str(p)
    stats = _import_bytes(store, name, data, fmt, title=title, url=url, path=saved)
    stats["source"] = "download"
    return stats


def update_known_lists(store, offline: bool = False, only: list[str] | None = None,
                       log_fn=None) -> list[dict]:
    """Atualiza as listas conhecidas para `lists/` e importa para o SQLite."""
    by_name = {k["name"]: k for k in KNOWN_LISTS}
    selected: list[dict] = []
    if only:
        for n in only:
            n = n.strip()
            if not n:
                continue
            if n not in by_name:
                return [{"name": n, "ok": False, "error": f"lista desconhecida: {n}"}]
            selected.append(by_name[n])
    else:
        selected = list(KNOWN_LISTS)
    results: list[dict] = []
    for item in selected:
        name = item["name"]
        file_path = LISTS_DIR / item["file"]
        url = item.get("url")
        source = "local"
        if url and not offline:
            try:
                data = download_bytes(url)
                file_path.parent.mkdir(parents=True, exist_ok=True)
                file_path.write_bytes(data)
                source = "download"
            except Exception as e:
                if not file_path.exists():
                    r = {"name": name, "ok": False, "error": f"download falhou: {e}"}
                    results.append(r)
                    if log_fn:
                        log_fn(r)
                    continue
                source = "local(fallback)"
                if log_fn:
                    log_fn({"name": name, "ok": True, "msg": f"download falhou ({e}); usando {file_path}"})
        if not file_path.exists():
            r = {"name": name, "ok": False, "error": f"arquivo ausente: {file_path}"}
            results.append(r)
            if log_fn:
                log_fn(r)
            continue
        try:
            data = file_path.read_bytes()
            stats = _import_bytes(store, name, data, item.get("format", "auto"),
                                  title=item.get("title"), url=url, path=str(file_path))
            stats.update({"ok": True, "source": source, "name": name})
        except Exception as e:
            stats = {"name": name, "ok": False, "error": str(e)}
        results.append(stats)
        if log_fn:
            log_fn(stats)
    return results


def seed_bundled_lists(store) -> list[dict]:
    """Importa as cópias locais em `lists/` (usado no primeiro start)."""
    return update_known_lists(store, offline=True)


# ---------- engine de consulta (usada pelo proxy DNS) ----------
@dataclass(frozen=True)
class AdblockMatch:
    action: str          # "block" | "allow"
    domain: str          # regra que casou (domínio base)
    rule_id: int | None = None


class AdblockEngine:
    """Mantém as regras em memória e recarrega quando a revisão do DB muda."""

    def __init__(self, cfg: Config, store, refresh_interval: float = 0.25):
        self.cfg = cfg
        self.store = store
        self._refresh_interval = refresh_interval
        self._lock = threading.Lock()
        self._revision: int | None = None
        self._enabled = False
        self._block: dict[str, int] = {}
        self._allow: dict[str, int] = {}
        self._last_refresh = 0.0

    def refresh(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_refresh < self._refresh_interval:
            return
        with self._lock:
            now = time.monotonic()
            if not force and now - self._last_refresh < self._refresh_interval:
                return
            self._last_refresh = now
            try:
                rev = self.store.adblock_revision()
                enabled = self.store.adblock_enabled()
            except Exception:
                log.exception("adblock: falha lendo estado do banco")
                return
            if not force and rev == self._revision and enabled == self._enabled:
                return
            self._revision = rev
            self._enabled = enabled
            if not enabled:
                self._block = {}
                self._allow = {}
                return
            try:
                block, allow = self.store.adblock_load_rules()
            except Exception:
                log.exception("adblock: falha carregando regras")
                return
            self._block = block
            self._allow = allow
            log.info("adblock: %d dominios bloqueados, %d excecoes (rev %s)",
                     len(block), len(allow), rev)

    def check(self, qname: str) -> AdblockMatch | None:
        self.refresh()
        enabled = self._enabled
        if not enabled:
            return None
        block = self._block
        allow = self._allow
        if not block and not allow:
            return None
        name = (qname or "").strip().lower().rstrip(".")
        if not name:
            return None
        labels = name.split(".")
        if len(labels) < 2:
            return None
        candidates = [".".join(labels[i:]) for i in range(len(labels) - 1)]
        # exceção (allow) em qualquer sufixo vence bloqueios
        for cand in candidates:
            rid = allow.get(cand)
            if rid is not None:
                return AdblockMatch("allow", cand, rid)
        for cand in candidates:
            rid = block.get(cand)
            if rid is not None:
                return AdblockMatch("block", cand, rid)
        return None

    def invalidate(self) -> None:
        """Força releitura das regras na próxima consulta (após mudança no DB)."""
        self._last_refresh = 0.0

    def snapshot(self) -> dict:
        self.refresh()
        return {
            "enabled": self._enabled,
            "revision": self._revision,
            "rules_block": len(self._block),
            "rules_allow": len(self._allow),
        }
