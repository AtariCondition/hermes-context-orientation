#!/usr/bin/env python3
"""subtask_model_audit — 90-day audit of auxiliary/subtask model assignments.

Looks at where the *non-main* model work actually ran (session_model_usage task
names: background_review, compression, approval, prompt_suggestion, vision,
title_generation, ...), compares it with the policy (aux/background work on the
cheap DeepInfra tier; agent crons pinned), flags drift, and posts a digest to
Hermes Post with the meeting invite.

Reads: every profile's state.db (default + named profiles), each
config.yaml auxiliary section, each cron jobs.json, models_dev_cache.json prices.

Usage: subtask_model_audit.py [--days 90] [--dry]
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from kit_common import notify, profile_homes

HERMES = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
PROFILES = profile_homes()


def main_provider(home: Path) -> str:
    try:
        import yaml
        cfg = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8")) or {}
        return str(((cfg.get("model") or {}).get("provider") or "")).strip()
    except Exception:
        return ""


MAIN_PROVIDERS = {p for p in (main_provider(h) for h in PROFILES.values()) if p}


def price_for(model: str):
    try:
        cache = json.loads((HERMES / "models_dev_cache.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    hit = {}

    def walk(o):
        if isinstance(o, dict):
            if o.get("id") == model and isinstance(o.get("cost"), dict):
                hit.update(o["cost"])
                return True
            return any(walk(v) for v in o.values())
        if isinstance(o, list):
            return any(walk(x) for x in o)
        return False

    if walk(cache) and hit:
        return (hit.get("input", 0), hit.get("output", 0), hit.get("cache_read", 0) or 0)
    return None


def cost_usd(model, i, o, c, est):
    if est:
        return est
    p = price_for(model)
    if not p:
        return 0.0
    return i * p[0] / 1e6 + o * p[1] / 1e6 + c * p[2] / 1e6


def aux_config(home: Path) -> dict:
    """auxiliary.* provider/model from a profile's config.yaml (best-effort)."""
    out = {}
    try:
        import yaml
        cfg = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8")) or {}
        aux = cfg.get("auxiliary") or {}
        for k, v in aux.items():
            if isinstance(v, dict):
                out[k] = {"provider": v.get("provider", ""), "model": v.get("model", "")}
    except Exception:
        pass
    return out


def cron_pins(home: Path) -> list[dict]:
    out = []
    try:
        d = json.loads((home / "cron" / "jobs.json").read_text(encoding="utf-8"))
    except Exception:
        return out
    items = d if isinstance(d, list) else d.get("jobs", d)
    if isinstance(items, dict):
        items = list(items.values())
    for j in items:
        if not isinstance(j, dict) or not j.get("name"):
            continue
        out.append({
            "name": j.get("name"), "no_agent": bool(j.get("no_agent")),
            "model": j.get("model") or "", "provider": j.get("provider") or "",
        })
    return out


def worker_tier(home: Path):
    """(provider, model) for the escalation 'worker' tier, model_map first then model_aliases."""
    try:
        import yaml
        cfg = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8")) or {}
    except Exception:
        return None
    dm = (((cfg.get("delegation") or {}).get("backends") or {}).get("model_map") or {})
    for o in dm.get("options") or []:
        if isinstance(o, dict) and o.get("name") == "worker" and o.get("model"):
            return (o.get("provider") or "", o["model"])
    a = ((cfg.get("model_aliases") or {}).get("worker"))
    if isinstance(a, dict) and a.get("model"):
        return (a.get("provider") or "", a["model"])
    return None


