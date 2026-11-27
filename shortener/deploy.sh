#!/usr/bin/env bash
# Deploy the meshlinks Worker (short links), its KV namespace and routes.
#
# Usage:
#   CF_ACCOUNT_ID=... CF_ZONE_ID=... SHORT_HOST=links.example.com \
#     CF_EDGE_TOKEN=... ./deploy.sh
#
#   DRY_RUN=1 ... ./deploy.sh     # preview, change nothing
#
# Required token permissions (Cloudflare > My Profile > API Tokens):
#   Account  Workers Scripts       Edit
#   Account  Workers KV Storage    Edit
#   Account  Account Settings      Read
#   Zone     Workers Routes        Edit
#   Zone     Dynamic Redirect      Edit   (only needed to scope an existing
#                                          catch-all redirect on the host)
#   Zone     Zone                  Read
set -euo pipefail
cd "$(dirname "$0")"

[ -f .env ] && { set -a; . ./.env; set +a; }

API="https://api.cloudflare.com/client/v4"
: "${CF_ACCOUNT_ID:?set CF_ACCOUNT_ID}"
: "${CF_ZONE_ID:?set CF_ZONE_ID}"
: "${SHORT_HOST:?set SHORT_HOST (e.g. links.example.com)}"
ACCOUNT_ID="$CF_ACCOUNT_ID"
ZONE_ID="$CF_ZONE_ID"
HOST="$SHORT_HOST"
ROOT_REDIRECT="${ROOT_REDIRECT:-https://example.com/}"
WORKER="${WORKER_NAME:-meshlinks}"
DRY_RUN="${DRY_RUN:-0}"

: "${CF_EDGE_TOKEN:?set CF_EDGE_TOKEN (Workers Scripts:Edit + Workers KV Storage:Edit + Workers Routes:Edit)}"

cf() { # cf METHOD PATH [json-body]
  local method="$1" path="$2" body="${3:-}"
  if [ -n "$body" ]; then
    curl -sS -X "$method" "$API$path" \
      -H "Authorization: Bearer $CF_EDGE_TOKEN" \
      -H "Content-Type: application/json" --data "$body"
  else
    curl -sS -X "$method" "$API$path" -H "Authorization: Bearer $CF_EDGE_TOKEN"
  fi
}

py() { python3 -c "$1"; }

echo "== preflight =="
OUT="$(cf GET "/accounts/$ACCOUNT_ID/storage/kv/namespaces?per_page=5")"
if [ "$(printf '%s' "$OUT" | py 'import sys,json; print(json.load(sys.stdin).get("success"))')" != "True" ]; then
  printf '%s\n' "$OUT" | py 'import sys,json; d=json.load(sys.stdin); print("ERROR:", [e.get("message") for e in d.get("errors") or []])'
  echo "Token lacks Workers KV Storage:Edit (or Account Settings:Read). Fix permissions and retry."
  exit 1
fi
echo "token ok"

echo "== KV namespace =="
KV_ID="$(cf GET "/accounts/$ACCOUNT_ID/storage/kv/namespaces?per_page=100" \
  | py "import sys,json
d=json.load(sys.stdin)
for n in d.get('result') or []:
    if n['title']=='$WORKER': print(n['id']); break")"
if [ -z "$KV_ID" ]; then
  if [ "$DRY_RUN" = "1" ]; then
    echo "would create KV namespace '$WORKER'"; KV_ID="<new>"
  else
    KV_ID="$(cf POST "/accounts/$ACCOUNT_ID/storage/kv/namespaces" "{\"title\":\"$WORKER\"}" \
      | py 'import sys,json; d=json.load(sys.stdin); print((d.get("result") or {}).get("id",""))')"
    [ -n "$KV_ID" ] || { echo "failed to create KV namespace"; exit 1; }
    echo "created KV namespace $KV_ID"
  fi
else
  echo "KV namespace exists: $KV_ID"
fi

echo "== link token =="
if [ -z "${LINK_TOKEN:-}" ] && [ -f .env ]; then
  LINK_TOKEN="$(sed -n 's/^LINK_TOKEN=//p' .env | tail -1)"
fi
if [ -z "${LINK_TOKEN:-}" ]; then
  LINK_TOKEN="$(openssl rand -hex 24)"
  if [ "$DRY_RUN" != "1" ]; then
    printf 'LINK_TOKEN=%s\n' "$LINK_TOKEN" >> .env
    echo "generated LINK_TOKEN (saved to shortener/.env)"
  else
    echo "would generate LINK_TOKEN"
  fi
fi

echo "== upload worker =="
if [ "$DRY_RUN" = "1" ]; then
  echo "would upload $WORKER (LINKS -> $KV_ID, ROOT_REDIRECT=$ROOT_REDIRECT)"
