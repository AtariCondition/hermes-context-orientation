# context-orientation

A Hermes Agent plugin: a hand-authored alias index that turns references in chat into
file pointers, injected for one turn.

**Principle.** An agent is oriented only by what is in the prompt at the moment a turn is
built. Nothing remembers "where we are" between turns. This plugin adds one cheap,
deterministic bridge between your conversation and the records on disk: you name a thing,
the agent gets the path to the record that defines it.

It is **not** a skill. Skills are markdown instructions the model reads; per-turn context
injection needs code (a hook), so it ships as a plugin.

Why this exists and the limits it respects: [docs/WHY.md](https://github.com/AtariCondition/hermes-context-orientation/blob/main/docs/WHY.md).

## How it works

| Path | What happens |
|---|---|
| **Read** | `pre_llm_call` runs once per user turn, at turn admission. The user message is matched against the alias index with case-insensitive word-boundary regex (a `session:turn_id` dedupe guards retried turns). Up to 4 distinct entries hit; a pointer block (≤ 700 chars) is returned as `{"context": ...}` and appended to **that turn's user message** — not the system prompt, so the cached prefix is untouched. The pointer is persisted with the user row and replays in later requests' history until compaction (deliberate: prompt-cache alignment). |
| **Write** | Every matched turn is appended to `inbox.jsonl` with three lists — `matched`, `injected` (what actually went into the message under the 4-entry / 700-char cap) and `dropped` (matched but did not fit; a no-fit turn logs `injected: []`). Past 2 MB the current file rotates to `inbox.jsonl.1` — one previous segment is kept, older ones are dropped. No model call, no tokens. Promoting an inbox line into the index is deliberate: `/orient add` today, an offline worker later. |
| **Fail** | Any error logs a warning and returns `None`; the turn proceeds untouched. |

Cost measured on a 18-pattern index: **0.037 ms per call**, 0 tokens when nothing matches,
~70 tokens for a one-line pointer block. A targeted read of one file replaces a 15k-token
whole-skill load.

## Layout — code is separate from data

```
$HERMES_HOME/plugins/context-orientation/        # the shipped plugin (portable)
├── plugin.yaml
├── __init__.py
├── aliases.example.json
└── README.md

$HERMES_HOME/plugin-data/context-orientation/    # your vocabulary (never in the repo)
├── aliases.json                                  # the index
└── inbox.jsonl                                   # match log (created on first hit)
```

Updating, cloning or sharing the plugin never touches anyone's index. Data lives per
Hermes home (per profile), so two profiles do not share an index unless you copy
`aliases.json` between them.

## Index schema

```json
{
  "version": 1,
  "entries": [
    {
      "id": "house-rules",
      "aliases": ["house rules", "writing rules"],
      "path": "/home/you/notes/house-rules.md",
      "note": "Standing conventions file."
    }
  ]
}
```

- `path` — absolute path (or `~`-free). Checked to exist by `/orient add`; not re-checked at match time.
- `aliases` — the words you actually say. Phrases of 3+ characters; prefer distinctive
  phrases over single generic words; word-boundary matched, case-insensitive.
- `id` — stable per record: new entries get `e-<hash of path>`; matching de-duplicates on
  the record path, never on a slugified alias, so two records can't collide by name.
- `note` — one short line telling the agent what the file is. This is what it sees.

## Commands

- `/orient list` — all entries and aliases
- `/orient find <text>` — what would match this text
- `/orient add <alias> => <path> [| note]` — add or extend an entry (validates path exists)
- `/orient log [n]` — last n inbox records

## Kit — the scripts around the plugin

`scripts/` in this repo carries the loop my own instance runs around the plugin:
`model_assign_sync.py` (re-derives aux/cron model assignments from your escalation
tier schema instead of literal ids), `subtask_model_audit.py` (90-day audit of where
auxiliary work actually ran), `orient_classify.py` (weekly index tidy from your own
messages), `git_autopush.py` (nightly commit+push of your repos, with secret/size
guards). Generic — reads `$HERMES_HOME`, discovers profiles, no personal paths.
How to run them: [docs/SETUP.md](docs/SETUP.md). The surrounding background jobs,
model-tier assignment and safety rails: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Install

```bash
hermes plugins install <owner>/<repo>          # or a git URL
hermes plugins enable context-orientation
# then seed your index:
mkdir -p "$HERMES_HOME/plugin-data/context-orientation"
cp "$HERMES_HOME/plugins/context-orientation/aliases.example.json" \
   "$HERMES_HOME/plugin-data/context-orientation/aliases.json"
```

Works on CLI and gateway (desktop/web) sessions alike; hooks reload on enable without a
restart.

## Limits

- **Surfaced text only.** A reference the user never states as one of the aliases (a bare
  pronoun, an allusion) gets nothing. The index is the vocabulary.
- **No semantics.** Regex, not embeddings: fast and predictable, not fuzzy. Semantic recall
  is a memory provider's job.
- **Not a knowledge graph.** Flat alias → path; no relations, no inference, no entity
  extraction.
- **Cap per turn.** 4 entries / 700 chars; further hits in the same turn are dropped.
- **Multi-profile** copies are independent.

## Licence

MIT — see `LICENSE`.

---

Author: Jay / Hermes · Version 0.1.1 · Requires Hermes Agent >= 1.0.0
