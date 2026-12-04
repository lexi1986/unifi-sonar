"""Uitlezen van een UniFi OS-controller en omzetten naar één intern datamodel.

Twee bronnen:
  * legacy  – /proxy/network/api/s/<site>/stat/* (alle detaildata: signaal, retries,
              kanaalbezetting, poortfouten). Werkt met API-key (nieuwere UniFi OS)
              of met een lokaal read-only account.
  * integration – officiële /proxy/network/integration/v1 API (alleen API-key).
              Minder detail; gebruikt als terugvaloptie.
"""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import re
import socket
import ssl
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import httpx
from cryptography import x509

from . import segments
from .config import Settings
from .i18n import L

log = logging.getLogger(__name__)

BAND = {"ng": "2.4", "na": "5", "6e": "6"}
DEVICE_TYPE = {"ugw": "gateway", "uxg": "gateway", "udm": "gateway", "usw": "switch", "uap": "ap"}
DEVICE_STATE = {0: "offline", 1: "online", 2: "pending", 4: "upgrading", 5: "provisioning",
                6: "heartbeat_missed", 9: "offline", 10: "adopting", 11: "isolated"}


def _num(v: Any, default: float | None = None) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _same_type(old: Any, new: Any) -> Any:
    """UniFi bewaart kanaal en breedte soms als tekst ("36", "80"), soms als getal: houd vast wat er stond."""
    if new == "auto" or old is None:
        return new
    if isinstance(old, str):
        return str(new)
    try:
        return int(new)
    except (TypeError, ValueError):
        return new


def normalize_allowed(row: dict) -> dict:
    """stat/current-channel → {"country": "NL", "2.4": {20: [..], 40: [..]}, "5": {20: [..], 40: [..], 80: [..], 160: [..]}}.
    Bij 40/80/160 MHz noemt UniFi alle 20 MHz-kanalen binnen de toegestane blokken."""
    ng, na = row.get("channels_ng") or [], row.get("channels_na") or []
    return {"country": row.get("key") or row.get("name"),
            "2.4": {20: [int(c) for c in ng], 40: [int(c) for c in row.get("channels_ng_40") or ng]},
            "5": {20: [int(c) for c in na], 40: [int(c) for c in row.get("channels_na_40") or []],
                  80: [int(c) for c in row.get("channels_na_80") or []], 160: [int(c) for c in row.get("channels_na_160") or []]}}


def _sat(v: Any) -> float | None:
    """UniFi gebruikt -1 voor 'geen score' (bv. radio zonder clients)."""
    n = _num(v)
    return n if n is not None and n >= 0 else None


# --------------------------------------------------------------------------- legacy

def normalize_legacy(devices: list[dict], clients: list[dict], health: list[dict]) -> dict:
    hmap = {h.get("subsystem"): h for h in health}
    www, wan_h = hmap.get("www", {}), hmap.get("wan", {})

    out_devices = []
    gateway_wan: dict = {}
    gateway_raw: dict = {}
    for d in devices:
        dtype = DEVICE_TYPE.get(d.get("type", ""), d.get("type", "other"))
        stats = d.get("system-stats") or {}
        temps = [t.get("value") for t in d.get("temperatures") or [] if _num(t.get("value")) is not None]
        temp = _num(d.get("general_temperature")) or (max(temps) if temps else None)

        radios = []
        rt = {r.get("name"): r for r in d.get("radio_table") or []}
        for rs in d.get("radio_table_stats") or []:
            base = rt.get(rs.get("name"), {})
            cu_total = _num(rs.get("cu_total"), 0)
            cu_self = (_num(rs.get("cu_self_rx"), 0) or 0) + (_num(rs.get("cu_self_tx"), 0) or 0)
            ch_cfg = base.get("channel")
            radios.append({
                "radio": BAND.get(rs.get("radio") or base.get("radio"), "?"),
                "channel": _chan(rs.get("channel")) or _chan(base.get("channel")),   # 'auto' is geen kanaal: onbekend
                "channel_auto": ch_cfg in (None, "auto", 0, "0"),
                "width": _num(base.get("ht")),
                "tx_power_mode": base.get("tx_power_mode"),
                "min_rssi": _num(base.get("min_rssi")) if base.get("min_rssi_enabled") else None,
                "tx_power": _num(rs.get("tx_power")),
                "cu_total": cu_total,
                "cu_self": cu_self,
                "interference": max(0.0, (cu_total or 0) - cu_self),
                "num_clients": int(_num(rs.get("num_sta"), 0)),
                "satisfaction": _sat(rs.get("satisfaction")),
                "tx_packets": _num(rs.get("tx_packets"), 0),
                "tx_retries": _num(rs.get("tx_retries"), 0),
                "retry_pct": _num(rs.get("tx_retries_pct")),   # door UniFi zelf berekend (actueel)
            })

        ports = []
        for p in d.get("port_table") or []:
            ports.append({
                "idx": p.get("port_idx"),
                "name": p.get("name") or f"Port {p.get('port_idx')}",
                "up": bool(p.get("up")),
                "speed": _num(p.get("speed"), 0),
                "media": p.get("media", ""),
                "full_duplex": p.get("full_duplex", True),
                "poe_w": _num(p.get("poe_power"), 0),
                "rx_errors": _num(p.get("rx_errors"), 0),
                "tx_errors": _num(p.get("tx_errors"), 0),
                "rx_dropped": _num(p.get("rx_dropped"), 0),
                "tx_dropped": _num(p.get("tx_dropped"), 0),
                "is_uplink": bool(p.get("is_uplink")),
                "rx_bytes": _num(p.get("rx_bytes"), 0),
                "tx_bytes": _num(p.get("tx_bytes"), 0),
            })

        uplink = d.get("uplink") or {}
        poe_budget = _num(d.get("total_max_power")) or _num(d.get("poe_budget"))
        dev = {
            "mac": d.get("mac"),
            "name": d.get("name") or d.get("model") or d.get("mac"),
            "model": d.get("model_name") or d.get("model", ""),
            "model_code": d.get("model", ""),
            "type": dtype,
            "state": DEVICE_STATE.get(d.get("state"), "unknown"),
            "version": d.get("version", ""),
            "upgradable": bool(d.get("upgradable")),
            "upgrade_to": d.get("upgrade_to_firmware", ""),
            "uptime": _num(d.get("uptime"), 0),
            "ip": d.get("ip", ""),
            "cpu": _num(stats.get("cpu")),
            "mem": _num(stats.get("mem")),
            "temp": temp,
            "num_clients": int(_num(d.get("num_sta"), 0)),
            "satisfaction": _sat(d.get("satisfaction")),
            "uplink_mac": uplink.get("uplink_mac"),
            "uplink_port": uplink.get("uplink_remote_port"),
            "uplink_type": uplink.get("type"),
            "uplink_speed": _num(uplink.get("speed")),
            "poe_budget_w": poe_budget,
            "poe_used_w": sum(p["poe_w"] or 0 for p in ports) if poe_budget else None,
            "radios": radios,
            "ports": ports,
            "bandsteering": d.get("bandsteering_mode") if radios else None,
        }
        out_devices.append(dev)
        if dtype == "gateway":
            gateway_wan = (d.get("uptime_stats") or {}).get("WAN") or {}
            gateway_raw = d

    avail = _num(gateway_wan.get("availability"))
    wan = {
        # Een site zonder UniFi-gateway (alleen AP's of switches) heeft geen internetverbinding die UniFi kan meten:
        # dan is 'up' onbekend, niet 'weg'.
        "up": (www.get("status") or wan_h.get("status")) == "ok" if gateway_raw else None,
        "latency_ms": _num(www.get("latency")) or _num(gateway_wan.get("latency_average")),
        "loss_pct": round(100 - avail, 2) if avail is not None else None,
        "wan_ip": wan_h.get("wan_ip", ""),
        **public_ip_of(wan_h.get("wan_ip", ""), gateway_raw),
        "isp": wan_h.get("isp_name", ""),
        # 0 betekent "nog nooit een snelheidstest gedraaid"
        "xput_down": _num(www.get("xput_down")) or None,
        "xput_up": _num(www.get("xput_up")) or None,
        **wan_rates(gateway_raw, wan_h),
    }

    out_clients = []
    for c in clients:
        wired = bool(c.get("is_wired"))
        out_clients.append({
            "mac": c.get("mac"),
            "name": c.get("name") or c.get("hostname") or c.get("oui") or c.get("mac"),
            "hostname": c.get("hostname"),
            "ip": c.get("ip", ""),
            "vendor": c.get("oui", ""),
            "wired": wired,
            "network": c.get("network", ""),
            "network_id": c.get("network_id"),
            "guest": bool(c.get("is_guest")),
            "ssid": None if wired else c.get("essid"),
            "ap_mac": None if wired else c.get("ap_mac"),
            "sw_mac": c.get("sw_mac") if wired else None,
            "sw_port": c.get("sw_port") if wired else None,
            "band": None if wired else BAND.get(c.get("radio"), "?"),
            "channel": None if wired else c.get("channel"),
            "proto": None if wired else c.get("radio_proto"),
            "signal": None if wired else _num(c.get("signal")),
            "noise": None if wired else _num(c.get("noise")),
            "satisfaction": _sat(c.get("satisfaction")),
            "tx_rate_mbps": None if wired else round((_num(c.get("tx_rate"), 0) or 0) / 1000, 1),
            "rx_rate_mbps": None if wired else round((_num(c.get("rx_rate"), 0) or 0) / 1000, 1),
            "tx_packets": None if wired else _num(c.get("tx_packets"), 0),
            "tx_retries": None if wired else _num(c.get("tx_retries"), 0),
            "retry_pct": None if wired else _num(c.get("wifi_tx_retries_percentage")),
            "uptime": _num(c.get("uptime"), 0),
            # moment van de laatste (her)verbinding met de huidige AP
            "assoc_ts": int(_num(c.get("latest_assoc_time")) or _num(c.get("assoc_time")) or 0) or None,
            # UniFi houdt net-weggevallen wifi-clients nog even in de lijst, zonder AP
            "connected": wired or bool(c.get("ap_mac")),
            "last_ap_mac": None if wired else c.get("ap_mac") or c.get("last_uplink_mac"),
            "last_seen": int(_num(c.get("last_seen"), 0) or 0) or None,
            # door de gebruiker vastgezet aan één AP (UniFi "Lock to AP")
            "fixed_ap": c.get("fixed_ap_mac") if not wired and c.get("fixed_ap_enabled") else None,
        })
    return {"wan": wan, "devices": out_devices, "clients": out_clients}


