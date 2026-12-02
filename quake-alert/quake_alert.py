#!/usr/bin/env python3
"""
Poll the USGS earthquake feed and announce qualifying events over Meshtastic
through the MeshMonitor REST API v1.

Runs as a long-lived loop by default. Also supports one-shot modes:

    python3 quake_alert.py            # run forever (poll every POLL_SECONDS)
    python3 quake_alert.py --once     # one poll, then exit (handy for cron)
    python3 quake_alert.py --seed     # record current events without alerting
    python3 quake_alert.py --test     # send a single test message, then exit
    python3 quake_alert.py --test-quake # send the latest real USGS event in the live format

Required env:
    MESHMONITOR_API_TOKEN   MeshMonitor API token (mm_v1_...)
                            Generate: top-right user menu > API Token > Generate

Optional env (defaults shown):
    MESHMONITOR_URL=http://meshmonitor:3001
    MESHTASTIC_CHANNEL=0              # comma-separated, e.g. 0 or 0,3
    MIN_MAGNITUDE=2.5
    POLL_SECONDS=60
    INITIAL_LOOKBACK_MINUTES=60       # cold-start window, seeded without alerts
    ALERT_ON_START=false              # true = alert for events already in the window
    EARTHQUAKE_ONLY=true              # drop quarry blasts/explosions
    CALIFORNIA_ONLY=true              # drop events just over the NV/AZ/MX border
    MIN_LATITUDE=32.5
    MAX_LATITUDE=36.0
    MIN_LONGITUDE=-124.5
    MAX_LONGITUDE=-114.0
    EXCLUDE_AREAS=                    # e.g. Monterey,Salinas — drop matching USGS place names
    STATE_FILE=/data/state.json
    DRY_RUN=false
    MAX_MESSAGE_BYTES=190             # stay under Meshtastic's 200-byte payload
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from shortlinks import shorten, short_code

USGS_URL = "https://earthquake.usgs.gov/fdsnws/event/1/query"

# USGS replaces automatic solutions (ids like ew1234567890) with reviewed ones
# (ids like ci41581136) under a *new* event id but the same origin time and
# epicenter. Anything inside this window/radius counts as the same earthquake.
REVISION_SECONDS = 120
REVISION_KM = 25.0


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
        self.min_magnitude = env_float("MIN_MAGNITUDE", 2.5)
        self.poll_seconds = max(30, env_int("POLL_SECONDS", 60))
        self.initial_lookback_minutes = max(0, env_int("INITIAL_LOOKBACK_MINUTES", 60))
        self.alert_on_start = env_bool("ALERT_ON_START", False)
        self.min_lat = env_float("MIN_LATITUDE", 32.5)
        self.max_lat = env_float("MAX_LATITUDE", 36.0)
        self.min_lon = env_float("MIN_LONGITUDE", -124.5)
        self.max_lon = env_float("MAX_LONGITUDE", -114.0)
        self.state_file = os.environ.get("STATE_FILE", "/data/state.json")
        self.dry_run = env_bool("DRY_RUN", False)
        self.max_message_bytes = max(60, env_int("MAX_MESSAGE_BYTES", 190))
        self.earthquake_only = env_bool("EARTHQUAKE_ONLY", True)
        self.california_only = env_bool("CALIFORNIA_ONLY", True)
        self.exclude_areas = [
            t.strip().lower()
            for t in os.environ.get("EXCLUDE_AREAS", "").split(",")
            if t.strip()
        ]
        # "minlat,maxlat,minlon,maxlon" boxes separated by ';'
        self.exclude_boxes = []
        for chunk in os.environ.get("EXCLUDE_BOXES", "").split(";"):
            parts = [p.strip() for p in chunk.split(",")]
            if len(parts) != 4:
                continue
            try:
                self.exclude_boxes.append(tuple(float(p) for p in parts))
            except ValueError:
                continue


# --------------------------------------------------------------------------- #
# State (dedupe)                                                              #
# --------------------------------------------------------------------------- #

def load_state(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
            if isinstance(data, dict) and isinstance(data.get("seen"), dict):
                return data
    except FileNotFoundError:
        pass
    except (OSError, json.JSONDecodeError) as exc:
        log(f"state: could not read {path} ({exc}); starting fresh")
    return {"seen": {}, "last_poll": None}


def save_state(path: str, state: dict) -> None:
    # Keep the file bounded: remember the 750 most recent event IDs.
    seen = state.get("seen", {})
    if len(seen) > 750:
        ordered = sorted(seen.items(), key=lambda item: item[1].get("t", 0), reverse=True)
        state["seen"] = dict(ordered[:750])

    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(state, handle, separators=(",", ":"))
    os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# USGS                                                                        #
# --------------------------------------------------------------------------- #

def fetch_quakes(cfg: Config, start_ms: int) -> list[dict]:
    start = datetime.fromtimestamp(start_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    params = {
        "format": "geojson",
        "starttime": start,
        "minmagnitude": f"{cfg.min_magnitude:g}",
        "minlatitude": f"{cfg.min_lat:g}",
        "maxlatitude": f"{cfg.max_lat:g}",
        "minlongitude": f"{cfg.min_lon:g}",
        "maxlongitude": f"{cfg.max_lon:g}",
        "orderby": "time",
    }
    if cfg.earthquake_only:
        # Excludes quarry blasts, explosions and other non-tectonic events.
        params["eventtype"] = "earthquake"
    url = f"{USGS_URL}?{urllib.parse.urlencode(params)}"
    request = urllib.request.Request(url, headers={"User-Agent": "meshmonitor-quake-alert/1.0"})
    with urllib.request.urlopen(request, timeout=45) as response:
        payload = json.load(response)
    features = payload.get("features", [])
    return features if isinstance(features, list) else []


# USGS place strings for California events end in ", CA" (or say "California").
# Events just over the border read ", NV", ", AZ", ", B.C., MX", etc.
CA_PLACE_RE = re.compile(r",\s*(?:CA|Calif\.?)\b|California", re.IGNORECASE)


def is_california(feature: dict, exclude_areas: tuple[str, ...] = ()) -> bool:
    place = (feature.get("properties", {}) or {}).get("place") or ""
    low = place.lower()
    # Monterey Park (LA County) is not the Monterey area; do not let the
    # generic "Monterey" exclusion swallow it.
    if "monterey park" in low:
        exclude_areas = tuple(t for t in exclude_areas if t != "monterey")
    if any(term in low for term in exclude_areas):
        return False
    return bool(CA_PLACE_RE.search(place))


def in_excluded_box(cfg: Config, feature: dict) -> bool:
    lat, lon = _epicenter(feature)
    if lat is None or lon is None:
        return False
    return any(
        min_lat <= lat <= max_lat and min_lon <= lon <= max_lon
        for min_lat, max_lat, min_lon, max_lon in cfg.exclude_boxes
    )


def filter_features(cfg: Config, features: list[dict]) -> list[dict]:
    kept = []
    boxed = 0
    for feature in features:
        if cfg.exclude_boxes and in_excluded_box(cfg, feature):
            boxed += 1
            continue
        if cfg.california_only and not is_california(feature, tuple(cfg.exclude_areas)):
            continue
        kept.append(feature)
    dropped = len(features) - len(kept)
    if dropped:
        log(f"ignored {dropped} event(s) outside the configured area"
            + (f" ({boxed} inside excluded boxes)" if boxed else ""))
    return kept


def format_quake(feature: dict, max_bytes: int = 190) -> str:
    props = feature.get("properties", {}) or {}
    coords = (feature.get("geometry", {}) or {}).get("coordinates") or []
    magnitude = props.get("mag")
    place = (props.get("place") or "Southern California").strip()
    event_time = props.get("time")
    event_id = feature.get("id")

    try:
        when = datetime.fromtimestamp(int(event_time) / 1000, tz=timezone.utc).astimezone()
        time_text = when.strftime("%H:%M")
        zone_text = when.strftime("%Z")
    except (TypeError, ValueError, OSError):
        time_text, zone_text = "??:??", ""

    prefix = f"[USGS] M{magnitude:g}" if isinstance(magnitude, (int, float)) else "[USGS]"
    time_part = f"{time_text} {zone_text}".strip() if time_text != "??:??" else ""

    coords_part = ""
    if len(coords) >= 2:
        coords_part = f"{coords[1]:.2f},{coords[0]:.2f}"
    depth_part = ""
    if len(coords) >= 3 and isinstance(coords[2], (int, float)):
        depth_part = f"d={coords[2]:.0f}km"

    link = ""
    if event_id:
        link = shorten(
            "q",
            f"quake:{event_id}",
            f"https://earthquake.usgs.gov/earthquakes/eventpage/{event_id}",
            log=log,
        )

    def assemble(p: str, c: str, d: str, url: str) -> str:
        parts = [prefix]
        if p:
            parts.append(p)
        if time_part:
            parts.append(time_part)
        if c:
            parts.append(c)
        if d:
            parts.append(d)
        if url:
            parts.append(url)
        return " | ".join(parts)

    text = assemble(place, coords_part, depth_part, link)
    if len(text.encode("utf-8")) <= max_bytes:
        return text

    # Never break the URL: shed depth first, then shorten the place.
    text = assemble(place, coords_part, "", link)
    if len(text.encode("utf-8")) <= max_bytes:
        return text

    fixed = assemble("", coords_part, "", link)
    budget = max_bytes - len(fixed.encode("utf-8")) - 4  # " | " plus the ellipsis
    if budget >= 8:
        text = assemble(truncate_bytes(place, budget), coords_part, "", link)
        if len(text.encode("utf-8")) <= max_bytes:
            return text

    text = assemble(place, "", "", link)
    if len(text.encode("utf-8")) <= max_bytes:
        return text

    return truncate_bytes(assemble("", "", "", link), max_bytes)


def truncate_bytes(text: str, limit: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[: limit - 1].decode("utf-8", errors="ignore").rstrip() + "…"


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
            "User-Agent": "meshmonitor-quake-alert/1.0",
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

def _epicenter(feature: dict) -> tuple[float | None, float | None]:
    coords = (feature.get("geometry", {}) or {}).get("coordinates") or []
    if len(coords) >= 2:
        try:
            return float(coords[1]), float(coords[0])
        except (TypeError, ValueError):
            pass
    return None, None


def _distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * radius * math.asin(min(1.0, math.sqrt(a)))


def _is_revision(meta: dict, t_ms: int, lat, lon) -> bool:
    """True when a new event id looks like a re-issued solution of a seen one."""
    try:
        dt = abs(int(meta.get("t") or 0) - int(t_ms)) / 1000.0
    except (TypeError, ValueError):
        return False
    if dt > REVISION_SECONDS:
        return False
    m_lat, m_lon = meta.get("lat"), meta.get("lon")
    if None in (lat, lon, m_lat, m_lon):
        return dt <= 30.0  # no coordinates to compare: require a tight time match
    try:
        return _distance_km(float(lat), float(lon), float(m_lat), float(m_lon)) <= REVISION_KM
    except (TypeError, ValueError):
        return dt <= 30.0


def poll_once(cfg: Config, state: dict, initial: bool = False, dry_seed: bool = False,
              force_alert: bool = False) -> int:
    now_ms = int(time.time() * 1000)
    last_poll = state.get("last_poll")

    # Always re-scan a full rolling window instead of anchoring to last_poll.
    # USGS often publishes an event minutes after its origin time; a window that
    # starts at the previous poll would step past the event and never see it
    # again. Duplicates are handled by the `seen` cache below.
    lookback_minutes = max(cfg.initial_lookback_minutes, 30)
    start_ms = now_ms - lookback_minutes * 60 * 1000

    try:
        features = fetch_quakes(cfg, start_ms)
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        log(f"USGS fetch failed: {exc}")
        return 0

    features = filter_features(cfg, features)

    seen = state.setdefault("seen", {})
    new_events = []
    for feature in features:
        event_id = feature.get("id")
        if not event_id or event_id in seen:
            continue
        props = feature.get("properties", {}) or {}
        t_ms = int(props.get("time") or 0)
        lat, lon = _epicenter(feature)
        original = next(
            (sid for sid, meta in seen.items() if _is_revision(meta, t_ms, lat, lon)),
            None,
        )
        if original:
            log(f"skipping {event_id}: revised solution of {original} "
                f"(M{props.get('mag')}, same origin)")
            seen[event_id] = {"t": t_ms, "mag": props.get("mag"), "lat": lat, "lon": lon}
            continue
        new_events.append(feature)

    # Oldest first so the channel reads in chronological order.
    new_events.sort(key=lambda f: (f.get("properties", {}) or {}).get("time") or 0)

    sent = 0
    for feature in new_events:
        props = feature.get("properties", {}) or {}
        text = format_quake(feature, cfg.max_message_bytes)

        should_alert = force_alert or (not dry_seed and (cfg.alert_on_start or not initial))
        if should_alert:
            log(f"new event M{props.get('mag')} {props.get('place')}")
            if send_message(cfg, text):
                sent += 1
        else:
            log(f"seeded event M{props.get('mag')} {props.get('place')} (no alert)")

        lat, lon = _epicenter(feature)
        seen[feature["id"]] = {
            "t": props.get("time") or 0,
            "mag": props.get("mag"),
            "lat": lat,
            "lon": lon,
        }

    state["last_poll"] = now_ms
    save_state(cfg.state_file, state)

    if not new_events:
        log(f"poll ok: {len(features)} event(s) in window, 0 new (seen cache {len(seen)})")
    else:
        log(f"poll ok: {len(features)} event(s) in window, {len(new_events)} new, {sent} alert(s)")
    return sent


def send_sample_quake(cfg: Config) -> int:
    """Send the most recent real USGS event using the live alert format.

    Falls back to a realistic synthetic event if the last 7 days were quiet, so
    you can always see what an alert looks like on the mesh.
    """
    now_ms = int(time.time() * 1000)
    try:
        features = fetch_quakes(cfg, now_ms - 7 * 24 * 3600 * 1000)
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        log(f"USGS fetch failed ({exc}); using synthetic sample")
        features = []

    features = filter_features(cfg, features)

    if features:
        feature = max(
            features,
            key=lambda f: (f.get("properties", {}) or {}).get("time") or 0,
        )
        props = feature.get("properties", {}) or {}
        log(f"most recent M{props.get('mag')} {props.get('place')} "
            f"({feature.get('id')}, {props.get('time')})")
        text = format_quake(feature, cfg.max_message_bytes)
    else:
        text = "USGS: M3.4 | 5 km NW of Anza, CA | 14:32 PST | 33.58,-116.71 | d=10km"
        log("no qualifying events in the last 7 days; using synthetic sample")

    log(f"sending sample alert to test channel(s) {cfg.test_channels}: {text}")
    return 0 if send_test_message(cfg, text) else 1


def main(argv: list[str]) -> int:
    cfg = Config()
    once = "--once" in argv
    seed = "--seed" in argv
    test = "--test" in argv
    test_quake = "--test-quake" in argv

    log(
        f"starting: url={cfg.base_url} source={cfg.source_id} channels={cfg.channels} "
        f"minM={cfg.min_magnitude:g} box=({cfg.min_lat},{cfg.min_lon})-({cfg.max_lat},{cfg.max_lon}) "
        f"poll={cfg.poll_seconds}s dry_run={cfg.dry_run}"
    )

    if not cfg.token and not cfg.dry_run:
        log("ERROR: MESHMONITOR_API_TOKEN is missing. Generate one in MeshMonitor:")
        log("  top-right user menu > API Token > Generate API Token")
        log("  then put it in .env as MM_API_TOKEN=mm_v1_... and restart the service")
        if test or test_quake or once or seed:
            return 2
        # Daemon mode: idle instead of crash-looping under restart: unless-stopped.
        while not cfg.token:
            time.sleep(300)
            cfg.token = os.environ.get("MESHMONITOR_API_TOKEN", "").strip()
        log("API token detected; starting poller")

    if test:
        return 0 if send_test_message(cfg, "test") else 1

    if test_quake:
        return send_sample_quake(cfg)

    state = load_state(cfg.state_file)
    first_run = state.get("last_poll") is None

    if seed:
        poll_once(cfg, state, initial=True, dry_seed=True)
        log("seed complete; future events will alert")
        return 0

    if once:
        # A one-shot run alerts the cold-start window; later runs only alert new events.
        poll_once(cfg, state, initial=first_run, force_alert=first_run)
        return 0

    # Long-running mode. On a cold start, seed the window first so a restart does
    # not dump an hour of old quakes onto the channel.
    if first_run:
        log("cold start: seeding current window without alerts")
        poll_once(cfg, state, initial=True, dry_seed=not cfg.alert_on_start)

    while True:
        try:
            poll_once(cfg, state, initial=False)
        except Exception as exc:  # keep the sidecar alive on unexpected errors
            log(f"unexpected error: {exc!r}")
        time.sleep(cfg.poll_seconds)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
