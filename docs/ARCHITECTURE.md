# Background architecture

What runs around the plugin in the instance this was built on, written up so someone
else can copy the shape. Nothing here depends on a particular model id, provider, or
person — the point is the structure: **deterministic cheap things run in the
background; the model is asked only where judgment is needed; assignments come from a
tier schema.**

## The two principles

1. **Orientation is what is in the prompt when a turn is built.** So the cheapest useful
   thing is a pointer to the record the user just named (the `context-orientation`
   plugin), and the next cheapest is a small index of your vocabulary that stays tidy.
2. **The bill is mostly the `auto` slots.** Auxiliary LLM work (a self-review fork after
   turns, composer suggestions, compression, approvals, vision) and agent-mode cron
   jobs all fall back to the main model unless told otherwise. Point them at your
   escalation schema's cheap tier, and derive that from the schema instead of typing
   model ids.

## Layers

```
 user message
   │
   ├─ pre_llm_call hook  (context-orientation plugin)        ← 0 tokens, ~0.04 ms
   │     alias match → pointer block into the user message   (≤ 4 entries, ≤ 700 chars)
   │     every hit appended to inbox.jsonl
   │
   ├─ main turn (session model)
   │     aux slots: background_review, compression, approval, vision, title, ...
   │     prompt_suggestion stays on the session model (it is the session's voice)
   │
   └─ cron
         no_agent scripts   → 0 model tokens (watchdogs / snapshots / syncs)
         agent jobs         → pinned to tier `worker` via the escalation schema
```

## Background jobs — the pattern catalogue

| Kind | Example | Cost | Why it is shaped that way |
|---|---|---|---|
| **Hook** | alias → pointer (`context-orientation`) | 0 calls | deterministic, model-independent; safe to run on every turn |
| **Watchdog script** | git auto-push, PR watch, spend/catalog watches | 0 tokens | `no_agent` script; silent stdout = no message; post one digest only on change |
| **Tier sync** | `model_assign_sync.py` (weekly) | 0 tokens | resolves tier `worker` from `delegation.backends.model_map.options` and re-writes aux + cron assignments; silent when nothing drifted |
| **Classifier (agent)** | `orient_classify.py` (weekly) | ~1 small call | the only place judgment is needed: accept a candidate alias only if it uniquely names one record |
| **Audit** | `subtask_model_audit.py` (90-day, one-shot) | 0 tokens | reads `session_model_usage` task rows; flags any aux task back on the main provider, any `auto` slot, any unpinned agent cron, any cron model ≠ resolved tier |
| **Snapshot** | tuning repo nightly | 0 tokens | mirrors the home (config, SOUL, memories, skills, scripts, cron, plugins, alias index) into a private git repo; secrets stay out by allowlist |
| **Digest** | weekly review, usage reports | script | reports go to one inbox channel (Hermes Post); the bot channel is for real-time only |

## Scheduling conventions that held up

- **`no_agent` first.** If it doesn't need a judgment, it is a script. Empty stdout
  sends nothing; non-zero exit sends an error alert. Most of the list above is
  `no_agent`.
- **One job, one purpose, one digest.** A script that changes something also posts a
  one-line summary of what it changed; a script that finds nothing stays quiet.
- **Cadence by cost of being late.** Watchdogs: minutes → hourly. Sync/classify: weekly.
  Audit: 90 days. One-shots for "check this in a quarter".
- **Everything writes a log file next to its state** (`plugin-data/<job>/log.jsonl` or
  `classifier-log.jsonl`) so a later audit is a `grep`, not an archaeology dig.

## Model assignment — the escalation schema

```
config.yaml
  delegation.backends.model_map.options:
      worker        →  cheap, default route (generation, background, crons)
      worker_high   →  cheap model thinking harder
      flagship      →  expensive consult, on call
      greybeard     →  rare reserve
  model_aliases.<tier>   (fallback for the same names)

auxiliary.background_review   → worker     (was provider: auto → main model)
auxiliary.compression/approval→ cheap aux  (Qwen-class)
auxiliary.vision              → cheap vision model
every agent-mode cron         → worker
prompt_suggestion             → session model (deliberate — it's the session's voice)
```

Hermes cron jobs and `auxiliary.*` blocks store a **literal** provider/model — they do
not resolve tier names. So `model_assign_sync.py` is the resolver: change the `worker`
tier in config, run the sync (or wait for the weekly cron), and every assignment
follows. The 90-day audit catches drift.

What this replaced, measured over 90 days in one profile pair: `background_review`
$4.07 + $0.70 (default) and $0.38 + $0.07 (second profile) on the main provider — about
23% of the provider's spend in the ledger, all from two `auto` slots.

## Safety rails that made automation acceptable

- **Autopush never stages** secret-looking filenames (`.env*`, `*secret*`, `*.pem`,
  `*.key`, `id_rsa`, ...) or files > 5 MB, skips diverged branches, only fast-forwards
  when the tree is clean, and reports everything it skipped.
- **Snapshots are allowlisted paths**, not "the whole home" — `.env`, `auth.json`,
  `state.db` never get mirrored.
- **The write side of the alias index is deliberate**: no model writes canon on the hot
  path; candidates are proposed, then accepted with a capped, logged classification
  step.
- **`hermes plugins validate`** is the gate for the plugin before a catalog entry or
  update.

## What is personal and stays out

The alias index (`aliases.json`), the match log (`inbox.jsonl`), `candidates.json`,
your records and your paths. The plugin code, the scripts and these docs are generic —
`$HERMES_HOME`, auto-discovered profiles, `HERMES_POST_PY` for the digest sink.
