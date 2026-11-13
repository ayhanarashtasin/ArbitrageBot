#!/usr/bin/env bash
set -euo pipefail
DIR="${ARBITRAGE_BOT_DIR:-/root/ArbitrageBot}"
LOGS="$DIR/logs"
LINKFILE="$DIR/data/tunnel.url"
mkdir -p "$LOGS" "$DIR/data"

# Load .env if present
if [ -f "$DIR/.env" ]; then
    set -a
    source "$DIR/.env"
    set +a
fi

if [ -z "${CLOUDFLARE_TUNNEL_TOKEN:-}" ] || [ -z "${PUBLIC_DASHBOARD_URL:-}" ] || [ "${CLOUDFLARE_ACCESS_PROTECTED:-false}" != "true" ]; then
    echo "Refusing a public tunnel: configure a named tunnel, PUBLIC_DASHBOARD_URL, and Cloudflare Access first." >&2
    echo "Set CLOUDFLARE_ACCESS_PROTECTED=true only after verifying the Access policy; otherwise use an SSH tunnel." >&2
    exit 1
fi
echo "$PUBLIC_DASHBOARD_URL" > "$LINKFILE"
exec /usr/local/bin/cloudflared tunnel --protocol http2 --no-autoupdate run --token "$CLOUDFLARE_TUNNEL_TOKEN"
