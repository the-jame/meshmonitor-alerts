# meshmonitor-alerts

Three small pollers that turn public safety feeds into short mesh messages via
[MeshMonitor](https://github.com/Yeraze/meshmonitor)'s REST API v1:

| Poller | Source | Posts |
|---|---|---|
| `quake-alert` | USGS FDSN event feed | earthquakes over a magnitude threshold inside a bounding box |
| `fire-alert` | CAL FIRE incident GeoJSON | wildfires over an acreage threshold, plus growth updates |
| `weather-alert` | NWS active alerts | severe weather warnings inside a bounding box |

Optional: [`shortener/`](shortener/) replaces long event URLs with
`https://your-host/q/ab12` links served from Cloudflare Workers + KV.

```
[USGS] M3.31 | 5 km WSW of Manhattan Beach, CA | 21:17 PST | 33.86,-118.46 | d=10km | https://links.example.com/q/3yog
[NWS] Severe Thunderstorm Warning | Los Angeles, CA | until 9:45 AM
[CAL FIRE] Norte Fire | 570 ac | 100% contained | Orange Co | https://links.example.com/f/wht6
```

## How it works

Each poller is a standalone Python container. It polls its feed, keeps a small
dedupe cache on a volume, and POSTs new events to:

```
POST {MESHMONITOR_URL}/api/v1/sources/{source_id}/messages
{"text": "...", "channel": N}
```

MeshMonitor does the radio work, so the pollers only need HTTP access and an
API token. Nothing here talks to a Meshtastic node directly.

## Quick start

```bash
git clone https://github.com/the-jame/meshmonitor-alerts
cd meshmonitor-alerts
cp .env.example .env
$EDITOR .env                     # set MM_API_TOKEN, region, channels

docker compose up -d --build
docker compose logs -f quake-alert
```

The compose file attaches the containers to an external network named
`meshmonitor` (override with `MESH_NETWORK`). If MeshMonitor runs elsewhere, set
`MESHMONITOR_URL` and drop the `networks:` block.

### Verify without posting to a real channel

```bash
docker compose run --rm quake-alert --test-quake
```

Tests and `--test-*` samples only ever go to `TEST_CHANNEL` (default `1`), never
to the production channels.

## Configuration

All three share these:

| Variable | Default | Meaning |
|---|---|---|
| `MESHMONITOR_URL` | `http://meshmonitor:3001` | API base URL |
| `MESHMONITOR_API_TOKEN` | — | `mm_v1_...` token |
| `MESHMONITOR_SOURCE_ID` | `default` | source id or `default` |
| `MESHTASTIC_CHANNEL` | `0` | channels for real alerts; comma-separate for several, e.g. `0,3` |
| `TEST_CHANNEL` | `1` | channel for tests/samples only |
| `SEND_GAP_SECONDS` | `15` | minimum gap between **any** two transmissions, across channels and alerts |
| `DRY_RUN` | `false` | log instead of send |

Each alert is posted once per configured channel. Failures are per channel and
retried three times on 429/5xx.

### quake-alert

| Variable | Default | Meaning |
|---|---|---|
| `MIN_MAGNITUDE` | `2.5` | minimum magnitude |
| `POLL_SECONDS` | `60` | poll interval |
| `INITIAL_LOOKBACK_MINUTES` | `60` | rolling query window |
| `ALERT_ON_START` | `false` | announce events found on first run |
| `EARTHQUAKE_ONLY` | `true` | drop quarry blasts and other non-tectonic events |
| `CALIFORNIA_ONLY` | `true` | require a `, CA` place string |
| `EXCLUDE_AREAS` | — | comma-separated place fragments to drop |
| `EXCLUDE_BOXES` | — | `minlat,maxlat,minlon,maxlon` rectangles, `;`-separated, dropped by epicenter |
| `MIN_LATITUDE` / `MAX_LATITUDE` | `32.5` / `36.0` | bounding box |
| `MIN_LONGITUDE` / `MAX_LONGITUDE` | `-124.5` / `-114.0` | bounding box |
| `MAX_MESSAGE_BYTES` | `190` | truncation budget |
| `STATE_FILE` | `/data/state.json` | dedupe cache |

The poller always queries a full rolling window rather than "since the last
poll". USGS publishes events minutes after their origin time, and a
last-poll-anchored window silently drops anything published after the poll
advanced past it. Duplicates are filtered by the `seen` cache.

### fire-alert

| Variable | Default | Meaning |
|---|---|---|
| `MIN_ACRES` | `100` | acreage threshold |
| `POLL_SECONDS` | `300` | poll interval |
| `UPDATE_MINUTES` | `90` | minimum minutes between growth updates |
| `GROWTH_ACRES` | `50` | acre increase that triggers an update |
| `TYPES` | `Wildfire,Fire` | accepted incident types |
| `EXCLUDE_COUNTIES` | — | comma-separated counties to drop |
| `ALERT_ON_START` | `false` | announce incidents active on first run |
| `STATE_FILE` | `/data/state.json` | known/alerted incidents |

### weather-alert

| Variable | Default | Meaning |
|---|---|---|
| `MIN_SEVERITY` | `Severe` | `Minor` / `Moderate` / `Severe` / `Extreme` |
| `POLL_SECONDS` | `300` | poll interval |
| `COOLDOWN_MINUTES` | `60` | per-alert silence window |
| `MAX_PER_HOUR` | `6` | hourly send cap (counts alerts, not channels) |
| `EVENTS` | a short list | accepted NWS event names |
| `AREA_TERMS` | — | required area-name fragments |
| `EXCLUDE_AREAS` | — | area-name fragments to drop |
| `USER_AGENT` | `meshmonitor-weather-alert/1.0` | NWS requires a UA |
| `STATE_FILE` | `/data/state.json` | seen alerts and cooldowns |

## Message format

Everything is one line, `|`-separated, prefixed with its source so the feed is
readable at a glance:

```
[USGS] M3.31 | 5 km WSW of Manhattan Beach, CA | 21:17 PST | 33.86,-118.46 | d=10km | <link>
[CAL FIRE] Norte Fire | 570 ac | 100% contained | Orange Co | <link>
[CAL FIRE update] Norte Fire | 690 ac (+120) | 90% contained | Orange Co | <link>
[NWS] Severe Thunderstorm Warning | Los Angeles, CA | until 9:45 AM
```

Messages are truncated to `MAX_MESSAGE_BYTES` without cutting a URL. Longest
fields go first: quake depth, then place; fire containment, then name.

## Short links

See [`shortener/README.md`](shortener/README.md). Set `SHORT_BASE` and
`SHORT_API_TOKEN` in your environment and the pollers swap full URLs for short
ones automatically. Shortening is best-effort — if the service is unreachable
the poller sends the full URL, so alerts never fail because of a link.

## Running without Docker

```bash
cd quake-alert
MESHMONITOR_URL=http://127.0.0.1:8080 \
MESHMONITOR_API_TOKEN=mm_v1_... \
MESHTASTIC_CHANNEL=0 \
STATE_FILE=./state.json \
python3 quake_alert.py --once
```

`--once` polls once; `--seed` marks existing events as seen without alerting;
`--test` sends a literal `test`; `--test-quake`/`--test-fire`/`--test-weather`
send a real recent event as a format demo.

## Notes

- LoRa has no delivery receipts for broadcasts. MeshMonitor may show an alert as
  `pending` or `failed` (routing error 5, `MAX_RETRANSMIT`) simply because no
  neighbour acknowledged it. The frame was still transmitted.
- Messages are airtime, not bandwidth. Keep the region tight and the thresholds
  sane; a channel posting dozens of M2.5 quakes an hour is noise.
- State volumes are required for dedupe; without them a restart re-posts
  anything inside the lookback window.

## License

MIT — see [LICENSE](LICENSE).