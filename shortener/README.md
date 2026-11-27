# Short links

A Cloudflare Worker that turns long event URLs into short ones:

```
https://links.example.com/q/3yog    ->  https://earthquake.usgs.gov/earthquakes/eventpage/ci41365223
https://links.example.com/f/wht6    ->  https://www.fire.ca.gov/incidents/2026/10/16/norte-fire/
```

Everything else on that hostname goes to `ROOT_REDIRECT`.

## Why

Alert texts are capped at 190 bytes and airtime is the real cost:

| | full URL | short |
|---|---|---|
| USGS | `https://earthquake.usgs.gov/earthquakes/eventpage/ci41363495` (62) | 25 |
| CAL FIRE | `https://www.fire.ca.gov/incidents/2026/10/16/norte-fire/` (58) | 25 |

A quake alert drops from ~146 to ~100 bytes; a fire alert from ~117 to ~86.

## Routes

| Route | Behaviour |
|---|---|
| `POST /api/link` | `{"key":"q:3yog","url":"https://..."}` with `Authorization: Bearer $LINK_TOKEN` → stores in KV |
| `GET /q/<slug>` | 302 to the stored URL, 404 if unknown |
| `GET /f/<slug>` | same |
| `GET /healthz` | `ok` |
| anything else | 302 to `ROOT_REDIRECT` |

## Deploy

Create a scoped Cloudflare API token
(*My Profile → API Tokens → Create Token*) with:

| Scope | Permission |
|---|---|
| Account → Workers Scripts | Edit |
| Account → Workers KV Storage | Edit |
| Account → Account Settings | Read |
| Zone → Workers Routes | Edit |
| Zone → Dynamic Redirect | Edit |
| Zone → Zone | Read |

Then:

```bash
cd shortener
cp ../.env.example .env
$EDITOR .env      # CF_ACCOUNT_ID, CF_ZONE_ID, SHORT_HOST, ROOT_REDIRECT, CF_EDGE_TOKEN

DRY_RUN=1 ./deploy.sh      # preview
./deploy.sh                # create KV, upload Worker, add routes, set secret
```

The script generates `LINK_TOKEN` on first run and prints:

```
SHORT_BASE=https://links.example.com
SHORT_API_TOKEN=<generated>
```

Put those in the pollers' environment and restart them.

If the hostname already has a catch-all redirect rule, `deploy.sh` appends
`not starts_with(http.request.uri.path, "/q/")` (and `/f/`, `/api/link`) to it
and writes `backup-redirect-rules-<ts>.json` first. You can also do that by hand
in **Rules → Redirect Rules**; without it, the redirect runs before the Worker
and short links never reach it.

## How the codes work

The pollers pick a deterministic 4-character base36 code from the source URL
(36⁴ = 1.68M values). Before creating a link they `GET` the candidate:

- `404` → free, create it
- `302` to the same target → reuse it
- `302` to a different target → salt the hash and retry

So re-sending the same alert reuses the same link, and two alerts can never
silently share a code.

## Notes

- KV writes are visible in the same colo immediately and propagate globally
  within ~60 s.
- Links expire after 365 days.
- `POST /api/link` only accepts `https:` targets.