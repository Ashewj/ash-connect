"""Persistência do histórico: clientes, consultas DNS, fluxos e HTTP."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from typing import Any, Iterable

# Um cliente e considerado "online" se houve atividade (DHCP, DNS, NAT,
# portal) nesse intervalo. O celular conectado emite mDNS/DNS periodicamente.
ONLINE_WINDOW = 75.0

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS clients (
    mac         TEXT PRIMARY KEY,
    ip          TEXT,
    hostname    TEXT,
    vendor      TEXT,
    first_seen  REAL,
    last_seen   REAL,
    bytes_in    INTEGER DEFAULT 0,
    bytes_out   INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS dns (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       REAL NOT NULL,
    mac      TEXT,
    ip       TEXT,
    qname    TEXT,
    qtype    TEXT,
    rcode    TEXT,
    answers  TEXT,
    latency_ms REAL
);

CREATE TABLE IF NOT EXISTS flows (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         REAL NOT NULL,
    last_ts    REAL NOT NULL,
    mac        TEXT,
    ip         TEXT,
    proto      TEXT,
    dst_ip     TEXT,
    dst_port   INTEGER,
    domain     TEXT,
    source     TEXT,
    bytes_out  INTEGER DEFAULT 0,
    bytes_in   INTEGER DEFAULT 0,
    closed     INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS http (
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    ts    REAL NOT NULL,
    mac   TEXT,
    ip    TEXT,
    host  TEXT,
    path  TEXT,
    method TEXT,
    ua    TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    ts    REAL NOT NULL,
    kind  TEXT,
    message TEXT
);

CREATE INDEX IF NOT EXISTS idx_dns_ts ON dns(ts);
CREATE INDEX IF NOT EXISTS idx_dns_name ON dns(qname);
CREATE INDEX IF NOT EXISTS idx_flows_ts ON flows(ts);
CREATE INDEX IF NOT EXISTS idx_flows_dst ON flows(dst_ip);
CREATE INDEX IF NOT EXISTS idx_http_ts ON http(ts);

-- Adblock (estilo Connectify): listas/regras e histórico de bloqueios no
-- mesmo SQLite do hotspot.
CREATE TABLE IF NOT EXISTS adblock_lists (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL UNIQUE,
    title         TEXT,
    url           TEXT,
    path          TEXT,
    format        TEXT,
    enabled       INTEGER NOT NULL DEFAULT 1,
    imported_at   REAL,
    rule_count    INTEGER NOT NULL DEFAULT 0,
    allow_count   INTEGER NOT NULL DEFAULT 0,
    skipped_count INTEGER NOT NULL DEFAULT 0,
    sha256        TEXT
);

CREATE TABLE IF NOT EXISTS adblock_rules (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    domain     TEXT NOT NULL,
    kind       TEXT NOT NULL DEFAULT 'block',
    hits       INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    UNIQUE(domain, kind)
);

CREATE TABLE IF NOT EXISTS adblock_rule_sources (
    domain  TEXT NOT NULL,
    kind    TEXT NOT NULL,
    list_id INTEGER NOT NULL,
    PRIMARY KEY (domain, kind, list_id)
);

CREATE TABLE IF NOT EXISTS adblock_hits (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      REAL NOT NULL,
    mac     TEXT,
    ip      TEXT,
    qname   TEXT NOT NULL,
    qtype   TEXT,
    rule    TEXT NOT NULL,
    kind    TEXT NOT NULL DEFAULT 'block',
    rule_id INTEGER
);

CREATE TABLE IF NOT EXISTS adblock_meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE INDEX IF NOT EXISTS idx_adblock_sources_list ON adblock_rule_sources(list_id);
CREATE INDEX IF NOT EXISTS idx_adblock_hits_ts ON adblock_hits(ts);
CREATE INDEX IF NOT EXISTS idx_adblock_hits_qname ON adblock_hits(qname);
CREATE INDEX IF NOT EXISTS idx_adblock_hits_ip ON adblock_hits(ip);
"""

