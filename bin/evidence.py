#!/usr/bin/env python3
"""Eidetic v6 STEP 1B — evidence event emission (append-under-lock).

The deterministic writer-path API that lands typed lifecycle events on a card's
`## Evidence` section (spec §3.2, §4.5). The markdown is the durable truth; the
`card_events` projection + `confidence` fold are rebuilt from it on reindex.

Rules honoured here:
  * DUAL-WRITE = ONE append to `## Evidence` (append-only, human-auditable).
  * Deterministic actor tier + Δ annotation per event_type — an LLM may suggest
    WHICH card a signal maps to, but never the Δ (§4.5). The fold recomputes the
    effective delta; the written Δ is decorative/audit.
  * Concurrency-safe: the append runs under a non-blocking flock so two sessions
    ending together cannot interleave a half-written line (risk #6), and an
    identical (ts, event_type) line is de-duped rather than double-applied.

Nothing here is public API; it is an internal v6 rail.
"""

import fcntl
import hashlib
import os
import re
import sys
import tempfile
import time
from datetime import datetime

# A shared lock dir in the system temp — the per-card lock file lives HERE, not
# next to the card, so it is never corpus litter and is never indexed.
_LOCK_DIR = os.path.join(tempfile.gettempdir(), "eidetic-evlocks")


def _lock_path_for(card_path):
    """A STABLE, PERSISTENT lock-file path for a card (audit NEW-1), keyed by its
    absolute path. Never unlinked: unlinking recreated the inode per open() and
    let a post-unlink opener flock a FRESH inode concurrently with a holder of
    the old one → a lost update under contention. A persistent path = one inode
    = true mutual exclusion; flock still auto-releases on close/process death, so
    a killed writer never leaves a stale lock (recoverable, no deadlock)."""
    try:
        os.makedirs(_LOCK_DIR, exist_ok=True)
        key = hashlib.sha1(os.path.abspath(card_path).encode("utf-8")).hexdigest()
        return os.path.join(_LOCK_DIR, key + ".lock")
    except OSError:  # pragma: no cover — temp unavailable; still flock-correct
        return card_path + ".evlock"

# Bounded retry/backoff so contended appends are LOSSLESS (audit F1b) rather than
# busy-exit-dropped: a handful of concurrent session-end / drift writers all
# serialize instead of silently losing an event. The budget is short enough that
# a permanently-held lock still returns False promptly.
_LOCK_ATTEMPTS = 40
_LOCK_BACKOFF_BASE = 0.004
_LOCK_BACKOFF_MAX = 0.04


def events_enabled():
    """Phase-A ACTIVATION flag (audit F1a, spec §10). Default OFF ⇒ a fresh v6
    install NEVER mutates user memory files: all `## Evidence` writes (emission +
    decay) are gated here. Flip EIDETIC_CONFIDENCE_EVENTS on to activate event
    accrual — the rails then exercise while ranking stays dark until the SEPARATE
    EIDETIC_CONFIDENCE_RANKING flag (Phase B). Two-stage rollout, one flag each."""
    return os.environ.get("EIDETIC_CONFIDENCE_EVENTS", "").strip().lower() in (
        "1", "on", "true", "yes")


def _acquire_under_retry(lock_fd):
    """Non-blocking flock with bounded exponential backoff. Returns True once
    held, or False only after the whole budget is exhausted (a stuck holder)."""
    delay = _LOCK_BACKOFF_BASE
    for _ in range(_LOCK_ATTEMPTS):
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            time.sleep(delay)
            delay = min(delay * 1.5, _LOCK_BACKOFF_MAX)
    return False

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import note_paths  # noqa: E402
try:
    import confidence as _C
except ImportError:  # pragma: no cover
    _C = None

