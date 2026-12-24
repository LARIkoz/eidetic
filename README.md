**English** · [Русский](README.ru.md)

# Eidetic: Claude Code memory across sessions and projects

[![Test](https://github.com/LARIkoz/eidetic/actions/workflows/test.yml/badge.svg)](https://github.com/LARIkoz/eidetic/actions/workflows/test.yml) [![Version](https://img.shields.io/badge/version-5.17.0-blue.svg)](CHANGELOG.md) [![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

Every Claude Code session starts with an empty context. Eidetic gives Claude Code a long-term memory: it takes the notes
Claude Code already writes about your projects, shows Claude your rules and the notes that matter at the start of each
session, and lets it search the rest, across all your projects. Outdated notes count for less.

An excerpt from the summary that Eidetic writes for Claude at a session start:

```markdown
## Behavioral Rules (type=feedback) — ALWAYS APPLY
- **use-real-db-in-tests**: Tests run against a real database, never a mock
## Recent Cross-Project
**auth-check** (finding, -tmp-app)
Use check_auth for API checks.
```

- **It is for you if** you explain the same things to Claude again and again, work on several projects, or have so many
  notes that some of them are wrong by now.
- **You do not need it** for one small project: `CLAUDE.md` and the memory built into Claude Code
  [are enough there](#do-i-need-this-if-claude-code-has-its-own-memory).
- **Be careful** if you keep clients strictly apart: rules and recent notes of one project are shown in the others, and
  Eidetic has no switch for this.

Your notes and the index are files on your machine. Eidetic has no account and no server.

## Install

You need macOS or Linux, [Claude Code](https://code.claude.com/docs), `git`, `python3` (3.9 or newer) and `sqlite3`.

**Small, without a model.** Takes a few seconds and searches by words. Only if your Python already has the package
`fastembed` does it download a model:

```bash
git clone https://github.com/LARIkoz/eidetic.git &&
  cd eidetic &&
  EIDETIC_EMBED_ENGINE=fastembed bash install.sh
```

**With semantic search,** which also finds a note by its meaning. On a Mac with Apple Silicon and Python 3.12 or newer
this downloads a model of about 1.1 GB. On other computers it does the same as the small installation, and you [add
semantic search afterwards](docs/settings.md#semantic-search):

```bash
git clone https://github.com/LARIkoz/eidetic.git &&
  cd eidetic &&
  bash install.sh
```

The installer asks up to four questions about models; Enter accepts the default. It remembers the answers; to add
semantic search to a small installation, see [semantic search](docs/settings.md#semantic-search). It adds hooks to
`~/.claude/settings.json` and puts its files under `~/.claude`: [the full
list](#what-does-it-change-and-what-leaves-my-computer). You can [remove it](#update-pause-or-remove) at any time;
your notes stay.

**What happens next:** open a new Claude Code session. Eidetic has indexed the notes in `~/.claude/projects/*/memory/`,
and Claude now sees a summary of them. With no notes yet there is little to see: ask Claude to remember something. To
check the installation:

```bash
bash ~/.claude/memory-system/bin/doctor.sh
```

Without semantic search it reports `degraded` and names what is missing. That is normal. You can also let an agent do
all this: give it [AGENTS.md](AGENTS.md).

## Do I need this if Claude Code has its own memory?

Often not. Claude Code has two kinds of memory built in, both [described in its
documentation](https://code.claude.com/docs/en/memory) (read on 24 December 2026): your `CLAUDE.md`, and auto memory,
the notes it writes for itself. For each project it loads the first 200 lines or 25 KB of the list `MEMORY.md` and opens
the other notes when it needs them.

| Your situation | What fits |
| --- | --- |
| One project, short `MEMORY.md` | the built-in memory |
| The knowledge is in your code, commits and documents | those; a note is useful only for the reason behind them |
| A rule must never be broken | a [hook](https://code.claude.com/docs/en/hooks) or a test |
| Several projects, many notes, some of them old | Eidetic, on top of the built-in memory: it reads the same notes |
| Every session recorded without your doing anything, a web viewer | [claude-mem](https://github.com/thedotmack/claude-mem) |
| Memory shared through the cloud, the same for many assistants | [Basic Memory](https://github.com/basicmachines-co/basic-memory), paid cloud plan |

**Does more memory make the answers better?** Not by itself, and no benchmark shows that Eidetic improves them. More
context can also distract. If your decisions are written in the repository and Claude finds them there, you gain little.
Eidetic helps with what rarely gets into a repository: your preferences, attempts that failed, and lessons from another
project.

## Does Claude Code remember between sessions?

*"Next day, same thing again": you explain the stack, the rules and yesterday's decision once more.*

Claude Code itself loads your `CLAUDE.md` and the first part of the list of its notes for this project. Eidetic adds at
every session start, without a command:

- your rules, from all projects; when there are too many to quote, the rest at least by name
- the notes of the current project, as many as fit; those of a project whose path begins the same way, such as `app-two`
  beside `app`, are mixed in
- the beginnings of notes from other projects changed in the last 14 days, as many as fit

The summary aims at 24,000 characters, about 10,000 tokens, on top of what Claude Code loads. With hundreds of rules it
gets longer. It can only contain what was written down. Claude Code writes notes by itself, and you can ask it to
remember something. You can also save a note from the terminal. Run this in the folder of the project; if Claude Code
has no notes there yet, the note is filed as belonging to no project:

```bash
echo "SQLite: one file, no server to run." | python3 ~/.claude/memory-system/bin/remember.py "Why SQLite"
```

The same title later adds an update to the same note. Notes saved this way count half in the search, because usually an
agent writes them. For full weight write the file yourself, in `~/.claude/projects/<project>/memory/`:

```markdown
---
name: use-real-db-in-tests
description: Tests run against a real database, never a mock
type: feedback
---
Tests use a real database. We were burned by a mock that hid a broken migration.
```

`type: feedback` makes it a rule. Claude Code uses the same type when it notes one of your corrections, so those become
rules too. [The note format](docs/MEMORY-SCHEMA.md) has the other types and fields.

Eidetic shows Claude a rule in every session, but it cannot force Claude to obey it. A
[hook](https://code.claude.com/docs/en/hooks) can: it blocks a command or an edit, whatever Claude decides.

## Can Claude use notes from my other projects?

*You solved this a month ago, in another repository, and Claude knows nothing about it.*

One search covers the notes of all your projects. In Claude Code type `/memory-recall why did we stop mocking the
database`. Claude can also start this search itself, but do not count on it. In a terminal (output shortened):

```bash
~/.claude/memory-system/bin/search.sh "database tests"
```

```
--- [1] score=4.4818 confidence=high (observed/user-explicit) [fts5] ---
  Confidence: all query terms matched
  File: ~/.claude/projects/-tmp-app/memory/use-real-db-in-tests.md
  Tests use a real database. We were burned by a mock that hid a broken migration.
```

When nothing fits well, the search says `No confident results` instead of passing off a weak match as a fact. By default
it looks for words; with [semantic search](docs/settings.md#semantic-search) it also finds a note by its meaning, and
one in another language. It says when a note was found only that way, and when it could not check whether the note fits.

**What it does not do:** it does not sync computers and does not share notes in a team.

## What happens to outdated notes?

*You changed a decision two months ago. The old note still comes up first, and Claude believes it.*

Eidetic checks the notes about once a day. In the search it ranks those lower that

- link to a note that no longer exists,
- have not been confirmed for a long time (60 to 365 days, depending on the kind of note),
- were extended by automatic capture three times or more and are still marked as written by an agent,
- are contradicted or replaced by another note that says so (`contradicts:`, `supersedes:`).

The first three count from the second check on. The session summary begins with the number of problems found and up to
eight examples. Eidetic does not delete notes on its own.

**What it does not do:** it does not compare notes with your code. If a function was renamed and no newer note says so,
the old note sinks only with age. Rules have no age limit.

## My CLAUDE.md is getting too long. What can I move?

*It began with ten lines. Now it is a junk drawer, and Claude skims it.*

Keep in `CLAUDE.md` what every session in this project needs. Move the rest, such as reasons, past failures and details
of one subsystem, into notes, one fact per file. The search finds them when they are needed. A rule that should hold in
all projects becomes a note with `type: feedback`.

A whole reference, such as API documentation or a book, belongs neither here nor there. Make it a [topic
base](docs/topic-bases.md): a separate index that Claude searches only in the projects where you attach it.

Eidetic neither reads nor changes your `CLAUDE.md`. It adds its own summary to the context, so do not expect it to save
tokens.

## What is on, and what you switch on yourself

| Feature | State after installation | To use it |
| --- | --- | --- |
| Context at session start, keyword search, checks for stale notes | on | nothing |
| Semantic search: finds a note by meaning, also across languages | on only if the installer set it up (Apple Silicon, Python 3.12+) | [install one package](docs/settings.md#semantic-search) and a model of 1 to 2 GB, or 130 MB for English only |
| Automatic capture: a model reads your conversations and files decisions, rules and lessons | **off** | one command, [see below](#automatic-capture) |
| Folders of your own notes: search finds them, nothing writes into them | off | [one line in the settings](docs/settings.md#folders-of-your-own-notes) |
| Export to Obsidian: a linked copy of your notes for reading | off | [one command, or a folder for regular export](docs/settings.md#obsidian-export) |

[Settings](docs/settings.md) has two more options: search through the functions of your code, and translation of
queries.

### Automatic capture

With capture on, a background job reads new conversations about once an hour and asks a model for decisions, rules and
lessons. It uses your `claude` command, or `codex` if Claude gives no answer, so parts of the conversation go to that
provider and count against your plan. Notes written this way are marked and count half. It is off because it has not
been proven in daily use yet.

```bash
bash ~/.claude/memory-system/bin/maintenance.sh capture on     # or: capture off
```

## Works with

| | Context at session start | Search on request | Automatic capture |
| --- | --- | --- | --- |
| **Claude Code** | yes | yes | if switched on |
| **Other agents with MCP** (Codex, Gemini, Cursor, Cline and so on) | no | yes, through the [bundled MCP server](docs/settings.md#other-agents-mcp) | no |

The installer expects the folder `~/.claude`. Windows is not supported.

## What does it change, and what leaves my computer?

- `~/.claude/memory-system/`: the program, its index and its logs
- `~/.claude/settings.json`: entries for four hooks; a copy from before the first installation lies beside it
- `~/.claude/hooks/`: four scripts. If you have a script of the same name, or changed one of ours, the installer stops and changes nothing
- `~/.claude/rules/memory-context.md`: the generated context that Claude Code loads
- `~/.claude/skills/`: the skills `memory-recall` and `eidetic-base`
- on macOS a LaunchAgent, `com.eidetic.maintenance`, which looks for work every 5 minutes
- with semantic search: `~/.venvs/eidetic-mlx`, and the model in `~/.cache/eidetic-mlx` or `~/.cache/fastembed`

**What leaves the computer.** Once every 6 hours at most, a session start asks GitHub whether there is a newer version;
nothing installs itself. Models are downloaded when semantic search is set up or first used. Your notes reach the
provider of the agent that reads them: Claude, and any other agent you connect. Beyond that, text goes to a model only
if you use automatic capture (conversations), the Obsidian export without `--no-polish` (notes) or a query
translator set to `cli` (your search query). Keys, tokens, e-mail addresses and similar data are taken out first, as far
as their form gives them away. If you let [another computer of yours](docs/settings.md#vectors-from-another-computer)
compute the vectors, the notes and questions go there unchanged. The logs of searches and tool calls stay local and hold
no query text and no commands:
[details](docs/settings.md#local-logs).

## Update, pause or remove

```bash
bash ~/.claude/memory-system/bin/update.sh                # install the newest version
bash ~/.claude/memory-system/bin/maintenance.sh off       # stop background work; `on` starts it again
```

With maintenance off, search and session context keep working from the last index.

To remove Eidetic, follow [Remove Eidetic](docs/settings.md#remove-eidetic): one command takes out its hooks and the
summary and leaves your notes and other settings alone. You then delete the skills and the program folder yourself.

## How it works

The hooks do almost nothing themselves. One background process per machine does the work: it updates the index, looks
for stale notes and, if you use them, prepares semantic search and exports the notes to Obsidian. A session start does
not wait for indexing; it reads the last finished index.

Search results are ranked by how well they match, multiplied by how well the note is proven, who wrote it, how fresh it
is and whether it is still current. Notes filed by an agent through capture or `remember.py` count half. Your files are
the truth and the index is disposable: `~/.claude/memory-system/bin/index.sh --full` rebuilds it. The exact weights are
in [How it works](docs/how-it-works.md).

The idea of linked notes that grow comes from [Zettelkasten](https://en.wikipedia.org/wiki/Zettelkasten) and Andrej
Karpathy's [LLM Wiki](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f).

## Documentation

- [Website](https://larikoz.github.io/eidetic/): how the memory of Claude Code works, what to do with a long `CLAUDE.md`, a comparison of memory tools
- [Settings](docs/settings.md): semantic search, capture, MCP, export, removal
- [How it works](docs/how-it-works.md): ranking, stale notes, confidence
- [Topic bases](docs/topic-bases.md): reference libraries per project
- [Prompts to copy](docs/prompts.md): let an agent install Eidetic or build a base
- [All documents](docs/README.md), including those for developers, and the [changelog](CHANGELOG.md)

Questions and bugs: [issues](https://github.com/LARIkoz/eidetic/issues). To help: [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE)