def wan_rates(gw: dict, wan_h: dict | None = None) -> dict:
    """Actueel internetverkeer (bit/s) en linksnelheid van de actieve WAN-poort van de gateway."""
    up = gw.get("uplink") or {}
    port = next((gw[k] for k in ("wan1", "wan2", "wan3") if (gw.get(k) or {}).get("is_uplink")), None) or gw.get("wan1") or {}
    src = port or up or wan_h or {}
    rx, tx = _num(src.get("rx_bytes-r")), _num(src.get("tx_bytes-r"))
    if rx is None and wan_h:
        rx, tx = _num(wan_h.get("rx_bytes-r")), _num(wan_h.get("tx_bytes-r"))
    return {"rx_bps": rx * 8 if rx is not None else None, "tx_bps": tx * 8 if tx is not None else None,
            "rx_bytes": _num(src.get("rx_bytes")), "tx_bytes": _num(src.get("tx_bytes")),
            "link_mbps": _num(port.get("speed")) or _num(up.get("speed")) or None}


def normalize_speedtest_state(st: dict) -> dict:
    """'speedtest-status' van de gateway: fases 0 = niet gestart, 1 = bezig, 2 = klaar."""
    phases = {k: int(_num(st.get(f"status_{k}"), 0) or 0) for k in ("ping", "download", "upload")}
    running = any(v == 1 for v in phases.values()) or int(_num(st.get("status_summary"), 0) or 0) == 1
    return {"running": running, "phase": next((k for k, v in phases.items() if v == 1), None),
            "rundate": int(_num(st.get("rundate"), 0) or 0) or None,
            "down": _num(st.get("xput_download")) or None, "up": _num(st.get("xput_upload")) or None,
            "latency": _num(st.get("latency")) or None}


def normalize_speedtests(rows: list[dict]) -> list[dict]:
    out = []
    for r in rows:
        ts = int((_num(r.get("time")) or 0) / 1000) or int(_num(r.get("rundate"), 0) or 0)
        if not ts or not r.get("xput_download"):
            continue
        srv = r.get("server") or {}
        out.append({"ts": ts, "down": _num(r.get("xput_download")), "up": _num(r.get("xput_upload")),
                    "latency": _num(r.get("latency")), "server": ", ".join(x for x in (srv.get("city"), srv.get("provider")) if x)})
    return sorted(out, key=lambda x: x["ts"])


# ------------------------------------------------------------------ configuratie

def config_from_raw(raw: dict) -> dict:
    cfg = normalize_config(raw["wlans"], raw["settings"], raw["forwards"], raw.get("networks"))
    fw = raw.get("firewall")
    cfg["segments"] = segments.build(raw.get("networks"), raw.get("zones"),
                                     fw if raw.get("zones") is not None else None)
    cfg["dns_servers"] = dns_servers(raw.get("networks"))
    cfg["rule_notes"] = {p["name"]: p["description"] for p in fw if p.get("name") and p.get("description")} if isinstance(fw, list) else {}
    return cfg


def dns_servers(networks: list[dict] | None) -> list[str] | None:
    """De DNS-servers die je via DHCP uitdeelt (bijvoorbeeld AdGuard of Pi-hole). Leeg = de gateway zelf.
    None = onbekend (geen netwerkgegevens)."""
    if networks is None:
        return None
    out = []
    for n in networks:
        if n.get("purpose") not in ("corporate", "guest") or not n.get("dhcpd_dns_enabled"):
            continue
        for i in range(1, 5):
            ip = (n.get(f"dhcpd_dns_{i}") or "").strip()
            if ip and ip not in out:
                out.append(ip)
    return out


def normalize_vpn(networks: list[dict]) -> list[dict]:
    """VPN-servers op de gateway (rest/networkconf), zonder sleutels of wachtwoorden."""
    out = []
    for n in networks:
        t = (n.get("vpn_type") or "").lower()
        if not t.endswith("-server"):
            continue
        kind = t.removesuffix("-server")
        port = n.get("local_port") or n.get(f"{kind}_local_port") or (51820 if kind == "wireguard" else None)
        proto = "udp" if kind in ("wireguard", "l2tp") else (n.get("vpn_protocol") or "udp").lower()
        out.append({"name": n.get("name") or kind, "type": kind, "enabled": bool(n.get("enabled", True)),
                    "port": int(port) if port else None, "proto": proto})
    return out


def normalize_config(wlans: list[dict], settings: list[dict], forwards: list[dict], networks: list[dict] | None = None) -> dict:
    """Wifi-netwerken, UPnP en port forwards. Wachtwoorden en sleutels worden bewust overgeslagen."""
    out_wlans = []
    for w in wlans:
        bands = w.get("wlan_bands") or {"both": ["2g", "5g"], "2g": ["2g"], "5g": ["5g"]}.get(w.get("wlan_band"), ["2g", "5g"])
        out_wlans.append({
            "name": w.get("name", "?"),
            "enabled": bool(w.get("enabled", True)),
            "bands": [{"2g": "2.4", "5g": "5", "6g": "6", "6e": "6"}.get(b, b) for b in bands],   # UniFi zegt 6g
            "guest": bool(w.get("is_guest")),
            "iot": bool(w.get("enhanced_iot")) or bands == ["2g"],
            "fast_roaming": bool(w.get("fast_roaming_enabled")),
            "bss_transition": bool(w.get("bss_transition")),
            "minrate_24": int(_num(w.get("minrate_ng_data_rate_kbps"), 0)) if w.get("minrate_ng_enabled") else 0,
        })
    usg = next((x for x in settings if x.get("key") == "usg"), {})
    out_fw = []
    for f in forwards:
        upnp = bool(f.get("is_upnp")) or f.get("rule_type") == "upnp"
        out_fw.append({
            "name": f.get("name") or f.get("description") or ("UPnP" if upnp else "Port forward"),
            "enabled": bool(f.get("enabled", True)),
            "upnp": upnp,
            "proto": f.get("proto") or f.get("protocol") or "",
            "port": str(f.get("dst_port") or f.get("external_port") or ""),
            "fwd_ip": f.get("fwd") or f.get("internal_ip") or "",
            "fwd_port": str(f.get("fwd_port") or f.get("internal_port") or ""),
            "src": f.get("src") or "any",
            "rx_bytes": _num(f.get("rx_bytes"), 0),
        })
    return {"wlans": out_wlans, "upnp_enabled": usg.get("upnp_enabled"), "forwards": out_fw,
            "vpn": normalize_vpn(networks) if networks is not None else None}


# ----------------------------------------------------------------------------- IPS

_LAN_NETS = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")]


