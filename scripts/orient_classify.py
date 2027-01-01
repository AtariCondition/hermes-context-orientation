#!/usr/bin/env python3
"""orient_classify — weekly cleanup + classification for the context-orientation index.

Runs by Hermes cron (no_agent) once a week. Two jobs:

  1. CLEANUP   drop index entries whose path no longer exists.
  2. CLASSIFY  grow the index from the week's user messages, two ways:
       * record-driven  — a record (project file / skill) whose name or H1 heading
                          the user actually said this week becomes an alias for it;
       * message-driven — a proper-noun phrase the user typed that matches exactly
                          one record becomes an alias for that record.

Auto-add rules (deliberate, capped, logged):
  - multi-word phrases need 1 mention; single words need >= 2;
  - the phrase must not already be an alias;
  - the target path must exist; record match must be unique;
  - at most MAX_ADDS per run (highest mention count first).

Everything it does is appended to classifier-log.jsonl next to aliases.json.
A one-line digest goes to Hermes Post (when HERMES_POST_PY is set) or stdout.

Usage: orient_classify.py [--days 7] [--dry] [--verbose]
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from kit_common import notify

HOME = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
DATA = HOME / "plugin-data" / "context-orientation"
ALIASES = DATA / "aliases.json"
LOG = DATA / "classifier-log.jsonl"
CANDIDATES = DATA / "candidates.json"
STATE_DB = HOME / "state.db"

RECORD_ROOTS = [
    str(HOME / "projects"),
    str(HOME / "skills"),
]
RECORD_SUFFIXES = {".md", ".yaml", ".yml"}
SKIP_DIRS = {".git", "workspaces", "node_modules", "__pycache__", "cache", ".venv", "venv"}
MAX_ADDS = 10

GENERIC = {
    "readme", "index", "notes", "note", "skill", "project", "projects", "brief",
    "config", "data", "assets", "script", "kanban", "hermes", "agent", "board",
    "open", "loops", "the", "and", "for", "with", "this", "that", "summary",
    "license", "changelog", "spec", "plan", "rules", "house", "intake",
}
SENTENCE_STARTERS = {
    "the", "this", "that", "it", "we", "i", "you", "a", "an", "and", "but", "so",
    "if", "when", "what", "is", "are", "do", "does", "can", "should", "yes", "no",
    "why", "how", "here", "there", "just", "now", "ok", "okay", "one", "two",
}

CONTEXT_BLOCK = re.compile(r"<context-orientation>.*?</context-orientation>", re.S)
OOB_BLOCK = re.compile(r"\[OUT-OF-BAND USER MESSAGE.*?\[/OUT-OF-BAND USER MESSAGE\]", re.S)
KANBAN_NOTE = re.compile(r"^\[kanban\] Task ", re.M)
CAP_PHRASE = re.compile(r"\b([A-Z][A-Za-z0-9]+(?:\s+[A-Z][A-Za-z0-9]+){0,3})\b")
QUOTED = re.compile(r"[\"“']([A-Za-z][A-Za-z0-9 \-]{2,40})[\"”']")
TAG = re.compile(r"^\[([A-Za-z][A-Za-z0-9 &\-\/]{2,40})\]\s*")
H1 = re.compile(r"^#\s+(.{3,80})$", re.M)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log_event(rec: dict) -> None:
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:  # pragma: no cover
        print(f"[warn] log failed: {e}", file=sys.stderr)


# ------------------------------------------------------------------ index

def load_aliases() -> dict:
    try:
        return json.loads(ALIASES.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": 1, "entries": []}


def save_aliases(data: dict) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    ALIASES.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def all_aliases(data: dict) -> set[str]:
    return {a.lower() for e in data.get("entries", []) for a in e.get("aliases", [])}


def add_alias(data: dict, alias: str, path: str, note: str) -> bool:
    """Add alias to the entry for `path`, creating the entry if needed."""
    alias = alias.strip().lower()
    if not alias or len(alias) < 4 or alias in all_aliases(data):
        return False
    for e in data.get("entries", []):
        if e.get("path") == path:
            e.setdefault("aliases", []).append(alias)
            if not e.get("note") and note:
                e["note"] = note
            return True
    eid = re.sub(r"[^a-z0-9]+", "-", alias).strip("-")[:48] or "entry"
    base, i = eid, 2
    while any(e.get("id") == eid for e in data.get("entries", [])):
        eid = f"{base}-{i}"
        i += 1
    data.setdefault("entries", []).append(
        {"id": eid, "aliases": [alias], "path": path, "note": note})
    return True


# ---------------------------------------------------------------- messages

def user_text(days: int) -> str:
    cutoff = time.time() - days * 86400
    con = sqlite3.connect(f"file:{STATE_DB}?mode=ro", uri=True)
    rows = con.execute(
        "select content from messages where role='user' and timestamp > ?", (cutoff,)
    ).fetchall()
    con.close()
    parts = []
    for (c,) in rows:
        if not c:
            continue
        t = CONTEXT_BLOCK.sub("", c)
        t = OOB_BLOCK.sub("", t)
        if KANBAN_NOTE.search(t):
            continue
        parts.append(t)
    return "\n".join(parts)


def mentions(text: str, phrase: str) -> int:
    return len(re.findall(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", text, re.I))


def cap_mentions(text: str, phrase: str) -> int:
    """Occurrences written with a capital first letter (proper-noun evidence)."""
    return len(re.findall(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", text))


def qualifies(text: str, phrase: str, n: int, toks: list[str]) -> bool:
    """Common precision gate for a candidate phrase."""
    if len(toks) == 1:
        if n < 2:
            return False
        cap = cap_mentions(text, phrase)
        return cap >= 1 and cap * 2 >= n
    return n >= 1


# ----------------------------------------------------------------- records

def scan_records() -> list[dict]:
    out = []
    for root in RECORD_ROOTS:
        rp = Path(root)
        if not rp.exists():
            continue
        for p in rp.rglob("*"):
            if p.suffix.lower() not in RECORD_SUFFIXES or not p.is_file():
                continue
            if any(part in SKIP_DIRS for part in p.parts):
                continue
            try:
                size = p.stat().st_size
            except OSError:
                continue
            if size < 40 or size > 400_000:
                continue
            phrases: list[str] = []
            stem = p.stem
            if stem.lower() not in {"index", "readme", "skill", "config", "__init__"}:
                s = stem.replace("_", " ").replace("-", " ").strip()
                if 4 <= len(s) <= 60:
                    phrases.append(s)
            title = ""
            try:
                head = p.read_text(encoding="utf-8", errors="ignore")[:4000]
            except OSError:
                head = ""
            m = H1.search(head)
            if m:
                title = m.group(1).strip()
                t = TAG.sub("", title)
                t = re.split(r"\s+[—–-]\s+|\s*\(|:", t)[0].strip()
                if 4 <= len(t) <= 60:
                    phrases.append(t)
                tm = TAG.match(title)
                if tm and 4 <= len(tm.group(1).strip()) <= 40:
                    phrases.append(tm.group(1).strip())
            if p.name == "SKILL.md":
                # skill name from its frontmatter `name:` line
                fm = re.search(r"^name:\s*[\"']?([a-z0-9\-_]+)", head, re.M)
                if fm:
                    s = fm.group(1).replace("-", " ").replace("_", " ")
                    if 4 <= len(s) <= 60:
                        phrases.append(s)
            if not phrases:
                continue
            out.append({
                "path": str(p),
                "phrases": sorted({x for x in phrases if x}),
                "title": (title or stem)[:120],
            })
    return out


def norm_tokens(s: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", s.lower()) if len(t) >= 2]


# ------------------------------------------------------------------ main

def run(days: int = 7, dry: bool = False, verbose: bool = False) -> int:
    data = load_aliases()
    entries = data.get("entries", [])
    existing = all_aliases(data)
    added: list[dict] = []
    dropped: list[str] = []

    # 1. cleanup
    kept = []
    for e in entries:
        p = e.get("path", "")
        if p and Path(p).exists():
            kept.append(e)
        else:
            dropped.append(f"{e.get('id')} → {p}")
    if dropped:
        data["entries"] = kept
        entries = kept

    # 2. classify
    text = user_text(days)
    records = scan_records()
    if verbose:
        print(f"[info] user text chars={len(text)} records={len(records)} aliases={len(existing)}")

    # 2a. record-driven
    cands: dict[str, dict] = {}
    for r in records:
        for ph in r["phrases"]:
            key = ph.lower().strip()
            if key in existing or key in cands:
                continue
            toks = norm_tokens(key)
            if not toks or len(key) < 4 or key in GENERIC:
                continue
            if all(t in GENERIC for t in toks):
                continue
            n = mentions(text, ph)
            if n == 0 or not qualifies(text, ph, n, toks):
                continue
            cands[key] = {"alias": key, "path": r["path"], "note": r["title"],
                          "mentions": n, "source": "record"}

    # 2b. message-driven
    for m in CAP_PHRASE.finditer(text):
        ph = m.group(1).strip()
        toks = norm_tokens(ph)
        if len(toks) < 2 and (len(toks) == 0 or len(toks[0]) < 4):
            continue
        if toks[0] in SENTENCE_STARTERS or ph.lower() in existing or ph.lower() in cands:
            continue
        if ph.lower() in GENERIC:
            continue
        n = mentions(text, ph)
        if not qualifies(text, ph, n, toks):
            continue
        # find records whose phrases contain all candidate tokens
        hits = []
        for r in records:
            for rp in r["phrases"]:
                rt = set(norm_tokens(rp))
                if rt and set(toks) <= rt and len(rt) <= len(toks) + 2:
                    hits.append((r["path"], r["title"], rp))
        paths = {h[0] for h in hits}
        if len(paths) == 1:
            path, title, rp = hits[0]
            cands[ph.lower()] = {"alias": ph.lower(), "path": path, "note": title,
                                 "mentions": n, "source": "message"}

    ranked = sorted(cands.values(), key=lambda c: (-c["mentions"], c["alias"]))
    if dropped and not dry:
        save_aliases(data)
        log_event({"ts": now_iso(), "dropped": dropped})

    if not dry:
        DATA.mkdir(parents=True, exist_ok=True)
        CANDIDATES.write_text(json.dumps(
            {"generated_at": now_iso(), "days": days, "candidates": ranked},
            ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    if verbose:
        print(f"[info] user_chars={len(text)} records={len(records)} "
              f"candidates={len(ranked)} dropped={len(dropped)}")
        for c in ranked:
            print(f"  {c['mentions']:3d}  {c['source'][:7]:7s}  {c['alias']!r:32s} -> {c['path']}")
        if dropped:
            print("  dropped:", dropped)
    return 0


def apply(names: list[str]) -> int:
    """Apply accepted candidates (by alias string) from candidates.json."""
    data = load_aliases()
    cands = {}
    if CANDIDATES.exists():
        for c in json.loads(CANDIDATES.read_text(encoding="utf-8")).get("candidates", []):
            cands[c["alias"].lower()] = c
    added, skipped = [], []
    for raw in names:
        key = raw.strip().strip("\"'").lower()
        c = cands.get(key)
        if not c or not Path(c["path"]).exists():
            skipped.append(key)
            continue
        if add_alias(data, c["alias"], c["path"], c.get("note", "")[:110]):
            added.append(c)
        else:
            skipped.append(key)
    if added:
        save_aliases(data)
        log_event({"ts": now_iso(), "added": added})
    print(json.dumps({"added": [a["alias"] for a in added], "skipped": skipped}))
    if added:
        lines = [f"Context orientation — aliases added ({len(added)})", ""]
        lines += [f'- "{a["alias"]}" → {a["path"]}  ({a["mentions"]} mention(s))' for a in added]
        lines += ["", f"Index now: {len(data.get('entries', []))} entries, "
                      f"{len(all_aliases(data))} aliases."]
        body = "\n".join(lines)
        if os.environ.get("ORIENT_DRY") != "1":
            notify("digest", "Context orientation — aliases added", body)
    return 0


def main(argv: list[str]) -> int:
    if argv and argv[0] == "apply":
        names = argv[1:]
        if "--file" in names:
            i = names.index("--file")
            names = names[:i] + [l.strip() for l in Path(names[i + 1]).read_text().splitlines()
                                 if l.strip()]
        return apply(names)
    days = 7
    dry = "--dry" in argv
    verbose = "--verbose" in argv
    if "--days" in argv:
        days = int(argv[argv.index("--days") + 1])
    return run(days=days, dry=dry, verbose=verbose)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
