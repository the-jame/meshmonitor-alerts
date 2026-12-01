#!/usr/bin/env python3
"""
Poll CAL FIRE's active incident feed and announce wildfires over a minimum
acreage through the MeshMonitor REST API v1.

Runs as a long-lived loop by default. One-shot modes:

    python3 fire_alert.py            # run forever (poll every POLL_SECONDS)
    python3 fire_alert.py --once     # one poll, then exit
    python3 fire_alert.py --seed     # record current incidents without alerting
    python3 fire_alert.py --test     # send a single test message, then exit
    python3 fire_alert.py --test-fire# send a real recent incident in live format

Required env:
    MESHMONITOR_API_TOKEN   MeshMonitor API token (mm_v1_...)
                            Generate: top-right user menu > API Token > Generate

Optional env (defaults shown):
    MESHMONITOR_URL=http://meshmonitor:3001
    MESHMONITOR_SOURCE_ID=default
    MESHTASTIC_CHANNEL=0              # comma-separated, e.g. 0 or 0,3
    MIN_ACRES=100
    POLL_SECONDS=300
    ALERT_ON_START=false              # true = announce incidents active at boot
    UPDATE_MINUTES=90                 # min minutes between growth updates per fire
    GROWTH_ACRES=50                   # min acre increase before an update
    TYPES=Wildfire,Fire               # CAL FIRE Type values to accept
    MIN_LATITUDE=32.5
    MAX_LATITUDE=36.0
    MIN_LONGITUDE=-124.5
    MAX_LONGITUDE=-114.0
    EXCLUDE_COUNTIES=                 # e.g. Monterey — drop CAL FIRE incidents by county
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
from datetime import datetime, timezone

from shortlinks import shorten, short_code

CALFIRE_URL = "https://incidents.fire.ca.gov/umbraco/api/IncidentApi/GeoJsonList"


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
        self.min_acres = env_float("MIN_ACRES", 100.0)
        self.poll_seconds = max(60, env_int("POLL_SECONDS", 300))
        self.alert_on_start = env_bool("ALERT_ON_START", False)
        self.update_minutes = max(0, env_int("UPDATE_MINUTES", 90))
        self.growth_acres = max(0.0, env_float("GROWTH_ACRES", 50.0))
        self.types = {
            t.strip().lower()
            for t in os.environ.get("TYPES", "Wildfire,Fire").split(",")
            if t.strip()
        }
        self.min_lat = env_float("MIN_LATITUDE", 32.5)
        self.max_lat = env_float("MAX_LATITUDE", 36.0)
        self.min_lon = env_float("MIN_LONGITUDE", -124.5)
        self.max_lon = env_float("MAX_LONGITUDE", -114.0)
        self.exclude_counties = [
            t.strip().lower()
            for t in os.environ.get("EXCLUDE_COUNTIES", "").split(",")
            if t.strip()
        ]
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
                data.setdefault("known", {})
                data.setdefault("alerted", {})
                return data
    except FileNotFoundError:
        pass
    except (OSError, json.JSONDecodeError) as exc:
        log(f"state: could not read {path} ({exc}); starting fresh")
    return {"known": {}, "alerted": {}, "last_poll": None}


def save_state(path: str, state: dict) -> None:
    cutoff = time.time() - 30 * 24 * 3600
    for key in ("known", "alerted"):
        bucket = state.get(key, {})
        state[key] = {
            uid: meta for uid, meta in bucket.items()
            if isinstance(meta, dict) and meta.get("t", 0) >= cutoff
        }
        if len(state[key]) > 3000:
            newest = sorted(state[key].items(), key=lambda item: item[1].get("t", 0), reverse=True)
            state[key] = dict(newest[:3000])

    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(state, handle, separators=(",", ":"))
    os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# CAL FIRE                                                                    #
# --------------------------------------------------------------------------- #

def fetch_incidents(cfg: Config, inactive: bool = False) -> list[dict]:
    url = f"{CALFIRE_URL}?inactive={'true' if inactive else 'false'}"
    request = urllib.request.Request(url, headers={"User-Agent": "meshmonitor-fire-alert/1.0"})
    with urllib.request.urlopen(request, timeout=45) as response:
        payload = json.load(response)
    features = payload.get("features", [])
    return features if isinstance(features, list) else []


def props(feature: dict) -> dict:
    return feature.get("properties", {}) or {}


def acres_of(p: dict) -> float:
    try:
        return float(p.get("AcresBurned") or 0)
    except (TypeError, ValueError):
        return 0.0


def in_bbox(p: dict, cfg: Config) -> bool:
    try:
        lat = float(p.get("Latitude"))
        lon = float(p.get("Longitude"))
    except (TypeError, ValueError):
        return False
    return cfg.min_lat <= lat <= cfg.max_lat and cfg.min_lon <= lon <= cfg.max_lon


def type_ok(p: dict, cfg: Config) -> bool:
    return str(p.get("Type") or "").strip().lower() in cfg.types


def is_active_incident(p: dict) -> bool:
    if p.get("Final") is True:
        return False
    if p.get("IsActive") is False:
        return False
    return True


def qualifies(p: dict, cfg: Config, require_active: bool = True) -> bool:
    if require_active and not is_active_incident(p):
        return False
    if not type_ok(p, cfg):
        return False
    county = str(p.get("County") or "").strip().lower()
    if any(term in county for term in cfg.exclude_counties):
        return False
    if not in_bbox(p, cfg):
        return False
    return acres_of(p) >= cfg.min_acres


def truncate_bytes(text: str, limit: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[: limit - 1].decode("utf-8", errors="ignore").rstrip() + "…"


def format_fire(p: dict, cfg: Config, delta: float | None = None) -> str:
    name = (p.get("Name") or "Fire").strip()
    raw_link = (p.get("Url") or "").strip()
    link = raw_link
    if raw_link and not cfg.dry_run:
        link = shorten("f", f"fire:{raw_link}", raw_link, log=log)
    county = (p.get("County") or "").strip()
    acres = acres_of(p)

    is_update = delta is not None and delta > 0
    label = "CAL FIRE update" if is_update else "CAL FIRE"
    acres_part = f"{int(round(acres)):,} ac"
    if is_update:
        acres_part += f" (+{int(round(delta)):,})"

    contained = p.get("PercentContained")
    try:
        cont_part = f"{int(round(float(contained)))}% contained"
    except (TypeError, ValueError):
        cont_part = ""
    county_part = f"{county} Co" if county else ""

    def assemble(title: str, include_cont: bool, url: str) -> str:
        parts = [f"[{label}] {title}".strip(), acres_part]
        if include_cont and cont_part:
            parts.append(cont_part)
        if county_part:
            parts.append(county_part)
        if url:
            parts.append(url)
        return " | ".join(parts)

    text = assemble(name, True, link)
    if len(text.encode("utf-8")) <= cfg.max_message_bytes:
        return text

    # Keep the URL usable: drop containment, then shorten the name.
    text = assemble(name, False, link)
    if len(text.encode("utf-8")) <= cfg.max_message_bytes:
        return text

    fixed = assemble("", False, link)
    budget = cfg.max_message_bytes - len(fixed.encode("utf-8")) - 4  # " | " + ellipsis
    if budget >= 8:
        text = assemble(truncate_bytes(name, budget), False, link)
        if len(text.encode("utf-8")) <= cfg.max_message_bytes:
            return text

    return truncate_bytes(assemble("Fire", False, link), cfg.max_message_bytes)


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
            "User-Agent": "meshmonitor-fire-alert/1.0",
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
        features = fetch_incidents(cfg)
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        log(f"CAL FIRE fetch failed: {exc}")
        return 0

    now = time.time()
    known = state.setdefault("known", {})
    alerted = state.setdefault("alerted", {})
    update_seconds = cfg.update_minutes * 60

    qualifying = []
    for feature in features:
        p = props(feature)
        uid = p.get("UniqueId")
        if not uid:
            continue
        if not qualifies(p, cfg):
            continue
        known[uid] = {"t": now, "acres": acres_of(p), "name": p.get("Name")}
        qualifying.append((uid, p))

    # Oldest starts first so the channel reads in order.
    qualifying.sort(key=lambda item: str(item[1].get("Started") or ""))

    sent = 0
    for uid, p in qualifying:
        current = acres_of(p)
        prev = alerted.get(uid)

        if prev is None:
            if seed and not cfg.alert_on_start:
                alerted[uid] = {"t": now, "acres": current}
                log(f"seeded {p.get('Name')} ({current:,.0f} ac) - no alert")
                continue
            log(f"new fire {p.get('Name')} ({current:,.0f} ac, {p.get('County')})")
            if send_message(cfg, format_fire(p, cfg)):
                sent += 1
                alerted[uid] = {"t": now, "acres": current}
            continue

        # Growth update: throttled per fire, and only if it grew meaningfully
        # since the last message we actually sent.
        if update_seconds <= 0 or cfg.growth_acres <= 0:
            continue
        since = now - float(prev.get("t", 0))
        grew = current - float(prev.get("acres", 0))
        if since < update_seconds or grew < cfg.growth_acres:
            continue

        log(f"fire grew {p.get('Name')} (+{grew:,.0f} ac, now {current:,.0f} ac)")
        if send_message(cfg, format_fire(p, cfg, delta=grew)):
            sent += 1
            alerted[uid] = {"t": now, "acres": current}

    state["last_poll"] = int(now * 1000)
    save_state(cfg.state_file, state)
    log(f"poll ok: {len(features)} active incident(s), {len(qualifying)} over "
        f"{cfg.min_acres:g} ac in area, {sent} alert(s)")
    return sent


def send_sample_fire(cfg: Config) -> int:
    """Send a real recent incident (active or recently finaled) as a format demo."""
    try:
        features = fetch_incidents(cfg, inactive=True)
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        log(f"CAL FIRE fetch failed ({exc}); using synthetic sample")
        features = []

    candidates = [
        f for f in features
        if qualifies(props(f), cfg, require_active=False)
    ]
    if candidates:
        feature = max(candidates, key=lambda f: str(props(f).get("Started") or ""))
        p = props(feature)
        log(f"most recent {p.get('Name')} ({acres_of(p):,.0f} ac, {p.get('County')})")
        text = format_fire(p, cfg)
    else:
        text = ("[CAL FIRE] Sample Fire | 500 ac | 25% contained | Los Angeles Co | "
                "https://www.fire.ca.gov/incidents/")
        log("no qualifying incidents in the archive; using synthetic sample")

    log(f"sending sample alert to test channel(s) {cfg.test_channels}: {text}")
    return 0 if send_test_message(cfg, text) else 1


def main(argv: list[str]) -> int:
    cfg = Config()
    once = "--once" in argv
    seed = "--seed" in argv
    test = "--test" in argv
    test_fire = "--test-fire" in argv

    log(
        f"starting: url={cfg.base_url} source={cfg.source_id} channels={cfg.channels} "
        f"minAcres={cfg.min_acres:g} update={cfg.update_minutes}m/+{cfg.growth_acres:g}ac "
        f"box=({cfg.min_lat},{cfg.min_lon})-({cfg.max_lat},{cfg.max_lon}) "
        f"poll={cfg.poll_seconds}s dry_run={cfg.dry_run}"
    )

    if not cfg.token and not cfg.dry_run:
        log("ERROR: MESHMONITOR_API_TOKEN is missing. Generate one in MeshMonitor:")
        log("  top-right user menu > API Token > Generate API Token")
        log("  then put it in .env as MM_API_TOKEN=mm_v1_... and restart the service")
        if test or test_fire or once or seed:
            return 2
        while not cfg.token:
            time.sleep(300)
            cfg.token = os.environ.get("MESHMONITOR_API_TOKEN", "").strip()
        log("API token detected; starting poller")

    if test:
        return 0 if send_test_message(cfg, "test") else 1

    if test_fire:
        return send_sample_fire(cfg)

    state = load_state(cfg.state_file)
    first_run = state.get("last_poll") is None

    if seed:
        poll_once(cfg, state, seed=True)
        log("seed complete; future incidents will alert")
        return 0

    if once:
        poll_once(cfg, state, seed=first_run and not cfg.alert_on_start)
        return 0

    if first_run:
        log("cold start: seeding currently active incidents without alerts")
        poll_once(cfg, state, seed=not cfg.alert_on_start)

    while True:
        try:
            poll_once(cfg, state)
        except Exception as exc:  # keep the sidecar alive on unexpected errors
            log(f"unexpected error: {exc!r}")
        time.sleep(cfg.poll_seconds)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
