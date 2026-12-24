# Settings

Everything here is optional. The commands use the default folder `~/.claude/memory-system`.

- [Where settings live](#where-settings-live)
- [Folders of your own notes](#folders-of-your-own-notes)
- [Semantic search](#semantic-search)
- [Automatic capture](#automatic-capture)
- [Query translation](#query-translation)
- [Code search](#code-search)
- [Obsidian export](#obsidian-export)
- [Other agents (MCP)](#other-agents-mcp)
- [Background work](#background-work)
- [Size of the session context](#size-of-the-session-context)
- [Local logs](#local-logs)
- [Check, update, rebuild](#check-update-rebuild)
- [Remove Eidetic](#remove-eidetic)
- [Experimental layers](#experimental-layers)

## Where settings live

Settings are variables that begin with `EIDETIC_`. Put them, one per line, into `~/.claude/memory-system/local.env`:

```
EIDETIC_VAULT_DIR=/Users/you/notes/eidetic
EIDETIC_VECTOR_QUIET=09:00-18:00
```

An update does not touch this file. The session-start hook and the background process read it. A search you start by hand
reads only its own environment and the small files that the installer writes: `.embed_profile`, `.embed_engine`,
`.translate_backend` and `.signal_model`. To change one of those four, run `install.sh` again with the variable named
below, or write the new value into the file.

## Folders of your own notes

Do you, or another program, keep notes somewhere else? Name the folders and files in `local.env`, separated by `:`, and
search finds them too:

```bash
EIDETIC_NOTE_PATHS="~/notes:~/other-agent/DECISIONS.md"
```

- Of a folder the `.md` files directly in it are read, not the folders below, and not `MEMORY.md` and `BACKLOG.md`.
- A file named by itself is read whatever it is called. If a file is a list, every item is found by itself, under its
  date if it begins with one (`- 2026-03-02 14:05 ...`). An item you take out disappears from the index.
- Eidetic never writes into these files and does not judge them: no capture, no checks for stale notes, no summaries.
- They do not appear at the start of a session, rules (`type: feedback`) included. A rule that every session must see
  belongs into a note of Eidetic.
- `EIDETIC_NOTE_CUT=" -- added by"` ends every line of these files where this text begins, in the index only. That helps
  when a program adds the same tail to each line.

The change counts from the next index run. `doctor.sh` names a folder or file that it cannot read. If the vectors come
from [another computer](#vectors-from-another-computer), these notes go there as well, with keys and passwords taken out.

## Semantic search

Keyword search needs the same words in the query and in the note. Semantic search also finds a note by its meaning, and a
note written in another language. It needs a local model:

| Profile                  | Model                 | Languages | Download     |
| ------------------------ | --------------------- | --------- | ------------ |
| `multilingual` (default) | multilingual-e5-large | about 100 | about 2 GB, on Apple Silicon 1.1 GB |
| `english`                | bge-small-en-v1.5     | English   | about 130 MB |

**Mac with Apple Silicon, Python 3.12 or newer.** The installer sets this up by default. It creates a Python environment
in `~/.venvs/eidetic-mlx`, downloads the model and computes the first vectors. To install without it:

```bash
EIDETIC_EMBED_ENGINE=fastembed bash install.sh
```

To add it later, run `EIDETIC_EMBED_PROFILE=multilingual EIDETIC_EMBED_ENGINE=mlx bash install.sh` in the cloned
repository. The engine `mlx` works only with the multilingual model.

**Linux, and other Macs.** Install the package `fastembed`; it needs Python 3.10 or newer. Eidetic's scripts use the
environment `~/.venvs/eidetic-mlx` whenever it exists, whatever is installed in it, so this works without touching the
Python of your system:

```bash
python3 -m venv ~/.venvs/eidetic-mlx
~/.venvs/eidetic-mlx/bin/pip install 'fastembed==0.8.0'
~/.claude/memory-system/bin/index.sh --full
```

The last command downloads the model to `~/.cache/fastembed` and computes the vectors. For many notes this takes a while,
because Eidetic limits itself to about 20 % of the processor ([resource budget](resource-budget.md)). For the smaller
English model run `EIDETIC_EMBED_PROFILE=english bash install.sh` first.

Keep the version `0.8.0`: another version can compute different vectors, and Eidetic then falls back to keyword search
until you rebuild the index.

If the model is missing or does not answer in time, a search returns keyword results and says so. The same happens right
after heavy work, such as the first indexing: Eidetic is then keeping to its [resource budget](resource-budget.md).

### Vectors from another computer

If this computer rarely has memory to spare, another computer of yours can compute the vectors. Copy the folder `bin/` there,
install the same embedding engine, and put one line into `~/.claude/memory-system/local.env` here:

```bash
EIDETIC_VECTOR_COMMAND=ssh -o BatchMode=yes HOST nice python3 eidetic/bin/embed_worker.py
```

The texts of new and changed notes go to that computer, and so does the question of a search. Nothing is kept there. Every
request for notes also asks for three known texts; unless their vectors come back the same, nothing is stored. Only an
empty store starts without this check.

- New notes are sent every three hours. If the other computer is busy, Eidetic asks again after ten minutes.
- A search waits five seconds for the vector of its question. Without an answer it returns keyword results and says so. It
  never loads the model here.
- In the background, the model here takes over only after a whole day without an answer, or when the experimental semantic
  checks need it. `install.sh` and `index.sh --full` still compute here.
- `maintenance.sh status` shows which computer did the last run, since when the other one refuses, and how many questions
  it answered in the last 24 hours.

The second check of a search ([confidence](how-it-works.md#search)) can run there as well. It needs a line of its own:

```bash
EIDETIC_CHECK_COMMAND=ssh -o BatchMode=yes HOST nice python3 eidetic/bin/embed_worker.py
```

It sends the question and the beginnings of the first five results. The other computer needs the package `fastembed` for
it, also when it computes the vectors with `mlx`, and the model must already be there: a check ends after five seconds,
which is too short for a download. Without this line nothing checks the results found by meaning when the vectors come
from another computer; two words of the question in the note then count as a weaker sign. Settings for the other
computer, in the environment of the command:

- `EIDETIC_CHECK_MODEL_DIR`: a folder with the compact build of the model (`onnx/model_quantized.onnx` and the JSON files of
  `jinaai/jina-reranker-v2-base-multilingual`). The download is 280 MB instead of 1.1 GB, and a check takes 0.9 GB of memory
  instead of up to 2.8 GB.
- `EIDETIC_CHECK_MIN_FREE_PCT`: free memory it needs, 25 % by default.
- `EIDETIC_CHECK_GATE`: a command that says with exit code 0 that the check may run now. It has one second.

### No model on this computer

`EIDETIC_NO_MODEL=1` in `local.env` forbids every load of a model on this computer, whatever else is set and whoever starts
the program: search, index, background work and semantic checks. Search then works by words, or with the vectors of another
computer if you named one. `doctor.sh` and `maintenance.sh status` say that the setting is on.

## Automatic capture

Off by default. With capture on, a background process looks at conversations that have new text, about once an hour and
one at a time. A model picks out decisions, rules, lessons and facts. Each one is added to a note on the same subject in
the same project, or to the file of the day in `signals/`. Such notes carry `source: agent-extracted` and count half as
much as notes without that mark.

```bash
bash ~/.claude/memory-system/bin/maintenance.sh capture          # shows on or off
bash ~/.claude/memory-system/bin/maintenance.sh capture on
bash ~/.claude/memory-system/bin/maintenance.sh capture off
```

Excerpts of the conversation go to the model of your own command-line tool: `claude` first, `codex` if Claude gives no
usable answer. Keys, tokens, e-mail addresses and similar data are taken out first, as far as their form gives them away.
A long conversation takes several requests. They count against your plan.

- `EIDETIC_SIGNAL_MODEL=haiku bash install.sh` selects the cheaper Claude model; the default is `sonnet`.
- `EIDETIC_SIGNAL_DELAY` sets how many seconds a conversation waits before it is read (3600).
- An empty file `~/.claude/memory-system/.signals-off` stops capture whatever else is set.

## Query translation

For notes in English and questions in another script (Russian, Arabic, Chinese, Japanese, Korean). Eidetic searches with
the original and with the translation and merges both. Off by default. Choose with
`EIDETIC_QUERY_TRANSLATE=<value> bash install.sh`:

| Value    | What translates                        | What it needs                                                                                                           |
| -------- | -------------------------------------- | ----------------------------------------------------------------------------------------------------------------------- |
| `apple`  | macOS, on the device                   | macOS 26 or newer, Xcode command line tools, the language added under System Settings → General → Translation Languages |
| `opusmt` | a local model, Russian to English only | `ctranslate2`, `sentencepiece` and `huggingface_hub` in the same environment                                            |
| `cli`    | the `codex` command                    | an account; the query is sent to the provider                                                                           |
| `auto`   | `apple`, or `opusmt` if that is missing | never sends the query to a provider                                                                                     |
| `off`    | nothing                                |                                                                                                                         |

If a translator fails, the search goes on without it.

## Code search

With tree-sitter installed, each session start indexes the functions and classes of the current project (`.py`, `.js`,
`.ts`, `.tsx`, `.sh`). They then appear in search results; `search.sh "rate limit" --type code` shows only code.

```bash
python3 -m venv ~/.venvs/eidetic-mlx     # only if the environment does not exist yet
~/.venvs/eidetic-mlx/bin/pip install tree-sitter tree-sitter-python tree-sitter-javascript tree-sitter-bash
```

Add `tree-sitter-typescript` for TypeScript.

## Obsidian export

```bash
bash ~/.claude/memory-system/bin/export-vault.sh --no-polish              # to ~/Documents/eidetic-vault/
bash ~/.claude/memory-system/bin/export-vault.sh ~/my-vault --no-polish   # to another folder
```

The vault is a copy for reading: a start page, one folder per type of note, links between notes. Eidetic never reads it
back, so changes made in the vault are lost. The target must be a new folder or one that Eidetic made. On a Mac with
Obsidian the vault is also opened there; `--no-open` prevents that.

Without `--no-polish` the script sends each note to Claude to be rewritten for easier reading, if it finds a program
called `claude-batch`. That program is not part of Eidetic.

For a regular export set `EIDETIC_VAULT_DIR` in `local.env`. The background process then exports at most once an hour,
only after a change and without any model. On macOS choose a folder outside Documents and Desktop, because macOS asks for
permission when a background program opens those.

## Other agents (MCP)

Any agent that speaks MCP can search the same notes through the bundled server. Write the full path; most programs do
not expand `~`:

```json
{
  "mcpServers": {
    "eidetic": {
      "command": "python3",
      "args": ["/Users/you/.claude/memory-system/mcp_server.py"]
    }
  }
}
```

If you use semantic search, put `/Users/you/.venvs/eidetic-mlx/bin/python3` in place of `python3`.

The tools are `memory_search`, `memory_search_detail`, `memory_serendipity` (connections to other projects),
`memory_health`, `memory_reindex`, `memory_lint` and `export_vault`. There is no tool for writing notes; use
[`remember.py`](MEMORY-SCHEMA.md#how-notes-are-written). An agent should respect the field `no_confident_results`: when
it is true, the results are guesses; `message` says in plain words how sure they are.

Context at session start works only in Claude Code, because it uses Claude Code's hooks. The installer needs the folder
`~/.claude`; without Claude Code, create it yourself.

## Background work

One process per machine does all background work. On macOS a LaunchAgent starts it every 5 minutes. On Linux, and with
`EIDETIC_SCHEDULER=hooks` set before the installation, a hook starts it when it has not run for 15 minutes.

```bash
bash ~/.claude/memory-system/bin/maintenance.sh status    # age of the index, waiting work, failures
bash ~/.claude/memory-system/bin/maintenance.sh off
bash ~/.claude/memory-system/bin/maintenance.sh on
```

Optional work waits while memory is short or the machine is busy:

| Variable                      | Default | Meaning                                                |
| ----------------------------- | ------- | ------------------------------------------------------ |
| `EIDETIC_VECTOR_INTERVAL`     | 10800   | least number of seconds between two loads of the model |
| `EIDETIC_VECTOR_MIN_FREE_PCT` | 40      | free memory in percent needed to load the model        |
| `EIDETIC_VECTOR_MAX_LOAD_PER_CORE` | 1  | highest load per core at which the model may start; 0 ignores the load |
| `EIDETIC_VECTOR_QUIET`        | unset   | no model at these times, for example `09:00-18:00`; separate several with commas |
| `EIDETIC_MIN_FREE_PCT`        | 20      | free memory in percent needed for other optional work  |
| `EIDETIC_MAX_LOAD_PER_CORE`   | 4       | highest load per core for everything but the model; 0 ignores the load |

All settings of the process are listed at the top of [`bin/maintenance_runner.py`](../bin/maintenance_runner.py).

## Size of the session context

The context has a budget of 24,000 characters. Rules (`type: feedback`) are never dropped: when they do not fit, the
less important ones appear only by name. With hundreds of rules that list can exceed the budget.
`EIDETIC_FEEDBACK_OVERFLOW=pointer` in `local.env` replaces the names that do not fit with one line and leaves out the
block about the latest handoff.

## Local logs

These files stay on your computer:

| File in `~/.claude/memory-system/` | Content                                                                                    | Switch                                                         |
| ---------------------------------- | ------------------------------------------------------------------------------------------ | -------------------------------------------------------------- |
| `db/usage.log`                     | which notes a search found, with a hash in place of the query                              | `EIDETIC_USAGE_LOG=off`                                        |
| `db/inject_log.jsonl`              | size of the context of each session, names of the notes and of the project folder          | `EIDETIC_VALUE_TELEMETRY=off`                                  |
| `db/sessions.db`                   | the sessions per project, with the folder                                                  |                                                                |
| `events/lifecycle/`                | that a file was edited or a command ran, its kind and result; no commands, paths or output | remove the `lifecycle-signals.sh` entries from `settings.json` |
| `events/question-vectors.log`      | time, seconds and result of each question to the other computer, never its text            |                                                                |
| `events/question-checks.log`       | the same for the second check of a search                                                |                                                                |
| `log.md`                           | notes added by `remember.py` or by capture, and updates of Eidetic                         |                                                                |

`python3 ~/.claude/memory-system/bin/usage_stats.py --top 20` shows which notes are found most and which never.

## Check, update, rebuild

```bash
bash ~/.claude/memory-system/bin/doctor.sh           # full check with advice
bash ~/.claude/memory-system/bin/update.sh           # install the newest version from GitHub
bash ~/.claude/memory-system/bin/index.sh --full     # rebuild the index from the notes
```

Without semantic search and Obsidian export the doctor says `degraded` and lists both as things to fix. That is expected:
keyword search and session context work.

## Remove Eidetic

Close your Claude Code sessions first. Then run:

```bash
bash ~/.claude/memory-system/bin/rollback.sh
rm -f ~/.claude/skills/{memory-recall,eidetic-base}/SKILL.md
rmdir ~/.claude/skills/memory-recall ~/.claude/skills/eidetic-base
```

`rollback.sh` stops the background process and takes Eidetic's own entries, hook scripts and summary out. A longer command of
yours that also starts one of these scripts stays, and so does that script. A script that is not exactly a version Eidetic
has shipped, because it is yours or you changed it, stays too, with its entry. The program names all of these. All other
settings stay as they are. Use the version from 5.15.0 on: before that, `rollback.sh` put back an old copy of
`settings.json`. To get the newer one, run `update.sh` first.

Your notes in `~/.claude/projects/` stay. So do two copies of your settings, which you can delete once Claude Code starts
as usual: `~/.claude/settings.json.before-rollback` and `~/.claude/settings.json.pre-memory-system`. The last summary is kept
as `~/.claude/rules/memory-context.md.before-rollback`, which Claude Code does not load; a file of that name that Eidetic
did not generate stays where it is. The folder `~/.claude/memory-system/` stays too, because `memory/` and `signals/`
inside it can hold notes that belong to no project. Look into them, then delete the folder. If you used semantic search, `~/.venvs/eidetic-mlx`, `~/.cache/eidetic-mlx` and `~/.cache/fastembed` hold the program and the model.

Versions before 5.15.0 copied every script in `~/.claude/hooks/` to a file ending in `.bak` before each installation, and
`update.sh` keeps the previous scripts as `*.sh.pre-update`. Delete these copies when you do not need them. If an installation wrote over a skill or a summary that was not from Eidetic, the
earlier file is beside it, ending in `.before-eidetic`. If you installed with `EIDETIC_SETUP_CRON=1`, also remove the line with
`export-vault.sh` with `crontab -e`.

## Experimental layers

The code contains further layers that are off and not recommended for general use: a confidence value per note,
recognition of contradictions nobody declared, summaries across several notes, and filing of answers after a check by a
model. Some of them need services that are not part of this repository. The [changelog](../CHANGELOG.md) describes them
under 5.14.0.
