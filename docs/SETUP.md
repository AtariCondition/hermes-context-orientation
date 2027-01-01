# Kit — the scripts around the plugin

The plugin alone gives you the read path (alias → pointer, every turn). These scripts
are the rest of the loop: keep the index tidy, keep model assignments on your cheap
tier, and make the assignments follow your tier schema instead of a literal model id.

Everything here reads `$HERMES_HOME` (default `~/.hermes`) and auto-discovers named
profiles under `<root>/profiles/*`. No personal paths, names, or models are baked in.
`kit_common.py` must sit next to the scripts (they import it).

| Script | What it does | Suggested cron |
|---|---|---|
| `orient_classify.py` | Scans the last N days of user messages against record names (md/yaml files under `$HERMES_HOME/projects` and `$HERMES_HOME/skills`), drops index entries whose path vanished, writes `candidates.json`, and `apply "<alias>" …` adds accepted candidates. Run `--dry --verbose` to see the candidate table. | weekly, agent-mode, `--days 7 --verbose` then `apply` |
| `model_assign_sync.py` | Resolves tier `worker` from your escalation schema (`delegation.backends.model_map.options`, fallback `model_aliases.worker`) and writes the resolved provider/model into `auxiliary.background_review` and every agent-mode cron, in every profile. `--check` = drift only. Silent when nothing drifted. | weekly, `no_agent` |
| `subtask_model_audit.py` | 90-day audit of where auxiliary work actually ran (`session_model_usage` task rows): model, provider, calls, cost. Flags aux tasks on your main provider, `provider: auto` slots, unpinned agent crons, and crons whose model differs from the resolved `worker` tier. `--dry` prints the brief. | one-shot ~90 days out, `no_agent` |
| `git_autopush.py` | Optional: for every git repo under `$HERMES_HOME/projects` with a github.com origin, commits safe working-tree changes (skips secret-looking files and files > 5 MB) and pushes ahead commits; fetches and fast-forwards when clean and behind; skips diverged branches. `--dry`. | nightly, `no_agent` |

## Setting the crons up

Run in the profile's cron (CLI or `cronjob_manage`), `script` paths are relative to
`$HERMES_HOME/scripts/`:

```bash
# weekly index tidy: agent runs the scan, reads candidates, applies the good ones
hermes cron create --name orient-classify-weekly --schedule "0 4 * * 0" \
  --script orient_classify.py --no-agent            # or agent-mode with a classification prompt
hermes cron create --name model-assign-sync-weekly --schedule "45 3 * * 0" \
  --script model_assign_sync.py --no-agent
hermes cron create --name subtask-model-audit-90d --schedule "2027-04-01T09:00:00" \
  --script subtask_model_audit.py --no-agent        # one-shot
hermes cron create --name git-autopush-nightly --schedule "30 22 * * *" \
  --script git_autopush.py --no-agent
```

`no_agent` scripts deliver their stdout verbatim; empty stdout sends nothing (watchdog
pattern). The scripts also speak to **Hermes Post** if you have it — set
`HERMES_POST_PY=/path/to/post.py` and digests go there (`--kind digest`); without it
they print the digest.

## What to edit for your setup

- **`model_assign_sync.py`** — `AUX_ASSIGN` (task → tier) and `CRON_TIER`. Add more
  `auxiliary.*` tasks that should follow a tier; don't type model ids.
- **`git_autopush.py`** — `SYNC` pairs (live dir → repo dir), `ROOTS`, `EXCLUDE`.
  Commits use the repo's own git identity (`git config user.name/email`).
- **`orient_classify.py`** — `RECORD_ROOTS` if your records don't live under
  `projects/` and `skills/`; `GENERIC` for words that must never become aliases.

## Principle

The tier schema stays the source of truth. Hermes cron jobs and `auxiliary.*` blocks
store a literal provider/model — they do not resolve tier names — so
`model_assign_sync.py` is the resolver: change the `worker` tier in config, run the
sync (or wait for the weekly cron), and every assignment follows.
