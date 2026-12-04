"""Sonar blijft werken als er iets misgaat: een fout in een bijzaak, een hapering van de controller, een tijd uit staan."""
import asyncio
import time

import httpx
import pytest

from app import rules, rules_extra, unifi_client as uc
from app.collector import Collector
from app.config import Settings
from app.db import DB


def demo(tmp_path, monkeypatch) -> Collector:
    monkeypatch.setenv("NO_DOTENV", "1")
    st = Settings(mode="mock", db_path=str(tmp_path / "s.db"), mock_seed_hours=0, data_dir=str(tmp_path))
    return Collector(st, DB(st.db_path))


def keys(col, prefix=""):
    return {i["key"] for i in col.latest["issues"] if i["key"].startswith(prefix)}


# ------------------------------------------------------------------ 1. een fout in een bijzaak
def test_failing_step_does_not_stop_the_poll(tmp_path, monkeypatch):
    col = demo(tmp_path, monkeypatch)

    async def boom(*a, **k):
        raise ValueError("invalid literal for int() with base 10: 'auto'")
    monkeypatch.setattr(col.vuln, "tick", boom)
    snap = asyncio.run(col.tick())
    assert col.latest is snap and col.last_ok and snap["devices"]                    # het dashboard krijgt gewoon nieuwe gegevens
    issue = next(i for i in snap["issues"] if i["key"] == "sonar_check:vulnscan")
    assert "auto" in issue["detail"] and issue["en"]["title"].startswith("Sonar can't run")
    assert len(keys(col)) > 5                                                        # en de andere controles draaien door
    monkeypatch.undo()
    monkeypatch.setenv("NO_DOTENV", "1")
    asyncio.run(col.tick())
    assert not keys(col, "sonar_check:") and not col.step_errors                      # hersteld: melding weg


def test_failing_rule_keeps_its_previous_issues(tmp_path, monkeypatch):
    col = demo(tmp_path, monkeypatch)
    for _ in range(80):                                   # de demo maakt zijn verbindingen willekeurig: door tot er een lek is
        asyncio.run(col.tick())
        if keys(col, "dns_leak:"):
            break
    leaks = keys(col, "dns_leak:")
    assert leaks and all(i.get("src") for i in col.latest["issues"])

    def boom(*a, **k):
        raise KeyError("kapot")
    monkeypatch.setattr(rules_extra, "dns_leaks", boom)
    asyncio.run(col.tick())
    after = keys(col)
    assert leaks <= after                                # de lekmeldingen blijven staan in plaats van 'opgelost' te worden
    assert "sonar_check:dns_leaks" in after and len(after) > 5      # de andere controles draaien gewoon door
    assert col.latest["rule_errors"]["dns_leaks"].startswith("KeyError")


def test_all_rules_failing_keeps_everything(tmp_path, monkeypatch):
    col = demo(tmp_path, monkeypatch)
    asyncio.run(col.tick())
    asyncio.run(col.tick())
    before = keys(col)
    resolved = lambda: col.db.q("SELECT COUNT(*) n FROM issues WHERE resolved_at IS NOT NULL")[0]["n"]  # noqa: E731
    was = resolved()

    def boom(*a, **k):
        raise RuntimeError("alles kapot")
    monkeypatch.setattr(rules, "evaluate", boom)
    snap = asyncio.run(col.tick())
    assert before <= keys(col) and "sonar_check:rules" in keys(col) and col.latest is snap
    assert resolved() == was                              # niets wordt ten onrechte 'opgelost'


def test_events_are_not_repeated_after_a_crash(tmp_path, monkeypatch):
    """Loopt de ronde na het opslaan toch vast, dan mag de volgende ronde dezelfde gebeurtenissen niet nog eens schrijven."""
    col = demo(tmp_path, monkeypatch)
    asyncio.run(col.tick())
    first = col.prev

    def boom(*a, **k):
        raise RuntimeError("stuk")
    monkeypatch.setattr(col.db, "sync_issues", boom)
    with pytest.raises(RuntimeError):
        asyncio.run(col.tick())
    assert col.prev is not first                          # de vergelijking schuift wel op


def test_internal_error_is_not_called_controller_down(tmp_path, monkeypatch):
    col = demo(tmp_path, monkeypatch)

    async def gone(dt):
        raise httpx.ConnectError("All connection attempts failed")
    monkeypatch.setattr(col, "_fetch", gone)
    with pytest.raises(uc.ControllerError, match="geen verbinding"):
        asyncio.run(col.tick())

    async def bug(dt):
        raise ValueError("invalid literal for int() with base 10: 'auto'")
    monkeypatch.setattr(col, "_fetch", bug)
    with pytest.raises(ValueError):                       # een fout in Sonar zelf heet geen storing van de controller
        asyncio.run(col.tick())


