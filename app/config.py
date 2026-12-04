"""Instellingen.

Volgorde (laatste wint): standaardwaarden → omgevingsvariabelen (.env) → <DATA_DIR>/config.json.
config.json wordt door de setup-wizard geschreven en is alleen leesbaar voor de service.
"""
from __future__ import annotations

import json
import re
import os
from dataclasses import dataclass, field
from pathlib import Path

CONFIG_KEYS = ("mode", "controller_url", "site", "api_key", "username", "password", "verify_tls",
               "allowed_hosts", "notify", "home_country", "mqtt", "language", "advisories", "auth", "backup_daily",
               "backup_keys", "tls_pin", "vulnscan", "adguard", "sites")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


@dataclass
class Thresholds:
    """Drempels voor de issue-detectie. Alles is via env te overschrijven (TH_<NAAM>)."""

    # Afgestemd op een echt thuisnetwerk: mediaan retries 2.4 GHz ≈4%, 5 GHz ≈15%;
    # UniFi-satisfaction ligt normaal ≥92.
    client_signal_warn_24: float = -75.0  # dBm, 2.4 GHz (IoT werkt hier nog prima)
    client_signal_crit_24: float = -82.0
    client_signal_warn: float = -74.0     # dBm, 5/6 GHz
    client_signal_crit: float = -80.0
    client_retry_warn: float = 25.0       # % van verzonden pakketten
    client_retry_crit: float = 40.0
    client_satisfaction_warn: float = 80.0
    client_satisfaction_crit: float = 60.0
    client_roams_per_hour: float = 12.0
    client_low_rate_mbps: float = 24.0    # lage linksnelheid bij goed signaal
    radio_cu_warn: float = 60.0           # % kanaalbezetting
    radio_cu_crit: float = 80.0
    radio_interference_warn: float = 35.0  # % bezetting door anderen
    radio_retry_warn: float = 20.0
    radio_retry_min_clients: float = 3.0   # retries op een (bijna) lege radio zijn ruis
    port_errors_per_hour: float = 50.0
    port_flaps_per_hour: float = 3.0
    poe_budget_warn: float = 85.0          # % van budget
    device_cpu_warn: float = 85.0
    device_mem_warn: float = 90.0
    device_temp_warn: float = 75.0         # °C
    wan_latency_warn: float = 50.0         # ms
    wan_latency_crit: float = 150.0
    wan_drops_warn: float = 1.0            # % pakketverlies

    @classmethod
    def from_env(cls) -> "Thresholds":
        t = cls()
        for name in t.__dataclass_fields__:
            setattr(t, name, _float(f"TH_{name.upper()}", getattr(t, name)))
        return t


