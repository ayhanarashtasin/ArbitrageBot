#!/usr/bin/env bash
set -euo pipefail
DIR="${ARBITRAGE_BOT_DIR:-/root/ArbitrageBot}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="$DIR/.venv/bin/python"
if [ ! -x "$PYTHON" ]; then
    PYTHON="$SCRIPT_DIR/.venv/bin/python"
fi
if [ ! -x "$PYTHON" ]; then
    PYTHON="python3"
fi

exec "$PYTHON" - "$DIR" <<'PY'
import os
import sys
from pathlib import Path

from dotenv import dotenv_values

root = Path(sys.argv[1])
config = {**os.environ, **dotenv_values(root / ".env")}
token = config.get("CLOUDFLARE_TUNNEL_TOKEN")
url = config.get("PUBLIC_DASHBOARD_URL")
if not token or not url or config.get("CLOUDFLARE_ACCESS_PROTECTED") != "true":
    print("Refusing a public tunnel: configure a named tunnel, PUBLIC_DASHBOARD_URL, and Cloudflare Access first.",
          file=sys.stderr)
    print("Set CLOUDFLARE_ACCESS_PROTECTED=true only after verifying the Access policy; otherwise use an SSH tunnel.",
          file=sys.stderr)
    sys.exit(1)  # the service deliberately does not restart on an unconfigured tunnel

link = root / "data" / "tunnel.url"
link.parent.mkdir(parents=True, exist_ok=True)
link.write_text(f"{url}\n", encoding="utf-8")
cloudflared = "/usr/local/bin/cloudflared"
os.execve(cloudflared, [cloudflared, "tunnel", "--protocol", "http2", "--no-autoupdate", "run"],
          {**os.environ, "TUNNEL_TOKEN": token})
PY
