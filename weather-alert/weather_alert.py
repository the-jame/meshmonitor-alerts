#!/usr/bin/env python3
"""
Poll the National Weather Service for severe weather alerts and announce them
through the MeshMonitor REST API v1.

Default scope: Red Flag Warnings, Severe Thunderstorm Warnings, Flash Flood
Warnings/Emergencies, severity Severe or Extreme, inside the San Diego -> Fresno
box. Zone-based alerts (Red Flag) are located by fetching NWS zone geometry.

One-shot modes:

    python3 weather_alert.py            # run forever (poll every POLL_SECONDS)
    python3 weather_alert.py --once     # one poll, then exit
    python3 weather_alert.py --seed     # record current alerts without sending
    python3 weather_alert.py --test     # send a single test message, then exit
    python3 weather_alert.py --test-weather # send a real archived alert as a demo

Required env:
    MESHMONITOR_API_TOKEN   MeshMonitor API token (mm_v1_...)

Optional env (defaults shown):
    MESHMONITOR_URL=http://meshmonitor:3001
    MESHMONITOR_SOURCE_ID=default
    MESHTASTIC_CHANNEL=0
    POLL_SECONDS=300
    ALERT_ON_START=false
    MIN_SEVERITY=Severe
    EVENTS=Red Flag Warning,Severe Thunderstorm Warning,Tornado Warning,Flash Flood Warning,Flash Flood Emergency
    COOLDOWN_MINUTES=60               # suppress repeat alerts for the same event+zone
    MAX_PER_HOUR=6                    # hard cap on messages per rolling hour (0 = unlimited)
    MIN_LATITUDE=32.5
    MAX_LATITUDE=36.0
    MIN_LONGITUDE=-124.5
    MAX_LONGITUDE=-114.0
    EXCLUDE_AREAS=                    # e.g. Santa Cruz — drop alerts whose areaDesc matches
    AREA_TERMS=San Diego,Orange,Los Angeles,...   # fallback for geometry-less alerts
    USER_AGENT=meshmonitor-weather-alert/1.0
    STATE_FILE=/data/state.json
    DRY_RUN=false
    MAX_MESSAGE_BYTES=190
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

NWS_API = "https://api.weather.gov"
SEVERITY_RANK = {"extreme": 4, "severe": 3, "moderate": 2, "minor": 1, "unknown": 0}
DEFAULT_EVENTS = (
    "Red Flag Warning,Severe Thunderstorm Warning,Tornado Warning,"
    "Flash Flood Warning,Flash Flood Emergency"
)
DEFAULT_AREA_TERMS = (
    "San Diego,Orange,Los Angeles,Riverside,San Bernardino,Ventura,"
    "Santa Barbara,Kern,San Luis Obispo,Fresno,Santa Clarita,Santa Monica,"
    "San Gabriel,Antelope Valley,Cuyama,Tehachapi,Santa Ynez,San Fernando,"
    "Santa Susana,Malibu,Santa Ana"
)


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    print(f"[{stamp}] {message}", flush=True)


class Config:
    def __init__(self) -> None:
        self.base_url = os.environ.get("MESHMONITOR_URL", "http://meshmonitor:3001").rstrip("/")
        self.source_id = os.environ.get("MESHMONITOR_SOURCE_ID", "default").strip() or "default"
        self.token = os.environ.get("MESHMONITOR_API_TOKEN", "").strip()
        raw_channels = os.environ.get("MESHTASTIC_CHANNEL", "0")
        self.channels = list(dict.fromkeys(
            int(tok)
            for tok in raw_channels.replace(";", ",").replace(" ", ",").split(",")
            if tok.strip().isdigit()
        )) or [0]
        self.channel = self.channels[0]  # first channel, for logs/back-compat
        raw_test = os.environ.get("TEST_CHANNEL", "1")
        self.test_channels = list(dict.fromkeys(
            int(tok)
            for tok in raw_test.replace(";", ",").replace(" ", ",").split(",")
            if tok.strip().isdigit()
        )) or [1]
        self.send_gap = max(0, env_int("SEND_GAP_SECONDS", 15))
        self.poll_seconds = max(60, env_int("POLL_SECONDS", 300))
        self.alert_on_start = env_bool("ALERT_ON_START", False)
        self.min_severity = os.environ.get("MIN_SEVERITY", "Severe").strip().lower()
        self.events = {
            e.strip().lower()
            for e in os.environ.get("EVENTS", DEFAULT_EVENTS).split(",")
            if e.strip()
        }
        self.cooldown_minutes = max(0, env_int("COOLDOWN_MINUTES", 60))
        self.max_per_hour = max(0, env_int("MAX_PER_HOUR", 6))
        self.min_lat = env_float("MIN_LATITUDE", 32.5)
        self.max_lat = env_float("MAX_LATITUDE", 36.0)
        self.min_lon = env_float("MIN_LONGITUDE", -124.5)
        self.max_lon = env_float("MAX_LONGITUDE", -114.0)
        self.exclude_areas = [
            t.strip().lower()
            for t in os.environ.get("EXCLUDE_AREAS", "").split(",")
            if t.strip()
        ]
        self.area_terms = [
            t.strip().lower()
            for t in os.environ.get("AREA_TERMS", DEFAULT_AREA_TERMS).split(",")
            if t.strip()
        ]
        self.user_agent = os.environ.get(
            "USER_AGENT", "meshmonitor-weather-alert/1.0"
        ).strip()
        self.state_file = os.environ.get("STATE_FILE", "/data/state.json")
        self.dry_run = env_bool("DRY_RUN", False)
        self.max_message_bytes = max(60, env_int("MAX_MESSAGE_BYTES", 190))


# --------------------------------------------------------------------------- #
# State                                                                       #
# --------------------------------------------------------------------------- #

def load_state(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
            if isinstance(data, dict):
                data.setdefault("seen", {})
                data.setdefault("cooldowns", {})
                data.setdefault("sent_times", [])
                return data
    except FileNotFoundError:
        pass
    except (OSError, json.JSONDecodeError) as exc:
        log(f"state: could not read {path} ({exc}); starting fresh")
    return {"seen": {}, "cooldowns": {}, "sent_times": [], "last_poll": None}


def save_state(path: str, state: dict) -> None:
    now = time.time()
    cutoff = now - 7 * 24 * 3600
    seen = state.get("seen", {})
    state["seen"] = {
        key: meta for key, meta in seen.items()
        if isinstance(meta, dict) and meta.get("t", 0) >= cutoff
    }
    if len(state["seen"]) > 2000:
        newest = sorted(state["seen"].items(), key=lambda item: item[1].get("t", 0), reverse=True)
        state["seen"] = dict(newest[:2000])

    cooldowns = state.get("cooldowns", {})
    state["cooldowns"] = {
        key: ts for key, ts in cooldowns.items()
        if isinstance(ts, (int, float)) and ts >= cutoff
    }
    state["sent_times"] = [
        ts for ts in state.get("sent_times", [])
        if isinstance(ts, (int, float)) and ts >= now - 3600
    ]

    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(state, handle, separators=(",", ":"))
    os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# NWS                                                                         #
# --------------------------------------------------------------------------- #

def _nws_get(cfg: Config, url: str) -> dict:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": cfg.user_agent, "Accept": "application/geo+json"},
    )
    with urllib.request.urlopen(request, timeout=45) as response:
        return json.load(response)


def fetch_active(cfg: Config) -> list[dict]:
    payload = _nws_get(cfg, f"{NWS_API}/alerts/active?area=CA")
    features = payload.get("features", [])
    return features if isinstance(features, list) else []


def fetch_archive(cfg: Config, days: int) -> list[dict]:
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    params = {
        "area": "CA",
        "severity": "Severe,Extreme",
        "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "end": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    payload = _nws_get(cfg, f"{NWS_API}/alerts?{urllib.parse.urlencode(params)}")
    features = payload.get("features", [])
    return features if isinstance(features, list) else []


# --------------------------------------------------------------------------- #
# Geography                                                                   #
# --------------------------------------------------------------------------- #

_ZONE_GEOMETRY_CACHE: dict[str, dict | None] = {}


def get_zone_geometry(cfg: Config, url: str) -> dict | None:
    if url in _ZONE_GEOMETRY_CACHE:
        return _ZONE_GEOMETRY_CACHE[url]
    geometry = None
    try:
        payload = _nws_get(cfg, url)
        geometry = payload.get("geometry")
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        log(f"zone lookup failed for {url}: {exc}")
    if len(_ZONE_GEOMETRY_CACHE) > 500:
        _ZONE_GEOMETRY_CACHE.clear()
    _ZONE_GEOMETRY_CACHE[url] = geometry
    return geometry


def _iter_points(geometry: dict):
    kind = geometry.get("type")
    coords = geometry.get("coordinates") or []
    if kind == "Polygon":
        rings = coords
    elif kind == "MultiPolygon":
        rings = [ring for polygon in coords for ring in polygon]
    else:
        return
    for ring in rings:
        for point in ring:
            if isinstance(point, (list, tuple)) and len(point) >= 2:
                yield point[0], point[1]


def intersects_bbox(cfg: Config, geometry: dict | None) -> bool:
    if not geometry:
        return False
    min_lon = min_lat = float("inf")
    max_lon = max_lat = float("-inf")
    found = False
    for lon, lat in _iter_points(geometry):
        try:
            lon, lat = float(lon), float(lat)
        except (TypeError, ValueError):
            continue
        found = True
        min_lon, max_lon = min(min_lon, lon), max(max_lon, lon)
        min_lat, max_lat = min(min_lat, lat), max(max_lat, lat)
    if not found:
        return False
    return not (
        max_lon < cfg.min_lon or min_lon > cfg.max_lon
        or max_lat < cfg.min_lat or min_lat > cfg.max_lat
    )


def alert_in_region(cfg: Config, feature: dict) -> bool:
    geometry = feature.get("geometry")
    if geometry:
        return intersects_bbox(cfg, geometry)

    p = feature.get("properties", {}) or {}
    for zone_url in p.get("affectedZones") or []:
        if isinstance(zone_url, str) and intersects_bbox(cfg, get_zone_geometry(cfg, zone_url)):
            return True

    desc = (p.get("areaDesc") or "").lower()
    return any(term in desc for term in cfg.area_terms)


# --------------------------------------------------------------------------- #
# Filtering / formatting                                                      #
# --------------------------------------------------------------------------- #

def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def is_expired(p: dict) -> bool:
    when = parse_time(p.get("expires") or p.get("ends"))
    return bool(when and when < datetime.now(timezone.utc))


def severity_ok(cfg: Config, p: dict) -> bool:
    actual = SEVERITY_RANK.get(str(p.get("severity") or "").lower(), 0)
    required = SEVERITY_RANK.get(cfg.min_severity, SEVERITY_RANK["severe"])
    return actual >= required


def event_ok(cfg: Config, p: dict) -> bool:
    return str(p.get("event") or "").strip().lower() in cfg.events


def alert_key(p: dict) -> str:
    """Identity of a warning: event + area + expiry.

    NWS re-issues an alert with a refreshed ``onset`` (and a new CAP id) while
    the event, area and expiry are unchanged, so onset must not be part of the
    identity or the same warning re-alerts as soon as the cooldown expires.
    The expiry stays in the key, so a genuine extension is new information.
    """
    return "|".join([
        str(p.get("event") or "").strip().lower(),
        str(p.get("areaDesc") or "").strip().lower(),
        str(p.get("expires") or p.get("ends") or "").strip(),
    ])


def cooldown_key(p: dict) -> str:
    """Stable per-event, per-area key so updates don't re-alert."""
    event = str(p.get("event") or "").strip().lower()
    ugc = (p.get("geocode") or {}).get("UGC") or []
    if isinstance(ugc, list) and ugc:
        return f"{event}|{sorted(str(zone) for zone in ugc)[0]}"
    area = str(p.get("areaDesc") or "").split(";")[0].strip().lower()
    return f"{event}|{area}"