@dataclass
class Settings:
    mode: str = ""                     # "live", "mock" (demodata) of "" (nog niet ingesteld)
    controller_url: str = ""           # bv. https://192.168.1.10 (UniFi OS)
    site: str = "default"
    api_key: str = ""
    username: str = ""
    password: str = ""
    verify_tls: bool = False
    tls_pin: str = ""            # zonder verify_tls: het certificaat van de controller, vastgelegd bij de eerste verbinding
    poll_seconds: int = 60
    retention_days: int = 14
    db_path: str = ""                  # leeg = automatisch in data_dir (los bestand voor demodata)
    data_dir: str = "data"
    mock_seed_hours: int = 6
    home_country: str = "NL"   # waar de bogen op de wereldkaart vertrekken
    language: str = ""         # "nl" of "en"; leeg = nog niet gekozen (dan volgt de app de browser)
    backup_daily: bool = False # elke dag een verse UniFi-backup laten maken (anders alleen de automatische kopiëren)
    advisories: bool = True    # beveiligingsadviezen van Ubiquiti ophalen (openbare feed, er gaat niets mee)
    allowed_hosts: list = field(default_factory=list)   # extra hostnamen (instellingenpagina); env ALLOWED_HOSTS telt ook
    mqtt: dict = field(default_factory=dict)            # Home Assistant via MQTT, zie ha_mqtt.py
    notify: dict = field(default_factory=dict)          # meldingen naar buiten, zie notify.py
    auth: dict = field(default_factory=dict)            # optionele inlog (hash en geheim), zie auth.py
    vulnscan: dict = field(default_factory=dict)        # outside (Shodan) en nightly (poortcheck 's nachts); beide uit tot je ze aanzet
    adguard: dict = field(default_factory=dict)         # AdGuard Home: instances, personal, watch; zie adguard.py
    backup_keys: dict = field(default_factory=dict)   # openbare sleutel en de ingepakte privésleutel
    sites: list = field(default_factory=list)         # extra sites op dezelfde controller: [{"name": .., "label": ..}]
    thresholds: Thresholds = field(default_factory=Thresholds)

    # Eén site, tenzij er extra sites zijn ingesteld: dan krijgt elke site een eigen SiteSettings (zie onderaan).
    primary = True       # de site waar Sonar zelf in staat (de 'site' hierboven)
    site_label = ""      # naam van de site voor in meldingen; leeg zolang er maar één site is

    @property
    def configured(self) -> bool:
        return self.mode == "mock" or (self.mode == "live" and bool(self.controller_url)
                                       and bool(self.api_key or (self.username and self.password)))

    @property
    def database(self) -> str:
        if self.db_path:
            return self.db_path
        return str(Path(self.data_dir) / ("demo.db" if self.mode == "mock" else "unifi.db"))

    @property
    def config_file(self) -> Path:
        return Path(self.data_dir) / "config.json"

    @classmethod
    def load(cls, data_dir: str | None = None) -> "Settings":
        s = cls.from_env()
        if data_dir:
            s.data_dir = data_dir
        if s.config_file.exists():
            try:
                stored = json.loads(s.config_file.read_text())
            except (OSError, ValueError):
                stored = {}
            for k in CONFIG_KEYS:
                if k in stored:
                    setattr(s, k, stored[k])
        return s

    def save(self) -> None:
        """Schrijf de verbindingsgegevens weg; alleen leesbaar voor de eigenaar (de service)."""
        Path(self.data_dir).mkdir(parents=True, exist_ok=True)
        tmp = self.config_file.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({k: getattr(self, k) for k in CONFIG_KEYS}, f, indent=2)
        os.replace(tmp, self.config_file)

    @classmethod
    def from_env(cls) -> "Settings":
        mode = _env("UNIFI_MODE").lower()
        if not mode and _env("UNIFI_URL") and (_env("UNIFI_API_KEY") or _env("UNIFI_USERNAME")):
            mode = "live"   # oude .env-installaties zonder UNIFI_MODE
        return cls(
            mode=mode,
            controller_url=_env("UNIFI_URL").rstrip("/"),
            site=_env("UNIFI_SITE", "default"),
            api_key=_env("UNIFI_API_KEY"),
            username=_env("UNIFI_USERNAME"),
            password=_env("UNIFI_PASSWORD"),
            verify_tls=_env("UNIFI_VERIFY_TLS", "false").lower() in ("1", "true", "yes"),
            poll_seconds=max(15, int(_float("POLL_SECONDS", 60))),
            retention_days=max(1, int(_float("RETENTION_DAYS", 14))),
            db_path=_env("DB_PATH"),
            data_dir=_env("DATA_DIR", "data"),
            mock_seed_hours=int(_float("MOCK_SEED_HOURS", 6)),
            language=_env("LANGUAGE").lower()[:2],
            thresholds=Thresholds.from_env(),
        )


def site_slug(name: str) -> str:
    """Sitenaam als veilig stukje bestandsnaam (UniFi gebruikt korte codes als 'default' of 'x7k2m9ab')."""
    return re.sub(r"[^a-z0-9_-]", "_", (name or "").lower())[:40] or "site"


class SiteSettings:
    """De instellingen zoals één site ze ziet. Alles komt uit de gedeelde Settings (drempels, meldingen, taal), behalve
    de site zelf en zijn database. Wat alleen kan op het netwerk waar Sonar zelf in staat (DNS-filter, poortcheck,
    Home Assistant, backups van de controller) staat voor de andere sites uit."""

    _OWN = ("_base", "site", "primary", "site_label")
    _LOCAL_ONLY = {"adguard": dict, "vulnscan": dict, "mqtt": dict, "backup_daily": bool}

    def __init__(self, base: Settings, name: str, label: str = "", primary: bool = True) -> None:
        object.__setattr__(self, "_base", base)
        object.__setattr__(self, "site", name)
        object.__setattr__(self, "primary", primary)
        object.__setattr__(self, "site_label", label)

    def __getattr__(self, key):
        if key in self._LOCAL_ONLY and not self.primary:
            return self._LOCAL_ONLY[key]()
        return getattr(self._base, key)

    def __setattr__(self, key, value) -> None:
        if key in self._OWN:
            object.__setattr__(self, key, value)
        else:
            setattr(self._base, key, value)

    @property
    def database(self) -> str:
        base = self._base.database
        if self.primary:
            return base
        p = Path(base)
        return str(p.with_name(f"{p.stem}-{site_slug(self.site)}{p.suffix}"))

    @property
    def mock_seed_hours(self) -> int:
        return self._base.mock_seed_hours if self.primary else min(1, self._base.mock_seed_hours)