else
  META="$(py "import json; print(json.dumps({'main_module':'worker.js','compatibility_date':'2026-01-01','bindings':[{'type':'kv_namespace','name':'LINKS','namespace_id':'$KV_ID'},{'type':'plain_text','name':'ROOT_REDIRECT','text':'$ROOT_REDIRECT'}]}))")"
  OUT="$(curl -sS -X PUT "$API/accounts/$ACCOUNT_ID/workers/scripts/$WORKER" \
    -H "Authorization: Bearer $CF_EDGE_TOKEN" \
    -F "metadata=$META;type=application/json" \
    -F "worker.js=@worker.js;type=application/javascript+module")"
  printf '%s' "$OUT" | py 'import sys,json; d=json.load(sys.stdin); print("upload:", "ok" if d.get("success") else [e.get("message") for e in d.get("errors") or []])'
  printf '%s' "$OUT" | py 'import sys,json; sys.exit(0 if json.load(sys.stdin).get("success") else 1)' \
    || { echo "worker upload failed"; exit 1; }

  OUT="$(cf PUT "/accounts/$ACCOUNT_ID/workers/scripts/$WORKER/secrets" \
    "{\"name\":\"LINK_TOKEN\",\"type\":\"secret_text\",\"text\":\"$LINK_TOKEN\"}")"
  printf '%s' "$OUT" | py 'import sys,json; d=json.load(sys.stdin); print("secret:", "ok" if d.get("success") else [e.get("message") for e in d.get("errors") or []])'
fi

echo "== worker routes =="
ROUTES="$(cf GET "/zones/$ZONE_ID/workers/routes" | py 'import sys,json; d=json.load(sys.stdin); print("\n".join(r["pattern"] for r in (d.get("result") or [])))')"
for p in "$HOST/q/*" "$HOST/f/*" "$HOST/api/link"; do
  if printf '%s\n' "$ROUTES" | grep -qx "$p"; then
    echo "route exists: $p"
  elif [ "$DRY_RUN" = "1" ]; then
    echo "would add route: $p -> $WORKER"
  else
    OUT="$(cf POST "/zones/$ZONE_ID/workers/routes" "{\"pattern\":\"$p\",\"script\":\"$WORKER\"}")"
    printf '%s' "$OUT" | py 'import sys,json; d=json.load(sys.stdin); print("route:", "ok" if d.get("success") else [e.get("message") for e in d.get("errors") or []])'
  fi
done

echo "== scope existing redirect rules =="
RULESETS="$(cf GET "/zones/$ZONE_ID/rulesets?phase=http_request_dynamic_redirect")"
printf '%s' "$RULESETS" | py "import sys,json
d=json.load(sys.stdin)
if not d.get('success'):
    print('skip:', [e.get('message') for e in d.get('errors') or []])
else:
    print('rulesets:', [(r.get('id'), len(r.get('rules') or [])) for r in d.get('result') or []])"

if [ "$DRY_RUN" = "1" ]; then
  printf '%s' "$RULESETS" | py "import sys,json
d=json.load(sys.stdin)
for rs in d.get('result') or []:
    for r in rs.get('rules') or []:
        print(' rule:', r.get('action'), '|', r.get('expression'))"
  echo "dry run: stopping before rule rewrite"
  exit 0
fi

TS="$(date +%Y%m%d-%H%M%S)"
printf '%s' "$RULESETS" > "backup-redirect-rules-$TS.json"
echo "backup: shortener/backup-redirect-rules-$TS.json"

printf '%s' "$RULESETS" | py "import sys,json
d=json.load(sys.stdin)
EXCL=['/q/','/f/','/api/link']
out=[]
for rs in d.get('result') or []:
    changed=False
    for r in rs.get('rules') or []:
        if r.get('action')!='redirect': continue
        expr=r.get('expression') or ''
        if any(x in expr for x in EXCL): continue
        if '$HOST' not in expr and expr not in ('true',''): continue
        extra=''.join(' and not starts_with(http.request.uri.path, \"%s\")' % p for p in EXCL)
        r['expression']=('(%s)' % (expr or 'true')) + extra
        changed=True
    if changed:
        path='/tmp/meshlinks-ruleset-%s.json' % rs['id']
        with open(path,'w') as f:
            json.dump({'name':rs.get('name'),'description':rs.get('description') or '','rules':rs['rules'],'phase':rs.get('phase')}, f)
        out.append('%s %s' % (rs['id'], path))
    else:
        print('unchanged:', rs['id'])
print('\n'.join(out))
" > /tmp/meshlinks-rulesets.txt

while read -r ID PATCH_JSON; do
  [ -n "${ID:-}" ] || continue
  OUT="$(curl -sS -X PUT "$API/zones/$ZONE_ID/rulesets/$ID" \
    -H "Authorization: Bearer $CF_EDGE_TOKEN" \
    -H "Content-Type: application/json" \
    --data @"$PATCH_JSON")"
  printf '%s' "$OUT" | py 'import sys,json; d=json.load(sys.stdin); print("  ruleset updated:", "ok" if d.get("success") else [e.get("message") for e in d.get("errors") or []])'
done < /tmp/meshlinks-rulesets.txt

echo
echo "== done =="
echo "short links: https://$HOST/q/<slug>  https://$HOST/f/<slug>"
echo "add to your poller environment:"
echo "  SHORT_BASE=https://$HOST"
echo "  SHORT_API_TOKEN=$LINK_TOKEN"