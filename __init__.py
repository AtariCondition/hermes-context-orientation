"""Context Orientation — system-level alias router for Hermes Agent.

Principle: an agent is oriented only by what is in the prompt at the moment a
turn is built. Nothing remembers "where we are". This plugin adds one cheap,
deterministic bridge between conversation and the records on disk:

  * Read path — a hand-authored alias index (alias -> path) is matched against
    the new user message. The pre_llm_call hook runs once per user turn, at turn
    admission; on a hit a short POINTER block is appended to that turn's user
    message (never the system prompt, so the cached prefix is untouched). It is
    persisted with the user row and replays in later requests' history until
    compaction, which is deliberate (prompt-cache alignment). The model then
    decides whether to open the file.
  * Write path — every match is appended to inbox.jsonl (zero model cost).
    Promotion of the inbox into the index is deliberate: `/orient add` now, or
    an offline worker later. Nothing writes canon automatically and no model
    call ever runs on the hot path.
  * Cost — nothing matched: ~0 tokens, a few ms. Matched: ~40-90 tokens per
    pointer line (+ the one file the model chooses to read).

Code and data are separate. This directory is the shipped plugin (portable,
publishable). The user's own vocabulary lives in the Hermes data dir:
  $HERMES_HOME/plugin-data/context-orientation/aliases.json   (the index)
  $HERMES_HOME/plugin-data/context-orientation/inbox.jsonl    (match log)
So the plugin can be updated, cloned or shared without touching anyone's index.

Fail-open: any error returns None and the turn proceeds untouched.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger("plugins.context-orientation")

PLUGIN_ID = "context-orientation"
BASE = Path(__file__).resolve().parent


def _resolve_home() -> Path:
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:
        return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")


DATA_DIR = _resolve_home() / "plugin-data" / PLUGIN_ID
ALIASES_PATH = DATA_DIR / "aliases.json"
INBOX_PATH = DATA_DIR / "inbox.jsonl"

MAX_INJECTED_ENTRIES = 4      # pointer lines per turn
MAX_INJECTED_CHARS = 700      # hard cap on the injected block
MAX_INBOX_BYTES = 2 * 1024 * 1024  # rotate (truncate) inbox past 2 MB
MAX_SEEN_TURNS = 256          # turn-id dedupe window

_lock = threading.Lock()
_patterns_cache: dict[str, Any] = {"mtime": None, "patterns": []}
_seen_turns: list[str] = []


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- index load

def load_patterns() -> list[tuple[re.Pattern, str, dict]]:
    """Compiled (pattern, alias, entry) list, re-read only when the file changes."""
    try:
        mtime = ALIASES_PATH.stat().st_mtime_ns
    except FileNotFoundError:
        return []
    with _lock:
        if _patterns_cache["mtime"] == mtime:
            return _patterns_cache["patterns"]
    try:
        data = json.loads(ALIASES_PATH.read_text(encoding="utf-8"))
    except Exception:
        logger.warning("context-orientation: aliases.json unreadable", exc_info=True)
        return []
    patterns: list[tuple[re.Pattern, str, dict]] = []
    for entry in data.get("entries", []):
        if not isinstance(entry, dict) or not entry.get("path"):
            continue
        for alias in entry.get("aliases", []):
            alias = (alias or "").strip()
            if len(alias) < 3:
                continue
            pat = re.compile(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", re.IGNORECASE)
            patterns.append((pat, alias, entry))
    with _lock:
        _patterns_cache["mtime"] = mtime
        _patterns_cache["patterns"] = patterns
    return patterns


def match_text(text: str, limit: int = MAX_INJECTED_ENTRIES) -> list[tuple[str, dict]]:
    """Return [(alias, entry)] for the first `limit` distinct entries that hit.

    Identity is the record's canonical path (not a slugged id): two entries whose
    aliases normalise to the same slug must still be two distinct hits.
    """
    hits: list[tuple[str, dict]] = []
    seen: set[str] = set()
    for pat, alias, entry in load_patterns():
        key = str(entry.get("path") or entry.get("id") or "")
        if key in seen:
            continue
        if pat.search(text):
            seen.add(key)
            hits.append((alias, entry))
            if len(hits) >= limit:
                break
    return hits


# ------------------------------------------------------------------- inbox

def append_inbox(record: dict) -> None:
    """Append one record. Past MAX_INBOX_BYTES the current segment is rotated to
    inbox.jsonl.1 (one previous segment kept; anything older is dropped)."""
    try:
        with _lock:
            INBOX_PATH.parent.mkdir(parents=True, exist_ok=True)
            if INBOX_PATH.exists() and INBOX_PATH.stat().st_size > MAX_INBOX_BYTES:
                try:
                    INBOX_PATH.replace(INBOX_PATH.with_name(INBOX_PATH.name + ".1"))
                except OSError:
                    INBOX_PATH.write_text("", encoding="utf-8")
            with INBOX_PATH.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        logger.warning("context-orientation: inbox append failed", exc_info=True)


# -------------------------------------------------------------------- hook

def _extract_text(msg: Any) -> str:
    """Flatten the hook's user_message (str | dict | list of parts) to text."""
    if msg is None:
        return ""
    if isinstance(msg, str):
        return msg
    if isinstance(msg, list):
        return "\n".join(t for t in (_extract_text(m) for m in msg) if t)
    if isinstance(msg, dict):
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            out = []
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    out.append(part["text"])
                elif isinstance(part, str):
                    out.append(part)
            return "\n".join(out)
    return str(msg)


def _fresh_turn(session_id: str, turn_id: str) -> bool:
    key = f"{session_id}:{turn_id}"
    with _lock:
        if key in _seen_turns:
            return False
        _seen_turns.append(key)
        del _seen_turns[:-MAX_SEEN_TURNS]
    return True


def pre_llm_call(session_id: str = "", turn_id: str = "", user_message: Any = None,
                 platform: str = "", model: str = "", **kwargs: Any) -> dict[str, Any] | None:
    try:
        text = _extract_text(user_message)
        if not text or not turn_id:
            return None
        if not _fresh_turn(session_id or "", str(turn_id)):
            return None
        hits = match_text(text)
        if not hits:
            return None
        header = (
            "<context-orientation>\n"
            "This message references existing system records. Open one with read_file only if it "
            "bears on the answer; do not paste it back."
        )
        footer = "\n</context-orientation>"
        budget = MAX_INJECTED_CHARS - len(header) - len(footer) - 2
        kept: list[tuple[str, dict, str]] = []
        dropped: list[tuple[str, dict]] = []
        for alias, entry in hits:
            note = (entry.get("note") or "").strip()
            line = f'- "{alias}" → {entry["path"]}' + (f" — {note}" if note else "")
            if len(line) + 1 > budget:
                dropped.append((alias, entry))  # later, smaller entries may still fit
                continue
            kept.append((alias, entry, line))
            budget -= len(line) + 1
        rec = {
            "ts": _now(),
            "session_id": session_id,
            "turn_id": str(turn_id),
            "platform": platform,
            "model": model,
            "matched": [{"alias": a, "id": e.get("id"), "path": e.get("path")} for a, e in hits],
            "injected": [{"alias": a, "id": e.get("id"), "path": e.get("path")} for a, e, _ in kept],
            "dropped": [{"alias": a, "id": e.get("id"), "path": e.get("path")} for a, e in dropped],
            "injected_chars": 0,
        }
        if not kept:
            append_inbox(rec)   # matched but nothing fit: log it, inject nothing
            return None
        block = header + "\n" + "\n".join(line for _, _, line in kept) + footer
        rec["injected_chars"] = len(block)
        append_inbox(rec)
        return {"context": block}
    except Exception:
        logger.warning("context-orientation: hook error (fail-open)", exc_info=True)
        return None


# ----------------------------------------------------------------- command

def _save_entries(entries: list[dict]) -> None:
    ALIASES_PATH.parent.mkdir(parents=True, exist_ok=True)
    ALIASES_PATH.write_text(
        json.dumps({"version": 1, "entries": entries}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _read_entries() -> list[dict]:
    try:
        return json.loads(ALIASES_PATH.read_text(encoding="utf-8")).get("entries", [])
    except FileNotFoundError:
        return []


def command(raw: str = "", **kwargs: Any) -> str:
    """/orient [list | find <text> | add <alias> => <path> [| note] | log [n]]"""
    try:
        args = (raw or "").strip()
        cmd = args.split(None, 1)[0].lower() if args else "list"
        rest = args[len(cmd):].strip() if args else ""

        if cmd == "list":
            entries = _read_entries()
            if not entries:
                return "orient: index is empty."
            out = [f"orient: {len(entries)} entries"]
            for e in entries:
                out.append(f"  {e.get('id')}: {len(e.get('aliases', []))} aliases → {e.get('path')}")
                out.append(f"    {', '.join(e.get('aliases', []))}")
            return "\n".join(out)

        if cmd == "find":
            if not rest:
                return "orient: usage /orient find <text>"
            hits = match_text(rest, limit=10)
            if not hits:
                return "orient: no alias matched."
            return "\n".join(f'  "{a}" → {e.get("path")} — {e.get("note", "")}' for a, e in hits)

        if cmd == "add":
            # /orient add <alias> => <path> [| note]
            if "=>" not in rest:
                return "orient: usage /orient add <alias> => <path> [| note]"
            left, right = rest.split("=>", 1)
            alias = left.strip().strip('"').lower()
            note = ""
            if "|" in right:
                right, note = right.split("|", 1)
                note = note.strip()
            path = right.strip()
            if not alias or not path:
                return "orient: alias and path are required."
            if not Path(path).exists():
                return f"orient: path does not exist: {path}"
            entries = _read_entries()
            for e in entries:
                if e.get("path") == path:
                    if alias in [a.lower() for a in e.get("aliases", [])]:
                        return f"orient: '{alias}' already mapped to {path}"
                    e.setdefault("aliases", []).append(alias)
                    if note:
                        e["note"] = note
                    _save_entries(entries)
                    return f"orient: added alias '{alias}' → {path}"
            # id from the record path (stable, unique per record) — never from the
            # alias slug: two records with 'project notes' / 'project-notes' must
            # stay two entries.
            eid = "e-" + hashlib.sha1(path.encode("utf-8")).hexdigest()[:10]
            if any(e.get("id") == eid and e.get("path") != path for e in entries):
                eid += "-" + str(sum(1 for e in entries if e.get("path") == path) + 1)
            entries.append({"id": eid, "aliases": [alias], "path": path, "note": note})
            _save_entries(entries)
            return f"orient: created entry '{eid}' → {path}"

        if cmd == "log":
            try:
                n = int(rest or 10)
            except ValueError:
                n = 10
            if not INBOX_PATH.exists():
                return "orient: inbox is empty."
            lines = INBOX_PATH.read_text(encoding="utf-8").splitlines()[-n:]
            out = []
            for ln in lines:
                try:
                    r = json.loads(ln)
                    ids = ", ".join(h.get("id") or "?" for h in r.get("injected", r.get("hits", [])))
                    out.append(f"  {r.get('ts')}  [{ids}]  {r.get('injected_chars')}ch")
                except Exception:
                    continue
            return "\n".join(out) or "orient: inbox is empty."

        return "orient: usage /orient list | find <text> | add <alias> => <path> [| note] | log [n]"
    except Exception as exc:  # command surface must never raise
        logger.warning("context-orientation: command error", exc_info=True)
        return f"orient: error: {exc}"


# ---------------------------------------------------------------- register

def register(ctx: Any) -> None:
    ctx.register_hook("pre_llm_call", pre_llm_call)
    ctx.register_command(
        "orient",
        command,
        description="Context orientation alias index: list | find <text> | add <alias> => <path> [| note] | log [n]",
        args_hint="[list|find|add|log]",
    )
    logger.info("context-orientation registered (pre_llm_call, /orient)")
