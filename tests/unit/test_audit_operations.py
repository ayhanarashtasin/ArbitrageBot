import io
import json
import os
from pathlib import Path
import subprocess

import pytest

from app.tools import health_check


@pytest.mark.parametrize("ok,expected", [(True, 0), (False, 1), (None, 1)])
def test_container_health_check_reads_the_health_body(monkeypatch, ok, expected):
    class Response(io.BytesIO):
        status = 200

    monkeypatch.setattr(health_check, "urlopen", lambda *a, **k: Response(json.dumps({"ok": ok}).encode()))
    assert health_check.main() == expected


def test_management_script_never_unlinks_the_os_lock():
    source = Path("scripts/bot").read_text()
    assert 'rm -f "$DIR/data/bot.lock"' not in source


def test_unprotected_quick_tunnel_is_refused_before_cloudflared_runs(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLOUDFLARE_") and k != "PUBLIC_DASHBOARD_URL"}
    env["ARBITRAGE_BOT_DIR"] = str(tmp_path)
    result = subprocess.run(["bash", "scripts/run-tunnel.sh"], env=env, capture_output=True, text=True)
    assert result.returncode == 1 and "Refusing a public tunnel" in result.stderr
    assert not (tmp_path / "data/tunnel.url").exists()
