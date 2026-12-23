#!/usr/bin/env python3
"""Everything that needs the embedding model, in one process and one load.

Started by maintenance_runner.py when the machine is calm: vectors for texts
that have none, then the queued semantic checks (M1/M2). Finished batches and
cards are committed one by one, so a run that ends early loses nothing.

Usage: model_run.py <index.db> <vectors.db> [seconds]
"""

import contextlib
import os
import subprocess
import sys
import time

BIN = os.path.dirname(os.path.abspath(__file__))
if BIN not in sys.path:
    sys.path.insert(0, BIN)
CRITICAL = 4   # macOS memory pressure level


def memory_critical():
    """The model itself raises the pressure, so only the last level stops a run."""
    if sys.platform != "darwin":
        return False
    try:
        level = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
                               capture_output=True, text=True, timeout=5, check=True).stdout
        return int(level) >= CRITICAL
    except (OSError, ValueError, subprocess.SubprocessError):
        return True


def run_semantic(index_db, keep_going):
    """(cards finished, cards tried). Each card takes the index lock on its own."""
    import index_impl
    done = tried = 0
    limit = None
    while limit is None or tried < limit:
        if not keep_going():
            break
        with index_impl.index_lock(index_db) as canonical:
            conn = index_impl.init_db(canonical)
            try:
                pending = index_impl.pending_ingest_paths(conn)
                if (not pending or not index_impl.events_enabled()
                        or index_impl.relation_propagation_needed(conn)):
                    break
                limit = len(pending) if limit is None else limit
                left = index_impl.maintain_pending(conn, pending, True)
            finally:
                conn.close()
        tried += 1
        done += len(pending) - len(left)
    return done, tried


def main(argv):
    if len(argv) < 3:
        print("Usage: model_run.py <index.db> <vectors.db> [seconds]", file=sys.stderr)
        return 2
    index_db, vector_db = argv[1], argv[2]
    end = time.monotonic() + (float(argv[3]) if len(argv) > 3 else 240)
    os.environ["EIDETIC_INGEST_BATCH_SIZE"] = "1"

    import embed

    def keep_going():
        return time.monotonic() < end and not memory_critical()

    lock = embed._acquire_embed_lock(vector_db)
    if lock is None:
        print("another embed run holds the lock", file=sys.stderr)
        return 75
    with contextlib.closing(lock):
        left = embed.run_incremental(index_db, vector_db, keep_going)
    done, tried = run_semantic(index_db, keep_going)
    print("{} chunks left; {} of {} semantic checks done".format(left, done, tried))
    # Nothing finished although something was tried: let the caller wait longer.
    return 75 if tried and not done else 0


if __name__ == "__main__":
    from bounded_worker import cooperative_termination
    from embed import _reexec_under_mlx_venv
    _reexec_under_mlx_venv(os.path.abspath(__file__))
    cooperative_termination()
    sys.exit(main(sys.argv))
