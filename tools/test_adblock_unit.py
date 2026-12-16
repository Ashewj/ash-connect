"""Testes unitários do adblock (parsers, engine, SQLite, sinkhole DNS).

Usa um banco temporário — não toca em state/ashconnect.db.
Uso: python tools\\test_adblock_unit.py
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if hasattr(sys.stdout, "buffer"):
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from dnslib import DNSRecord, DNSQuestion, QTYPE, RR, A

from ashconnect.adblock import AdblockEngine, normalize_domain, parse_rules
from ashconnect.config import Config
from ashconnect.db import Store
from ashconnect.dnsproxy import DnsProxy


def main() -> int:
    # ---- parsers ----
    r = parse_rules("# c\nads.example.com=0.0.0.0\nip6-localhost=::1\ntracker.test=127.0.0.1\nbad=1.2.3.4\n")
    print("connectify:", sorted(r.blocks), r.skipped, r.reasons, r.format)
    assert r.format == "connectify"
    assert r.blocks == {"ads.example.com", "tracker.test"}, r.blocks
    assert "alias_local" in r.reasons and "ip_nao_sinkhole" in r.reasons

    r = parse_rules("0.0.0.0 ads.hosts.test # c\n127.0.0.1 tracker.hosts.test\n0.0.0.0 localhost\n"
                    "0.0.0.0 dual.example.test alias.example.test\n")
    print("hosts:", sorted(r.blocks), r.skipped, r.format)
    assert r.format == "hosts"
    assert r.blocks == {"ads.hosts.test", "tracker.hosts.test", "dual.example.test", "alias.example.test"}

    ab = """! comment