def qualifies(cfg: Config, feature: dict, check_expiry: bool = True) -> bool:
    p = feature.get("properties", {}) or {}
    if str(p.get("status") or "Actual") != "Actual":
        return False
    if str(p.get("messageType") or "") == "Cancel":
        return False
    if not event_ok(cfg, p):
        return False
    if not severity_ok(cfg, p):
        return False
    desc = str(p.get("areaDesc") or "").lower()
    if any(term in desc for term in cfg.exclude_areas):
        return False
    if check_expiry and is_expired(p):
        return False
    return alert_in_region(cfg, feature)


def truncate_bytes(text: str, limit: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[: limit - 1].decode("utf-8", errors="ignore").rstrip() + "…"


def format_alert(cfg: Config, p: dict) -> str:
    event = (p.get("event") or "Weather Alert").strip()

    segments = [s.strip() for s in (p.get("areaDesc") or "").split(";") if s.strip()]
    if segments:
        area = segments[0]
        if len(segments) > 1:
            extra = len(segments) - 1
            area += f" +{extra} zone" + ("" if extra == 1 else "s")
    else:
        area = "California"

    until = ""
    expires = parse_time(p.get("expires") or p.get("ends"))
    if expires:
        local = expires.astimezone()
        hour = local.strftime("%I").lstrip("0") or "12"
        until = f"until {hour}:{local.strftime('%M %p')}"

    text = f"[NWS] {event} | {area}"
    if until:
        text += f" | {until}"
    return truncate_bytes(text, cfg.max_message_bytes)


# --------------------------------------------------------------------------- #
# MeshMonitor send                                                            #
# --------------------------------------------------------------------------- #

_last_send_at = 0.0


def _throttle(cfg: Config) -> None:
    """Keep at least SEND_GAP_SECONDS between any two transmissions."""
    global _last_send_at
    if cfg.send_gap <= 0:
        return
    now = time.monotonic()
    if _last_send_at:
        wait = cfg.send_gap - (now - _last_send_at)
        if wait > 0:
            log(f"spacing messages: waiting {wait:.0f}s")
            time.sleep(wait)
    _last_send_at = time.monotonic()


def _send_one(cfg: Config, text: str, channel: int) -> bool:
    _throttle(cfg)
    body = json.dumps({"text": text, "channel": channel}).encode("utf-8")
    request = urllib.request.Request(
        f"{cfg.base_url}/api/v1/sources/{urllib.parse.quote(cfg.source_id, safe='')}/messages",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {cfg.token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "meshmonitor-weather-alert/1.0",
        },
    )

    for attempt in range(1, 4):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read().decode("utf-8", errors="replace")
                log(f"sent (HTTP {response.status}) ch={channel}: {text}")
                if raw:
                    log(f"  response: {raw[:300]}")
                return True
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            if exc.code in (429, 500, 502, 503, 504) and attempt < 3:
                log(f"send HTTP {exc.code}, retrying in {attempt * 5}s: {detail}")
                time.sleep(attempt * 5)
                continue
            log(f"send FAILED HTTP {exc.code}: {detail}")
            return False
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt < 3:
                log(f"send error ({exc}), retrying in {attempt * 5}s")
                time.sleep(attempt * 5)
                continue
            log(f"send FAILED: {exc}")
            return False
    return False


def _send_to(cfg: Config, text: str, channels: list[int]) -> bool:
    text = truncate_bytes(text, cfg.max_message_bytes)

    if cfg.dry_run:
        log(f"DRY_RUN would send to channels {channels}: {text}")
        return True

    if not cfg.token:
        log("ERROR: MESHMONITOR_API_TOKEN is not set; cannot send")
        return False

    results = [_send_one(cfg, text, channel) for channel in channels]
    if len(results) > 1 and all(results):
        log(f"delivered to channels {channels}")
    return all(results)


def send_message(cfg: Config, text: str) -> bool:
    """Send to the production channels; True only if all succeed."""
    return _send_to(cfg, text, cfg.channels)


def send_test_message(cfg: Config, text: str) -> bool:
    """Send only to TEST_CHANNEL: format tests must never hit the public channels."""
    return _send_to(cfg, text, cfg.test_channels)




# --------------------------------------------------------------------------- #
# Polling                                                                     #
# --------------------------------------------------------------------------- #

def poll_once(cfg: Config, state: dict, seed: bool = False) -> int:
    try:
        features = fetch_active(cfg)
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        log(f"NWS fetch failed: {exc}")
        return 0

    now = time.time()
    seen = state.setdefault("seen", {})
    cooldowns = state.setdefault("cooldowns", {})
    sent_times = [
        ts for ts in state.setdefault("sent_times", [])
        if isinstance(ts, (int, float)) and ts >= now - 3600
    ]
    state["sent_times"] = sent_times
    cooldown_seconds = cfg.cooldown_minutes * 60

    qualifying = []
    for feature in features:
        if not qualifies(cfg, feature):
            continue
        p = feature.get("properties", {}) or {}
        key = alert_key(p)
        if key in seen:
            continue
        qualifying.append((key, p))

    qualifying.sort(key=lambda item: str(item[1].get("onset") or ""))

    sent = 0
    suppressed = 0
    for key, p in qualifying:
        ckey = cooldown_key(p)
        label = f"{p.get('event')} ({(p.get('areaDesc') or '')[:50]})"

        if seed and not cfg.alert_on_start:
            seen[key] = {"t": now}
            cooldowns[ckey] = now
            log(f"seeded {label} - no alert")
            continue

        if cfg.max_per_hour > 0 and len(sent_times) >= cfg.max_per_hour:
            seen[key] = {"t": now}
            suppressed += 1
            log(f"suppressed {label}: hourly cap {cfg.max_per_hour} reached")
            continue

        last = cooldowns.get(ckey)
        if cooldown_seconds > 0 and isinstance(last, (int, float)) and now - last < cooldown_seconds:
            seen[key] = {"t": now}
            suppressed += 1
            log(f"suppressed {label}: cooldown {cfg.cooldown_minutes}m")
            continue

        log(f"new alert {p.get('event')} [{(p.get('severity') or '')}] "
            f"{(p.get('areaDesc') or '')[:70]}")
        if send_message(cfg, format_alert(cfg, p)):
            sent += 1
            seen[key] = {"t": now}
            cooldowns[ckey] = now
            sent_times.append(now)

    state["last_poll"] = int(now * 1000)
    save_state(cfg.state_file, state)
    log(f"poll ok: {len(features)} active CA alert(s), {len(qualifying)} candidate(s), "
        f"{sent} sent, {suppressed} suppressed")
    return sent


def send_sample_weather(cfg: Config) -> int:
    """Send a real archived severe alert as a format demo."""
    try:
        features = fetch_archive(cfg, days=60)
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        log(f"NWS fetch failed ({exc}); using synthetic sample")
        features = []

    candidates = [f for f in features if qualifies(cfg, f, check_expiry=False)]
    if candidates:
        feature = max(candidates, key=lambda f: str((f.get("properties") or {}).get("onset") or ""))
        p = feature.get("properties", {}) or {}
        log(f"most recent {p.get('event')} [{(p.get('severity') or '')}] "
            f"{(p.get('areaDesc') or '')[:70]}")
        text = format_alert(cfg, p)
    else:
        local = (datetime.now(timezone.utc) + timedelta(hours=1)).astimezone()
        hour = local.strftime("%I").lstrip("0") or "12"
        text = f"[NWS] Flash Flood Warning | San Diego County | until {hour}:{local.strftime('%M %p')}"
        log("no qualifying archived alerts; using synthetic sample")

    log(f"sending sample alert to test channel(s) {cfg.test_channels}: {text}")
    return 0 if send_test_message(cfg, text) else 1


def main(argv: list[str]) -> int:
    cfg = Config()
    once = "--once" in argv
    seed = "--seed" in argv
    test = "--test" in argv
    test_weather = "--test-weather" in argv

    log(
        f"starting: url={cfg.base_url} source={cfg.source_id} channels={cfg.channels} "
        f"severity>={cfg.min_severity} events={len(cfg.events)} "
        f"box=({cfg.min_lat},{cfg.min_lon})-({cfg.max_lat},{cfg.max_lon}) "
        f"poll={cfg.poll_seconds}s dry_run={cfg.dry_run}"
    )

    if not cfg.token and not cfg.dry_run:
        log("ERROR: MESHMONITOR_API_TOKEN is missing. Generate one in MeshMonitor:")
        log("  top-right user menu > API Token > Generate API Token")
        if test or test_weather or once or seed:
            return 2
        while not cfg.token:
            time.sleep(300)
            cfg.token = os.environ.get("MESHMONITOR_API_TOKEN", "").strip()
        log("API token detected; starting poller")

    if test:
        return 0 if send_test_message(cfg, "test") else 1

    if test_weather:
        return send_sample_weather(cfg)

    state = load_state(cfg.state_file)
    first_run = state.get("last_poll") is None

    if seed:
        poll_once(cfg, state, seed=True)
        log("seed complete; future alerts will send")
        return 0

    if once:
        poll_once(cfg, state, seed=first_run and not cfg.alert_on_start)
        return 0

    if first_run:
        log("cold start: seeding currently active alerts without sending")
        poll_once(cfg, state, seed=not cfg.alert_on_start)

    while True:
        try:
            poll_once(cfg, state)
        except Exception as exc:  # keep the sidecar alive on unexpected errors
            log(f"unexpected error: {exc!r}")
        time.sleep(cfg.poll_seconds)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
