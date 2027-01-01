"""Shared helpers for the context-orientation kit scripts.

HOME resolution and profile discovery work off $HERMES_HOME (or ~/.hermes),
so the scripts run unchanged in the default profile and every named profile.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))


def profile_homes() -> dict[str, Path]:
    """Default home + every named profile under <root>/profiles/*.

    Works whether $HERMES_HOME is the root ("default") home or a named profile
    (<root>/profiles/<name>): the root is found from the path in both cases.
    """
    home = hermes_home().resolve()
    root = home.parent.parent if home.parent.name == "profiles" else home
    out: dict[str, Path] = {}
    if (root / "config.yaml").exists() or (root / "state.db").exists():
        out["default"] = root
    pdir = root / "profiles"
    if pdir.is_dir():
        for p in sorted(pdir.iterdir()):
            if p.is_dir() and ((p / "config.yaml").exists() or (p / "state.db").exists()):
                out[p.name] = p
    if not out:
        out["default"] = home
    return out


def notify(kind: str, subject: str, body: str) -> None:
    """Post to Hermes Post when HERMES_POST_PY points at a post.py-compatible script;
    otherwise print to stdout (so a no_agent cron delivers it verbatim)."""
    post = os.environ.get("HERMES_POST_PY", "")
    if post and Path(post).exists():
        r = subprocess.run(
            ["python3", post, "send", "--kind", kind, "--subject", subject, "--body-file", "-"],
            input=body, text=True, capture_output=True, timeout=60)
        if r.returncode == 0:
            return
        print(f"[warn] post failed: {r.stderr.strip()[:200]}", file=sys.stderr)
    print(subject)
    print(body)