[Adblock Plus 2.0]
||ads.easylist.test^
||sub.ads.easylist.test^$third-party
@@||ads.easylist.test^
||tracker.test^$important
||path.test/ads.js
||ctx.test^$domain=foo.com
example.org##.ad
@@||allow.example^$generichide
||removed.test^$badfilter
||removed.test^
/regex/
||wild*.test^
||plain.test
@@||plain.test^
"""
    r = parse_rules(ab)
    print("adblock:", r.format, "blocks", sorted(r.blocks), "allows", sorted(r.allows),
          "skipped", r.skipped, r.reasons)
    assert r.format == "adblock"
    assert "ads.easylist.test" in r.allows and "ads.easylist.test" not in r.blocks
    assert "sub.ads.easylist.test" in r.blocks
    assert "tracker.test" in r.blocks
    assert "removed.test" not in r.blocks
    assert "path.test" not in r.blocks and "ctx.test" not in r.blocks and "wild.test" not in r.blocks
    assert "allow.example" not in r.allows and "allow.example" not in r.blocks
    assert "plain.test" in r.allows and "plain.test" not in r.blocks
    assert r.reasons.get("cosmetica") == 1 and r.reasons.get("modificador_contexto") == 1

    r = parse_rules("*.simple.test\nfoo.simple.test # x\nbad domain\n")
    print("domains:", sorted(r.blocks), r.skipped, r.format)
    assert r.format == "domains"
    assert r.blocks == {"simple.test", "foo.simple.test"}
    assert normalize_domain("  Ads.Example.COM. ") == "ads.example.com"
    assert normalize_domain("localhost") is None and normalize_domain("bad..x") is None

    # ---- DB + engine + DNS ----
    tmp = tempfile.mkdtemp(prefix="ash_ab_")
    try:
        cfg = Config.load()
        cfg.db_path = os.path.join(tmp, "test.db")
        store = Store(cfg.db_path)
        assert store.adblock_init(True) is True
        eng = AdblockEngine(cfg, store, refresh_interval=0.0)
        assert eng.check("x.ads.easylist.test") is None
        res = store.adblock_import_list(
            "l1", {"blocked.test", "deep.blocked.test", "sub.allowed.test", "tracker.test",
                   "doubleclick.test"}, {"allowed.test", "doubleclick.test"},
            title="T1", format="adblock", skipped=3)
        print("import:", res)
        eng.refresh(force=True)
        print("engine:", eng.snapshot())
        assert eng.snapshot()["rules_block"] == 4 and eng.snapshot()["rules_allow"] == 2
        m = eng.check("x.blocked.test"); print("check x.blocked.test:", m)
        assert m and m.action == "block" and m.domain == "blocked.test"
        m = eng.check("x.deep.blocked.test"); print("check x.deep.blocked.test (mais especifica):", m)
        assert m and m.action == "block" and m.domain == "deep.blocked.test"
        m = eng.check("x.sub.allowed.test"); print("check x.sub.allowed.test (allow vence):", m)
        assert m and m.action == "allow" and m.domain == "allowed.test"
        m = eng.check("doubleclick.test"); print("check doubleclick.test (allow):", m)
        assert m and m.action == "allow" and m.domain == "doubleclick.test"
        m = eng.check("tracker.test"); print("check tracker.test:", m)
        assert m and m.action == "block" and m.domain == "tracker.test"
        assert eng.check("safe.example") is None

        store.adblock_set_enabled(False)
        assert eng.check("x.blocked.test") is None
        assert store.adblock_lookup("x.blocked.test")["effective"] == "disabled"
        store.adblock_set_enabled(True)
        m = eng.check("x.blocked.test"); assert m and m.action == "block"

        ar = store.adblock_add_rule("tracker.test", "allow"); print("add allow:", ar); assert ar["added"]
        m = eng.check("tracker.test"); assert m and m.action == "allow"
        rr = store.adblock_remove_rule("tracker.test", "allow"); print("remove allow:", rr); assert rr["removed"]
        m = eng.check("tracker.test"); assert m and m.action == "block"

        ar = store.adblock_add_rule("manual.test", "block"); assert ar["added"] and ar["new_rule"]
        m = eng.check("a.manual.test"); assert m and m.action == "block" and m.domain == "manual.test"
        rr = store.adblock_remove_rule("manual.test", "block"); assert rr["removed"] and rr["canonical_deleted"]
        assert eng.check("a.manual.test") is None

        dr = store.adblock_remove_list("l1"); print("remove list:", dr)
        assert eng.check("x.ads.test") is None
        assert store.adblock_rules() == []
        store.adblock_import_list("l1", {"ads.test", "doubleclick.test"}, {"doubleclick.test"},
                                  title="T1", format="adblock")
        eng.refresh(force=True)
        print("lists:", store.adblock_lists())
        print("lookup:", json.dumps(store.adblock_lookup("x.ads.test"), ensure_ascii=False))

        proxy = DnsProxy(cfg, store, None, adblock=eng)
        proxy.upstreams = []
        proxy.set_client_map({"192.168.137.101": "12:34:23:C5:5A:3B"})
        hit_forward = {"n": 0}

        def fake_forward(data):
            hit_forward["n"] += 1
            qrec = DNSRecord.parse(data)
            resp = qrec.reply()
            resp.add_answer(RR(qrec.q.qname, QTYPE.A, rdata=A("93.184.216.34"), ttl=60))
            return resp.pack(), 1.2

        proxy._forward = fake_forward

        def ask(name, qtype):
            q = DNSRecord(q=DNSQuestion(name, qtype))
            raw = proxy._handle(q.pack(), "192.168.137.101")
            return DNSRecord.parse(raw)

        resp = ask("x.ads.test", QTYPE.A)
        print("A blocked replies:", [(str(rr.rname), str(rr.rdata)) for rr in resp.rr],
              "rcode", resp.header.rcode)
        assert resp.header.rcode == 0 and len(resp.rr) == 1 and str(resp.rr[0].rdata) == "0.0.0.0"
        assert hit_forward["n"] == 0
        resp = ask("ads.test", QTYPE.AAAA)
        print("AAAA blocked replies:", [str(rr.rdata) for rr in resp.rr])
        assert len(resp.rr) == 1 and str(resp.rr[0].rdata) == "::"
        assert hit_forward["n"] == 0
        resp = ask("x.ads.test", QTYPE.MX)
        print("MX blocked replies:", len(resp.rr), "rcode", resp.header.rcode)
        assert len(resp.rr) == 0 and resp.header.rcode == 0
        assert hit_forward["n"] == 0
        resp = ask("normal.example", QTYPE.A)
        print("normal replies:", [str(rr.rdata) for rr in resp.rr])
        assert hit_forward["n"] == 1 and str(resp.rr[0].rdata) == "93.184.216.34"
        resp = ask("doubleclick.test", QTYPE.A)
        print("allow exception replies:", [str(rr.rdata) for rr in resp.rr])
        assert hit_forward["n"] == 2
        store.adblock_set_enabled(False)
        resp = ask("x.ads.test", QTYPE.A)
        assert hit_forward["n"] == 3 and str(resp.rr[0].rdata) == "93.184.216.34"
        store.adblock_set_enabled(True)
        resp = ask("x.ads.test", QTYPE.A)
        assert hit_forward["n"] == 3 and str(resp.rr[0].rdata) == "0.0.0.0"

        hits = store.adblock_hits(10)
        print("hits count:", len(hits), "first:",
              {k: hits[-1][k] for k in ("qname", "qtype", "rule", "ip", "mac")})
        blocked_dns = [r for r in store.dns_log(50) if r["rcode"] == "BLOCKED"]
        print("dns BLOCKED:", len(blocked_dns), "answers of first:", blocked_dns[-1]["answers"])
        st = store.adblock_stats()
        print("stats:", {k: st[k] for k in ("enabled", "revision", "rules_block", "rules_allow",
                                           "lists", "hits_total", "hits_24h")},
              "top:", st["top_blocked"][:2])
        assert len(blocked_dns) == 4
        assert st["hits_total"] == 4
        print("ALL UNIT TESTS OK")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