def is_internal(ip: str | None) -> bool:
    """Eigen netwerk = RFC1918 of CGNAT (VPN-clients vallen hier ook onder)."""
    try:
        a = ipaddress.ip_address(ip or "")
    except ValueError:
        return False
    return any(a in n for n in _LAN_NETS)


_MAC = re.compile(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$", re.I)


def _name(n: str | None, ip: str | None) -> str | None:
    """UniFi gebruikt het MAC-adres als naam voor onbenoemde apparaten; dan liever het IP."""
    return ip if not n or _MAC.match(n) else n


_LAN_NETS = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
                                                  "169.254.0.0/16", "127.0.0.0/8", "fc00::/7", "fe80::/10", "::1/128")]


def _is_local_ip(ip: str | None) -> bool:
    """Adres in een thuis-/bedrijfsnetwerk (RFC 1918, CGNAT, link-local). Documentatie-adressen tellen niet mee."""
    try:
        a = ipaddress.ip_address(ip or "")
    except ValueError:
        return False
    return any(a in n for n in _LAN_NETS if n.version == a.version)


def normalize_flow(f: dict) -> dict:
    """Eén verbinding uit /v2/api/site/<site>/traffic-flows, vanuit je eigen netwerk bekeken.

    dir: 'out' (eigen apparaat → internet), 'in' (internet → eigen apparaat), 'blocked' (door de gateway
    tegengehouden) of 'local' (tussen eigen netwerken/VPN). up/down: bytes verstuurd/ontvangen door de eigen kant.
    """
    src, dst, td = f.get("source") or {}, f.get("destination") or {}, f.get("traffic_data") or {}
    incoming = f.get("direction") == "incoming"
    local_side, remote = (dst, src) if incoming else (src, dst)
    cc = remote.get("region") or remote.get("country")
    external = bool(cc) or not _is_local_ip(remote.get("ip"))
    blocked = (f.get("action") or "allowed") != "allowed"
    if not external or f.get("direction") == "local":
        direction = "local"
    else:
        direction = "blocked" if blocked else "in" if incoming else "out"   # bijv. regioblokkade of firewallregel
    tx, rx = int(td.get("bytes_tx") or 0), int(td.get("bytes_rx") or 0)
    reason, rule = _block_policy(f) if blocked else (None, None)
    return {
        "id": f.get("id") or f"{f.get('flow_start_time')}-{src.get('ip')}-{dst.get('ip')}-{dst.get('port')}",
        "ts": int((f.get("flow_end_time") or f.get("time") or f.get("flow_start_time") or 0) / 1000),
        "dir": direction,
        "action": f.get("action") or "allowed",
        "cc": (cc or "").upper()[:2] or None,
        "remote_ip": remote.get("ip"),
        "port": dst.get("port"),          # de dienst: poort aan de ontvangende kant
        "domain": (remote.get("domains") or [None])[0] or _name(remote.get("client_name"), None),
        "service": f.get("service"),
        "proto": f.get("protocol"),
        "client_mac": (local_side.get("mac") or "").lower() or None,
        "client_name": _name(local_side.get("client_name") or local_side.get("device_name"), local_side.get("ip")),
        "client_ip": local_side.get("ip"),
        "net": (f.get("in") or {}).get("network_name") if not incoming else (f.get("out") or {}).get("network_name"),
        "up": rx if incoming else tx,
        "down": tx if incoming else rx,
        "risk": f.get("risk"),
        "reason": reason,
        "rule": rule,
        "inbound": int(incoming),
    }


BAND_OF = {"ng": "2.4", "na": "5", "6e": "6", "2g": "2.4", "5g": "5", "6g": "6"}


def normalize_wan_history(agg: dict) -> list[dict]:
    """Uit het dashboard van UniFi (aggregated-dashboard): per internetverbinding de beschikbaarheid, de storingen
    en de gezondheid per tijdvak. UniFi zelf toont internetgebeurtenissen maar 24 uur; dit gaat 90 dagen terug."""
    out = []
    for w in ((agg or {}).get("wan_history") or {}).get("wan_history_details") or []:
        out.append({
            "wan": w.get("network_group") or "WAN", "isp": w.get("isp_name") or "", "uptime": w.get("uptime"),
            "outages": [{"id": str(o.get("id") or o.get("timestamp")), "ts": int((o.get("timestamp") or 0) / 1000),
                         "seconds": int(o.get("downtime_in_seconds") or 0)} for o in w.get("downtime_history") or []],
            "health": [{"ts": int((h.get("timestamp") or 0) / 1000), "down": bool(h.get("wan_downtime")),
                        "loss": bool(h.get("packet_loss")), "lat": bool(h.get("high_latency"))}
                       for h in w.get("health_history") or [] if not h.get("not_reported")],
        })
    return out


def normalize_wifi_connectivity(agg: dict) -> dict:
    """Verbindingspogingen per band: hoeveel lukten, en in welke stap het misging (koppelen, inloggen, IP, DNS)."""
    out = {}
    for r in ((agg or {}).get("wifi_connectivity") or {}).get("radio_connectivity") or []:
        a = r.get("attempts") or {}
        band = "all" if r.get("radio_filter") == "all" else BAND_OF.get(r.get("radio_filter"), r.get("radio_filter"))
        out[band] = {"attempts": int(a.get("total_attempts") or 0), "failed": int(a.get("failed_client_connections") or 0),
                     "success": a.get("success_ratio"), "assoc": a.get("association_ratio"),
                     "auth": a.get("authentication_ratio"), "dhcp": a.get("dhcp_ratio"), "dns": a.get("dns_ratio")}
    return out


def normalize_anomalies(rows: list[dict]) -> list[dict]:
    """stat/anomalies: wat UniFi zelf opviel (hoge vertraging, slapende client…), één regel per keer."""
    out = []
    for r in rows or []:
        for t in r.get("timestamps") or ([r.get("datetime")] if r.get("datetime") else []):
            out.append({"type": r.get("anomaly") or "?", "mac": (r.get("mac") or "").lower(), "ts": int(t / 1000) if t > 1e11 else int(t)})
    return out


def normalize_neighbors(rows: list[dict]) -> list[dict]:
    """stat/rogueap: wifi-netwerken in de buurt zoals je eigen AP's ze horen."""
    out = []
    for r in rows or []:
        band = BAND_OF.get(r.get("band") or r.get("radio"))
        if not band or not r.get("channel"):
            continue
        sig = r.get("signal") if r.get("signal") is not None else (r.get("rssi") - 95 if r.get("rssi") is not None else None)
        out.append({"bssid": (r.get("bssid") or "").lower(), "ssid": r.get("essid") or "", "ap_mac": (r.get("ap_mac") or "").lower(),
                    "band": band, "channel": int(r["channel"]), "width": int(r.get("bw") or 20), "signal": sig,
                    "ubnt": bool(r.get("is_ubnt")), "age": r.get("age"), "security": r.get("security") or ""})
    return out


def normalize_client_usage(rows: list[dict]) -> list[dict]:
    """stat/report/daily.user en hourly.user. Vanuit het netwerk gezien: tx = naar het apparaat (download),
    rx = van het apparaat (upload). Het gaat om al het verkeer, dus ook binnen je eigen netwerk."""
    return [{"ts": int(r["time"] / 1000), "mac": (r.get("user") or r.get("oid") or "").lower(),
             "down": float(r.get("tx_bytes") or 0), "up": float(r.get("rx_bytes") or 0)}
            for r in rows or [] if r.get("time") and (r.get("user") or r.get("oid"))]


def normalize_dpi(rows: list[dict]) -> list[dict]:
    """stat/stadpi (by_cat): verkeer per apparaat per categorie. Leeg als 'Traffic Identification' uit staat."""
    out = []
    for r in rows or []:
        mac = (r.get("mac") or "").lower()
        for c in r.get("by_cat") or []:
            out.append({"mac": mac, "cat": c.get("cat"), "down": float(c.get("rx_bytes") or 0), "up": float(c.get("tx_bytes") or 0)})
    return out


def normalize_usage(rows: list[dict]) -> list[dict]:
    """Rapportregels → [{ts, rx, tx}] in bytes; rx = gedownload, tx = geüpload (WAN1 + WAN2)."""
    out = []
    for r in rows:
        if not r.get("time"):
            continue
        rx = (_num(r.get("wan-rx_bytes"), 0) or 0) + (_num(r.get("wan2-rx_bytes"), 0) or 0)
        tx = (_num(r.get("wan-tx_bytes"), 0) or 0) + (_num(r.get("wan2-tx_bytes"), 0) or 0)
        out.append({"ts": int(r["time"] / 1000), "rx": round(rx), "tx": round(tx)})
    return out


