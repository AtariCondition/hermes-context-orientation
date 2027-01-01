#!/usr/bin/env python3
"""model_assign_sync — keep auxiliary/cron model assignments derived from the escalation schema.

Source of truth is the tier schema in config.yaml (the same order escalation-guard uses):
  1. delegation.backends.model_map.options  (name -> provider/model/reasoning_effort)
  2. model_aliases.<tier>                    (fallback)

Assignments (tier name -> target):
  * auxiliary.background_review  -> worker   (both profiles)
  * every agent-mode cron (no_agent False)  -> worker (both profiles)

The profile config and cron jobs store a *resolved* provider/model (Hermes cron and
auxiliary blocks do not resolve tier aliases themselves), so this script is the
resolver: run it after a tier's model changes and the assignments follow.
Re-run: `model_assign_sync.py` (apply, silent when nothing drifted) or `--check`.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml

from kit_common import notify, profile_homes

PROFILES = profile_homes()
STATE = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes") / "plugin-data" / "model-assign-sync"
LOG = STATE / "log.jsonl"

# auxiliary tasks that should follow a tier (task -> tier)
AUX_ASSIGN = {"background_review": "worker"}
# cron tier: every agent-mode cron on this tier
CRON_TIER = "worker"


def load_cfg(home: Path) -> dict:
    try:
        return yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def resolve_tier(cfg: dict, tier: str) -> tuple[str, str] | None:
    """(provider, model) for a tier name, escalation-schema order."""
    dm = (((cfg.get("delegation") or {}).get("backends") or {}).get("model_map") or {})
    for o in dm.get("options") or []:
        if isinstance(o, dict) and o.get("name") == tier and o.get("model"):
            return (o.get("provider") or "", o["model"])
    ma = cfg.get("model_aliases") or {}
    a = ma.get(tier) if isinstance(ma, dict) else None
    if isinstance(a, dict) and a.get("model"):
        return (a.get("provider") or "", a["model"])
    if isinstance(a, str) and a:
        return ("", a)
    return None


def run(profile_home: Path, args: list[str]) -> subprocess.CompletedProcess:
    env = dict(os.environ, HERMES_HOME=str(profile_home))
    return subprocess.run(args, capture_output=True, text=True, timeout=60, env=env)


def log(rec: dict) -> None:
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def main(argv: list[str]) -> int:
    check = "--check" in argv
    changes: list[str] = []

    for prof, home in PROFILES.items():
        cfg = load_cfg(home)
        tier = resolve_tier(cfg, CRON_TIER)
        if not tier:
            changes.append(f"{prof}: tier {CRON_TIER!r} not resolvable in config — check delegation model_map")
            continue
        prov, model = tier

        # 1. auxiliary assignments
        aux = cfg.get("auxiliary") or {}
        for task, tname in AUX_ASSIGN.items():
            t = resolve_tier(cfg, tname) or tier
            tp, tm = t
            cur = aux.get(task) if isinstance(aux.get(task), dict) else {}
            if cur.get("provider") == tp and cur.get("model") == tm:
                continue
            changes.append(f"{prof}: auxiliary.{task} {cur.get('provider') or '?'}/{cur.get('model') or '?'} -> {tp}/{tm} (tier {tname})")
            if not check:
                run(home, ["hermes", "config", "set", f"auxiliary.{task}.provider", tp])
                run(home, ["hermes", "config", "set", f"auxiliary.{task}.model", tm])

        # 2. agent-mode crons
        try:
            d = json.loads((home / "cron" / "jobs.json").read_text(encoding="utf-8"))
        except Exception:
            d = {}
        items = d if isinstance(d, list) else d.get("jobs", d)
        if isinstance(items, dict):
            items = list(items.values())
        for j in items:
            if not isinstance(j, dict) or j.get("no_agent") or not j.get("name"):
                continue
            jid = j.get("id") or j.get("job_id")
            if not jid:
                continue
            if j.get("model") == model and j.get("provider") == prov:
                continue
            changes.append(f"{prof}: cron {j['name']} ({jid}) {j.get('model') or 'unpinned'} -> {model}")
            if not check:
                run(home, ["hermes", "cron", "edit", jid, "--model", model, "--provider", prov])

    if changes:
        print("\n".join(changes))
        if not check:
            log({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "changes": changes})
            body = "Model assignments re-derived from the escalation schema (tier worker):\n\n" + "\n".join(
                f"- {c}" for c in changes)
            notify("digest", "Model assignments synced to escalation schema", body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
