# Bounded recall and index maintenance

For developers: how search and indexing stay responsive when a model is slow, missing or busy.

Search retains a model-free lexical answer first. Optional translation,
vector retrieval and reranking run in an isolated process group with a 30-second
wall deadline (`EIDETIC_SEARCH_TIMEOUT`, finite, positive, at most 300 seconds).
Timeout/failure returns lexical results with `retrieval_mode=lexical` and an
explicit `degraded_reason`. Confidence and lifecycle gates are unchanged: no
lexical match is not evidence that a memory does not exist. A fallback is not
proof that cross-lingual semantic search is healthy.

Incremental CLI indexing commits lexical rows and relation metadata, closes the
connection and releases its lock before launching semantic maintenance. That
worker reacquires the canonical index lock without waiting and has a 30-second
deadline (`EIDETIC_MAINTENANCE_TIMEOUT`, same validation). The default worker batch is one card. It acknowledges only
completed batches. Exceptions and governor deferrals retain queued cards.
M3 session-bound producer work stays in the original invocation; it is never
replayed as a semantic queue entry. Existing direct Python callers can retain
inline maintenance; the production CLI defaults to the separate worker.

The shared 20% CPU/GPU policy remains enabled. Ordinary lock admission waits at most two
seconds (`EIDETIC_RESOURCE_WAIT_SECONDS`, 0 through 30); compute is refused when
busy or when admission cooldown would exceed that wait. Debt is persisted before
cooldown. Completed model work cools outside the shared lock; CPU-only
checkpoints wait for CPU debt, not GPU debt. Admission rechecks under the lock
after every wait. Supervised model workers allow up to 30 seconds of admission
within their overall deadline. New CLI reads apply CPU-only backpressure before
retrieval; final settlement preserves ready results without waiting for cooldown.
Unpaid CPU checkpoints append to `.resource-budget-deferred.jsonl`; the next
state settlement consumes rows with a durable byte offset, without truncating
the journal. A timed-out process group receives TERM then KILL and is reaped.
Since native code may not unwind accounting on cancellation, model slots write
an atomic per-worker activity receipt. Recovery charges only an unfinished slot,
never time merely waiting for admission. Guardian and supervisor observations
share a recovery identity; settlement applies only the larger observation rather
than summing duplicate charges. Unmeasurable active CPU work is charged
conservatively. Receipts also record settled CPU, so the supervisor charges only
the measured remainder rather than charging a failed worker twice.

All source memories remain authoritative. No model, confidence threshold,
vector geometry, corpus, source file or existing memory store is replaced.

Background work no longer runs inside hooks. `hooks/semantic-maintenance.sh` and
SessionStart only touch `.maintenance-wanted`; `bin/maintenance_runner.py` does the
work once per machine. See its module docstring for files, settings and limits.
Vectors and M1/M2 share one model load in `bin/model_run.py`. That run sets
`EIDETIC_COMPUTE_BURST=1`: it records its compute debt as usual but does not wait between
batches, because waiting would keep the loaded model in memory. Later work pays the debt.
With `EIDETIC_VECTOR_COMMAND` the vectors come from another machine (`bin/vector_remote.py`), checked against known ones
before anything is written, and a search asks it for the vector of its question; the model here is then loaded for M1/M2,
or after a day without an answer. `EIDETIC_NO_MODEL` forbids that too (`bin/model_gate.py`). A search that meets the compute budget answers from the text index.
M1/M2 activation remains opt-in through the user's settings, which the runner reads.
Neither uses Darwin `taskpolicy -b` (which can starve model file reads). Install and
update keep one asynchronous Stop hook and preserve unrelated hooks. Timeouts of a
requested vector refresh preserve the prior vector error and report incomplete
progress; only a successful refresh clears the failure marker.

## Cancellation

A separate process-group guard enforces the worker deadline even if its calling
supervisor receives SIGKILL. Supervisor SIGTERM is handled cooperatively.
Abnormal exits recover unfinished model receipts; idle admission waits incur no GPU charge.
Workers settle final CPU in `finally`, including resource deferrals. Optional
worker launch failures do not turn an already-committed lexical update into a
failed write. Legacy JSON-list search emits fallback warnings on stderr.

Supervised workers set `EIDETIC_RETURN_COMPLETED_COMPUTE=1`: a completed model
operation returns its result before post-work cooldown, while the next compute
admission must still pay the persisted shared debt. This prevents killing a
ready result just because its cooldown exceeds the remaining worker deadline.
Standalone callers retain the existing post-work wait behavior. This is not a
budget bypass: a new process sees the same CPU/GPU deadlines.

Deferred-charge appends are fsynced and start with a newline, isolating subsequent
records from a short write. A malformed record remains in the append-only file
and receives one conservative maximum-worker-window charge once framed; an
unfinished tail defers work without advancing the offset. The consumed offset
is committed with that debt. No ledger truncation or state reset is performed.

The bounded workflow covers ordinary recall and incremental maintenance. An
explicit full vector rebuild remains an operator maintenance operation, outside
these interactive deadlines. The M1/M2 hooks still suppress some
non-budget errors; the worker detects budget deferrals and escaping exceptions,
not every historical fail-open path.

## Resumable vector catch-up

Incremental vector writes commit each configured compute microbatch (one
chunk under the default budget), rather than waiting for 64 chunks. Interruption
preserves completed vectors and the next run embeds only the remaining suffix.
A full rebuild is one transaction.