def test_parsing_bug_is_not_blamed_on_the_controller(monkeypatch, tmp_path):
    c = uc.UnifiClient(Settings(mode="live", controller_url="https://unifi.invalid", verify_tls=True, api_key="k", data_dir=str(tmp_path)))

    async def bad(*a, **k):
        raise ValueError("invalid literal for int() with base 10: 'auto'")
    monkeypatch.setattr(c, "_fetch_legacy", bad)
    monkeypatch.setattr(c, "_fetch_integration", bad)
    with pytest.raises(RuntimeError) as e:
        asyncio.run(c.fetch())
    assert not isinstance(e.value, uc.ControllerError) and "niet verwerken" in str(e.value) and "herstarten" not in str(e.value)
    assert "onvolledig antwoord" not in uc.explain_errors([ValueError("invalid literal")])


def test_controller_hiccup_in_a_step_is_no_sonar_bug(tmp_path, monkeypatch):
    """Een time-out van de controller in een bijzaak is geen fout in Sonar: geen melding, volgende ronde opnieuw."""
    col = demo(tmp_path, monkeypatch)

    async def slow(*a, **k):
        raise httpx.ReadTimeout("")
    monkeypatch.setattr(col, "_expire_pauses", slow)
    snap = asyncio.run(col.tick())
    assert not col.step_errors and not [i for i in snap["issues"] if i["key"].startswith("sonar_check:")]


def test_persistent_rule_failure_logs_the_traceback_once(tmp_path, monkeypatch, caplog):
    col = demo(tmp_path, monkeypatch)

    def boom(*a, **k):
        raise KeyError("kapot")
    monkeypatch.setattr(rules_extra, "dns_leaks", boom)
    rules._logged.clear()
    with caplog.at_level("ERROR", logger="app.rules"):
        for _ in range(3):
            asyncio.run(col.tick())
    assert sum("dns_leaks" in r.getMessage() for r in caplog.records) == 1


# ------------------------------------------------------------------ 2. bronwissel
def test_source_switch_is_not_a_firmware_update(tmp_path, monkeypatch):
    col = demo(tmp_path, monkeypatch)
    asyncio.run(col.tick())
    col.prev = {**col.prev, "source": "legacy-key", "devices": [{**d, "version": (d.get("version") or "1.0") + ".15592"} for d in col.prev["devices"]]}
    snap = {**col.prev, "source": "integration", "ts": col.prev["ts"] + 60,
            "devices": [{**d, "version": d["version"].rsplit(".", 1)[0]} for d in col.prev["devices"]]}
    assert not [e for e in col._enrich(snap) if e["kind"] == "device_upgrade"]
    snap["source"] = "legacy-key"                         # zelfde bron, ander versienummer: dat is wel een update
    assert [e for e in col._enrich(snap) if e["kind"] == "device_upgrade"]