# event_type -> (actor label written to the line, actor_tier). Deterministic.
_ACTOR_FOR = {
    "observed": ("agent-extracted", 1),
    "verified_by_test": ("test", 2),
    "confirmed": ("user-explicit", 3),
    "corrected": ("user-explicit", 3),
    "contradicted": ("user-explicit", 3),  # tier 2 when test-sourced (pass actor="test")
    "decayed": ("system", 2),
}
_ACTOR_TIER = {"agent-extracted": 1, "agent": 1, "test": 2, "verification": 2,
               "user-explicit": 3, "system": 2}


def _base_delta(event_type):
    if _C is not None:
        return _C.EVENT_SPECS.get(event_type, {"delta": 0.0})["delta"]
    return {"observed": 0.05, "verified_by_test": 0.15, "confirmed": 0.20,
            "corrected": -0.40, "contradicted": -0.30, "decayed": -0.10}.get(event_type, 0.0)


def format_line(event_type, actor, ts, session_id=None, delta=None, note=""):
    """Render one `## Evidence` line (parsed back by index_impl.parse_evidence_events)."""
    if delta is None:
        delta = _base_delta(event_type)
    parts = [ts, event_type, actor]
    if session_id:
        parts.append(f"sess={session_id}")
    parts.append(f"Δ{'+' if delta >= 0 else ''}{delta:.2f}")
    if note:
        clean = str(note).replace("\n", " ").replace('"', "'").strip()
        parts.append(f'"{clean}"')
    return "- " + " · ".join(parts)


def _insert_into_evidence(content, line):
    """Return content with `line` appended to the `## Evidence` section (created
    at the end if absent). Idempotent: if an identical (ts · event_type) line
    already exists, returns content unchanged."""
    ts_type = " · ".join(line[2:].split(" · ")[:2])  # "<ts> · <event_type>"
    for existing in content.splitlines():
        st = existing.strip()
        if st.startswith("- ") and st[2:].startswith(ts_type):
            return content  # de-dup (risk #6)

    lines = content.splitlines(keepends=True)
    # find the `## Evidence` heading and the end of its block (next `## ` or EOF)
    ev_idx = None
    for i, ln in enumerate(lines):
        if ln.strip().lower() == "## evidence":
            ev_idx = i
            break
    if ev_idx is None:
        body = content.rstrip("\n")
        return body + f"\n\n## Evidence\n\n{line}\n"
    end = len(lines)
    for j in range(ev_idx + 1, len(lines)):
        if lines[j].lstrip().startswith("## "):
            end = j
            break
    block = "".join(lines[ev_idx:end]).rstrip("\n")
    rest = "".join(lines[end:])
    new_block = block + f"\n{line}\n"
    prefix = "".join(lines[:ev_idx])
    if rest:
        new_block += "\n"
    return prefix + new_block + rest


import contextlib as _contextlib


@_contextlib.contextmanager
def card_lock(card_path):
    """Acquire the SAME persistent per-card flock `append_event` uses, for a caller
    that needs its own read-modify-write of the card FILE to be atomic w.r.t. event
    appends and other writers (M2's region byte-splice). Yields True if held, False
    if the retry budget was exhausted (a stuck holder — the caller must fail LOUD,
    never silently drop the write). The lock FILE persists (NEW-1); flock auto-
    releases on close/process death (no deadlock, stale-lock-loud-recovery)."""
    lock_path = _lock_path_for(card_path)
    lock_fd = None
    try:
        lock_fd = open(lock_path, "a")
        held = _acquire_under_retry(lock_fd)
        yield held
    finally:
        if lock_fd is not None:
            lock_fd.close()


