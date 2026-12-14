#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
source .env.local

: "${RELAY_KEY:?Missing RELAY_KEY}"

delay="${1:-15}"

echo "Sending Telegram test in $delay seconds..."
sleep "$delay"

printf '%s' "$RELAY_KEY" | curl -fsS -G \
  'https://ticket-buzz-grok-relay.samuelpl0888.workers.dev/grok-alert' \
  --data-urlencode 'k@-' \
  --data-urlencode 'text=TICKETS — 🧪 WRIST VIBRATION TEST' \
  -w '\nHTTP %{http_code}\n'
