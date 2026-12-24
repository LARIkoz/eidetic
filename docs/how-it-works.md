# How it works

- [What is indexed](#what-is-indexed)
- [Session start](#session-start)
- [Search](#search)
- [Ranking](#ranking)
- [Stale notes](#stale-notes)
- [Saving without duplicates](#saving-without-duplicates)
- [Safety](#safety)

## What is indexed

- `~/.claude/projects/*/memory/` and its `signals/` folder: the notes of your projects
- `~/.claude/agent-memory/`: the notes of subagents
- `~/.claude/skills/*/SKILL.md`: your installed skills
- `~/.claude/memory-system/memory/`: notes that belong to no project
- folders and files of your own, if you [name them](settings.md#folders-of-your-own-notes): read only, found by search, not
  shown at the start of a session

Files named `MEMORY.md` and `BACKLOG.md` are left out: they are lists, and Claude Code loads the first one itself. A note
is split at its headings, and long sections are split further, so a search returns the matching section.

The index is a SQLite database with full-text search (FTS5). It can be deleted at any time; `index.sh --full` builds it
again from the files.

## Session start

A hook writes `~/.claude/rules/memory-context.md`, a file that Claude Code loads by itself. It contains, in this order:

1. notes with problems, see [Stale notes](#stale-notes)
2. your rules (`type: feedback`): the most important with their description, the next shortened, the rest by name
3. a handoff file (`state.md`) of the project, if one was written in the last 30 minutes
4. notes of the current project
5. notes from other projects changed in the last 14 days

The hook reads the last finished index. It asks for a new one but does not wait for it, so a note you just wrote can
appear one session later. If the index is missing, the previous context stays in place.

The current project is the git repository: a session in a subfolder or in a second git worktree gets the same notes as one
in the main folder, as in Claude Code's own memory. Notes that a tool filed under the name of the worktree itself are shown
there too. Outside a repository the project is the folder in which you started Claude Code. All sessions share the one
file, so the project that started last decides its content.

## Search

A search first looks for the exact phrase, then for all words, then for any of them. When the keyword result is weak or
the query contains letters outside the English alphabet, and a model is installed, Eidetic also compares meanings and
merges both lists. This step has 30 seconds; after that you get the keyword result.

Every result has a confidence:

| Confidence | When                                                                             |
| ---------- | -------------------------------------------------------------------------------- |
| `high`     | the phrase or all words match, or a very close meaning that the check confirms   |
| `medium`   | most words match, or a match by meaning that the check confirms                  |
| `low`      | everything else                                                                  |

Notes written by an agent, stale notes and replaced notes get `medium` at most. The check exists because the model gives
similar scores to true matches and to notes that are merely close: a second model reads the question together with the
first five results. It is asked only when words alone carry no result. Without it, two words of the question in the note
count as a weaker sign. The answer says in plain words how it was found:

- *Found by meaning*, with the sign that supports it. A note about the same subject can still look like an answer, so read
  it before you rely on it.
- *Not certain*: notes are close in meaning, but nothing could check them. Up to five are named.
- *No confident results*: the check says that the closest notes are probably about something else, and up to three are named; or only weak matches of words were found.

Programs see `no_confident_results: true` in the last two cases, and the field `found_by` tells them apart.

## Ranking

```
score = match × evidence × source × freshness × status
```

| Factor    | Values                                                                                             |
| --------- | -------------------------------------------------------------------------------------------------- |
| evidence  | validated 1.0 · observed 0.7 · hypothesis 0.4                                                      |
| source    | you 1.0 · agent 0.5 · generated or imported 0.3                                                    |
| freshness | verified in the last 30 days 1.0 · older 0.5 · no date 0.7; then multiplied by the penalties below |
| status    | current 1.0 · resolved or fixed 0.75 · superseded, deprecated or obsolete 0.35 · archived 0.25     |

The fields come from the head of the note; [the note format](MEMORY-SCHEMA.md) explains them. A note without `source:`
counts as yours, and that includes the notes Claude Code writes by itself. Notes from `remember.py` and from capture
carry the agent mark.

When keyword search and meaning are combined, both lists are ranked this way first and then merged by position
(reciprocal rank fusion). The values are in [`bin/constants.py`](../bin/constants.py) and
[`bin/search_impl.py`](../bin/search_impl.py).

## Stale notes

The background process checks all notes about once a day:

| Problem      | Found when                                          | Penalty |
| ------------ | --------------------------------------------------- | ------- |
| dead link    | `[[name]]` points to a note that does not exist     | × 0.8   |
| too old      | not verified for longer than the limit for its kind | × 0.5   |
| unconfirmed  | three or more additions by capture, still marked `source: agent-extracted` | × 0.3   |
| contradicted | another note declares `contradicts: this-note`      | × 0.4   |

The age limits are 60 days for a status, to-do or bug, 90 for a finding (the default), decision, reference, research note
or handoff, 120 for a synthesis, 180 for a profile and 365 for a concept or an entity. Rules have no age limit. Apart from this, a note with a `last_verified`
date loses half its freshness after 30 days, rules included.

- Several problems multiply, down to 0.1 at the lowest.
- The first three count only from the second check on, so a passing error does no harm. A declared contradiction counts at
  once.
- When the problem is gone, the penalty is gone after the next check.
- `supersedes: old-note` in a newer note marks the old one as replaced.
- A note can only push down another one if it is at least as new and comes from an equally trusted source. Otherwise the
  dispute is shown but changes nothing.

The check does not change your notes.

**What it does not notice:** that something changed in the code while no note says so. If a function was renamed and the
note about it has no dead link, the note loses weight only with age, or when you or an agent write a newer note with
`supersedes:` or `contradicts:`.

## Saving without duplicates

`remember.py` turns the title into a file name. The same title in the same project adds a dated `## Update` to the
existing note; a new title makes a new note with links to related ones. Text saved by an agent is never added to one of
your rules.

[Automatic capture](settings.md#automatic-capture) compares keywords. With enough rare words in common it adds to an
existing note of the same project; otherwise it writes to the file of the day. A sentence that says the same in very
different words can therefore be stored twice.

## Safety

- Files are written to a temporary file and then renamed, so an interrupted write leaves the old version.
- A failed index run leaves the last committed index in place.
- If vectors, a translator or the model fail, search goes on with keywords. The exception is the resource budget: while
  heavy work is being paid off, a search can ask you to try again later.
- Eidetic has a cooperative limit of about 20 % of processor and graphics time: [resource budget](resource-budget.md).