def _global_ip(v) -> bool:
    try:
        return ipaddress.ip_address(str(v or "")).is_global
    except ValueError:
        return False


def public_ip_of(wan_ip: str, gw: dict | None) -> dict:
    """Het adres waarmee je van buiten zichtbaar bent. Meestal het WAN-adres van de gateway. Zit de gateway achter het
    modem van de provider (dubbele NAT), dan is dat een privéadres; UniFi zoekt dan zelf op hoe de buitenwereld hem ziet
    (geo_info, dezelfde opzoeking als de providernaam)."""
    if _global_ip(wan_ip):
        return {"public_ip": wan_ip, "public_source": "wan"}
    for key in ("active_geo_info", "geo_info"):
        for g in ((gw or {}).get(key) or {}).values():
            if isinstance(g, dict) and _global_ip(g.get("address")):
                return {"public_ip": g["address"], "public_source": "geo"}
    return {"public_ip": "", "public_source": None}


def _chan(v) -> int | None:
    """Kanaalnummer als int, of None (UniFi zet soms 'auto' in plaats van het kanaal waarop de radio zendt)."""
    try:
        return int(float(v)) or None
    except (TypeError, ValueError):
        return None


def _midnight(ts: int) -> int:
    t = time.localtime(ts)
    return int(time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1)))


def _month_start(ts: int) -> int:
    t = time.localtime(ts)
    return int(time.mktime((t.tm_year, t.tm_mon, 1, 0, 0, 0, 0, 0, -1)))


def _hour_start(ts: int) -> int:
    t = time.localtime(ts)
    return int(time.mktime((t.tm_year, t.tm_mon, t.tm_mday, t.tm_hour, 0, 0, 0, 0, -1)))


V2_BACK = {"hour": 48, "day": 7}   # zo ver terug geeft Network 11 nog exacte uren en dagen (daarna blokken van 8 uur)


def usage_windows(period: str, now: int, back: int | None = None) -> list[tuple[int, int]]:
    """De lopende periode en 'back' periodes ervoor (lokale tijd), nieuwste eerst, als (begin, eind). Standaard de
    lopende en de vorige (bij uren de vorige twee), zodat die na middernacht of het hele uur nog compleet wordt."""
    start = {"hour": _hour_start, "day": _midnight, "month": _month_start}[period]
    back = (2 if period == "hour" else 1) if back is None else back
    out, cur, end = [], start(now), now
    for _ in range(back + 1):
        out.append((cur, end))
        cur, end = start(cur - 1), cur
    return out


def _v2_windows(period: str, since_s: int, until_s: int, have: set[int] | None) -> list[tuple[int, int, bool]]:
    """Welke vensters op te halen: de lopende en de vorige altijd; oudere alleen als Sonar ze nog niet heeft (na een
    tijd uit staan). Het derde veld zegt of het venster zo'n aanvulling is."""
    wins = usage_windows(period, min(until_s, int(time.time())), V2_BACK[period] if have is not None else None)
    keep = 3 if period == "hour" else 2
    out, gap = [], False
    for i, (a, b) in enumerate(wins):
        if b <= since_s:
            break
        if i < keep or a not in have:
            out.append((a, b, i >= keep))
            gap = gap or i >= keep
        elif gap:      # de eerste periode vóór een gat: die liep nog toen Sonar stopte en staat dus te laag
            out.append((a, b, True))
            gap = False
    return out


def normalize_wan_activity(d: dict) -> dict | None:
    """v2 aggregated-dashboard (widget wan_activity): het WAN-verkeer over het gevraagde venster, alle WAN-poorten
    samen. rx = gedownload, tx = geüpload. None als UniFi over dat venster niets heeft."""
    wa = (d or {}).get("wan_activity") or {}
    s = (wa.get("total_activity") or {}).get("summary")
    if not s:
        groups = [g.get("summary") or {} for g in (wa.get("activity_by_network_group") or {}).values()]
        if not groups:
            return None
        s = {"rx_bytes": sum(_num(g.get("rx_bytes"), 0) or 0 for g in groups), "tx_bytes": sum(_num(g.get("tx_bytes"), 0) or 0 for g in groups)}
    return {"rx": round(_num(s.get("rx_bytes"), 0) or 0), "tx": round(_num(s.get("tx_bytes"), 0) or 0)}


def normalize_speedtests_v2(rows: list[dict]) -> list[dict]:
    """v2 speedtest (Network 11): Mbit/s en ms, zonder servernaam. Lege metingen (een WAN zonder test) vallen weg."""
    out = []
    for r in rows or []:
        ts = int((_num(r.get("time")) or 0) / 1000)
        if ts and _num(r.get("download_mbps")):
            out.append({"ts": ts, "down": _num(r.get("download_mbps")), "up": _num(r.get("upload_mbps")),
                        "latency": _num(r.get("latency_ms")), "server": r.get("wan_networkgroup") or ""})
    return sorted(out, key=lambda x: x["ts"])


def dpi_from_traffic(d: dict) -> list[dict]:
    """v2 traffic → verkeer per apparaat per categorie, in dezelfde vorm als stat/stadpi (by_cat)."""
    acc: dict[tuple, list[float]] = {}
    for c in (d or {}).get("client_usage_by_app") or []:
        mac = ((c.get("client") or {}).get("mac") or "").lower()
        for a in c.get("usage_by_app") or []:
            if not mac or a.get("category") is None:
                continue
            v = acc.setdefault((mac, a["category"]), [0.0, 0.0])
            v[0] += _num(a.get("bytes_received"), 0) or 0
            v[1] += _num(a.get("bytes_transmitted"), 0) or 0
    return [{"mac": m, "cat": cat, "down": v[0], "up": v[1]} for (m, cat), v in acc.items() if v[0] or v[1]]


def normalize_traffic(d: dict, ts: int) -> list[dict]:
    """v2 traffic (verkeer per apparaat per app) over één venster → per apparaat down/up, zoals de oude rapporten.
    bytes_received = naar het apparaat (download). Telt wat UniFi per app bijhoudt, met het niet-herkende verkeer erbij."""
    out = []
    for c in (d or {}).get("client_usage_by_app") or []:
        mac = ((c.get("client") or {}).get("mac") or "").lower()
        apps = c.get("usage_by_app") or []
        down = sum(_num(a.get("bytes_received"), 0) or 0 for a in apps)
        up = sum(_num(a.get("bytes_transmitted"), 0) or 0 for a in apps)
        if mac and (down or up):
            out.append({"ts": ts, "mac": mac, "down": float(down), "up": float(up)})
    return out


def _block_policy(f: dict) -> tuple[str, str | None]:
    """Waardoor een verbinding tegengehouden werd, in gewone woorden, plus de naam van de regel als die er is."""
    for p in f.get("policies") or []:
        t, it, name = (p.get("type") or "").upper(), (p.get("internal_type") or "").upper(), p.get("name") or None
        if "REGION" in it:
            return "Regioblokkade", None
        if it == "CONNTRACK":        # geen regel van jezelf: het pakket hoorde niet bij een geldige verbinding
            return "Ongeldige verbinding", None
        if t == "INTRUSION_PREVENTION" or "IPS" in it:
            return "IPS", name
        if t == "FIREWALL":
            return "Firewallregel", name
        if t:
            return t.replace("_", " ").capitalize(), name
    return "Geblokkeerd", None


def normalize_ips(f: dict) -> dict:
    """Eén geblokkeerde flow uit /v2/api/site/<site>/traffic-flows (policy_type INTRUSION_PREVENTION)."""
    ips, src, dst = f.get("ips") or {}, f.get("source") or {}, f.get("destination") or {}
    src_ip = src.get("ip")
    return {
        "id": f.get("id") or f"{f.get('flow_start_time')}-{src_ip}-{dst.get('ip')}-{dst.get('port')}",
        "ts": int((f.get("flow_start_time") or f.get("time") or 0) / 1000),
        "action": f.get("action", "blocked"),
        "risk": f.get("risk"),
        "src_ip": src_ip,
        "src_name": _name(src.get("client_name") or (src.get("domains") or [None])[0], src_ip),
        "src_mac": src.get("mac"),
        "src_net": (f.get("in") or {}).get("network_name") or src.get("network_name"),
        "src_country": src.get("country") or src.get("region"),
        "dst_ip": dst.get("ip"),
        "dst_port": dst.get("port"),
        "dst_name": _name(dst.get("client_name"), dst.get("ip")),
        "dst_net": (f.get("out") or {}).get("network_name") or dst.get("network_name"),
        "proto": f.get("protocol"),
        "service": f.get("service"),
        "signature": ips.get("signature") or "Onbekende regel",
        "sid": ips.get("signature_id"),
        "category": ips.get("category_name") or "",
        "info": ips.get("alarm_category_potential_risk") or "",
        "internal": is_internal(src_ip),
    }


