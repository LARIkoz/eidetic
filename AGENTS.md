# Install Eidetic with an agent

For a coding agent (Claude Code, Codex, Cursor and others) that a user asked to install Eidetic. Goal: a working
installation whose optional parts the user knowingly chose.

## Steps

1. **Check.** You need macOS or Linux, `git`, `python3` 3.9 or newer, `sqlite3` and the folder `~/.claude`. If
   `~/.claude/memory-system/bin/doctor.sh` exists, Eidetic is installed already: run it, show the result and stop.

2. **Clone.** The installer must be run from the cloned folder.

   ```bash
   git clone https://github.com/LARIkoz/eidetic.git && cd eidetic
   ```

3. **Ask the user four things.** Name the default; "defaults" is a valid answer.

   | Variable | Values | Meaning |
   | --- | --- | --- |
   | `EIDETIC_EMBED_ENGINE` | `mlx`, `fastembed` | `mlx` is the default on Apple Silicon with Python 3.12+ and the `multilingual` profile: it creates `~/.venvs/eidetic-mlx` and downloads a model of about 1.1 GB. `fastembed` is the default elsewhere: it installs nothing, and search works with keywords until the user adds the package, see step 5. |
   | `EIDETIC_EMBED_PROFILE` | `multilingual` (default), `english` | the model for semantic search: about 100 languages, or English only and much smaller |
   | `EIDETIC_QUERY_TRANSLATE` | `off` (default), `auto`, `apple`, `opusmt`, `cli` | translation of questions into the language of the notes |
   | `EIDETIC_SIGNAL_MODEL` | `sonnet` (default), `haiku` | the model for automatic capture, used only if the user switches capture on |

4. **Install** with the answers; leave out what stays at the default.

   ```bash
   EIDETIC_NONINTERACTIVE=1 EIDETIC_EMBED_ENGINE=fastembed bash install.sh
   ```

   `EIDETIC_NONINTERACTIVE=1` suppresses the questions. With `apple`, or `auto` on macOS, the installer may ask for a
   language pack that only the user can add: System Settings → General → Translation Languages. Pass that on. Without the
   pack search still works.

5. **Semantic search with `fastembed`,** only if the user wants it; needs Python 3.10 or newer and a download of about
   2 GB:

   ```bash
   python3 -m venv ~/.venvs/eidetic-mlx
   ~/.venvs/eidetic-mlx/bin/pip install 'fastembed==0.8.0'
   ~/.claude/memory-system/bin/index.sh --full
   ```

6. **Check the result** and report it:

   ```bash
   bash ~/.claude/memory-system/bin/doctor.sh
   ```

   There must be no line with ❌. `VERDICT: ⚠️ degraded` with hints about `fastembed` and the vault export is normal for an
   installation without these two options. "0 memory files found" is normal where Claude Code has not kept any notes yet. With semantic search the section "Functional canary" must show ✅.

7. **Tell the user:** a new Claude Code session gets the context by itself; `/memory-recall <question>` searches; automatic
   capture from conversations is off and `bash ~/.claude/memory-system/bin/maintenance.sh capture on` switches it on;
   how to remove everything is in [docs/settings.md](docs/settings.md#remove-eidetic).

## Rules

- Do not switch capture on and do not install optional packages without the user's word.
- Change a choice later by running `install.sh` again with the variable. After a change of the embedder run
  `~/.claude/memory-system/bin/index.sh --full`.
- For agents other than Claude Code add the [MCP server](docs/settings.md#other-agents-mcp).
- To work on the code of this repository, read [CLAUDE.md](CLAUDE.md) and [CONTRIBUTING.md](CONTRIBUTING.md).