def main(argv: list[str]) -> int:
    days = 90
    dry = "--dry" in argv
    if "--days" in argv:
        days = int(argv[argv.index("--days") + 1])
    cutoff = time.time() - days * 86400

    rows = []
    for prof, home in PROFILES.items():
        db = home / "state.db"
        if not db.exists():
            continue
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            q = """select coalesce(nullif(task,''),'(main)') t, model, billing_provider,
                          sum(api_call_count), sum(input_tokens), sum(output_tokens),
                          sum(cache_read_tokens), sum(estimated_cost_usd)
                   from session_model_usage where last_seen >= ? group by 1,2,3"""
            for r in con.execute(q, (cutoff,)):
                rows.append((prof,) + tuple(r))
            con.close()
        except Exception as e:
            print(f"[warn] {prof}: {e}", file=sys.stderr)

    agg = defaultdict(lambda: [0, 0, 0, 0, 0.0])  # calls, in, out, cache, cost
    for prof, task, model, prov, calls, i, o, c, est in rows:
        key = (prof, task, model, prov or "")
        a = agg[key]
        a[0] += calls or 0
        a[1] += i or 0
        a[2] += o or 0
        a[3] += c or 0
        a[4] += cost_usd(model, i or 0, o or 0, c or 0, est or 0)

    aux_tasks = sorted({k[1] for k in agg if k[1] != "(main)"})
    lines = [f"Model-assignment audit — last {days} days", ""]
    lines.append(f"Profiles: {', '.join(PROFILES)}")
    lines.append("")

    # observed table: aux tasks
    lines.append("## Auxiliary tasks — observed")
    lines.append("")
    lines.append("| task | profile | model | provider | calls | in | out | cost |")
    lines.append("|---|---|---|---|---:|---:|---:|---:|")
    for k, v in sorted(agg.items(), key=lambda kv: -kv[1][4]):
        prof, task, model, prov = k
        if task == "(main)":
            continue
        lines.append(f"| {task} | {prof} | {model} | {prov or '?'} | {v[0]:,} | {v[1]/1e6:.2f}M | {v[2]/1e6:.2f}M | ${v[4]:.4f} |")
    lines.append("")

    # flags
    flags = []
    for k, v in agg.items():
        prof, task, model, prov = k
        if task != "(main)" and prov in MAIN_PROVIDERS:
            flags.append(f"{task} ({prof}) ran on {prov} — {v[0]} calls, ~${v[4]:.2f}")
    for prof, home in PROFILES.items():
        for t, cfg in aux_config(home).items():
            if cfg.get("provider") in ("auto", ""):
                flags.append(f"auxiliary.{t} in {prof} has provider={cfg.get('provider')!r} (falls back to main)")
        tier = worker_tier(home)
        for j in cron_pins(home):
            if j["no_agent"]:
                continue
            if not j["model"]:
                flags.append(f"cron {j['name']} ({prof}) is agent-mode with no model pin")
            elif tier and j["model"] != tier[1]:
                flags.append(f"cron {j['name']} ({prof}) model {j['model']} != escalation tier 'worker' ({tier[1]}) — run model_assign_sync.py")
    lines.append("## Flags")
    if flags:
        lines += [f"- {f}" for f in sorted(set(flags))]
    else:
        lines.append("- none — no aux task on the main provider, no unpinned agent cron")
    lines.append("")

    # main spend for context
    main_cost = sum(v[4] for k, v in agg.items() if k[1] == "(main)")
    aux_cost = sum(v[4] for k, v in agg.items() if k[1] != "(main)")
    lines.append("## Totals")
    lines.append(f"- main sessions: ${main_cost:.2f}")
    lines.append(f"- auxiliary/subtask: ${aux_cost:.2f} across {len(aux_tasks)} tasks")
    lines.append("")

    lines.append("## Questions for the meeting")
    lines.append(f"- Are the auxiliary tasks ({', '.join(aux_tasks) or 'none'}) still on DeepInfra, or did one drift back to the main model?")
    lines.append("- Did `background_review` quality hold on DeepSeek V4.1 Flash, or does any task need a stronger tier?")
    lines.append("- Should `display.prompt_suggestions` stay on (it runs on the session model)?")
    lines.append("- Any agent cron that deserves the main model rather than the pinned cheap tier?")
    lines.append("- Any new profile or cron added since the pin that did not get the pin?")
    lines.append("")
    lines.append("Reply in this thread to hold the meeting; say 'refresh' for fresh numbers.")
    body = "\n".join(lines)

    if dry:
        print(body)
        return 0
    notify("digest", f"Model-assignment audit — {datetime.now(timezone.utc).strftime('%Y-%m-%d')}", body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
