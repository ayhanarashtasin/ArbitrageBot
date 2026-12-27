import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

import pytest

from app.tools import health_check


@pytest.mark.parametrize("ok,expected", [(True, 0), (False, 1), (None, 1)])
def test_container_health_check_reads_the_health_body(monkeypatch, ok, expected):
    class Response(io.BytesIO):
        status = 200

    monkeypatch.setattr(health_check, "urlopen", lambda *a, **k: Response(json.dumps({"ok": ok}).encode()))
    assert health_check.main() == expected


def test_management_script_never_unlinks_the_os_lock():
    source = Path("scripts/bot").read_text(encoding="utf-8")
    assert 'rm -f "$DIR/data/bot.lock"' not in source


def test_unprotected_quick_tunnel_is_refused_before_cloudflared_runs(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLOUDFLARE_") and k != "PUBLIC_DASHBOARD_URL"}
    env["ARBITRAGE_BOT_DIR"] = tmp_path.as_posix()
    bash = "bash"
    if os.name == "nt":
        # The system bash.exe may be a WSL launcher with no Linux distribution.
        git = shutil.which("git")
        git_bash = Path(git).parents[1] / "bin" / "bash.exe" if git else None
        if git_bash and git_bash.is_file():
            bash = str(git_bash)
        # Give the actual tunnel script a POSIX venv layout backed by the test interpreter.
        python = tmp_path / ".venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text(f'#!/bin/sh\nexec {shlex.quote(Path(sys.executable).as_posix())} "$@"\n',
                          encoding="utf-8", newline="\n")
    result = subprocess.run([bash, "scripts/run-tunnel.sh"], env=env, capture_output=True, text=True)
    assert result.returncode == 1 and "Refusing a public tunnel" in result.stderr
    assert not (tmp_path / "data/tunnel.url").exists()
