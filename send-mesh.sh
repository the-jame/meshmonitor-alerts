#!/usr/bin/env bash
# Send an arbitrary message over the mesh through MeshMonitor's REST API v1.
#
# Usage:
#   ./send-mesh.sh "hello from the API"          # uses MESHTASTIC_CHANNEL or 0
#   ./send-mesh.sh "hello" 2                     # force a channel
#   MESH_BASE=http://meshmonitor:3001 ./send-mesh.sh "hi"
#
# Environment:
#   MM_API_TOKEN             MeshMonitor API token (mm_v1_...)
#   MESHMONITOR_URL          MeshMonitor base URL (default http://meshmonitor:3001)
#   MESHMONITOR_SOURCE_ID    Source id or "default"
#   MESHTASTIC_CHANNEL       Default channel when the second argument is omitted

set -euo pipefail

cd "$(dirname "$0")"

# Load .env without exporting everything.
if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

TOKEN="${MM_API_TOKEN:-}"
BASE="${MESH_BASE:-${MESHMONITOR_URL:-http://meshmonitor:3001}}"
SOURCE="${MESH_SOURCE:-${MESHMONITOR_SOURCE_ID:-default}}"
CHANNEL="${2:-${MESHTASTIC_CHANNEL:-0}}"

if [[ -z "$TOKEN" ]]; then
  echo "ERROR: MM_API_TOKEN is not set. Add it to .env:" >&2
  echo "  MM_API_TOKEN=mm_v1_..." >&2
  echo "Generate one in MeshMonitor: user menu > API Token > Generate API Token" >&2
  exit 1
fi

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 \"message text\" [channel]" >&2
  exit 1
fi

TEXT="$1"

# Build JSON safely with python (handles quotes/newlines/UTF-8).
BODY=$(TEXT="$TEXT" CHANNEL="$CHANNEL" python3 -c '
import json, os
print(json.dumps({"text": os.environ["TEXT"], "channel": int(os.environ["CHANNEL"])}))
')

curl -sS -X POST "$BASE/api/v1/sources/$SOURCE/messages" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json" \
  --data "$BODY"
echo