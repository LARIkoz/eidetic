# Eidetic — Agent Instructions

You are working with Eidetic, a long-term memory system for Claude Code.

## Quick Setup (run this)

```bash
bash install.sh
```

This installs everything: FTS5 index, hooks, recall skill, session counter. Zero pip installs needed.

## What happens after install

- **Every session start:** Your context is enriched with 59+ behavioral rules + project context + recent cross-project knowledge. This is automatic — you don't need to do anything.
- **Automatic capture (off by default):** with `EIDETIC_SIGNALS=on` in `~/.claude/memory-system/local.env`, decisions, rules, and failures are extracted from marked conversations once an hour and compounded into existing memory files. Do not switch it on without asking the user.
- **Mid-session:** Use `/memory-recall <query>` to search all memories in an isolated context.

## If you're migrating from built-in auto-memory

The system runs in parallel with MEMORY.md auto-load (Phase A). Nothing breaks. After 5 stable sessions, the user can disable auto-memory in settings.json.

**Do NOT:**

- Delete or modify existing MEMORY.md files
- Disable auto-memory without user confirmation
- Manually create memories without checking FTS5 first (use compound.py)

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

## Architecture (for modifications)

```
~/.claude/memory-system/bin/   — all scripts (index, search, assemble, compound, lint, cleanup)
~/.claude/memory-system/db/    — SQLite databases (index.db, sessions.db)
~/.claude/hooks/               — SessionStart + Stop hooks
~/.claude/skills/memory-recall/ — context:fork recall skill
~/.claude/rules/memory-context.md — auto-generated, auto-loaded by Claude
```

## Key invariants

1. **Files are truth.** index.db is derived. Delete it → reindex → identical results.
2. **Feedback rules always visible.** If a type=feedback memory exists, it MUST appear in memory-context.md. Truncation of feedback rules is a P3 violation.
3. **Compound before create.** Before writing a new memory, search FTS5 for existing memory on same topic. Update existing → don't duplicate.
4. **Agent-extracted = 0.5x weight.** Memories you create are discounted vs. user-created ones. This prevents hallucination reinforcement loops.
5. **Atomic writes.** Always use tempfile + os.replace(). Never write directly to a file that other hooks might read.
6. **Hooks do not work, the runner does.** SessionStart and Stop only touch `.maintenance-wanted`; `bin/maintenance_runner.py` does indexing, vectors, semantic checks, drift and vault export once per machine under `.maintenance.lock`, and reads marked conversations one at a time under `.signals.lock`. The embedding model is loaded only by `bin/model_run.py` and by a search. SessionStart takes no shared lock: it reads the last committed index and replaces `memory-context.md` atomically, so a session never starts without context. Signal compounding still writes under `~/.claude/memory-system/.memory.lockfile` via `bin/lock_runner.py`. The approved v5.0.1 lifecycle JSONL stream is the narrow exception: one bounded `O_APPEND` write per metadata-only event line, with the fallback documented in the canonical plan. Update the hook docs if this changes.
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
- **Rollback everything:** `bash ~/.claude/memory-system/bin/rollback.sh` — 5 seconds, restores pre-install state.