# OUI (prefixo MAC) -> fabricante, subconjunto útil para aparelhos comuns
OUI_VENDOR = {
    "AC:5A:14": "Samsung", "5C:0A:5B": "Samsung", "8C:77:12": "Samsung",
    "3C:5A:B4": "Google", "F4:F5:D8": "Google", "DA:A1:19": "Google",
    "A4:83:E7": "Apple", "D0:81:7A": "Apple", "F0:18:98": "Apple",
    "3C:CD:5D": "Apple", "BC:92:6B": "Apple",
    "64:A2:F9": "OnePlus", "94:65:2D": "OnePlus",
    "74:AC:B9": "Huawei", "48:DB:50": "Huawei",
    "64:CC:2E": "Xiaomi", "50:8F:4C": "Xiaomi", "78:11:DC": "Xiaomi",
    "30:5A:3A": "Motorola", "C0:EE:FB": "Motorola",
    "38:18:4C": "Sony", "04:5D:4B": "Sony",
    "00:1A:11": "Google", "00:0C:29": "VMware", "00:50:56": "VMware",
}


def vendor_for(mac: str | None) -> str | None:
    if not mac:
        return None
    return OUI_VENDOR.get(mac.upper()[:8])


def normalize_mac(mac: str | None) -> str | None:
    if not mac:
        return None
    m = str(mac).strip().upper().replace("-", ":")
    return m or None


def _device_conditions(mac: str | None, ip: str | None) -> tuple[str, list[Any]]:
    """Clausula SQL (mac=? OR ip=?) para filtrar registros de um aparelho."""
    clauses: list[str] = []
    args: list[Any] = []
    m = normalize_mac(mac)
    if m:
        clauses.append("mac=?")
        args.append(m)
    if ip:
        clauses.append("ip=?")
        args.append(ip)
    return (" AND (" + " OR ".join(clauses) + ")", args) if clauses else ("", [])


