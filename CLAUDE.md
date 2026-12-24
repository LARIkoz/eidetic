# Eidetic — Agent Instructions

You are working with Eidetic, a long-term memory system for Claude Code.

## Quick Setup (run this)

```bash
bash install.sh
```

Run it from the cloned folder. It installs the index, the hooks and two skills. On Apple Silicon with Python 3.12+ the
default also creates `~/.venvs/eidetic-mlx` and downloads a model of about 1.1 GB; `EIDETIC_EMBED_ENGINE=fastembed`
avoids that and needs no pip package. Installing for a user: follow [AGENTS.md](AGENTS.md).

## What happens after install

- **Every session start:** Your context gets all behavioral rules (at least by name), the notes of the project and recent notes from other projects. This is automatic — you don't need to do anything.
- **Automatic capture (off by default):** after `~/.claude/memory-system/bin/maintenance.sh capture on`, decisions, rules, and failures are extracted from marked conversations once an hour and compounded into existing memory files. Do not switch it on without asking the user.
- **Mid-session:** Use `/memory-recall <query>` to search all memories in an isolated context.

## If you're migrating from built-in auto-memory

The system runs beside Claude Code's own memory and indexes the notes it writes. Leave that memory on: it is where most notes come from.

**Do NOT:**

- Delete or modify existing MEMORY.md files
- Disable auto-memory without user confirmation
- Create a memory by hand without searching first (`bin/search.sh`); `bin/remember.py` updates a card of the same title

## Commit identity (maintainer machines only)

Maintainer commits (the LARIkoz fleet) MUST use the neutral identity — set once per clone:

```bash
git config user.name "Eidetic Maintainers"
git config user.email "maintainers@eidetic.invalid"
```

`.invalid` is an RFC 2606 reserved TLD: the address can never be verified by any GitHub account,
so commits map to nobody — now or ever. Never use `*@users.noreply.github.com` for a neutral
identity (`eidetic@users.noreply.github.com` is the noreply address of an unrelated dormant
GitHub account and misattributes our commits to it). Do not add AI attribution trailers
(Co-Authored-By, session links) — the committed `.claude/settings.json` disables them for
Claude Code; other agents must not add their own either. External contributors: ignore this
section and commit with your own identity.

## Website

`site/` is published to GitHub Pages by `.github/workflows/pages.yml`. The `google-site-verification` tag in `site/index.html`
and the key file `site/d0af06c5d1c895da7bad1608b474e1a0.txt` (IndexNow) must stay: search engines check them again.

## Architecture (for modifications)

```
~/.claude/memory-system/bin/   — all scripts (index, search, assemble, compound, lint, cleanup)
~/.claude/memory-system/db/    — SQLite databases (index.db, sessions.db)
~/.claude/hooks/               — SessionStart + Stop hooks
~/.claude/skills/memory-recall/, eidetic-base/ — recall skill (own context) and topic-base skill
~/.claude/rules/memory-context.md — auto-generated, auto-loaded by Claude
```

Documents: [docs/README.md](docs/README.md) is the index. When behaviour changes, change `README.md`, `README.ru.md` and the guide in `docs/`
in the same commit. `install.sh` and `update.sh` read the version from the badge in `README.md`.

## Key invariants

1. **Files are truth.** index.db is derived. Delete it → reindex → identical results.
2. **Feedback rules always visible.** If a type=feedback memory exists, it MUST appear in memory-context.md (not files named by `EIDETIC_NOTE_PATHS`: those are search only and never written, `bin/note_paths.py`). Truncation of feedback rules is a P3 violation.
3. **Compound before create.** Before writing a new memory, search FTS5 for existing memory on same topic. Update existing → don't duplicate.
4. **Agent-extracted = 0.5x weight.** Memories you create are discounted vs. user-created ones. This prevents hallucination reinforcement loops.
5. **Atomic writes.** Always use tempfile + os.replace(). Never write directly to a file that other hooks might read.
6. **Hooks do not work, the runner does.** SessionStart and Stop only touch `.maintenance-wanted`; `bin/maintenance_runner.py` does indexing, vectors, semantic checks, drift and vault export once per machine under `.maintenance.lock`, and reads marked conversations one at a time under `.signals.lock`. The embedding model is loaded only by `bin/model_run.py`, `index.sh --full`, `bin/embed_worker.py` (for another computer) and a search; with `EIDETIC_VECTOR_COMMAND` a search does not load it. SessionStart takes no shared lock: it reads the last committed index and replaces `memory-context.md` atomically, so a session never starts without context. Signal compounding still writes under `~/.claude/memory-system/.memory.lockfile` via `bin/lock_runner.py`. The approved v5.0.1 lifecycle JSONL stream is the narrow exception: one bounded `O_APPEND` write per metadata-only event line, with the fallback documented in the canonical plan. Update the hook docs if this changes.
7. **Weak recall is not memory.** Programmatic consumers must use `--json-object` or MCP `memory_search` and honor `no_confident_results=true`.
8. **Lifecycle matters.** `card_kind`, `status`, `supersedes`, and `superseded_by` affect recall. Current cards should outrank resolved/superseded/archived cards.

## Commands you can run

```bash
~/.claude/memory-system/bin/search.sh "query" --limit 5    # Search
~/.claude/memory-system/bin/search.sh "query" --json-object # Agent-safe structured search
~/.claude/memory-system/bin/search.sh --detail mem_...      # Fetch full content for a search result
~/.claude/memory-system/bin/index.sh --incremental          # Reindex
~/.claude/memory-system/bin/maintenance.sh status           # Index age, waiting work (also: off, on)
~/.claude/memory-system/bin/health.sh                       # Health check
~/.claude/memory-system/bin/lint.sh                         # Find issues
~/.claude/memory-system/bin/cleanup.sh --report             # Stale candidates
```

## Troubleshooting

- **Hook not firing:** Check `~/.claude/settings.json` — hooks must be registered under SessionStart and Stop.
- **Search returns nothing:** Run `index.sh --full` to rebuild.
- **memory-context.md empty:** Check if `~/.claude/rules/` directory exists. Check `health.sh` output.
- **Remove it:** [docs/settings.md](docs/settings.md#remove-eidetic). `bin/rollback.sh` takes only Eidetic's own entries and scripts out.
