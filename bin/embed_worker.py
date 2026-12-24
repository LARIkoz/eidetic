#!/usr/bin/env python3
"""Embeds texts for another machine: a request on stdin, the answer on stdout.

Started by the command in EIDETIC_VECTOR_COMMAND (see vector_remote.py), usually
over ssh. Keeps nothing: no text reaches a file here, and the model is gone when
the process ends. Refuses (exit 75) while this machine is short of memory or busy.

Needs this folder and an embedding engine on the machine; no Eidetic install.
The limits are those of the maintenance runner (EIDETIC_VECTOR_MIN_FREE_PCT,
EIDETIC_MAX_LOAD_PER_CORE), set in the environment of the command. A question of a
search ("kind": "query") is a second of work: only a real shortage of memory refuses
it (EIDETIC_QUESTION_MIN_FREE_PCT, 10), and one at a time is answered.

The second check of a search ("kind": "check") reads the question and a few notes with
the cross-encoder. It is meant to stay out of the way: lowest priority, one at a time,
only with EIDETIC_CHECK_MIN_FREE_PCT (25) of memory free, ended for good when the
seconds of the request are over. EIDETIC_CHECK_GATE names a command that says whether
it may run now (exit 0); it has one second. EIDETIC_CHECK_MODEL_DIR: a folder with the
compact build of the model (onnx/model_quantized.onnx and the tokenizer files).

Request:  {"geometry": {...}, "seconds": 120, "kind": "passage" or "query", "texts": ["...", ...]}
Answer:   {"geometry": {...}, "vectors": [["<text_key>", "<base64 float32>"], ...]}
          for the first texts; fewer than asked when the time ran out
Check:    {"kind": "check", "seconds": 5, "question": "...", "texts": [...], "geometry": {"check": "<model>"}}
Answer:   {"geometry": {"check": "<model>"}, "scores": [["<text_key>", <number>], ...]}
A refusal is one line on stderr that starts with REFUSAL and holds no text.
"""

import base64
import fcntl
import hashlib
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time

BIN = os.path.dirname(os.path.abspath(__file__))
if BIN not in sys.path:
    sys.path.insert(0, BIN)
BATCH = 8
LONGEST = 600
REFUSAL = "eidetic: "
QUESTION_WAIT = 4


def text_key(text):
    """Tells the caller which of its texts a vector belongs to."""
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def gate_reason():
    gate = os.environ.get("EIDETIC_CHECK_GATE", "").strip()
    if not gate:
        return ""
    try:
        done = subprocess.run(shlex.split(gate), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=1)
    except (OSError, ValueError, subprocess.SubprocessError):
        return "nobody says whether the check may run"
    return "reserved for other work" if done.returncode else ""


def question_reason(least_free=("EIDETIC_QUESTION_MIN_FREE_PCT", 10)):
    """Why a question cannot be answered now. Its turn lasts until this process ends."""
    from maintenance_runner import number, pressure
    level, free, _ = pressure()
    if level >= 4 or free < number(*least_free):
        return "short of memory, {:.0f}% free".format(free)
    turn = os.open(os.path.join(tempfile.gettempdir(), "eidetic-question-{}.lock".format(os.getuid())),
                   os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    end = time.monotonic() + QUESTION_WAIT
    while True:
        try:
            fcntl.flock(turn, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return ""
        except BlockingIOError:
            if time.monotonic() >= end:
                return "other questions first"
            time.sleep(0.05)


def check(request, answer):
    """Scores of the cross-encoder. The alarm ends the process whatever it is doing."""
    signal.alarm(max(1, min(60, int(request["seconds"]))))
    os.nice(19)
    reason = gate_reason() or question_reason(("EIDETIC_CHECK_MIN_FREE_PCT", 25))
    if reason:
        print(REFUSAL + "busy, " + reason, file=sys.stderr)
        return 75
    import rerank
    geometry = {"check": rerank.MODEL_NAME}
    if request["geometry"] != geometry:
        print(REFUSAL + "another model there", file=sys.stderr)
        return 78
    texts = request["texts"]
    scores = rerank.scores(request["question"], texts)
    if len(scores) != len(texts):
        print(REFUSAL + "the model for the check does not run there", file=sys.stderr)
        return 1
    with os.fdopen(answer, "w", encoding="utf-8") as out:
        json.dump({"geometry": geometry, "scores": [(text_key(t), s) for t, s in zip(texts, scores)]}, out)
    return 0


def main():
    answer = os.dup(1)
    os.dup2(2, 1)   # whatever a library prints must not get into the answer
    # The caller may be gone without this process hearing of it, also while it reads.
    signal.alarm(60)
    request = json.load(sys.stdin)
    if request.get("kind") == "check":
        return check(request, answer)
    seconds = min(LONGEST, float(request["seconds"]))
    signal.alarm(int(seconds) + 60)
    end = time.monotonic() + seconds

    from maintenance_runner import busy_reason
    from model_run import memory_critical
    question = request.get("kind") == "query"
    # The strict limit of a computer somebody works on is not meant for this one.
    os.environ.setdefault("EIDETIC_VECTOR_MAX_LOAD_PER_CORE", os.environ.get("EIDETIC_MAX_LOAD_PER_CORE", "4"))
    reason = question_reason() if question else busy_reason(model=True)
    if reason:
        print(REFUSAL + "busy, " + reason, file=sys.stderr)
        return 75

    import embed
    geometry = embed.geometry()
    if request["geometry"] != geometry:
        print(REFUSAL + "another embedder there", file=sys.stderr)
        return 78
    encode = embed.embed_query_texts if question else embed.embed_texts
    texts, vectors = request["texts"], []
    for start in range(0, len(texts), BATCH):
        if start and (time.monotonic() >= end or memory_critical()):
            break
        batch = texts[start:start + BATCH]
        blobs = encode(batch)
        if len(blobs) != len(batch):
            print(REFUSAL + "the embedder there lost a text", file=sys.stderr)
            return 1
        vectors += [(text_key(text), base64.b64encode(blob).decode()) for text, blob in zip(batch, blobs)]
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