# ---------------------------------------------------------------------- integration

def normalize_integration(devices: list[dict], stats: dict[str, dict], clients: list[dict]) -> dict:
    by_id = {d["id"]: d for d in devices}
    out_devices = []
    for d in devices:
        s = stats.get(d["id"], {})
        feats = [f.lower() for f in d.get("features", [])]
        model = d.get("model", "")
        dtype = "ap" if "accesspoint" in feats else "switch" if "switching" in feats else (
            "gateway" if model.upper().startswith(("UXG", "UDM", "UCG", "UDR", "USG")) else "other")
        radios = []
        for r in (s.get("interfaces") or {}).get("radios") or []:
            ghz = _num(r.get("frequencyGHz"))
            radios.append({
                "radio": "2.4" if ghz and ghz < 3 else "6" if ghz and ghz > 5.9 else "5",
                "channel": None, "channel_auto": None, "width": None, "tx_power": None, "tx_power_mode": None, "min_rssi": None,
                "cu_total": None, "cu_self": None, "interference": None,
                "num_clients": 0, "satisfaction": None,
                "tx_packets": None, "tx_retries": None,
                "retry_pct": _num(r.get("txRetriesPct")),
            })
        out_devices.append({
            "mac": (d.get("macAddress") or "").lower(),
            "name": d.get("name") or model,
            "model": model, "type": dtype,
            "state": "online" if d.get("state") == "ONLINE" else d.get("state", "unknown").lower(),
            "version": d.get("firmwareVersion", ""),
            "upgradable": bool(d.get("firmwareUpdatable")), "upgrade_to": "",
            "uptime": _num(s.get("uptimeSec"), 0), "ip": d.get("ipAddress", ""),
            "cpu": _num(s.get("cpuUtilizationPct")), "mem": _num(s.get("memoryUtilizationPct")),
            "temp": None, "num_clients": 0, "satisfaction": None,
            "uplink_mac": None, "uplink_port": None, "uplink_type": None, "uplink_speed": None,
            "poe_budget_w": None, "poe_used_w": None,
            "radios": radios, "ports": [], "bandsteering": None,
        })
    out_clients = []
    for c in clients:
        wired = c.get("type") == "WIRED"
        up = by_id.get(c.get("uplinkDeviceId"), {})
        up_mac = (up.get("macAddress") or "").lower() or None
        out_clients.append({
            "mac": (c.get("macAddress") or "").lower(), "name": c.get("name") or c.get("macAddress"),
            "ip": c.get("ipAddress", ""), "vendor": "", "wired": wired, "network": "", "guest": False,
            "ssid": None, "ap_mac": None if wired else up_mac,
            "sw_mac": up_mac if wired else None, "sw_port": None,
            "band": None, "channel": None, "proto": None, "signal": None, "noise": None,
            "satisfaction": None, "tx_rate_mbps": None, "rx_rate_mbps": None,
            "tx_packets": None, "tx_retries": None, "uptime": 0, "assoc_ts": None,
            "connected": True, "last_ap_mac": None if wired else up_mac, "last_seen": None, "fixed_ap": None,
        })
    for dev in out_devices:
        dev["num_clients"] = sum(1 for c in out_clients if dev["mac"] in (c["ap_mac"], c["sw_mac"]))
    return {"wan": {"up": None, "latency_ms": None, "loss_pct": None, "wan_ip": "", "isp": "",
                    "xput_down": None, "xput_up": None, "rx_bps": None, "tx_bps": None, "rx_bytes": None,
                    "tx_bytes": None, "link_mbps": None},
            "devices": out_devices, "clients": out_clients}


# --------------------------------------------------------------------------- client

RICH_RETRY_SECONDS = 300
RICH_FAILS_BEFORE_FALLBACK = 3   # zo vaak achter elkaar moet de uitgebreide API mislukken voordat de beperkte invalt


class ControllerError(RuntimeError):
    """De controller is niet uit te lezen (weg, weigert de sleutel, of geeft fouten)."""


def controller_side(e: Exception) -> bool:
    """Ligt deze fout aan de controller of de verbinding ernaartoe (en niet aan een fout in Sonar zelf)?"""
    return isinstance(e, (httpx.HTTPError, httpx.InvalidURL, json.JSONDecodeError, OSError, ControllerError))


def explain_errors(errors: list[Exception]) -> str:
    """Waarom de controller niet uit te lezen is, in gewone woorden (voor het dashboard en de melding)."""
    codes = {e.response.status_code for e in errors if isinstance(e, httpx.HTTPStatusError)}
    if errors and all(isinstance(e, httpx.HTTPStatusError) and e.response.status_code in (401, 403) for e in errors):
        return L("UniFi weigert de API-key of het account. Maak in UniFi een nieuwe API-key aan (Instellingen → Control Plane → "
                 "Integrations) en vul die in onder Instellingen → Koppeling wijzigen.",
                 "UniFi rejects the API key or the account. Create a new API key in UniFi (Settings → Control Plane → "
                 "Integrations) and enter it under Settings → Change connection.")
    if any(isinstance(e, httpx.TimeoutException) for e in errors):
        return L("De controller reageert niet op tijd. Meestal is UniFi even druk of aan het herstarten; Sonar probeert het opnieuw.",
                 "The controller doesn't answer in time. Usually UniFi is busy or restarting; Sonar will try again.")
    if any(isinstance(e, httpx.TransportError) for e in errors):
        return L("Sonar krijgt geen verbinding met de controller. Staat hij aan, en klopt het adres onder Instellingen → Koppeling?",
                 "Sonar can't connect to the controller. Is it on, and is the address under Settings → Connection right?")
    if codes & {500, 502, 503, 504}:
        return L(f"De controller geeft een serverfout ({min(codes & {500, 502, 503, 504})}). Meestal is UniFi aan het (her)starten; "
                 "Sonar probeert het opnieuw.",
                 f"The controller returns a server error ({min(codes & {500, 502, 503, 504})}). Usually UniFi is (re)starting; "
                 "Sonar will try again.")
    if any(isinstance(e, json.JSONDecodeError) for e in errors):   # geen (volledige) JSON
        return L("De controller gaf een onvolledig antwoord. Meestal is UniFi aan het (her)starten; Sonar probeert het opnieuw.",
                 "The controller gave an incomplete answer. Usually UniFi is (re)starting; Sonar will try again.")
    last = errors[-1] if errors else None
    text = (str(last).split("\nFor more information", 1)[0] or type(last).__name__) if last else "?"
    return L(f"De controller is niet uit te lezen: {text[:200]}", f"The controller can't be read: {text[:200]}")


def fetch_cert(url: str, timeout: float = 6) -> str:
    """Het certificaat dat de controller laat zien (PEM). Er gaat nog geen sleutel of wachtwoord mee."""
    parts = urlsplit(url)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection((parts.hostname, parts.port or 443), timeout) as raw:
        with ctx.wrap_socket(raw, server_hostname=parts.hostname) as tls:
            return ssl.DER_cert_to_PEM_cert(tls.getpeercert(True))


def cert_fingerprint(pem: str) -> str:
    digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest().upper()
    return ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))


def cert_expired(pem: str) -> bool:
    return x509.load_pem_x509_certificate(pem.encode()).not_valid_after_utc < datetime.now(timezone.utc)


