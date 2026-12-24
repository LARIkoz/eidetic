# Contributing to Eidetic

Bug reports, questions and pull requests are welcome. For a larger change open an issue first, so that nobody works for
nothing.

## Try your change

```bash
python3 -m unittest discover -s tests                # the whole suite, without a model and without pip packages
```

The tests use temporary folders. To try an installation without touching your own, give it another home:

```bash
export HOME="$(mktemp -d)" && mkdir "$HOME/.claude" && EIDETIC_EMBED_ENGINE=fastembed bash install.sh
bash "$HOME/.claude/memory-system/bin/doctor.sh"
```

Close that terminal afterwards, because `HOME` stays changed in it.

## Rules

- The core uses only bash, sqlite3 and the Python standard library, and runs on Python 3.9. Everything else is optional
  and must fail softly.
- Write files through a temporary file and `os.replace()`.
- A hook must never stop a session: it exits with 0 and loses no data.
- Cards written by an agent carry `source: agent-extracted`.
- The notes are the truth; the index can always be rebuilt from them.

More for work on the code: [CLAUDE.md](CLAUDE.md), [vocabulary](CONTEXT.md), [developer documents](docs/README.md).

## Report a bug

Say what you did, what you expected and what happened, and add the output of:

```bash
bash ~/.claude/memory-system/bin/doctor.sh
```

Look through it first: it contains your user name in paths and can contain names of your notes.