# ------------------------------------------------------------------ 3. snelheid
def test_window_queries_use_the_time_index(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    plans = {}
    orig = db.conn.execute
    for name, fn in (("client", db.client_window), ("roams", db.client_roams), ("radio", db.radio_window), ("port", db.port_window)):
        seen = []
        db.q = lambda sql, args=(), seen=seen: seen.append(sql) or []
        fn(0)
        plans[name] = " ".join(r[3] for r in orig("EXPLAIN QUERY PLAN " + seen[0], (0,)))
    assert "ix_client_ts" in plans["client"] and "ix_client_ts" in plans["roams"]
    assert "ix_radio_ts" in plans["radio"] and "ix_port_ts" in plans["port"]


def test_memo_reuses_answers_only_inside_the_block(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    db.set_kv("x", {"n": 1})
    with db.memo():
        assert db.get_kv("x") == {"n": 1}
        db.set_kv("x", {"n": 2})
        assert db.get_kv("x") == {"n": 1}                 # zelfde vraag, zelfde antwoord: de tweede taal leest niet opnieuw
    assert db.get_kv("x") == {"n": 2}


def test_ports_without_link_are_not_stored(tmp_path, monkeypatch):
    col = demo(tmp_path, monkeypatch)
    snap = asyncio.run(col.tick())
    up = sum(1 for d in snap["devices"] for p in d["ports"] if p["up"])
    down = sum(1 for d in snap["devices"] for p in d["ports"] if not p["up"])
    assert down and col.db.q("SELECT COUNT(*) n, MIN(up) m FROM port_samples")[0]["n"] == up


# ------------------------------------------------------------------ 4. aanvullen na uit staan (Network 11)
def test_missing_days_are_filled_up_to_a_week(monkeypatch):
    now = int(time.mktime((2026, 12, 4, 10, 40, 0, 0, 0, -1)))
    monkeypatch.setattr(uc.time, "time", lambda: now)
    mid = uc._midnight(now)
    have = {mid - 86400, mid - 2 * 86400}                 # Sonar stond 3 dagen uit: -3, -4 en -5 ontbreken
    have |= {uc._midnight(mid - k * 86400 - 1) for k in (5, 6)}
    asked = []

    def handler(req):
        if "/stat/report/" in req.url.path:
            return httpx.Response(200, json={"data": []})
        a = int(req.url.params["start"]) // 1000
        asked.append(a)
        return httpx.Response(200, json={"wan_activity": {"total_activity": {"summary": {"rx_bytes": 1e9, "tx_bytes": 1e8}}}})
    c = uc.UnifiClient(Settings(mode="live", controller_url="https://ctrl.example", api_key="k"))
    c.http = httpx.AsyncClient(base_url="https://ctrl.example", transport=httpx.MockTransport(handler))
    c.source = "legacy-key"
    rows = asyncio.run(c.usage("day", now - 400 * 86400, now, have))
    days_back = sorted(round((mid - a) / 86400) for a in asked)
    # vandaag en gisteren altijd; -3, -4 en -5 ontbreken; -6 liep nog toen Sonar stopte en staat dus te laag: ook opnieuw
    assert days_back == [0, 1, 3, 4, 5, 6]                 # -2 en -7 heeft Sonar al compleet
    assert len(rows) == 6 and asyncio.run(c.usage("month", 0, now, set())) == []


def test_month_is_the_sum_of_its_days(tmp_path, monkeypatch):
    """Network 11 telt over een lang venster uren van vóór het venster mee. Heeft Sonar alle dagen, dan is hun som de maand."""
    from app import db as dbmod
    now = int(time.mktime((2026, 12, 4, 10, 40, 0, 0, 0, -1)))
    monkeypatch.setattr(dbmod.time, "time", lambda: now)
    db = DB(str(tmp_path / "u.db"))
    dec = int(time.mktime((2026, 12, 1, 0, 0, 0, 0, 0, -1)))
    oct_ = int(time.mktime((2026, 10, 1, 0, 0, 0, 0, 0, -1)))
    with db.lock, db.conn:
        db.conn.execute("INSERT INTO usage VALUES ('month', ?, 169e9, 20e9)", (dec,))      # te hoog bewaard
        db.conn.execute("INSERT INTO usage VALUES ('month', ?, 500e9, 50e9)", (oct_,))     # alleen het maandrapport
    db.store_usage("day", [{"ts": dec + i * 86400, "rx": r, "tx": 1e9} for i, r in enumerate((30e9, 86e9, 27e9, 8e9))]
                   + [{"ts": oct_ + 3 * 86400, "rx": 10e9, "tx": 1e9}])
    months = {r["ts"]: r["rx"] for r in db.usage("month", 0)}
    assert months[dec] == 151e9                             # alle vier de dagen aanwezig: de som telt
    assert months[oct_] == 500e9                            # dagen ontbreken: het maandrapport blijft
    nov_day = int(time.mktime((2026, 11, 30, 0, 0, 0, 0, 0, -1)))
    db.store_usage("day", [{"ts": nov_day, "rx": 5e9, "tx": 1e9}])
    assert {r["ts"]: r["rx"] for r in db.usage("month", 0)}[int(time.mktime((2026, 11, 1, 0, 0, 0, 0, 0, -1)))] == 5e9   # nieuwe maandrij


# ------------------------------------------------------------------ 5. gewijzigd IP achter een modem
def test_ip_change_follows_the_public_address(tmp_path, monkeypatch):
    col = demo(tmp_path, monkeypatch)
    col.db.set_kv("wan_ip", {"ip": "192.168.178.20"})       # tot nu toe het privéadres achter het modem
    snap = {"wan": {"wan_ip": "192.168.178.20", "public_ip": "93.184.216.34"}}
    col._track_wan_ip(snap, 1000)
    assert snap["wan_ip_change"] is None and col.db.get_kv("wan_ip") == {"ip": "93.184.216.34"}   # geen valse wijziging
    snap = {"wan": {"wan_ip": "192.168.178.20", "public_ip": "93.184.216.35"}}
    col._track_wan_ip(snap, 2000)
    assert snap["wan_ip_change"] == {"ip": "93.184.216.35", "old": "93.184.216.34", "changed": 2000}


# ------------------------------------------------------------------ 8. foutmeldingen
def test_connection_errors_are_explained():
    req = httpx.Request("GET", "https://ctrl.example/x")
    def status(code):
        return httpx.HTTPStatusError(f"Client error '{code}' for url 'https://ctrl.example/x'\nFor more information check: https://developer.mozilla.org",
                                     request=req, response=httpx.Response(code, request=req))
    assert "weigert de API-key" in uc.explain_errors([status(401), status(401)])
    assert "niet op tijd" in uc.explain_errors([httpx.ReadTimeout("", request=req)])
    assert "geen verbinding" in uc.explain_errors([httpx.ConnectError("All connection attempts failed")])
    assert "serverfout (502)" in uc.explain_errors([status(502), status(502)])
    import json as _json
    assert "onvolledig antwoord" in uc.explain_errors([_json.JSONDecodeError("Expecting value", "", 0)])
    for e in ([status(401)], [status(502)], [status(404)]):
        assert "developer.mozilla.org" not in uc.explain_errors(e)
