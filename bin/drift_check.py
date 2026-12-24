#!/usr/bin/env python3
"""Eidetic v2.5 — Drift Detection

Detects stale/decaying memories via four checks: wikilink validation, age
thresholds, confidence escalation, and DECLARED contradictions. Reads from
index.db, writes to drift_state.db (separate from the derived index — P1).
Runs at SessionStart (24h throttle). No file mutations.

Charter: P1 (derived separate), P5 (quality tracked), P6 (improves). NOTE on
P11 (truth maintenance): contradictions DECLARED in frontmatter
(`contradicts:`/`contradicted_by:`, propagated onto targets at index time)
are surfaced as `contradicted` findings here and penalized 0.4x in ranking
immediately (declared facts bypass the first_seen grace gate). Automated
SEMANTIC contradiction detection — noticing that two cards disagree without
anyone declaring it — remains v6 territory.
"""

import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta

AGE_THRESHOLDS = {
    "feedback": None,
    "user": 180,
    "reference": 90,
    "project": 30,
    "code": None,
}
CARD_KIND_AGE_THRESHOLDS = {
    "finding": 90,
    "research": 90,
    "synthesis": 120,
    "reference": 90,
    "handoff": 90,
    "decision": 90,
    # Knowledge-type pages (Karpathy): methodologies/entities are near-timeless,
    # so they decay slowly. Set explicitly via frontmatter card_kind:.
    "concept": 365,
    "entity": 365,
    "status": 60,
    "todo": 60,
    "bug": 60,
}
INACTIVE_STATUSES = {"archived", "deprecated", "fixed", "obsolete", "resolved", "superseded"}
DEFAULT_AGE_DAYS = 60

try:
    from constants import DRIFT_PENALTIES, DECLARED_DRIFT_TYPES
except ImportError:
    DRIFT_PENALTIES = {"broken_wikilink": 0.8, "age_stale": 0.5, "confidence_escalation": 0.3,
                       "contradicted": 0.4, "unresolved_relation": 1.0, "relation_claim": 1.0}
    DECLARED_DRIFT_TYPES = {"contradicted"}


def get_drift_db_path(index_db_path):
    return os.path.join(os.path.dirname(index_db_path), "drift_state.db")


