# Why context-orientation

*(the thinking behind the plugin — the short version)*

## The problem

An agent is oriented only by what is in the prompt at the moment a turn is built. Nothing
remembers "where we are" between turns. At session start a Hermes session gets a fixed stack
— identity (SOUL.md), a frozen memory snapshot, one project context file, the skill index
(names and descriptions only), the tool list — and from then on the only additions are the
transcript, whatever a tool call fetches, and whatever a hook injects.

That produces four hard limits:

1. **No topic state.** Nothing holds "current topic = X" except the transcript. There is no
   in-between step where the agent notices it has changed domain and swaps schemas.
2. **Frozen prefix, not frozen input.** The system prefix does not change mid-session;
   skill-index additions and memory changes reach the next request as staged turn notes.
   Compaction can later summarise or drop retained material.
3. **Retrieval is pull, not push.** Skill bodies, notes, cards, past sessions — all behind an
   explicit tool call. A vague skill description means a skill is never fetched.
4. **Nothing pulls the reins in.** Once a body or chunk lands in the transcript it replays in
   later requests until compaction drops it. "Not drawing in extra stuff" is achieved by not
   injecting it.

## The design

A hand-authored alias index maps the words a person actually says to the path of the record
that defines the thing. A `pre_llm_call` hook (once per user turn, at turn admission) matches the turn text
(case-insensitive word-boundary regex) and appends a **pointer block** — up to 4 entries, 700
chars max — to that turn's **user message**, never the system prompt. The pointer is persisted
with the user row and replays in later requests' history until compaction (deliberate:
prompt-cache alignment). The model then decides whether to open the file.

- **Read path** is automatic and deterministic. No model call on the hot path, no embeddings.
- **Write path** is deliberate: every match appends to `inbox.jsonl`; a weekly job scans the
  week's user messages and record names, proposes candidates, has the agent classify them
  (accept only distinctive names of specific records), and applies the accepted ones.
- **Code and data are separate.** The plugin directory is portable; the user's vocabulary
  lives in `$HERMES_HOME/plugin-data/context-orientation/`.

Measured on an 18-pattern index: **0.037 ms per turn**, 0 tokens when nothing matches, about
70 tokens for a pointer block. A targeted read of one file replaces a 15k-token whole-skill
load.

## What it is not

- Not semantic memory: a memory provider's job (embeddings, fuzzy recall).
- Not a knowledge graph: flat alias → path, no relations, no inference, no entity extraction.
- Not auto-tagging: nothing writes canon automatically. The index grows on a schedule, with
  judgment, and every change is logged.

## Related work

Keyword-triggered context injection exists in other harnesses (e.g. OpenCode's
`opencode-context-router` injects skill files by task), and "routing queries to memory" is
part of the current context-engineering writing. This plugin's point on the map is the
deliberately boring one: deterministic pointer lookup over a hand-authored vocabulary, a
logged inbox, and a weekly classifier — checkable, cheap, and model-independent.

## The practice

Capability is a product; habit is a system. The model gets stronger on the lab's schedule —
the harness is the part you train: files, canon, lexicon, rituals, and a weekly tidy-up so
the vocabulary does not drift. That is the "gym".
