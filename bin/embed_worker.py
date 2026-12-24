#!/usr/bin/env python3
"""Embeds texts for another machine: a request on stdin, the answer on stdout.

Started by the command in EIDETIC_VECTOR_COMMAND (see vector_remote.py), usually
over ssh. Keeps nothing: no text reaches a file here, and the model is gone when
the process ends. Refuses (exit 75) while this machine is short of memory or busy.

Needs this folder and an embedding engine on the machine; no Eidetic install.
The limits are those of the maintenance runner (EIDETIC_VECTOR_MIN_FREE_PCT,
EIDETIC_MAX_LOAD_PER_CORE), set in the environment of the command.

Request:  {"geometry": {...}, "seconds": 120, "texts": ["...", ...]}
Answer:   {"geometry": {...}, "vectors": ["<base64 float32>", ...]}
          vectors of the first texts; fewer than asked when the time ran out
"""

import base64
import json
import os
import signal
import sys
import tempfile
import time

BIN = os.path.dirname(os.path.abspath(__file__))
if BIN not in sys.path:
    sys.path.insert(0, BIN)
BATCH = 8
LONGEST = 600


def main():
    answer = os.dup(1)
    os.dup2(2, 1)   # whatever a library prints must not get into the answer
    request = json.load(sys.stdin)
    end = time.monotonic() + min(LONGEST, float(request["seconds"]))
    # The caller may be gone without this process hearing of it.
    signal.alarm(int(min(LONGEST, float(request["seconds"]))) + 60)

    from maintenance_runner import busy_reason
    from model_run import memory_critical
    reason = busy_reason(model=True)
    if reason:
        print("busy: " + reason, file=sys.stderr)
        return 75

    import embed
    geometry = embed.geometry()
    if request["geometry"] != geometry:
        print("another embedder here: {}".format(geometry), file=sys.stderr)
        return 78
    texts, vectors = request["texts"], []
    for start in range(0, len(texts), BATCH):
        if start and (time.monotonic() >= end or memory_critical()):
            break
        vectors += [base64.b64encode(blob).decode() for blob in embed.embed_texts(texts[start:start + BATCH])]
    with os.fdopen(answer, "w", encoding="utf-8") as out:
        json.dump({"geometry": geometry, "vectors": vectors}, out)
    return 0


if __name__ == "__main__":
    from embed import _reexec_under_mlx_venv
    _reexec_under_mlx_venv(os.path.abspath(__file__))
    with tempfile.TemporaryDirectory(prefix="eidetic-vectors-") as scratch:
        # One short run pays no compute debt and leaves no account of it.
        os.environ.update(EIDETIC_COMPUTE_BURST="1", EIDETIC_RETURN_COMPLETED_COMPUTE="1",
                          EIDETIC_RESOURCE_ROOT=scratch)
        code = main()
    sys.exit(code)
