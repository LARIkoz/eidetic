# The note format

A note (the code calls it a card) is one Markdown file: a head between two lines `---`, then the text. One fact, or one
answer, per file. If this page and the code differ, the code is right: `bin/constants.py`, `bin/drift_check.py` and
`bin/index_impl.py`.

The shortest useful head:

```yaml
---
name: use-real-db-in-tests
description: Tests run against a real database, never a mock
type: feedback
---
```

## All fields

```yaml
---
name: synthesis-eidetic-vs-claude-mem-6-moats # stable kebab slug == filename stem
description: "one-line searchable hook" # used for recall relevance + MOC
type: project # user | feedback | project | reference
card_kind: synthesis # optional; inferred if absent (see below)
evidence: observed # validated | observed | hypothesis
source: agent-extracted # user-explicit (default) | agent-extracted | system-generated | imported
last_verified: 2026-06-18 # YYYY-MM-DD; drives age; without it the file date counts
status: current # optional; inferred if absent
superseded_by: other-card-name # optional; sets status=superseded
supersedes: older-card-name # optional; marks the OTHER card as superseded
contradicts: other-card-name # optional; lowers the OTHER card's rank
---
```

`name` and `description` make a card easy to find. The rest have defaults: a card without
`source` counts as written by you, a card without `evidence` as `observed`.
Nested `metadata:` blocks (`metadata: { type: ... }`) are also accepted by the
indexer for back-compat, but flat keys are canonical.

## `type` — the 4 buckets

| type        | meaning                                | vault folder  |
| ----------- | -------------------------------------- | ------------- |
| `user`      | who the user is (profile, preferences) | `profile/`    |
| `feedback`  | how the agent should work (rules)      | `rules/`      |
| `project`   | ongoing work, goals, findings          | `projects/`   |
| `reference` | pointers to external/durable knowledge | `references/` |

How fast a card ages depends on its `card_kind`, which is inferred when absent.

## `card_kind` — the knowledge type

Finer than `type`. **Explicit `card_kind:` always wins.** If absent it is
inferred from `type` + name/description terms (`bin/index_impl.py:infer_card_kind`).
Surfaced to the agent in injected context and used for per-kind age drift.

| card_kind   | set by                                      | age drift | notes                                     |
| ----------- | ------------------------------------------- | --------- | ----------------------------------------- |
| `rule`      | inferred (type=feedback)                    | timeless  | behavioral guidance                       |
| `profile`   | inferred (type=user)                        | 180 d     | user/partner profile                      |
| `code`      | inferred (type=code)                        | timeless¹ | code-index chunk                          |
| `handoff`   | inferred ("handoff")                        | 90 d      | session handoff                           |
| `todo`      | inferred                                    | 60 d      | next-session work                         |
| `status`    | inferred                                    | 60 d      | current-state snapshot                    |
| `bug`       | inferred                                    | 60 d      | bug / regression                          |
| `decision`  | inferred                                    | 90 d      | a decision made                           |
| `synthesis` | inferred ("synthesis") **or** `remember.py` | 120 d     | a filed-back answer / synthesis           |
| `research`  | inferred                                    | 90 d      | research finding                          |
| `concept`   | **explicit only**                           | 365 d     | methodology / framework (near-timeless)   |
| `entity`    | **explicit only**                           | 365 d     | a person / tool / product (near-timeless) |
| `reference` | inferred                                    | 90 d      | external pointer                          |
| `finding`   | inferred (fallback)                         | 90 d      | default                                   |

¹ code freshness is covered by source-mtime reindexing, not calendar age.

`concept` and `entity` are **explicit-only** by design: inferring "this card is
about an entity" from prose is high false-positive (the same reason regex path
extraction was dropped). Authors set them explicitly.

## Ranking weights

The weights multiply; [How it works](how-it-works.md#ranking) shows the whole formula.

```
EVIDENCE_WEIGHTS = { validated: 1.0, observed: 0.7, hypothesis: 0.4 }
SOURCE_WEIGHTS   = { user-explicit: 1.0, agent-extracted: 0.5, system-generated: 0.3, imported: 0.3 }
DRIFT_PENALTIES  = { broken_wikilink: 0.8, age_stale: 0.5, confidence_escalation: 0.3, contradicted: 0.4 }
```

`source: agent-extracted = 0.5` is the **self-referential discount** — the
system trusts what the agent wrote itself half as much as what the user said.
The Obsidian vault export uses a richer curation scale (foundational tier,
user-implicit source); that is deliberate and must not be folded into the
3-tier runtime constants.

## Lifecycle

- **status** — `current` (default) → `superseded` / `deprecated` / `obsolete` /
  `archived` / `resolved` / `fixed`. Inactive statuses are de-ranked, not
  deleted. Set by `status:`, by `superseded_by:`, or by another card's `supersedes:`.
  That mark works within one project and only while the declaring card is at least as new as the other one.
- **drift** (`bin/drift_check.py`) — four signals penalize stale cards:
  `broken_wikilink` (a `[[link]]` whose target left the index), `age_stale`
  (`last_verified` older than the kind/type threshold, and `evidence != hypothesis`),
  `confidence_escalation` (3+ agent-extracted updates, 0 user-explicit),
  `contradicted` (another card declares `contradicts:` this one).
- **compounding** — a re-touched topic appends to the card's `## History`
  section rather than creating a duplicate. `last_verified` is _not_ bumped on a
  compound (it tracks human/explicit verification, not churn).

## How notes are written

1. **By you or by Claude Code.** A `.md` file in `~/.claude/projects/<project>/memory/`.
2. **By `bin/remember.py "<title>"`.** Files a whole answer from standard input as one card (`card_kind: synthesis`
   unless `--kind` says otherwise). The same title in the same project appends `## Update <date>`; a new card gets
   `## Related` links to its neighbours. Other options: `remember.py --help`.
3. **By [automatic capture](settings.md#automatic-capture)**, off by default. `hooks/session-signals.sh` extracts lines that
   start with `Decision:`, `Rule:`, `Worked:`, `Failed:` or `Knowledge:`, and `bin/compound.py` appends each to the
   `## History` of a matching card or to `signals/<date>.md`. These carry `source: agent-extracted`.

Paths 2 and 3 also add a line to `~/.claude/memory-system/log.md`:

```
grep '^## \[' ~/.claude/memory-system/log.md     # the whole timeline
```
