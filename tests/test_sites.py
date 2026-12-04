"""Meerdere sites op één controller: elke site zijn eigen verzamelaar en database, en elk verzoek bij de goede site."""
import asyncio
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main, unifi_client as uc
from app.config import Settings, SiteSettings, site_slug


@pytest.fixture
def two_sites(tmp_path, monkeypatch):
    """Demo met een hoofdsite en een filiaal, gestart zoals de echte service (via de lifespan)."""
    monkeypatch.setenv("NO_DOTENV", "1")
    s = Settings(mode="mock", data_dir=str(tmp_path), mock_seed_hours=0, sites=[{"name": "default", "label": "Thuis"},
                                                                               {"name": "filiaal", "label": "Filiaal"}])
    s.save()
    monkeypatch.setattr(main, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(main.rt, "settings", s)
    monkeypatch.setattr(main.rt, "sites", {})
    with TestClient(main.app) as c:
        ready = lambda: len(main.rt.sites) == 2 and all(x.collector and x.collector.latest for x in main.rt.sites.values())  # noqa: E731
        for _ in range(300):
            if ready():
                break
            time.sleep(0.1)
        assert ready(), "de twee demo-sites kwamen niet op gang"
        yield c


B = {"X-Sonar-Site": "filiaal"}


def test_site_settings_view(tmp_path):
    base = Settings(mode="live", controller_url="https://x", api_key="k", data_dir=str(tmp_path))
    base.adguard, base.vulnscan, base.mqtt, base.backup_daily = {"instances": [1]}, {"outside": True}, {"enabled": True}, True
    main_, other = SiteSettings(base, "default", "Thuis", True), SiteSettings(base, "Kantoor/../x", "Kantoor", False)
    assert main_.database.endswith("unifi.db") and other.database.endswith("unifi-kantoor____x.db")   # geen pad uit de sitenaam
    assert main_.adguard == {"instances": [1]} and other.adguard == {} and other.vulnscan == {} and other.mqtt == {} and other.backup_daily is False
    assert other.thresholds is base.thresholds and other.site == "Kantoor/../x" and base.site == "default"
    base.notify = {"channels": [1]}
    assert other.notify == {"channels": [1]}                 # gedeelde instellingen komen meteen door
    other.tls_pin = "pin"
    assert base.tls_pin == "pin" and site_slug("") == "site"


def test_single_site_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.setenv("NO_DOTENV", "1")
    s = Settings(mode="mock", data_dir=str(tmp_path), mock_seed_hours=0)
    monkeypatch.setattr(main, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(main.rt, "settings", s)
    monkeypatch.setattr(main.rt, "sites", {})
    with TestClient(main.app) as c:
        assert list(main.rt.sites) == ["default"] and not main.rt.multi
        col = main.rt.collector
        assert col.s.database.endswith("demo.db") and col.s.site_label == "" and col.notifier._link("issues") == ""
        st = c.get("/api/status").json()
        assert st["site"] == {"name": "default", "label": "default", "primary": True, "multi": False}
        assert c.get("/api/status", headers={"X-Sonar-Site": "default"}).status_code == 200
        assert c.get("/api/status", headers=B).status_code == 400


def test_each_request_reaches_its_own_site(two_sites):
    c = two_sites
    assert set(main.rt.sites) == {"default", "filiaal"} and main.rt.multi
    a, b = c.get("/api/snapshot").json(), c.get("/api/snapshot", headers=B).json()        # gewone (sync) route
    assert len(a["devices"]) > len(b["devices"]) and a["wan"]["isp"] != b["wan"]["isp"]   # het filiaal is echt een ander netwerk
    assert c.get("/api/snapshot?site=filiaal").json()["wan"]["isp"] == b["wan"]["isp"]     # ook als queryparameter (link uit een melding)
    assert c.get("/api/status", headers=B).json()["site"] == {"name": "filiaal", "label": "Filiaal", "primary": False, "multi": True}
    assert c.get("/api/sites", headers=B).json()["current"] == "filiaal"                   # async route
    assert c.get("/api/sites").json()["current"] == "default"                              # en daarna weer de hoofdsite: niets blijft hangen
    assert c.get("/api/snapshot", headers={"X-Sonar-Site": "bestaat-niet"}).status_code == 400
    r = c.post("/api/mute", json={"key": "x:1", "hours": 1}, headers={"X-Sonar-Site": "bestaat-niet"})
    assert r.status_code == 400 and r.json()["detail"] == "unknown_site"                   # een schrijfactie valt nooit terug op de hoofdsite
    dbs = {x.collector.s.database for x in main.rt.sites.values()}
    assert len(dbs) == 2 and any(d.endswith("demo-filiaal.db") for d in dbs)


def test_overview_and_local_only(two_sites):
    c = two_sites
    d = c.get("/api/sites?available=true").json()
    assert [(x["name"], x["label"], x["primary"]) for x in d["sites"]] == [("default", "Thuis", True), ("filiaal", "Filiaal", False)]
    assert all(x["running"] and x["devices"] for x in d["sites"]) and {x["name"] for x in d["available"]} == {"default", "filiaal"}
    assert c.post("/api/vulnscan/run", json={}, headers=B).status_code == 400              # poortcheck: alleen het eigen netwerk
    assert c.post("/api/backups/run", json={}, headers=B).status_code == 400
    assert c.get("/api/me", headers=B).json()["found"] is False
    assert c.get("/api/adguard", headers=B).json()["active"] is False and c.get("/api/adguard").json()["active"] is True
    other = main.rt.sites["filiaal"].collector
    assert other.notifier._link("issues").endswith("/?site=filiaal#/issues") or other.notifier._link("issues") == ""


def test_notifications_name_the_site_and_one_outage_message(two_sites):
    home, other = main.rt.sites["default"].collector, main.rt.sites["filiaal"].collector
    sent = []

    async def send(ch, msg):
        sent.append(msg["title"])
    for col in (home, other):
        col.notifier.send = send
    main.rt.settings.notify = {"channels": [{"id": "a", "kind": "webhook", "url": "https://hook.example", "enabled": True}], "base_url": "https://sonar.example"}
    assert other.notifier._link("issues") == "https://sonar.example/?site=filiaal#/issues"
    asyncio.run(other.notifier._safe_send({"kind": "webhook"}, {"title": "AP offline"}))
    assert sent == ["[Filiaal] AP offline"]
    sent.clear()
    home.last_error = "controller weg"
    for col in (home, other):                              # de hele controller ligt eruit: één melding, van de hoofdsite
        asyncio.run(col.notifier.collector_error("weg", 1000))
        asyncio.run(col.notifier.collector_error("weg", 1000 + 600))
    assert len(sent) == 1 and sent[0].startswith("[Thuis] ")
    home.last_error = None
    other.notifier._down_since, other.notifier._down_sent = None, False
    asyncio.run(other.notifier.collector_error("site weg", 5000))
    asyncio.run(other.notifier.collector_error("site weg", 5000 + 600))
    assert len(sent) == 2 and sent[1].startswith("[Filiaal] ")     # alleen deze site hapert: dat hoor je wel


def test_save_sites_validates_and_restarts(two_sites):
    c = two_sites
    assert c.post("/api/sites/save", json={"sites": [{"name": "../etc", "label": "x"}]}).status_code == 400
    assert c.post("/api/sites/save", json={"sites": [{"name": "onbekend", "label": "x"}]}).status_code == 400
    r = c.post("/api/sites/save", json={"sites": [{"name": "default", "label": "Thuis"}]})
    assert r.status_code == 200 and [x["name"] for x in r.json()["sites"]] == ["default"]
    assert list(main.rt.sites) == ["default"] and c.get("/api/status", headers=B).status_code == 400


def test_broken_site_does_not_stop_the_others(tmp_path, monkeypatch):
    monkeypatch.setenv("NO_DOTENV", "1")
    s = Settings(mode="mock", data_dir=str(tmp_path), mock_seed_hours=0, sites=[{"name": "kapot", "label": "Kapot"}, {"name": "filiaal", "label": "Filiaal"}])
    monkeypatch.setattr(main, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(main.rt, "settings", s)
    monkeypatch.setattr(main.rt, "sites", {})
    real = main.Collector

    def collector(view, db):
        if view.site == "kapot":
            raise RuntimeError("database stuk")
        return real(view, db)
    monkeypatch.setattr(main, "Collector", collector)
    with TestClient(main.app) as c:
        assert set(main.rt.sites) == {"default", "filiaal"}
        row = next(x for x in c.get("/api/sites").json()["sites"] if x["name"] == "kapot")
        assert row["running"] is False and row["last_error"]
        st = c.get("/api/status", headers={"X-Sonar-Site": "kapot"}).json()
        # geen wizard 'eerste keer instellen' voor een site die niet draait: Sonar ís ingesteld
        assert st["setup_required"] is False and st["last_error"] and st["site"] == {"name": "kapot", "label": "Kapot", "primary": False, "multi": True}
        assert c.get("/api/snapshot", headers={"X-Sonar-Site": "kapot"}).status_code == 409


def test_every_unifi_call_carries_its_own_site():
    """Een verzamelaar voor site B mag nooit gegevens van een andere site ophalen: de site zit in elk pad."""
    paths = []

    def handler(req):
        paths.append(req.url.path)
        if req.url.path.endswith("/stat/health"):
            return httpx.Response(200, json={"data": [{"subsystem": "wan", "status": "ok"}]})
        return httpx.Response(200, json={"data": []})
    base = Settings(mode="live", controller_url="https://ctrl.example", api_key="k", verify_tls=True)
    c = uc.UnifiClient(SiteSettings(base, "siteb", "B", False))
    c.http = httpx.AsyncClient(base_url="https://ctrl.example", transport=httpx.MockTransport(handler))

    async def run():
        await c.fetch()
        now = int(time.time())
        await c.usage("day", now - 86400, now)
        await c.client_usage("hour", now - 3600, now)
        await c.fetch_config_raw()
        await c.speedtests(now - 86400, now)
    asyncio.run(run())
    assert paths and all("/s/siteb/" in p or "/site/siteb/" in p for p in paths), [p for p in paths if "siteb" not in p]


def test_site_without_gateway_has_no_internet_alarm():
    """Een site met alleen AP's (de gateway staat ergens anders) heeft geen WAN die UniFi meet: geen 'internet is weg'."""
    ap = {"mac": "aa:00:00:00:00:01", "type": "uap", "name": "AP", "state": 1, "radio_table": [], "radio_table_stats": []}
    health = [{"subsystem": "wan", "status": "unknown"}, {"subsystem": "www", "status": "unknown"}]
    assert uc.normalize_legacy([ap], [], health)["wan"]["up"] is None
    gw = {"mac": "aa:00:00:00:00:02", "type": "ugw", "name": "GW", "state": 1}
    assert uc.normalize_legacy([gw], [], health)["wan"]["up"] is False      # mét gateway blijft het een echte storing


def test_site_with_its_own_router(two_sites):
    """Het filiaal in de demo heeft een eigen router: alleen switches en AP's in UniFi. Sonar bewaakt het gewoon, maar
    meet er geen internet, verbruik, verbindingen of blokkades en slaat de controles over die een gateway nodig hebben."""
    c = two_sites
    home, branch = main.rt.sites["default"].collector, main.rt.sites["filiaal"].collector
    a, b = c.get("/api/snapshot").json(), c.get("/api/snapshot", headers=B).json()
    assert a["has_gateway"] is True and b["has_gateway"] is False
    assert not any(d["type"] == "gateway" for d in b["devices"]) and b["devices"] and b["clients"]
    assert b["wan"]["up"] is None
    gw_only = ("wan_down", "wan_", "pf_", "upnp", "vpn_", "fw_", "segment", "dns_leak", "wan_outage", "wan_ip", "bufferbloat")
    assert not [i["key"] for i in b["issues"] if i["key"].startswith(gw_only)]
    assert [i for i in a["issues"] if i["key"].startswith(("fw_", "dns_leak"))]            # op de hoofdsite draaien ze wel
    assert any(i["category"] == "wifi" for i in b["issues"])                               # wifi-controles werken er gewoon
    count = lambda col, table: col.db.q(f"SELECT COUNT(*) n FROM {table}")[0]["n"]         # noqa: E731
    assert count(home, "flows") > 0 and count(branch, "flows") == 0 and count(branch, "ips_events") == 0
    assert count(branch, "usage") == 0 and count(branch, "device_samples") > 0