class Store:
    """SQLite com serialização por lock (thread-safe no processo)."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA)

    # ---------- helpers ----------
    def _exec(self, sql: str, args: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, tuple(args))

    def _many(self, sql: str, rows: Iterable[Iterable[Any]]) -> None:
        with self._lock:
            self._conn.executemany(sql, rows)

    # ---------- clientes ----------
    def upsert_client(self, mac: str, ip: str | None = None, hostname: str | None = None) -> None:
        now = time.time()
        with self._lock:
            row = self._conn.execute("SELECT mac FROM clients WHERE mac=?", (mac,)).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO clients(mac, ip, hostname, vendor, first_seen, last_seen) VALUES(?,?,?,?,?,?)",
                    (mac, ip, hostname, vendor_for(mac), now, now),
                )
            else:
                self._conn.execute(
                    "UPDATE clients SET ip=COALESCE(?,ip), hostname=COALESCE(?,hostname), last_seen=? WHERE mac=?",
                    (ip, hostname, now, mac),
                )

    def touch_client(self, mac: str | None = None, ip: str | None = None) -> None:
        """Atualiza o 'ultimo visto' sem alterar bytes (atividade DNS/NAT/portal)."""
        if not mac and not ip:
            return
        now = time.time()
        if mac:
            self._exec("UPDATE clients SET last_seen=? WHERE mac=?", (now, mac))
        if ip:
            self._exec("UPDATE clients SET last_seen=? WHERE ip=?", (now, ip))

    def add_client_bytes(self, mac: str | None, ip: str | None, sent: int = 0, received: int = 0) -> None:
        if not mac and not ip:
            return
        with self._lock:
            if mac:
                self._conn.execute(
                    "UPDATE clients SET bytes_out=bytes_out+?, bytes_in=bytes_in+?, last_seen=? WHERE mac=?",
                    (sent, received, time.time(), mac),
                )
            elif ip:
                self._conn.execute(
                    "UPDATE clients SET bytes_out=bytes_out+?, bytes_in=bytes_in+?, last_seen=? WHERE ip=?",
                    (sent, received, time.time(), ip),
                )

    def clients(self, online_window: float = ONLINE_WINDOW) -> list[dict]:
        now = time.time()
        rows = self._exec("SELECT * FROM clients ORDER BY last_seen DESC").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["online"] = bool(d.get("last_seen") and now - d["last_seen"] <= online_window)
            out.append(d)
        # conectados agora primeiro; depois o histórico mais recente
        out.sort(key=lambda d: (not d["online"], -(d.get("last_seen") or 0)))
        return out

    def delete_client(self, ident: str) -> dict:
        """Remove um dispositivo e todo o historico dele (por MAC ou IP)."""
        key = (ident or "").strip()
        mac = key.upper().replace("-", ":")
        row = self.client_by_mac(mac) or self.client_by_ip(key)
        macs = {mac}
        ips = {key}
        if row:
            macs.add(row["mac"])
            if row.get("ip"):
                ips.add(row["ip"])
        stats = {"clients": 0, "dns": 0, "flows": 0, "http": 0, "events": 0, "adblock_hits": 0}
        with self._lock:
            for m in sorted(m for m in macs if m):
                stats["dns"] += self._conn.execute("DELETE FROM dns WHERE mac=?", (m,)).rowcount
                stats["flows"] += self._conn.execute("DELETE FROM flows WHERE mac=?", (m,)).rowcount
                stats["http"] += self._conn.execute("DELETE FROM http WHERE mac=?", (m,)).rowcount
                stats["adblock_hits"] += self._conn.execute(
                    "DELETE FROM adblock_hits WHERE mac=?", (m,)).rowcount
                stats["events"] += self._conn.execute(
                    "DELETE FROM events WHERE kind='dhcp' AND message LIKE ?", (f"%{m}%",)).rowcount
            for ip in sorted(i for i in ips if i):
                stats["dns"] += self._conn.execute("DELETE FROM dns WHERE ip=?", (ip,)).rowcount
                stats["flows"] += self._conn.execute("DELETE FROM flows WHERE ip=?", (ip,)).rowcount
                stats["http"] += self._conn.execute("DELETE FROM http WHERE ip=?", (ip,)).rowcount
                stats["adblock_hits"] += self._conn.execute(
                    "DELETE FROM adblock_hits WHERE ip=?", (ip,)).rowcount
            for m in sorted(m for m in macs if m):
                stats["clients"] += self._conn.execute("DELETE FROM clients WHERE mac=?", (m,)).rowcount
        return stats

    def client_by_mac(self, mac: str) -> dict | None:
        r = self._exec("SELECT * FROM clients WHERE mac=?", (mac,)).fetchone()
        return dict(r) if r else None

    def client_by_ip(self, ip: str) -> dict | None:
        r = self._exec("SELECT * FROM clients WHERE ip=?", (ip,)).fetchone()
        return dict(r) if r else None

    # ---------- DNS ----------
    def add_dns(self, mac: str | None, ip: str | None, qname: str, qtype: str,
                rcode: str, answers: list[str], latency_ms: float) -> None:
        self._exec(
            "INSERT INTO dns(ts, mac, ip, qname, qtype, rcode, answers, latency_ms) VALUES(?,?,?,?,?,?,?,?)",
            (time.time(), mac, ip, qname, qtype, rcode, json.dumps(answers), latency_ms),
        )
        self.touch_client(mac=mac, ip=ip)

    def dns_log(self, limit: int = 100, since: float | None = None,
                mac: str | None = None, ip: str | None = None) -> list[dict]:
        q = "SELECT * FROM dns WHERE 1=1"
        args: list[Any] = []
        if since:
            q += " AND ts>=?"
            args.append(since)
        cond, cargs = _device_conditions(mac, ip)
        q += cond
        args.extend(cargs)
        q += " ORDER BY ts DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self._exec(q, args).fetchall()]

    # ---------- fluxos ----------
    def add_flow(self, mac: str | None, ip: str, proto: str, dst_ip: str, dst_port: int,
                 domain: str | None, source: str | None) -> int:
        now = time.time()
        cur = self._exec(
            "INSERT INTO flows(ts, last_ts, mac, ip, proto, dst_ip, dst_port, domain, source) VALUES(?,?,?,?,?,?,?,?,?)",
            (now, now, mac, ip, proto, dst_ip, dst_port, domain, source),
        )
        self.touch_client(mac=mac, ip=ip)
        return cur.lastrowid

    def update_flow(self, flow_id: int, sent: int = 0, received: int = 0,
                    domain: str | None = None, source: str | None = None, closed: bool = False) -> None:
        if domain or source:
            self._exec(
                "UPDATE flows SET bytes_out=bytes_out+?, bytes_in=bytes_in+?, last_ts=?, "
                "domain=COALESCE(?,domain), source=COALESCE(?,source), closed=MAX(closed,?) WHERE id=?",
                (sent, received, time.time(), domain, source, 1 if closed else 0, flow_id),
            )
        else:
            self._exec(
                "UPDATE flows SET bytes_out=bytes_out+?, bytes_in=bytes_in+?, last_ts=?, closed=MAX(closed,?) WHERE id=?",
                (sent, received, time.time(), 1 if closed else 0, flow_id),
            )

    def flows(self, limit: int = 100, since: float | None = None, mac: str | None = None,
              ip: str | None = None) -> list[dict]:
        q = "SELECT * FROM flows WHERE 1=1"
        args: list[Any] = []
        if since:
            q += " AND ts>=?"
            args.append(since)
        cond, cargs = _device_conditions(mac, ip)
        q += cond
        args.extend(cargs)
        q += " ORDER BY last_ts DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self._exec(q, args).fetchall()]

    def recent_dns_ip_map(self, ip: str, max_age: float = 600) -> str | None:
        cutoff = time.time() - max_age
        rows = self._exec(
            "SELECT qname, answers FROM dns WHERE ts>=? ORDER BY ts DESC LIMIT 200", (cutoff,)
        ).fetchall()
        needle = f'"{ip}"'
        for name, answers in rows:
            if answers and needle in answers:
                return name
        return None

    # ---------- HTTP ----------
    def add_http(self, mac: str | None, ip: str | None, host: str, path: str,
                 method: str, ua: str | None) -> None:
        self._exec(
            "INSERT INTO http(ts, mac, ip, host, path, method, ua) VALUES(?,?,?,?,?,?,?)",
            (time.time(), mac, ip, host, path, method, ua),
        )
        self.touch_client(mac=mac, ip=ip)

    def http_log(self, limit: int = 100, mac: str | None = None,
                 ip: str | None = None) -> list[dict]:
        q = "SELECT * FROM http WHERE 1=1"
        args: list[Any] = []
        cond, cargs = _device_conditions(mac, ip)
        q += cond
        args.extend(cargs)
        q += " ORDER BY ts DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self._exec(q, args).fetchall()]

    # ---------- eventos ----------
    def event(self, kind: str, message: str) -> None:
        self._exec("INSERT INTO events(ts, kind, message) VALUES(?,?,?)", (time.time(), kind, message))

    def events(self, limit: int = 100) -> list[dict]:
        return [dict(r) for r in self._exec("SELECT * FROM events ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()]

    # ---------- adblock ----------
    def _bump_adblock_rev_locked(self) -> int:
        row = self._conn.execute(
            "SELECT value FROM adblock_meta WHERE key='revision'").fetchone()
        try:
            rev = int(row[0]) if row and row[0] is not None else 0
        except (TypeError, ValueError):
            rev = 0
        rev += 1
        self._conn.execute(
            "INSERT OR REPLACE INTO adblock_meta(key,value) VALUES('revision',?)", (str(rev),))
        return rev

    def adblock_init(self, default_enabled: bool = True) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM adblock_meta WHERE key='enabled'").fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO adblock_meta(key,value) VALUES('enabled',?)",
                    ("1" if default_enabled else "0",))
            row = self._conn.execute(
                "SELECT value FROM adblock_meta WHERE key='revision'").fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO adblock_meta(key,value) VALUES('revision','1')")
            row = self._conn.execute(
                "SELECT value FROM adblock_meta WHERE key='enabled'").fetchone()
            return bool(row and str(row[0]) in ("1", "true", "True", "on", "yes"))

    def adblock_enabled(self) -> bool:
        row = self._exec("SELECT value FROM adblock_meta WHERE key='enabled'").fetchone()
        if row is None or row[0] is None:
            return True
        return str(row[0]) in ("1", "true", "True", "on", "yes")

    def adblock_revision(self) -> int:
        row = self._exec("SELECT value FROM adblock_meta WHERE key='revision'").fetchone()
        try:
            return int(row[0]) if row and row[0] is not None else 0
        except (TypeError, ValueError):
            return 0

    def adblock_set_enabled(self, enabled: bool) -> int:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO adblock_meta(key,value) VALUES('enabled',?)",
                ("1" if enabled else "0",))
            rev = self._bump_adblock_rev_locked()
            self._conn.execute(
                "INSERT INTO events(ts,kind,message) VALUES(?,?,?)",
                (time.time(), "adblock", "adblock " + ("ligado" if enabled else "desligado")))
            return rev

    def adblock_import_list(self, name: str, blocks: Iterable[str], allows: Iterable[str], *,
                            title: str | None = None, url: str | None = None,
                            path: str | None = None, format: str | None = None,
                            skipped: int = 0, sha256: str | None = None,
                            enabled: bool = True) -> dict:
        """Substitui as regras de uma lista no banco (transação atômica)."""
        allows_s = sorted(set(allows or ()))
        allow_set = set(allows_s)
        blocks_s = sorted(d for d in set(blocks or ()) if d not in allow_set)
        now = time.time()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT id FROM adblock_lists WHERE name=?", (name,)).fetchone()
                if row is None:
                    cur = self._conn.execute(
                        "INSERT INTO adblock_lists(name,title,url,path,format,enabled,imported_at,"
                        "rule_count,allow_count,skipped_count,sha256) VALUES(?,?,?,?,?,?,?,0,0,?,?)",
                        (name, title or name, url, path, format, 1 if enabled else 0,
                         now, skipped, sha256))
                    list_id = cur.lastrowid
                else:
                    list_id = int(row[0])
                    self._conn.execute(
                        "UPDATE adblock_lists SET title=COALESCE(?,title), url=COALESCE(?,url), "
                        "path=COALESCE(?,path), format=COALESCE(?,format), enabled=?, imported_at=?, "
                        "skipped_count=?, sha256=COALESCE(?,sha256) WHERE id=?",
                        (title, url, path, format, 1 if enabled else 0, now, skipped, sha256, list_id))

                self._conn.execute("DELETE FROM adblock_rule_sources WHERE list_id=?", (list_id,))
                self._conn.execute(
                    "DELETE FROM adblock_rules WHERE NOT EXISTS ("
                    "SELECT 1 FROM adblock_rule_sources s "
                    "WHERE s.domain=adblock_rules.domain AND s.kind=adblock_rules.kind)")

                for kind, domains in (("block", blocks_s), ("allow", allows_s)):
                    self._conn.executemany(
                        "INSERT OR IGNORE INTO adblock_rules(domain,kind,hits,created_at) "
                        "VALUES(?,?,0,?)", ((d, kind, now) for d in domains))
                    self._conn.executemany(
                        "INSERT OR IGNORE INTO adblock_rule_sources(domain,kind,list_id) "
                        "VALUES(?,?,?)", ((d, kind, list_id) for d in domains))

                self._conn.execute(
                    "UPDATE adblock_lists SET rule_count=?, allow_count=? WHERE id=?",
                    (len(blocks_s), len(allows_s), list_id))
                rev = self._bump_adblock_rev_locked()
                self._conn.execute(
                    "INSERT INTO events(ts,kind,message) VALUES(?,?,?)",
                    (time.time(), "adblock",
                     f"lista {name}: {len(blocks_s)} bloqueios, {len(allows_s)} excecoes "
                     f"({skipped} ignoradas)"))
                self._conn.execute("COMMIT")
                return {"id": list_id, "name": name, "blocks": len(blocks_s),
                        "allows": len(allows_s), "skipped": skipped, "revision": rev}
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def adblock_remove_list(self, name: str) -> dict:
        with self._lock:
            row = self._conn.execute(
                "SELECT id FROM adblock_lists WHERE name=?", (name,)).fetchone()
            if row is None:
                return {"removed": False, "name": name}
            list_id = int(row[0])
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute("DELETE FROM adblock_rule_sources WHERE list_id=?", (list_id,))
                self._conn.execute(
                    "DELETE FROM adblock_rules WHERE NOT EXISTS ("
                    "SELECT 1 FROM adblock_rule_sources s "
                    "WHERE s.domain=adblock_rules.domain AND s.kind=adblock_rules.kind)")
                self._conn.execute("DELETE FROM adblock_lists WHERE id=?", (list_id,))
                rev = self._bump_adblock_rev_locked()
                self._conn.execute(
                    "INSERT INTO events(ts,kind,message) VALUES(?,?,?)",
                    (time.time(), "adblock", f"lista {name} removida"))
                self._conn.execute("COMMIT")
                return {"removed": True, "name": name, "revision": rev}
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def _manual_list_id_locked(self) -> int:
        row = self._conn.execute(
            "SELECT id FROM adblock_lists WHERE name='manual'").fetchone()
        if row is not None:
            return int(row[0])
        cur = self._conn.execute(
            "INSERT INTO adblock_lists(name,title,format,enabled,imported_at,"
            "rule_count,allow_count,skipped_count) VALUES('manual','Regras manuais','manual',1,?,0,0,0)",
            (time.time(),))
        return int(cur.lastrowid)

    def _manual_counts_locked(self) -> None:
        self._conn.execute(
            "UPDATE adblock_lists SET "
            "rule_count=(SELECT COUNT(*) FROM adblock_rule_sources s "
            "            WHERE s.list_id=adblock_lists.id AND s.kind='block'), "
            "allow_count=(SELECT COUNT(*) FROM adblock_rule_sources s "
            "             WHERE s.list_id=adblock_lists.id AND s.kind='allow') "
            "WHERE name='manual'")

    def adblock_add_rule(self, domain: str, kind: str = "block") -> dict:
        if kind not in ("block", "allow"):
            raise ValueError("kind deve ser 'block' ou 'allow'")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                list_id = self._manual_list_id_locked()
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO adblock_rules(domain,kind,hits,created_at) "
                    "VALUES(?,?,0,?)", (domain, kind, time.time()))
                new_rule = cur.rowcount > 0
                cur2 = self._conn.execute(
                    "INSERT OR IGNORE INTO adblock_rule_sources(domain,kind,list_id) "
                    "VALUES(?,?,?)", (domain, kind, list_id))
                added = cur2.rowcount > 0
                self._manual_counts_locked()
                rev = self._bump_adblock_rev_locked() if added else self.adblock_revision()
                if added:
                    self._conn.execute(
                        "INSERT INTO events(ts,kind,message) VALUES(?,?,?)",
                        (time.time(), "adblock", f"regra manual {kind} {domain}"))
                self._conn.execute("COMMIT")
                return {"domain": domain, "kind": kind, "added": added,
                        "new_rule": new_rule, "revision": rev}
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def adblock_remove_rule(self, domain: str, kind: str = "block") -> dict:
        if kind not in ("block", "allow"):
            raise ValueError("kind deve ser 'block' ou 'allow'")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT id FROM adblock_lists WHERE name='manual'").fetchone()
                if row is None:
                    self._conn.execute("COMMIT")
                    return {"removed": False, "domain": domain, "kind": kind,
                            "remaining": [], "reason": "sem regras manuais"}
                list_id = int(row[0])
                cur = self._conn.execute(
                    "DELETE FROM adblock_rule_sources WHERE list_id=? AND domain=? AND kind=?",
                    (list_id, domain, kind))
                removed = cur.rowcount > 0
                remaining_rows = self._conn.execute(
                    "SELECT l.name FROM adblock_rule_sources s "
                    "JOIN adblock_lists l ON l.id=s.list_id "
                    "WHERE s.domain=? AND s.kind=? ORDER BY l.name", (domain, kind)).fetchall()
                remaining = [r[0] for r in remaining_rows]
                canonical_deleted = False
                if removed and not remaining:
                    d = self._conn.execute(
                        "DELETE FROM adblock_rules WHERE domain=? AND kind=?",
                        (domain, kind))
                    canonical_deleted = d.rowcount > 0
                self._manual_counts_locked()
                rev = self._bump_adblock_rev_locked() if removed else self.adblock_revision()
                if removed:
                    self._conn.execute(
                        "INSERT INTO events(ts,kind,message) VALUES(?,?,?)",
                        (time.time(), "adblock", f"regra manual {kind} {domain} removida"))
                self._conn.execute("COMMIT")
                return {"removed": removed, "domain": domain, "kind": kind,
                        "remaining": remaining, "canonical_deleted": canonical_deleted,
                        "revision": rev,
                        **({"reason": "regra nao esta na lista manual"} if not removed else {})}
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def adblock_load_rules(self) -> tuple[dict[str, int], dict[str, int]]:
        """Carrega regras ativas (listas habilitadas) para o engine em memória."""
        rows = self._exec(
            "SELECT r.id, r.domain, r.kind FROM adblock_rules r "
            "JOIN adblock_rule_sources s ON s.domain=r.domain AND s.kind=r.kind "
            "JOIN adblock_lists l ON l.id=s.list_id AND l.enabled=1 "
            "GROUP BY r.id").fetchall()
        block: dict[str, int] = {}
        allow: dict[str, int] = {}
        for rid, domain, kind in rows:
            if kind == "allow":
                allow[domain] = rid
            else:
                block[domain] = rid
        return block, allow

    def adblock_record_hit(self, mac: str | None, ip: str | None, qname: str,
                           qtype: str, rule: str, rule_id: int | None) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                "INSERT INTO adblock_hits(ts,mac,ip,qname,qtype,rule,kind,rule_id) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (now, mac, ip, qname, qtype, rule, "block", rule_id))
            if rule_id:
                self._conn.execute(
                    "UPDATE adblock_rules SET hits=hits+1 WHERE id=?", (rule_id,))

    def adblock_hits(self, limit: int = 100, mac: str | None = None,
                     ip: str | None = None) -> list[dict]:
        q = "SELECT * FROM adblock_hits WHERE 1=1"
        args: list[Any] = []
        cond, cargs = _device_conditions(mac, ip)
        q += cond
        args.extend(cargs)
        q += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self._exec(q, args).fetchall()]

    def adblock_rules(self, limit: int = 100, search: str | None = None,
                      kind: str | None = None) -> list[dict]:
        q = ("SELECT r.domain, r.kind, r.hits, r.created_at, "
             "(SELECT GROUP_CONCAT(l.name, ',') FROM adblock_rule_sources s "
             " JOIN adblock_lists l ON l.id=s.list_id "
             " WHERE s.domain=r.domain AND s.kind=r.kind) AS lists "
             "FROM adblock_rules r WHERE 1=1")
        args: list[Any] = []
        if kind:
            q += " AND r.kind=?"
            args.append(kind)
        if search:
            esc = search.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            q += " AND r.domain LIKE ? ESCAPE '\\'"
            args.append(f"%{esc}%")
        q += " ORDER BY r.hits DESC, r.domain ASC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self._exec(q, args).fetchall()]

    def adblock_lookup(self, qname: str) -> dict:
        """Explica a decisão do adblock para um domínio (regras que casam)."""
        name = (qname or "").strip().lower().rstrip(".")
        labels = [x for x in name.split(".") if x]
        candidates = [".".join(labels[i:]) for i in range(len(labels) - 1)] if len(labels) >= 2 else []
        out: dict[str, Any] = {
            "qname": name, "enabled": self.adblock_enabled(),
            "revision": self.adblock_revision(),
            "allow": [], "block": [], "decision": "none", "effective": "none",
        }
        for cand in candidates:
            for kind in ("allow", "block"):
                rows = self._exec(
                    "SELECT r.domain, r.kind, r.hits, r.created_at, "
                    "(SELECT GROUP_CONCAT(l.name, ',') FROM adblock_rule_sources s "
                    " JOIN adblock_lists l ON l.id=s.list_id "
                    " WHERE s.domain=r.domain AND s.kind=r.kind) AS lists "
                    "FROM adblock_rules r WHERE r.domain=? AND r.kind=?", (cand, kind)).fetchall()
                for r in rows:
                    d = dict(r)
                    d["lists"] = [x for x in (d.get("lists") or "").split(",") if x]
                    out[kind].append(d)
        if out["allow"]:
            out["decision"] = "allow"
        elif out["block"]:
            out["decision"] = "block"
        if out["enabled"]:
            out["effective"] = out["decision"]
        else:
            out["effective"] = "disabled" if out["decision"] == "block" else out["decision"]
        return out

    def adblock_lists(self) -> list[dict]:
        rows = self._exec(
            "SELECT l.*, "
            "(SELECT COUNT(*) FROM adblock_rule_sources s WHERE s.list_id=l.id AND s.kind='block') AS blocks, "
            "(SELECT COUNT(*) FROM adblock_rule_sources s WHERE s.list_id=l.id AND s.kind='allow') AS allows "
            "FROM adblock_lists l ORDER BY l.name").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["enabled"] = bool(d.get("enabled"))
            out.append(d)
        return out

    def adblock_has_lists(self) -> bool:
        return self._exec("SELECT COUNT(*) FROM adblock_lists").fetchone()[0] > 0

    def adblock_stats(self) -> dict:
        now = time.time()
        counts = {r[0]: r[1] for r in self._exec(
            "SELECT kind, COUNT(*) FROM adblock_rules GROUP BY kind").fetchall()}
        total_hits = self._exec("SELECT COUNT(*) FROM adblock_hits").fetchone()[0]
        hits_24h = self._exec(
            "SELECT COUNT(*) FROM adblock_hits WHERE ts>=?", (now - 86400,)).fetchone()[0]
        last = self._exec(
            "SELECT ts, qname, ip, mac, rule FROM adblock_hits ORDER BY id DESC LIMIT 1").fetchone()
        top_blocked = [dict(r) for r in self._exec(
            "SELECT rule, COUNT(*) AS hits FROM adblock_hits "
            "GROUP BY rule ORDER BY hits DESC, rule ASC LIMIT 10").fetchall()]
        top_clients = [dict(r) for r in self._exec(
            "SELECT ip, mac, COUNT(*) AS hits FROM adblock_hits "
            "GROUP BY ip, mac ORDER BY hits DESC LIMIT 10").fetchall()]
        lists = self._exec(
            "SELECT COUNT(*) FROM adblock_lists").fetchone()[0]
        return {
            "enabled": self.adblock_enabled(),
            "revision": self.adblock_revision(),
            "rules_block": counts.get("block", 0),
            "rules_allow": counts.get("allow", 0),
            "lists": lists,
            "hits_total": total_hits,
            "hits_24h": hits_24h,
            "last_hit": dict(last) if last else None,
            "top_blocked": top_blocked,
            "top_clients": top_clients,
        }

    # ---------- lease por MAC ----------
    def leased_ip(self, mac: str) -> str | None:
        c = self.client_by_mac(mac)
        return c["ip"] if c else None

    def ip_in_use(self, ip: str) -> str | None:
        c = self.client_by_ip(ip)
        return c["mac"] if c else None

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass
