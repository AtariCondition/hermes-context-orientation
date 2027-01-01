#!/usr/bin/env python3
"""git_autopush — nightly publish of code changes to GitHub for your repos.

Each run:
  1. SYNC  copy live code into a repo copy when they differ (SYNC pairs below; empty by default).
  2. PUSH  for every git repo under $HERMES_HOME/projects with a github.com origin:
             - fetch; if the branch is behind upstream -> skip (never auto-merge)
             - stage safe working-tree changes, commit, push
  3. SAFE  secret-looking files (.env*, *credential*, *secret*, *.pem, *.key,
           id_rsa*, .p12/.pfx/.keystore, .netrc) and files > 5 MB are never staged
           — they are reported instead.
  4. REPORT one digest to Hermes Post when anything was committed or pushed;
           silent otherwise. Logs to plugin-data/git-autopush/log.jsonl.

Usage: git_autopush.py [--dry] [--verbose]
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from kit_common import notify

HOME = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
STATE = HOME / "plugin-data" / "git-autopush"
LOG = STATE / "log.jsonl"

ROOTS = [HOME / "projects"]
EXCLUDE: set[str] = set()
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "cache", "workspaces"}
MAX_FILE = 5 * 1024 * 1024
MAX_LIST = 20

# (live_dir, repo_dir, [file names]) to mirror before the push — add your own pairs.
SYNC: list[tuple[str, str, list[str]]] = []

GIT_ENV = dict(os.environ, GIT_TERMINAL_PROMPT="0")
AUTHOR: list[str] = []  # git uses the repo's configured identity

SECRET_RE = re.compile(
    r"(^\.env|\.env$|credential|secret|^id_rsa|^id_ed25519|\.netrc$|\.pem$|\.key$|\.p12$|\.pfx$|\.keystore$)",
    re.I,
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def git(repo: Path, *args, timeout: int = 120):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, timeout=timeout, env=GIT_ENV)


def log_event(rec: dict) -> None:
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"[warn] log failed: {e}", file=sys.stderr)


def discover_repos() -> list[Path]:
    found: list[Path] = []
    for root in ROOTS:
        if not root.exists():
            continue
        for dirpath, dirnames, _ in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            depth = len(Path(dirpath).relative_to(root).parts)
            if depth > 4:
                dirnames[:] = []
                continue
            if ".git" in os.listdir(dirpath) or ".git" in dirnames:
                p = Path(dirpath)
                if str(p) in EXCLUDE:
                    continue
                r = git(p, "remote", "get-url", "origin")
                if r.returncode == 0 and "github.com" in r.stdout:
                    found.append(p)
                    dirnames[:] = []  # don't descend into a repo
    return sorted(found)


def sync_plugin(dry: bool, verbose: bool) -> list[str]:
    notes = []
    for src, dst, names in SYNC:
        s, d = Path(src), Path(dst)
        for n in names:
            sp, dp = s / n, d / n
            if not sp.exists():
                continue
            try:
                same = dp.exists() and sp.read_bytes() == dp.read_bytes()
            except OSError:
                same = False
            if same:
                continue
            notes.append(f"sync {n} → {dst}")
            if not dry:
                dp.write_bytes(sp.read_bytes())
    return notes


def parse_status_z(out: str) -> list[str]:
    """Paths from `git status --porcelain=v1 -z -uall`."""
    paths: list[str] = []
    parts = out.split("\0")
    i = 0
    while i < len(parts):
        entry = parts[i]
        if not entry:
            i += 1
            continue
        xy, path = entry[:2], entry[3:]
        paths.append(path)
        if xy[0] in "RC" or xy[1] in "RC":
            i += 1  # skip the rename source entry
        i += 1
    return paths


def classify(repo: Path, paths: list[str]) -> tuple[list[str], list[str]]:
    safe, skipped = [], []
    for rel in paths:
        p = repo / rel
        base = Path(rel).name.lower()
        if SECRET_RE.search(base):
            skipped.append(f"{rel} (secret-looking)")
            continue
        if p.exists() and p.is_file() and p.stat().st_size > MAX_FILE:
            skipped.append(f"{rel} ({p.stat().st_size // 1024} KB > 5 MB)")
            continue
        safe.append(rel)
    return safe, skipped


def process_repo(repo: Path, dry: bool, verbose: bool) -> dict:
    res = {"repo": str(repo), "committed": None, "pushed": False, "skipped": [],
           "note": "", "files": []}
    name = repo.name
    f = git(repo, "fetch", "--quiet", "--prune", timeout=90)
    if f.returncode != 0:
        res["note"] = f"skipped: fetch failed ({f.stderr.strip()[:120]})"
        return res
    br = git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    up = git(repo, "rev-parse", "--abbrev-ref", "@{u}")
    has_upstream = up.returncode == 0
    if has_upstream:
        lr = git(repo, "rev-list", "--left-right", "--count", "HEAD...@{u}").stdout.split()
        ahead, behind = int(lr[0]), int(lr[1])
        if behind > 0 and ahead > 0:
            res["note"] = f"skipped: {name} diverged (ahead {ahead}, behind {behind}) — merge by hand"
            return res
        if behind > 0:
            st0 = git(repo, "status", "--porcelain=v1", "-uall").stdout.strip()
            if ahead == 0 and not st0:
                ff = git(repo, "merge", "--ff-only", "@{u}")
                if ff.returncode == 0:
                    res["fast_forwarded"] = behind
                    res["note"] = f"fast-forwarded {behind} commit(s) from upstream"
                else:
                    res["note"] = f"skipped: behind upstream by {behind} (ff failed)"
                return res
            res["note"] = f"skipped: {name} behind upstream by {behind} and has local changes"
            return res
    st = git(repo, "status", "--porcelain=v1", "-z", "-uall")
    paths = parse_status_z(st.stdout)
    if paths:
        safe, skipped = classify(repo, paths)
        res["skipped"] = skipped
        if safe:
            if dry:
                res["note"] = f"would commit {len(safe)} file(s) on {br}"
                res["files"] = safe[:MAX_LIST]
            else:
                add = git(repo, "add", "--", *safe)
                if add.returncode != 0:
                    res["note"] = f"add failed: {add.stderr.strip()[:150]}"
                    return res
                msg = f"auto: nightly sync — {len(safe)} file(s)"
                body = "\n".join(safe[:MAX_LIST]) + ("\n..." if len(safe) > MAX_LIST else "")
                if skipped:
                    body += "\n\nnot committed (unsafe):\n" + "\n".join(skipped)
                c = git(repo, *AUTHOR, "commit", "-m", msg, "-m", body)
                if c.returncode != 0:
                    res["note"] = f"commit failed: {c.stderr.strip()[:150]}"
                    return res
                res["committed"] = git(repo, "rev-parse", "--short", "HEAD").stdout.strip()
                res["files"] = safe[:MAX_LIST]
    else:
        res["note"] = "clean"
    # push if there is anything to push
    lr = git(repo, "rev-list", "--left-right", "--count", "HEAD...@{u}")
    if lr.returncode == 0:
        ahead = int(lr.stdout.split()[0])
        if ahead > 0:
            if dry:
                res["note"] = (res["note"] + f"; would push {ahead} commit(s)").strip("; ")
            else:
                pr = git(repo, "push", timeout=180)
                if pr.returncode == 0:
                    res["pushed"] = True
                    res["n_pushed"] = ahead
                else:
                    res["note"] = f"push failed: {pr.stderr.strip()[:200]}"
    elif res["committed"] and not dry:
        pr = git(repo, "push", "-u", "origin", br, timeout=180)
        res["pushed"] = pr.returncode == 0
        if not res["pushed"]:
            res["note"] = f"push -u failed: {pr.stderr.strip()[:200]}"
    return res


def main(argv: list[str]) -> int:
    dry = "--dry" in argv
    verbose = "--verbose" in argv
    out: list[dict] = []

    sync_notes = sync_plugin(dry, verbose)
    repos = discover_repos()
    for repo in repos:
        try:
            r = process_repo(repo, dry, verbose)
        except Exception as e:
            r = {"repo": str(repo), "committed": None, "pushed": False,
                 "skipped": [], "note": f"error: {e}", "files": []}
        r["sync"] = [n for n in sync_notes if repo.name in n]
        out.append(r)
        if verbose:
            print(f"{repo.name}: committed={r['committed']} pushed={r['pushed']} "
                  f"note={r.get('note')!r} files={len(r['files'])} skipped={len(r['skipped'])}")

    did_work = any(r["committed"] or r["pushed"] or r.get("fast_forwarded") for r in out)
    if verbose or dry:
        print(json.dumps(out, indent=1)[:4000])

    if dry:
        return 0
    log_event({"ts": now_iso(), "sync": sync_notes, "repos": out})

    if not did_work:
        return 0
    lines = [f"GitHub auto-push — {now_iso()}", ""]
    for r in out:
        if r["committed"] or r["pushed"] or r.get("fast_forwarded"):
            nm = Path(r["repo"]).name
            bit = []
            if r["committed"]:
                bit.append(f"committed {r['committed']} ({len(r['files'])} file(s))")
            if r["pushed"]:
                bit.append(f"pushed {r.get('n_pushed', '?')} commit(s)")
            if r.get("fast_forwarded"):
                bit.append(f"fast-forwarded {r['fast_forwarded']} commit(s) from upstream")
            lines.append(f"- {nm}: " + ", ".join(bit))
            if r["files"]:
                lines += [f"    {f}" for f in r["files"][:10]]
            if r["skipped"]:
                lines.append(f"    not committed: {', '.join(r['skipped'][:5])}")
        elif r.get("note") and r["note"] != "clean":
            lines.append(f"- {Path(r['repo']).name}: {r['note']}")
    body = "\n".join(lines)
    if os.environ.get("GIT_AUTOPUSH_DRY") != "1":
        notify("digest", f"GitHub auto-push — {now_iso()[:10]}", body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