def init_drift_db(drift_path):
    conn = sqlite3.connect(drift_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS drift_findings (
            path TEXT NOT NULL,
            drift_type TEXT NOT NULL,
            detail TEXT,
            memory_type TEXT,
            detected_at TEXT NOT NULL,
            resolved_at TEXT,
            resolved_by TEXT,
            first_seen INTEGER DEFAULT 1,
            PRIMARY KEY (path, drift_type, detail)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS drift_meta (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    conn.commit()
    migrate_age_stale_details(conn)
    migrate_confidence_escalation_details(conn)
    migrate_broken_wikilink_details(conn)
    return conn


def normalize_age_stale_detail(detail):
    """Keep age-stale identity stable while threshold stays the same."""
    m = re.search(r"threshold=(\d+)d", detail or "")
    if m:
        return f"threshold={m.group(1)}d"
    return detail or ""


def migrate_age_stale_details(conn):
    """Normalize old age-stale details like `age=88d threshold=30d`.

    v2.5 stored changing age values in the primary key detail, so consecutive
    detections could never accumulate `first_seen`. Merge old rows into the
    stable threshold identity and preserve the highest detection count.
    """
    try:
        rows = conn.execute("""
            SELECT rowid, path, detail, first_seen, detected_at, resolved_at
            FROM drift_findings
            WHERE drift_type = 'age_stale'
        """).fetchall()
    except sqlite3.OperationalError:
        return

    for rowid, path, detail, first_seen, detected_at, resolved_at in rows:
        stable_detail = normalize_age_stale_detail(detail)
        if stable_detail == (detail or ""):
            continue

        existing = conn.execute("""
            SELECT rowid, first_seen, detected_at, resolved_at
            FROM drift_findings
            WHERE path = ? AND drift_type = 'age_stale' AND detail = ?
        """, (path, stable_detail)).fetchone()

        if existing and int(existing[0]) != int(rowid):
            existing_rowid, existing_seen, existing_detected, existing_resolved = existing
            merged_seen = max(int(existing_seen or 0), int(first_seen or 0))
            merged_detected = max(existing_detected or "", detected_at or "")
            merged_resolved = None if (resolved_at is None or existing_resolved is None) else existing_resolved
            conn.execute("""
                UPDATE drift_findings
                SET first_seen = ?, detected_at = ?, resolved_at = ?,
                    resolved_by = CASE WHEN ? IS NULL THEN NULL ELSE resolved_by END
                WHERE rowid = ?
            """, (merged_seen, merged_detected, merged_resolved, merged_resolved, existing_rowid))
            conn.execute("DELETE FROM drift_findings WHERE rowid = ?", (rowid,))
        else:
            conn.execute(
                "UPDATE drift_findings SET detail = ? WHERE rowid = ?",
                (stable_detail, rowid),
            )
    conn.commit()


def migrate_broken_wikilink_details(conn):
    """Normalize old `[[X]] not found` details to `[[X]]`."""
    try:
        rows = conn.execute("""
            SELECT rowid, path, detail, first_seen, detected_at, resolved_at
            FROM drift_findings
            WHERE drift_type = 'broken_wikilink' AND detail LIKE '%% not found'
        """).fetchall()
    except sqlite3.OperationalError:
        return

    for rowid, path, detail, first_seen, detected_at, resolved_at in rows:
        stable_detail = re.sub(r"\s+not found$", "", detail or "")
        if stable_detail == (detail or ""):
            continue

        existing = conn.execute("""
            SELECT rowid, first_seen, detected_at, resolved_at
            FROM drift_findings
            WHERE path = ? AND drift_type = 'broken_wikilink' AND detail = ?
        """, (path, stable_detail)).fetchone()

        if existing and int(existing[0]) != int(rowid):
            existing_rowid, existing_seen, existing_detected, existing_resolved = existing
            merged_seen = max(int(existing_seen or 0), int(first_seen or 0))
            merged_detected = max(existing_detected or "", detected_at or "")
            merged_resolved = None if (resolved_at is None or existing_resolved is None) else existing_resolved
            conn.execute("""
                UPDATE drift_findings
                SET first_seen = ?, detected_at = ?, resolved_at = ?,
                    resolved_by = CASE WHEN ? IS NULL THEN NULL ELSE resolved_by END
                WHERE rowid = ?
            """, (merged_seen, merged_detected, merged_resolved, merged_resolved, existing_rowid))
            conn.execute("DELETE FROM drift_findings WHERE rowid = ?", (rowid,))
        else:
            conn.execute(
                "UPDATE drift_findings SET detail = ? WHERE rowid = ?",
                (stable_detail, rowid),
            )
    conn.commit()


def normalize_confidence_escalation_detail(detail):
    """Keep confidence-escalation identity stable after the threshold is crossed."""
    if re.search(r"\bagent=\d+\b", detail or ""):
        return "threshold=3"
    return detail or ""


def migrate_confidence_escalation_details(conn):
    """Normalize old changing details like `agent=3` to the stable threshold key."""
    try:
        rows = conn.execute("""
            SELECT rowid, path, detail, first_seen, detected_at, resolved_at
            FROM drift_findings
            WHERE drift_type = 'confidence_escalation'
        """).fetchall()
    except sqlite3.OperationalError:
        return

    for rowid, path, detail, first_seen, detected_at, resolved_at in rows:
        stable_detail = normalize_confidence_escalation_detail(detail)
        if stable_detail == (detail or ""):
            continue

        existing = conn.execute("""
            SELECT rowid, first_seen, detected_at, resolved_at
            FROM drift_findings
            WHERE path = ? AND drift_type = 'confidence_escalation' AND detail = ?
        """, (path, stable_detail)).fetchone()

        if existing and int(existing[0]) != int(rowid):
            existing_rowid, existing_seen, existing_detected, existing_resolved = existing
            merged_seen = max(int(existing_seen or 0), int(first_seen or 0))
            merged_detected = max(existing_detected or "", detected_at or "")
            merged_resolved = None if (resolved_at is None or existing_resolved is None) else existing_resolved
            conn.execute("""
                UPDATE drift_findings
                SET first_seen = ?, detected_at = ?, resolved_at = ?,
                    resolved_by = CASE WHEN ? IS NULL THEN NULL ELSE resolved_by END
                WHERE rowid = ?
            """, (merged_seen, merged_detected, merged_resolved, merged_resolved, existing_rowid))
            conn.execute("DELETE FROM drift_findings WHERE rowid = ?", (rowid,))
        else:
            conn.execute(
                "UPDATE drift_findings SET detail = ? WHERE rowid = ?",
                (stable_detail, rowid),
            )
    conn.commit()


def should_run(drift_conn):
    try:
        row = drift_conn.execute(
            "SELECT value FROM drift_meta WHERE key = 'last_check'"
        ).fetchone()
        if row and time.time() - float(row[0]) < 86400:
            return False
    except (sqlite3.OperationalError, ValueError):
        pass
    return True


def record_run(drift_conn):
    drift_conn.execute(
        "INSERT OR REPLACE INTO drift_meta (key, value) VALUES ('last_check', ?)",
        (str(time.time()),)
    )
    drift_conn.commit()


def build_known_names(index_conn):
    names = set()
    rows = index_conn.execute("SELECT DISTINCT path, name FROM memory_chunks").fetchall()
    for path, name in rows:
        stem = os.path.basename(path).replace(".md", "")
        names.add(stem)
        if name:
            names.add(name)

    skill_dir = os.path.expanduser("~/.claude/skills")
    if os.path.isdir(skill_dir):
        for d in os.listdir(skill_dir):
            if os.path.isdir(os.path.join(skill_dir, d)):
                names.add(d)
    return names


def strip_markdown_code(content):
    if not content:
        return ""
    content = re.sub(r"```.*?```", "", content, flags=re.DOTALL)
    return re.sub(r"`[^`\n]*`", "", content)


def extract_wikilinks_from_content(content):
    if not content:
        return []
    content = strip_markdown_code(content)
    raw = re.findall(r'\[\[([^\]]+)\]\]', content)
    links = []
    seen = set()
    for link in raw:
        target = link.split("|")[0].split("#")[0].strip()
        if not target or target in seen:
            continue
        if "$" in target or "{" in target or "\\" in target:
            continue
        if re.match(r"^-[A-Za-z]\s", target) or "~/" in target:
            continue
        if re.search(r'(^|\s)(==|!=|-eq|-ne|-gt|-lt|-ge|-le)(\s|$)', target):
            continue
        if target in {"...", "filename", "folder/filename"} or len(target) < 2:
            continue
        # Memory names are whitespace-free kebab slugs (the `name:` frontmatter).
        # A spaced target is prose accidentally bracketed or an Obsidian display
        # title — never a memory link, so it is not a broken-link drift signal.
        if re.search(r"\s", target):
            continue
        seen.add(target)
        links.append(target)
    return links


def check_wikilink_drift(index_conn, known_names):
    rows = index_conn.execute("""
        SELECT DISTINCT path, type FROM memory_chunks
        WHERE source NOT IN ('code-index', 'note-folder')
    """).fetchall()

    findings = []
    for path, mem_type in rows:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
        except OSError:
            chunks = index_conn.execute("""
                SELECT content FROM memory_chunks
                WHERE path = ? AND source != 'code-index'
            """, (path,)).fetchall()
            content = "\n".join(row[0] or "" for row in chunks)
        if "[[" not in content:
            continue
        links = extract_wikilinks_from_content(content)
        for link in links:
            if link not in known_names:
                findings.append((path, mem_type, "broken_wikilink", f"[[{link}]]"))
    return findings


def check_age_drift(index_conn):
    now = datetime.now()
    findings = []
    columns = {
        row[1]
        for row in index_conn.execute("PRAGMA table_info(memory_chunks)").fetchall()
    }
    card_kind_expr = "card_kind" if "card_kind" in columns else "'' AS card_kind"
    status_expr = "status" if "status" in columns else "'' AS status"

    rows = index_conn.execute(f"""
        SELECT path, type, evidence, last_verified, mtime, {card_kind_expr}, {status_expr}
        FROM memory_chunks
        WHERE evidence != 'hypothesis' AND IFNULL(source, '') != 'note-folder'
          AND id IN (
              SELECT MIN(id)
              FROM memory_chunks
              WHERE evidence != 'hypothesis'
              GROUP BY path
          )
    """).fetchall()

    for path, mem_type, evidence, last_verified, mtime, card_kind, status in rows:
        if (status or "").lower() in INACTIVE_STATUSES:
            continue
        kind_thresh = CARD_KIND_AGE_THRESHOLDS.get((card_kind or "").lower())
        if kind_thresh is not None:
            threshold = kind_thresh
        else:
            threshold = AGE_THRESHOLDS.get(mem_type or "", DEFAULT_AGE_DAYS)
        if threshold is None:
            continue

        verified_dt = None
        if last_verified:
            try:
                clean = last_verified.replace("Z", "+00:00")
                verified_dt = datetime.fromisoformat(clean)
            except (ValueError, AttributeError):
                pass

        if verified_dt is None and mtime:
            try:
                timestamp = float(mtime)
                if timestamp > 10_000_000_000:
                    timestamp = timestamp / 1_000_000_000
                verified_dt = datetime.fromtimestamp(timestamp)
            except (ValueError, OSError, OverflowError, TypeError):
                verified_dt = None

        if verified_dt is None:
            continue

        compare_now = datetime.now(verified_dt.tzinfo) if verified_dt.tzinfo else now
        age_days = (compare_now - verified_dt).days
        if age_days > threshold:
            findings.append((
                path, mem_type, "age_stale",
                f"threshold={threshold}d"
            ))
    return findings


def check_confidence_escalation(index_conn):
    rows = index_conn.execute("""
        SELECT path, type, section_heading, content
        FROM memory_chunks
        WHERE source = 'agent-extracted'
    """).fetchall()

    path_counts = {}
    for path, mem_type, heading, content in rows:
        info = path_counts.setdefault(path, {"agent": 1, "events": 0, "type": mem_type})
        if info["type"] is None and mem_type is not None:
            info["type"] = mem_type
        event_text = strip_markdown_code(content or "")
        info["events"] += len(re.findall(r'(?m)^-\s+\d{4}-\d{2}-\d{2}:', event_text))

    user_paths = set()
    for row in index_conn.execute(
        "SELECT DISTINCT path FROM memory_chunks WHERE source = 'user-explicit'"
    ):
        user_paths.add(row[0])

    findings = []
    for path, info in path_counts.items():
        if info["events"]:
            info["agent"] = max(info["agent"], info["events"])
        if info["agent"] >= 3 and path not in user_paths:
            findings.append((
                path, info["type"], "confidence_escalation",
                "threshold=3"
            ))
    return findings


def check_declared_contradictions(index_conn):
    """Surface declared contradictions (truth-maintenance slice, not P11 auto-detect).

    The `contradicted_by` column is filled either by the card's own
    frontmatter or by index-time propagation from a card declaring
    `contradicts:` it (propagation is authoritative AND authority-gated —
    see index_impl.compute_relation_state — so only live, qualified
    declarations reach this column). The finding auto-resolves when the
    declaration is removed and the store reindexed.
    """
    try:
        rows = index_conn.execute("""
            SELECT DISTINCT path, type, contradicted_by
            FROM memory_chunks
            WHERE IFNULL(contradicted_by, '') != ''
        """).fetchall()
    except sqlite3.OperationalError:
        # Pre-v5.14 index without the column — nothing to surface.
        return []
    return [
        (path, mem_type, "contradicted", f"by={contradicted_by.strip()}")
        for path, mem_type, contradicted_by in rows
    ]


def check_relation_diagnostics(index_conn):
    """Diagnostics-only findings from declared relations (penalty 1.0 — visible
    in drift/lint output, never applied to ranking):

    - `unresolved_relation` on the DECLARER: its `contradicts:`/`supersedes:`
      target resolves to no card in its project (typo, deleted target, or an
      unqualified cross-project reference) — previously a silent no-op.
    - `relation_claim` on the TARGET: a declaration the authority gate refused
      (declarer older or lower source-tier), so the dispute stays visible while
      a low-trust card cannot down-rank a canonical one.
    """
    try:
        import index_impl
        _updates, unresolved, gated = index_impl.compute_relation_state(index_conn)
    except (ImportError, sqlite3.OperationalError):
        return []
    findings = []
    for declarer_path, relation, target in unresolved:
        findings.append((declarer_path, None, "unresolved_relation", f"{relation}: {target}"))
    for target_path, column, label in gated:
        relation = "contradicts" if column == "contradicted_by" else "supersedes"
        findings.append((
            target_path, None, "relation_claim",
            f"{relation}-claim by={label} (below authority; not penalized)",
        ))
    return findings


def write_findings(drift_conn, findings):
    now_iso = datetime.now().strftime("%Y-%m-%dT%H:%M:%SZ")
    new_count = 0
    for path, mem_type, drift_type, detail in findings:
        row = drift_conn.execute(
            "SELECT first_seen FROM drift_findings WHERE path = ? AND drift_type = ? AND detail = ?",
            (path, drift_type, detail)
        ).fetchone()

        if row:
            drift_conn.execute("""
                UPDATE drift_findings SET detected_at = ?,
                    first_seen = first_seen + 1, resolved_at = NULL, resolved_by = NULL
                WHERE path = ? AND drift_type = ? AND detail = ?
            """, (now_iso, path, drift_type, detail))
        else:
            drift_conn.execute("""
                INSERT INTO drift_findings (path, drift_type, detail, memory_type, detected_at, first_seen)
                VALUES (?, ?, ?, ?, ?, 1)
            """, (path, drift_type, detail, mem_type, now_iso))
            new_count += 1
    drift_conn.commit()
    return new_count


def auto_resolve(drift_conn, findings):
    finding_keys = {(p, dt, d) for p, _, dt, d in findings}
    now_iso = datetime.now().strftime("%Y-%m-%dT%H:%M:%SZ")

    existing = drift_conn.execute(
        "SELECT path, drift_type, detail, first_seen FROM drift_findings WHERE resolved_at IS NULL"
    ).fetchall()

    would_resolve = [e for e in existing if (e[0], e[1], e[2]) not in finding_keys]
    # Declared types penalize from first_seen=1 (no grace gate), so a bulk
    # disappearance of them must trip the safety valve exactly like any other
    # actively-penalizing finding.
    penalized_resolves = [
        e for e in would_resolve
        if int(e[3] or 0) > 1 or e[1] in DECLARED_DRIFT_TYPES
    ]
    if existing and len(penalized_resolves) > len(existing) * 0.5 and len(penalized_resolves) > 5:
        print(
            f"WARNING: auto-resolve blocked — {len(penalized_resolves)}/{len(existing)} "
            f"penalized active findings would be resolved in one run (possible detector regression)",
            file=sys.stderr,
        )
        return 0

    resolved = 0
    for path, drift_type, detail, _first_seen in would_resolve:
        drift_conn.execute("""
            UPDATE drift_findings SET resolved_at = ?, resolved_by = 'auto-resolve'
            WHERE path = ? AND drift_type = ? AND detail = ?
        """, (now_iso, path, drift_type, detail))
        resolved += 1
    drift_conn.commit()
    return resolved


def prune_orphans(drift_conn, index_conn):
    known_paths = set()
    for row in index_conn.execute("SELECT DISTINCT path FROM memory_chunks"):
        known_paths.add(row[0])

    all_drift_paths = drift_conn.execute(
        "SELECT DISTINCT path FROM drift_findings"
    ).fetchall()

    deleted = 0
    for (path,) in all_drift_paths:
        if path not in known_paths:
            drift_conn.execute("DELETE FROM drift_findings WHERE path = ?", (path,))
            deleted += 1
    drift_conn.commit()
    return deleted


def _last_evidence_event_is_decay(card_path):
    """True if the most recent `## Evidence` event is already `decayed`, so decay
    is emitted at most once per silence episode (idempotent across reindex)."""
    try:
        with open(card_path, "r", encoding="utf-8") as f:
            content = f.read()
    except OSError:
        return False
    last, in_ev = None, False
    for line in content.splitlines():
        st = line.strip()
        if st.startswith("## "):
            in_ev = st.lower() == "## evidence"
            continue
        if in_ev and st.startswith("- "):
            parts = [p.strip() for p in st[2:].split("·")]
            if len(parts) >= 2:
                last = parts[1].lower()
    return last == "decayed"


def emit_decay_events(index_conn, drift_conn):
    """§4.3 decay-on-silence. Reusing the SINGLE age clock (no second timer):
    when a MANAGED, non-feedback card's `age_stale` finding is penalizing
    (first_seen > 1 — the existing grace gate) AND its confidence is still above
    the 0.55 floor, append ONE synthetic `decayed` event so the fold drops it
    toward (never below) 0.55. Feedback cards are age-timeless → never decay.
    Idempotent: at most one decay per silence episode. Returns the count emitted.
    """
    try:
        import confidence as _conf
        import evidence
    except ImportError:  # pragma: no cover
        return 0
    try:
        rows = drift_conn.execute(
            "SELECT DISTINCT path FROM drift_findings "
            "WHERE drift_type = 'age_stale' AND resolved_at IS NULL AND first_seen > 1"
        ).fetchall()
    except sqlite3.OperationalError:
        return 0
    emitted = 0
    for (path,) in rows:
        try:
            row = index_conn.execute(
                "SELECT type, source, card_kind, confidence FROM memory_chunks "
                "WHERE path = ? LIMIT 1", (path,)
            ).fetchone()
        except sqlite3.OperationalError:
            continue
        if not row:
            continue
        typ, source, card_kind, conf = row
        if (typ or "").lower() == "feedback":
            continue  # age-timeless (§4.3, P3)
        if not _conf.is_managed(typ, source, card_kind):
            continue
        if (conf if conf is not None else 0.7) <= _conf.DECAY_FLOOR:
            continue  # already at/below the floor → no decay event (§4.3)
        if _last_evidence_event_is_decay(path):
            continue  # one decay per silence episode
        if evidence.decayed(path):
            emitted += 1
    return emitted


def main():
    if len(sys.argv) < 2:
        print("Usage: drift_check.py <index_db_path>", file=sys.stderr)
        sys.exit(1)

    index_db_path = sys.argv[1]
    if not os.path.exists(index_db_path):
        sys.exit(0)

    drift_db_path = get_drift_db_path(index_db_path)

    index_conn = sqlite3.connect(index_db_path)
    index_conn.execute("PRAGMA journal_mode=WAL")
    index_conn.execute("PRAGMA busy_timeout=5000")

    drift_conn = init_drift_db(drift_db_path)

    if not should_run(drift_conn):
        active = drift_conn.execute(
            "SELECT COUNT(*) FROM drift_findings WHERE resolved_at IS NULL"
        ).fetchone()[0]
        print(f"Drift check: skipped (ran <24h ago). {active} active findings.")
        index_conn.close()
        drift_conn.close()
        return

    # Surface a broken relation schema (missing/malformed *_explicit columns)
    # in the routine drift run — otherwise declared-relation truth-maintenance
    # is silently disabled and nothing tells the operator.
    try:
        import index_impl
        for problem in index_impl.check_relation_schema(index_conn):
            print(f"WARNING: relation schema — {problem}", file=sys.stderr)
        # §3.2 (audit F2): surface any `## Evidence` ↔ card_events divergence.
        evidence_divergences = index_impl.check_evidence_divergence(index_conn)
        for problem in evidence_divergences:
            print(f"WARNING: evidence divergence — {problem}", file=sys.stderr)
        if evidence_divergences:
            print(f"Doctor: {len(evidence_divergences)} card_events divergence(s) "
                  "(markdown wins; run index.sh --full).", file=sys.stderr)
    except ImportError:
        pass

    known_names = build_known_names(index_conn)

    all_findings = []
    all_findings.extend(check_wikilink_drift(index_conn, known_names))
    all_findings.extend(check_age_drift(index_conn))
    all_findings.extend(check_confidence_escalation(index_conn))
    all_findings.extend(check_declared_contradictions(index_conn))
    all_findings.extend(check_relation_diagnostics(index_conn))

    pruned = prune_orphans(drift_conn, index_conn)
    resolved = auto_resolve(drift_conn, all_findings)
    new_count = write_findings(drift_conn, all_findings)

    # STEP 1B §4.3: decay-on-silence rides the same age clock (after first_seen is
    # updated) — a penalizing age_stale finding on a managed non-feedback card
    # above 0.55 gets one synthetic `decayed` event on its `## Evidence`.
    decayed_count = emit_decay_events(index_conn, drift_conn)

    record_run(drift_conn)

    active = drift_conn.execute(
        "SELECT COUNT(*) FROM drift_findings WHERE resolved_at IS NULL"
    ).fetchone()[0]

    print(f"Drift check: {len(all_findings)} detected, {new_count} new, {resolved} resolved, {pruned} pruned, {decayed_count} decayed. {active} active.")
    index_conn.close()
    drift_conn.close()


if __name__ == "__main__":
    main()
