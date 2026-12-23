#!/usr/bin/env python3
"""FR-3 — the acquisition dark lane (ADR-0001): decision / finding / rule.

Route, per candidate: mechanical quote gate → judge (claim ⊨ quote, judged as
ONE unit — no `_split_claims`; a multi-sentence claim only partially supported
by its quote rejects WHOLE). An obvious transient recommendation/status/live
route fails the durability rail before the judge → dark log. ZERO writes outside `events/` (NFR-2):
until the D5 gate passes, nothing here touches /memory/, the index DB, the
oplog, or confidence events.

Grounding is the SESSION TRANSCRIPT itself (self-attestation, CONTEXT.md): the
quote must be a contiguous verbatim substring of ONE assistant turn's cleaned
text, compared under the judge's own normalization (`m3_judge._norm_tokens` —
one dialect, not two, NFR-6; `_norm_tokens` casefold-token-rejoins the STRING,
so contiguity survives normalization). Cleaned text means `<system-reminder>`
and local-command blocks are already stripped by `read_turns` — injected
content is unquotable by construction. USER turns are NOT quotable (owner
gate 2026-07-10, spec §10 Q1: fail-toward-miss beats fail-toward-junk).

Entailment checks faithful copy, not truth (ADR-0001); the durability rail
separately blocks the high-precision stale-state classes exposed by D4. The
remaining truth risk is priced by the D4 trust contract at activation.

Fail-toward-reject at every layer (NFR-3): quote absent → reject, ZERO judge
calls burned; judge route dead → `judge_unavailable`, never `would_file` (no
silent overlap fallback for acquisition); one candidate's failure never kills
the run (hook contract).
"""
import os
import sys
from pathlib import Path

_BIN = os.path.dirname(os.path.abspath(__file__))
if _BIN not in sys.path:
    sys.path.insert(0, _BIN)

import m3_judge  # noqa: E402
import m3_recall_miner as _miner  # noqa: E402  (read_turns — the SAME reader that mined)

try:
    import lifecycle_signals as _LC  # noqa: E402
except Exception:  # pragma: no cover
    _LC = None

DARK_FILE = "m3_acquisition_dark.jsonl"
MIN_QUOTE_TOKENS = 6  # the judge's verbatim gate floor (_quote_ok) — one fact


def _events_dir(memory_system):
    root = memory_system or os.environ.get(
        "EIDETIC_MEMORY_SYSTEM", os.path.expanduser("~/.claude/memory-system"))
    return os.path.join(str(root), "events")


def quote_in_assistant_turns(quote, turns):
    """Mechanical quote gate: normalized-contiguous substring of ONE assistant
    turn's cleaned text. `turns` = read_turns output [(role, text)]."""
    qn = m3_judge._norm_tokens(quote or "")
    if len(qn.split()) < MIN_QUOTE_TOKENS:
        return False
    return any(role == "assistant" and qn in m3_judge._norm_tokens(text)
               for role, text in turns or [])


def _append_dark(memory_system, record, dark_file=None):
    """Dark-log append via the shared O_APPEND helper (the m3_filed.jsonl
    pattern). Best-effort on the main lane — a log miss never blocks it; the
    agent lane passes its own `dark_file` (D3) and treats the returned bool
    as an acknowledgement (FR-3)."""
    if _LC is None:
        return False
    try:
        return bool(_LC._atomic_append_jsonl(
            Path(os.path.join(_events_dir(memory_system), dark_file or DARK_FILE)),
            _LC._compact_json(record)))
    except Exception:
        return False


def _process_one(cand, turns, memory_system, dark_file=None, extra_fields=None,
                 stats=None):
    """→ outcome ∈ would_file | would_reject | judge_unavailable | error,
    plus dark_append_failed on the acknowledged agent transport (FR-3).
    would_file / would_reject are DEFINITIVE (seen-cacheable, FR-8); the
    others are transient — retried on a later Stop. With `dark_file` set the
    append's boolean result PROPAGATES: a failed append returns the transient
    dark_append_failed, so no cache record and no ledger `done` can ever hide
    a missing dark row (worst case on retry is a duplicate row, which the
    report's key-dedup collapses). Defaults keep the main lane byte-identical."""
    claim = (cand.get("claim") or "").strip()
    quote = (cand.get("transcript_quote") or "").strip()
    quote_ok = bool(claim) and quote_in_assistant_turns(quote, turns)
    safety_reject = _miner.durability_reject_reason(cand)
    judge = None  # null in the dark log = judge never called (quote gate failed)
    if quote_ok and not safety_reject:
        if stats is not None:
            stats["judge_calls"] = stats.get("judge_calls", 0) + 1
        judge = m3_judge.verdict(claim, [quote])
    would_file = bool(quote_ok and not safety_reject and judge == "entailed")
    record = {
        "ts": _LC._recorded_at() if _LC else "",
        "session_id": str(cand.get("session_id") or ""),
        "project_slug": str(cand.get("project_slug") or ""),
        "kind": str(cand.get("kind") or ""),
        "claim": claim,
        "transcript_quote": quote,
        "quote_ok": quote_ok,
        "judge": judge,
        "would_file": would_file,
    }
    if cand.get("miner_policy"):
        record["miner_policy"] = str(cand.get("miner_policy"))
    if safety_reject:
        record["safety_reject"] = safety_reject
    if extra_fields:
        record.update(extra_fields)
    appended = _append_dark(memory_system, record, dark_file)
    if dark_file is not None and not appended:
        return "dark_append_failed"
    if would_file:
        return "would_file"
    if safety_reject or not quote_ok or judge == "not_entailed":
        return "would_reject"
    if judge == "judge_unavailable":
        return "judge_unavailable"
    return "error"


def process(transcript_path, candidates, *, memory_system=None, turns=None,
            dark_file=None, extra_fields=None, stats=None):
    """Run acquisition candidates through the dark lane.

    Returns (tally, outcomes): tally for the hook's one-line JSON, outcomes
    aligned 1:1 with `candidates` for the FR-8 seen-cache. `turns` may be
    injected (tests); default = re-read the SAME transcript via the miner's
    own `read_turns` (identical cleaning — the quote is checked against
    exactly what was minable).

    Agent-lane transport (FR-3, defaults preserve main-lane behavior
    byte-identically): `dark_file` targets a separate dark log and switches
    appends to acknowledged mode; `extra_fields` merges the agent metadata
    into every row; `stats` (a dict) accumulates `judge_calls` for the
    driver-line agent block."""
    tally = {}
    outcomes = []
    if turns is None:
        try:
            turns = _miner.read_turns(transcript_path)
        except Exception:
            turns = []
    silent = False
    for cand in candidates or []:
        if silent:
            # The judge did not answer: asking again only fills its queue. The
            # rest stays unjudged and is retried like the one that failed.
            tally["judge_unavailable"] = tally.get("judge_unavailable", 0) + 1
            outcomes.append("judge_unavailable")
            continue
        try:
            outcome = _process_one(cand, turns, memory_system,
                                   dark_file, extra_fields, stats)
        except Exception:  # one candidate never kills the run (hook contract)
            outcome = "error"
        silent = outcome == "judge_unavailable"
        tally[outcome] = tally.get(outcome, 0) + 1
        outcomes.append(outcome)
    return tally, outcomes
