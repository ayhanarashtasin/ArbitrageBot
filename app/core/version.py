"""Which code is running. Audit 2026-11-13 (H3): production ran a working tree five weeks ahead of its last commit,
with no record of what ran when. The startup alert and /health now name the commit and whether the tree had
uncommitted changes, so every deployment can be traced back to (and restored from) git."""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _git(*args: str) -> str | None:
    try:
        done = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def code_version() -> dict:
    """{"commit": short sha or "unknown", "dirty": True/False/None}. Never raises (no git, no repository: unknown)."""
    commit = _git("rev-parse", "--short=12", "HEAD")
    status = _git("status", "--porcelain") if commit else None
    return {"commit": commit or "unknown", "dirty": None if status is None else bool(status)}


def describe(version: dict) -> str:
    dirty = version.get("dirty")
    return f"{version.get('commit', 'unknown')}" + (" + uncommitted changes" if dirty else "" if dirty is False else "")