def append_event(card_path, event_type, actor=None, session_id=None, note="",
                 ts=None, delta=None, _locked=False, _content=None):
    """Append one typed event to a card's `## Evidence` under an exclusive lock.

    Returns True if a line was written, False on a no-op (unknown type, missing
    file, lock contention, or a de-duped identical event). Never raises.

    `_locked=True` skips acquiring the flock — the CALLER already holds this card's
    `card_lock` (M2's spool-under-lock). flock is per-open-file-description, so a
    second acquisition from the same process on a different fd would EWOULDBLOCK and
    the event would be silently dropped; `_locked` avoids that self-deadlock.
    """
    # A prepared region/marker and its event share one atomic replacement.
    # Only a caller already holding the card lock may supply prepared content.
    if _content is not None and not _locked:
        from maintenance_status import note_failure
        note_failure("evidence_write", "prepared_content_requires_lock")
        return False
    # Phase-A gate (F1a): default install writes nothing to user files.
    if not events_enabled():
        return False
    if event_type not in _ACTOR_FOR:
        return False
    if note_paths.read_only(card_path):     # EIDETIC_NOTE_PATHS: read, never written
        return False
    if not card_path or not os.path.exists(card_path):
        from maintenance_status import note_failure
        note_failure("evidence_write", "missing_card")
        return False
    if actor is None:
        actor = _ACTOR_FOR[event_type][0]
    ts = ts or datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    line = format_line(event_type, actor, ts, session_id=session_id, delta=delta, note=note)

    lock_path = _lock_path_for(card_path)
    lock_fd = None
    try:
        # PERSISTENT lock file (never unlinked) at a stable path → one inode →
        # TRUE mutual exclusion (audit NEW-1). "a" doesn't truncate a concurrent
        # holder's file. flock still auto-releases on close/process death.
        if not _locked:
            lock_fd = open(lock_path, "a")
            if not _acquire_under_retry(lock_fd):
                from maintenance_status import note_failure
                note_failure("evidence_write", "lock_contended")
                return False  # a stuck holder — bounded wait, no lost line under it
        with open(card_path, "r", encoding="utf-8", newline="") as f:
            content = f.read()
        if _content is not None:
            content = _content
        new_content = _insert_into_evidence(content, line)
        if new_content == content:
            # Keep the existing (timestamp, type) identity, but a different
            # requested line colliding with it has not actually been written.
            if line not in [existing.strip() for existing in content.splitlines()]:
                from maintenance_status import note_failure
                note_failure("evidence_write", "timestamp_collision")
            return False  # de-duped, or retryable collision
        d = os.path.dirname(card_path)
        fd, tmp = tempfile.mkstemp(dir=d, suffix=".evtmp")
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(new_content)
        os.replace(tmp, card_path)
        return True
    except Exception as exc:
        from maintenance_status import note_failure
        note_failure("evidence_write", exc)
        return False
    finally:
        if lock_fd is not None:
            lock_fd.close()  # release the flock; the lock FILE persists (NEW-1)


# --- typed emitters (deterministic tier + Δ; the writer-path entry points) ----
def observed(card_path, session_id=None, note=""):
    """Agent re-derived the pattern (tier 1). §4.5 bullet 1."""
    return append_event(card_path, "observed", session_id=session_id, note=note)


def confirmed(card_path, session_id=None, note=""):
    """User re-affirmed the behavior (tier 3)."""
    return append_event(card_path, "confirmed", session_id=session_id, note=note)


def corrected(card_path, session_id=None, note=""):
    """User corrected the behavior (tier 3, the strongest negative)."""
    return append_event(card_path, "corrected", session_id=session_id, note=note)


def verified_by_test(card_path, session_id=None, note=""):
    """A test the card is tied to passed (tier 2). §4.5 bullet 3."""
    return append_event(card_path, "verified_by_test", session_id=session_id, note=note)


def decayed(card_path, note="age_stale silence"):
    """Synthetic silence event (§4.3). Emitted by the indexer, not a user/test."""
    return append_event(card_path, "decayed", note=note)


def main(argv=None):
    argv = argv or sys.argv
    if len(argv) < 3:
        print("Usage: evidence.py <card_path> <event_type> [actor] [note]", file=sys.stderr)
        return 1
    ok = append_event(argv[1], argv[2],
                      actor=argv[3] if len(argv) > 3 else None,
                      note=argv[4] if len(argv) > 4 else "")
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