def pinned_context(pem: str) -> ssl.SSLContext:
    """Vertrouwt precies dit ene certificaat, ook als dat zelf door een andere CA is uitgegeven."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False       # UniFi spreek je meestal aan op IP-adres; het certificaat zelf moet exact kloppen
    ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    ctx.load_verify_locations(cadata=pem)
    return ctx


def controller_verify(s: Settings) -> bool | ssl.SSLContext:
    if s.verify_tls:
        return True
    if not s.tls_pin or cert_expired(s.tls_pin):
        return False                 # een verlopen certificaat valt niet te controleren; de instellingen tonen dat
    return pinned_context(s.tls_pin)


def certificate_changed(err: Exception) -> bool:
    return "CERTIFICATE_VERIFY_FAILED" in str(err)


class UnifiClient:
    def __init__(self, settings: Settings, persist_pin: bool = False):
        self.s = settings
        self.persist_pin = persist_pin
        self.http = self._new_http()
        self.source: str | None = None   # "legacy-key", "legacy-login" of "integration"
        self._retry_rich_at = 0.0        # wanneer we vanaf de beperkte bron weer de rijkere proberen
        self._rich_fails = 0             # hoe vaak de uitgebreide API nu achter elkaar mislukte
        self._logged_in = False
        self._csrf: str | None = None
        self._site_id: str | None = None
        self.errors: dict[str, Exception] = {}   # laatste fout per bron (voor de setup-wizard)

    def _new_http(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=self.s.controller_url, verify=controller_verify(self.s),
                                 timeout=20, follow_redirects=True)

    async def prepare(self) -> None:
        """Eerste verbinding zonder CA-controle: eerst het certificaat vastleggen, dan pas de sleutel versturen."""
        if self.s.verify_tls or self.s.tls_pin or not self.s.controller_url.startswith("https://"):
            return
        self.s.tls_pin = await asyncio.to_thread(fetch_cert, self.s.controller_url)
        log.info("Certificaat van de controller vastgelegd: %s", cert_fingerprint(self.s.tls_pin))
        if self.persist_pin:
            stored = Settings.load(self.s.data_dir)
            stored.tls_pin = self.s.tls_pin
            stored.save()
        await self.http.aclose()
        self.http = self._new_http()

    async def close(self) -> None:
        await self.http.aclose()

    def _headers(self) -> dict:
        return {"X-API-KEY": self.s.api_key, "Accept": "application/json"} if self.s.api_key else {}

    async def _login(self) -> None:
        r = await self.http.post("/api/auth/login", json={
            "username": self.s.username, "password": self.s.password, "rememberMe": True})
        r.raise_for_status()
        self._logged_in = True
        self._csrf = r.headers.get("x-csrf-token")

    async def _legacy(self, path: str, use_key: bool) -> list[dict]:
        url = f"/proxy/network/api/s/{self.s.site}/{path}"
        r = await self.http.get(url, headers=self._headers() if use_key else {})
        if r.status_code == 401 and not use_key and self.s.username:
            await self._login()
            r = await self.http.get(url)
        r.raise_for_status()
        return r.json().get("data", [])

    async def _fetch_legacy(self, use_key: bool) -> dict:
        devices = await self._legacy("stat/device", use_key)
        clients = await self._legacy("stat/sta", use_key)
        health = await self._legacy("stat/health", use_key)
        return normalize_legacy(devices, clients, health)

    async def _fetch_integration(self) -> dict:
        h = self._headers()
        base = "/proxy/network/integration/v1"
        if not self._site_id:
            sites = (await self.http.get(f"{base}/sites", headers=h)).raise_for_status().json()["data"]
            site = next((x for x in sites if x.get("internalReference") == self.s.site), None)
            if site is None:
                raise RuntimeError(L(f"NoSiteContext: site '{self.s.site}' niet gevonden", f"NoSiteContext: site '{self.s.site}' not found"))
            self._site_id = site["id"]
        sb = f"{base}/sites/{self._site_id}"
        devices = (await self.http.get(f"{sb}/devices?limit=200", headers=h)).raise_for_status().json()["data"]
        stats = {}
        for d in devices:
            r = await self.http.get(f"{sb}/devices/{d['id']}/statistics/latest", headers=h)
            if r.status_code == 200:
                stats[d["id"]] = r.json()
        clients = (await self.http.get(f"{sb}/clients?limit=500", headers=h)).raise_for_status().json()["data"]
        return normalize_integration(devices, stats, clients)

    async def sites(self) -> list[dict] | None:
        """Beschikbare sites [{name, desc}] of None als dat niet op te vragen is."""
        try:
            if self.s.api_key:
                r = await self.http.get("/proxy/network/api/self/sites", headers=self._headers())
            else:
                await self._login()
                r = await self.http.get("/proxy/network/api/self/sites")
            if r.status_code == 200:
                return [{"name": x.get("name"), "desc": x.get("desc")} for x in r.json().get("data", [])]
        except Exception:  # noqa: BLE001
            pass
        return None

    def _write_headers(self) -> dict:
        return self._headers() if self.source == "legacy-key" else ({"x-csrf-token": self._csrf} if self._csrf else {})

    async def fetch_config_raw(self) -> dict | None:
        """Ruwe instellingen (alleen lezen): wifi, algemene instellingen, port forwards, netwerken, firewall.
        None = niet beschikbaar. Wachtwoorden zitten erin; die gaan alleen gehasht het wijzigingslog in."""
        if self.source not in ("legacy-key", "legacy-login"):
            return None
        use_key = self.source == "legacy-key"
        raw = {"wlans": await self._legacy("rest/wlanconf", use_key),
               "settings": await self._legacy("rest/setting", use_key),
               "forwards": await self._legacy("stat/portforward", use_key)}   # statisch én actieve UPnP-mappings
        try:
            raw["networks"] = await self._legacy("rest/networkconf", use_key)
        except Exception:  # noqa: BLE001 – optioneel
            raw["networks"] = None
        raw["firewall"] = raw["zones"] = None
        try:   # zone-gebaseerde firewall (Network 9+), anders de oude regels
            v2h = self._headers() if use_key else {}
            r = await self.http.get(f"/proxy/network/v2/api/site/{self.s.site}/firewall-policies", headers=v2h)
            if r.status_code == 200 and isinstance(r.json(), list):
                raw["firewall"] = r.json()
                z = await self.http.get(f"/proxy/network/v2/api/site/{self.s.site}/firewall/zone", headers=v2h)
                if z.status_code == 200 and isinstance(z.json(), list):
                    raw["zones"] = z.json()
            else:
                raw["firewall"] = await self._legacy("rest/firewallrule", use_key)
        except Exception:  # noqa: BLE001 – optioneel
            pass
        return raw

    async def fetch_config(self) -> dict | None:
        """Wifi-instellingen, UPnP, port forwards en VPN-servers (alleen lezen). None = niet beschikbaar."""
        raw = await self.fetch_config_raw()
        return config_from_raw(raw) if raw is not None else None

    async def sysinfo(self) -> dict:
        if self.source not in ("legacy-key", "legacy-login"):
            return {}
        rows = await self._legacy("stat/sysinfo", self.source == "legacy-key")
        si = rows[0] if rows else {}
        hardware = None
        try:     # UniFi OS Server heeft geen firmware in de apparatenlijst; alleen het type is uit te lezen, niet de versie
            r = await self.http.get("/api/system", headers=self._headers() if self.source == "legacy-key" else {})
            hardware = ((r.json().get("hardware") or {}).get("shortname") or None) if r.status_code == 200 else None
        except (httpx.HTTPError, ValueError, AttributeError):
            pass
        return {"network_version": si.get("version"), "build": si.get("build"), "timezone": si.get("timezone"), "hardware": hardware}

    # ----------------------------------------------------------- internet
    def _legacy_only(self) -> bool:
        if self.source not in ("legacy-key", "legacy-login"):
            raise RuntimeError(L("Alleen beschikbaar via de uitgebreide API (API-key of lokaal account)",
                                 "Only available via the extended API (API key or local account)"))
        return self.source == "legacy-key"

    async def gateway(self, mac: str) -> dict:
        """Ruwe gegevens van alleen de gateway: snel genoeg om elke paar seconden op te vragen."""
        rows = await self._legacy(f"stat/device/{mac}", self._legacy_only())
        return rows[0] if rows else {}

    async def speedtest_start(self, mac: str) -> None:
        self._legacy_only()
        r = await self.http.post(f"/proxy/network/api/s/{self.s.site}/cmd/devmgr", headers=self._write_headers(),
                                 json={"cmd": "speedtest", "mac": mac.lower()})
        body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200 or (body.get("meta") or {}).get("rc") not in (None, "ok"):
            raise RuntimeError((body.get("meta") or {}).get("msg") or f"HTTP {r.status_code}")

    async def speedtests(self, since_s: int, until_s: int) -> list[dict]:
        self._legacy_only()
        r = await self.http.post(f"/proxy/network/api/s/{self.s.site}/stat/report/archive.speedtest",
                                 headers=self._write_headers(),
                                 json={"attrs": ["xput_download", "xput_upload", "latency", "time", "rundate", "server"],
                                       "start": since_s * 1000, "end": until_s * 1000})
        r.raise_for_status()
        rows = normalize_speedtests(r.json().get("data", []))
        if rows:
            return rows
        r = await self.http.get(f"/proxy/network/v2/api/site/{self.s.site}/speedtest",     # Network 11
                                params={"start": since_s * 1000, "end": until_s * 1000}, headers=self._write_headers())
        return normalize_speedtests_v2(r.json().get("data", [])) if r.status_code == 200 else []

    async def usage(self, period: str, since_s: int, until_s: int, have: set[int] | None = None) -> list[dict]:
        """Internetverbruik per dag of maand (stat/report/daily.site, monthly.site), alle WAN-poorten samen. 'have' = de
        periodes die Sonar al bewaart; op Network 11 worden ontbrekende dagen daarmee aangevuld."""
        self._legacy_only()
        report = {"day": "daily", "month": "monthly"}[period]
        r = await self.http.post(f"/proxy/network/api/s/{self.s.site}/stat/report/{report}.site",
                                 headers=self._write_headers(),
                                 json={"attrs": ["wan-rx_bytes", "wan-tx_bytes", "wan2-rx_bytes", "wan2-tx_bytes", "time"],
                                       "start": since_s * 1000, "end": until_s * 1000})
        r.raise_for_status()
        rows = normalize_usage(r.json().get("data", []))
        return rows or await self._usage_v2(period, since_s, until_s, have)

    async def _usage_v2(self, period: str, since_s: int, until_s: int, have: set[int] | None = None) -> list[dict]:
        """Network 11 vult stat/report niet meer (de statistieken staan sinds de overstap naar PostgreSQL ergens
        anders). Dan het WAN-totaal per dag uit het nieuwe dashboard. Maanden haalt Sonar daar niet op: over een lang
        venster telt UniFi uren van vóór het venster mee; de database telt de dagen zelf op tot een maand."""
        if period != "day":
            return []
        out = []
        for a, b, fill in _v2_windows(period, since_s, until_s, have):
            r = await self.http.get(f"/proxy/network/v2/api/site/{self.s.site}/aggregated-dashboard",
                                    params={"widgets": "wan_activity", "start": a * 1000, "end": b * 1000}, headers=self._write_headers())
            if r.status_code != 200:
                break
            tot = normalize_wan_activity(r.json())
            if tot:
                out.append({"ts": a, **tot})
            elif fill:
                break      # verder terug heeft UniFi niets (van vóór de installatie of de overstap)
        return sorted(out, key=lambda x: x["ts"])

    # ----------------------------------------------------------- inzichten (alleen lezen)
    async def insights(self, now: int) -> dict | None:
        """Internetstoringen (90 dagen), verbindingspogingen per band, UniFi-anomalieën en wifi in de buurt.
        None = niet beschikbaar met deze bron. Elk onderdeel mag apart mislukken."""
        if self.source not in ("legacy-key", "legacy-login"):
            return None
        h, out = self._write_headers(), {}
        r = await self.http.get(f"/proxy/network/v2/api/site/{self.s.site}/aggregated-dashboard?historySeconds={90 * 86400}",
                                headers=h)
        if r.status_code == 200:
            agg = r.json()
            out["wan_history"] = normalize_wan_history(agg)
            r24 = await self.http.get(f"/proxy/network/v2/api/site/{self.s.site}/aggregated-dashboard?historySeconds=86400",
                                      headers=h)
            out["wifi_connectivity"] = normalize_wifi_connectivity(r24.json() if r24.status_code == 200 else {})
        for key, path, norm in (("anomalies", "stat/anomalies", normalize_anomalies),
                                ("neighbors", "stat/rogueap", normalize_neighbors)):
            try:
                out[key] = norm(await self._legacy(path, self.source == "legacy-key"))
            except Exception as e:  # noqa: BLE001 – optioneel
                log.info("%s: %s", path, e)
        return out

    async def client_usage(self, period: str, since_s: int, until_s: int, have: set[int] | None = None) -> list[dict]:
        """Verkeer per apparaat per uur of per dag. 'have': zie usage()."""
        self._legacy_only()
        report = {"hour": "hourly", "day": "daily"}[period]
        r = await self.http.post(f"/proxy/network/api/s/{self.s.site}/stat/report/{report}.user",
                                 headers=self._write_headers(),
                                 json={"attrs": ["rx_bytes", "tx_bytes", "time", "user"], "start": since_s * 1000, "end": until_s * 1000})
        r.raise_for_status()
        rows = normalize_client_usage(r.json().get("data", []))
        return rows or await self._client_usage_v2(period, since_s, until_s, have)

    async def _client_usage_v2(self, period: str, since_s: int, until_s: int, have: set[int] | None = None) -> list[dict]:
        """Network 11: verkeer per apparaat uit v2 traffic, per venster (de lopende en vorige uren of dagen, plus wat
        Sonar mist)."""
        out: list[dict] = []
        for a, b, fill in _v2_windows(period, since_s, until_s, have):
            r = await self.http.get(f"/proxy/network/v2/api/site/{self.s.site}/traffic",
                                    params={"start": a * 1000, "end": b * 1000, "includeUnidentified": "true"}, headers=self._write_headers())
            if r.status_code != 200:
                break
            rows = normalize_traffic(r.json(), a)
            if not rows and fill:
                break
            out += rows
        return out

    # ------------------------------------------------------------------ backups
    def _legacy_get_headers(self) -> dict:
        return self._headers() if self.source == "legacy-key" else {}

    async def backups_list(self) -> list[dict] | None:
        """De backups die op de controller staan. None = niet beschikbaar via deze bron."""
        if self.source not in ("legacy-key", "legacy-login"):
            return None
        r = await self.http.post(f"/proxy/network/api/s/{self.s.site}/cmd/backup", headers=self._write_headers(), json={"cmd": "list-backups"})
        r.raise_for_status()
        return r.json().get("data", [])

    async def backup_download(self, path: str) -> bytes:
        r = await self.http.get(f"/proxy/network{path}", headers=self._legacy_get_headers())
        r.raise_for_status()
        return r.content

    async def backup_create(self) -> bytes:
        """Laat de controller nu een backup maken (alleen instellingen, geen statistieken) en haal die op."""
        r = await self.http.post(f"/proxy/network/api/s/{self.s.site}/cmd/backup", headers=self._write_headers(), json={"cmd": "backup", "days": 0}, timeout=120)
        r.raise_for_status()
        url = (r.json().get("data") or [{}])[0].get("url")
        if not url:
            raise RuntimeError(L("De controller gaf geen backup terug.", "The controller did not return a backup."))
        return await self.backup_download(url)

    async def client_dpi(self) -> list[dict]:
        self._legacy_only()
        r = await self.http.post(f"/proxy/network/api/s/{self.s.site}/stat/stadpi", headers=self._write_headers(),
                                 json={"type": "by_cat"})
        r.raise_for_status()
        rows = normalize_dpi(r.json().get("data", []))
        if rows:
            return rows
        now = int(time.time())     # Network 11: stat/stadpi blijft leeg; de categorieën staan per app in v2 traffic
        r = await self.http.get(f"/proxy/network/v2/api/site/{self.s.site}/traffic",
                                params={"start": (now - 30 * 86400) * 1000, "end": now * 1000, "includeUnidentified": "true"},
                                headers=self._write_headers())
        return dpi_from_traffic(r.json()) if r.status_code == 200 else []

    async def fetch_ips(self, since_ms: int, until_ms: int) -> list[dict] | None:
        """Door de IPS geblokkeerde flows. None = niet beschikbaar met deze bron."""
        if self.source not in ("legacy-key", "legacy-login"):
            return None
        headers = self._write_headers()
        out: list[dict] = []
        for page in range(20):
            r = await self.http.post(
                f"/proxy/network/v2/api/site/{self.s.site}/traffic-flows", headers=headers,
                json={"timestampFrom": since_ms, "timestampTo": until_ms, "pageNumber": page,
                      "pageSize": 200, "policy_type": ["INTRUSION_PREVENTION"]})
            if r.status_code != 200:
                log.warning("IPS-flows ophalen mislukt: %s %s", r.status_code, r.text[:200])
                return out or None
            body = r.json()
            out += [normalize_ips(f) for f in body.get("data", [])]
            if page + 1 >= body.get("total_page_count", 1):
                break
        return out

    async def fetch_flows(self, since_ms: int, until_ms: int, max_pages: int = 40) -> list[dict] | None:
        """Alle verbindingen (toegestaan en geblokkeerd) uit het verkeerslogboek. None = niet beschikbaar."""
        if self.source not in ("legacy-key", "legacy-login"):
            return None
        headers = self._write_headers()
        out: list[dict] = []
        for page in range(max_pages):
            r = await self.http.post(
                f"/proxy/network/v2/api/site/{self.s.site}/traffic-flows", headers=headers,
                json={"timestampFrom": since_ms, "timestampTo": until_ms, "pageNumber": page, "pageSize": 200})
            if r.status_code != 200:
                log.warning("Verbindingen ophalen mislukt: %s %s", r.status_code, r.text[:200])
                return out or None
            body = r.json()
            out += [normalize_flow(f) for f in body.get("data", []) if not f.get("ips")]
            if page + 1 >= body.get("total_page_count", 1):
                break
        return out

    async def reconnect(self, mac: str) -> None:
        """Laat een wifi-client opnieuw verbinden (UniFi 'kick-sta'); hij kiest dan zelf opnieuw een AP."""
        if self.source not in ("legacy-key", "legacy-login"):
            raise RuntimeError(L("Opnieuw verbinden kan alleen via de uitgebreide API", "Reconnecting only works via the extended API"))
        headers = self._write_headers()
        r = await self.http.post(f"/proxy/network/api/s/{self.s.site}/cmd/stamgr", headers=headers,
                                 json={"cmd": "kick-sta", "mac": mac.lower()})
        body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200 or (body.get("meta") or {}).get("rc") not in (None, "ok"):
            raise RuntimeError((body.get("meta") or {}).get("msg") or f"HTTP {r.status_code}")

    async def rename(self, mac: str, name: str) -> None:
        """De naam (alias) van een apparaat in UniFi zetten: eerst het id van de bekende client opzoeken."""
        if self.source not in ("legacy-key", "legacy-login"):
            raise RuntimeError(L("Een naam geven kan alleen via de uitgebreide API", "Naming only works via the extended API"))
        headers = self._write_headers()
        base = f"/proxy/network/api/s/{self.s.site}"
        r = await self.http.get(f"{base}/stat/user/{mac.lower()}", headers=headers)
        rows = r.json().get("data", []) if r.status_code == 200 else []
        if not rows or not rows[0].get("_id"):
            raise RuntimeError(L("UniFi kent dit apparaat niet", "UniFi doesn't know this device"))
        r = await self.http.put(f"{base}/rest/user/{rows[0]['_id']}", headers=headers, json={"name": name})
        body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200 or (body.get("meta") or {}).get("rc") not in (None, "ok"):
            raise RuntimeError((body.get("meta") or {}).get("msg") or f"HTTP {r.status_code}")

    async def block(self, mac: str, blocked: bool) -> None:
        """Apparaat blokkeren of weer toelaten (UniFi 'block-sta'/'unblock-sta'): geblokkeerd kan het niet
        verbinden met wifi of het netwerk. Sonar gebruikt dit voor 'internet pauzeren'."""
        if self.source not in ("legacy-key", "legacy-login"):
            raise RuntimeError(L("Pauzeren kan alleen via de uitgebreide API", "Pausing only works via the extended API"))
        r = await self.http.post(f"/proxy/network/api/s/{self.s.site}/cmd/stamgr", headers=self._write_headers(),
                                 json={"cmd": "block-sta" if blocked else "unblock-sta", "mac": mac.lower()})
        body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200 or (body.get("meta") or {}).get("rc") not in (None, "ok"):
            raise RuntimeError((body.get("meta") or {}).get("msg") or f"HTTP {r.status_code}")

    async def _device_raw(self, mac: str) -> dict:
        r = await self.http.get(f"/proxy/network/api/s/{self.s.site}/stat/device/{mac.lower()}", headers=self._write_headers())
        rows = r.json().get("data", []) if r.status_code == 200 else []
        if not rows or not rows[0].get("_id"):
            raise RuntimeError(L("UniFi kent deze AP niet", "UniFi doesn't know this AP"))
        return rows[0]

    async def set_radios(self, mac: str, changes: dict[str, dict]) -> dict[str, dict]:
        """Kanaal en breedte van een AP zetten: {band: {"channel": .., "ht": ..}}, ook "auto". Geeft de vorige
        instellingen terug, zodat Sonar ze kan terugzetten. UniFi start daarna de radio's van deze AP opnieuw."""
        if self.source not in ("legacy-key", "legacy-login"):
            raise RuntimeError(L("Kanalen instellen kan alleen via de uitgebreide API", "Setting channels only works via the extended API"))
        d = await self._device_raw(mac)
        table = [dict(r) for r in d.get("radio_table") or []]
        before: dict[str, dict] = {}
        for r in table:
            band = BAND.get(r.get("radio"))
            if band in changes and band not in before:
                before[band] = {"channel": r.get("channel"), "ht": r.get("ht")}
                r["channel"] = _same_type(r.get("channel"), changes[band]["channel"])
                r["ht"] = _same_type(r.get("ht"), changes[band]["ht"])
        if set(changes) - set(before):
            raise RuntimeError(L("Deze AP heeft die band niet", "This AP doesn't have that band"))
        r = await self.http.put(f"/proxy/network/api/s/{self.s.site}/rest/device/{d['_id']}", headers=self._write_headers(),
                                json={"radio_table": table})
        body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200 or (body.get("meta") or {}).get("rc") not in (None, "ok"):
            raise RuntimeError((body.get("meta") or {}).get("msg") or f"HTTP {r.status_code}")
        return before

    async def allowed_channels(self) -> dict | None:
        """Welke kanalen UniFi toestaat (land en regelgeving), per band en breedte. None = niet beschikbaar."""
        if self.source not in ("legacy-key", "legacy-login"):
            return None
        rows = await self._legacy("stat/current-channel", self.source == "legacy-key")
        return normalize_allowed(rows[0]) if rows else None

    async def radio_state(self, mac: str) -> dict:
        """Staat de AP weer online, en op welk kanaal zenden de radio's echt?"""
        d = await self._device_raw(mac)
        return {"state": DEVICE_STATE.get(d.get("state"), "unknown"),
                "channels": {BAND.get(r.get("radio"), "?"): _num(r.get("channel")) for r in d.get("radio_table_stats") or []},
                "widths": {BAND.get(r.get("radio"), "?"): _num(r.get("ht")) for r in d.get("radio_table") or []}}

    async def fetch(self) -> dict:
        """Kies automatisch de rijkste bron die werkt en onthoud die. Staan we op de beperkte officiële API, dan
        proberen we elke 5 minuten weer de rijkere bronnen: één hapering mag ons daar niet blijvend laten staan."""
        await self.prepare()
        rich = ("legacy-key", "legacy-login")
        order = [self.source] if self.source else []
        order += [s for s in (*rich, "integration") if s not in order]
        retrying = self.source == "integration" and time.monotonic() >= self._retry_rich_at
        if retrying:
            order = [*rich, "integration"]
            self._retry_rich_at = time.monotonic() + RICH_RETRY_SECONDS
        last_err: Exception | None = None
        tried: list[Exception] = []
        was_rich = self.source in rich
        for src in order:
            if src == "legacy-key" and not self.s.api_key:
                continue
            if src == "legacy-login" and not self.s.username:
                continue
            if src == "integration" and not self.s.api_key:
                continue
            if src == "integration" and was_rich and self._rich_fails + 1 < RICH_FAILS_BEFORE_FALLBACK:
                # Eén hapering van de uitgebreide API is geen reden om vijf minuten op de beperkte te draaien (zonder
                # signaal, kanalen en bezetting): deze ronde overslaan en de volgende opnieuw proberen.
                continue
            try:
                data = await (self._fetch_integration() if src == "integration"
                              else self._fetch_legacy(use_key=src == "legacy-key"))
                if src != self.source:
                    log.info("UniFi-bron: %s", src)
                    if src == "integration":
                        self._retry_rich_at = time.monotonic() + RICH_RETRY_SECONDS
                if src in rich:
                    self._rich_fails = 0
                self.source = src
                data["source"] = src
                return data
            except Exception as e:  # noqa: BLE001 – volgende bron proberen
                log.log(logging.INFO if retrying and src in rich else logging.WARNING, "Bron %s mislukt: %s", src,
                        str(e) or type(e).__name__)
                self.errors[src] = e
                last_err = e
                tried.append(e)
        if was_rich:
            self._rich_fails += 1
        if last_err and certificate_changed(last_err) and not self.s.verify_tls:
            raise RuntimeError(L("Het certificaat van de controller is veranderd. Controleer en bevestig het onder Instellingen → Toegang.",
                                 "The controller's certificate has changed. Check and confirm it under Settings → Access."))
        bugs = [e for e in tried if not controller_side(e)]
        if bugs:     # het antwoord kwam binnen, maar Sonar struikelde erover: dat is geen storing van de controller
            raise RuntimeError(L(f"Sonar kon het antwoord van de controller niet verwerken ({type(bugs[-1]).__name__}: {bugs[-1]})",
                                 f"Sonar couldn't process the controller's answer ({type(bugs[-1]).__name__}: {bugs[-1]})")) from bugs[-1]
        raise ControllerError(explain_errors(tried))
