#!/usr/bin/env python3
"""Vectors for new texts from another machine; no model is loaded here.

EIDETIC_VECTOR_COMMAND is a command that runs embed_worker.py there, for example
  ssh -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15 HOST nice python3 eidetic/bin/embed_worker.py
It gets the texts on stdin and answers with the vectors. The texts of your notes
leave this machine that way: name only a machine of your own. Off unless set.

Every request carries three texts whose vector is known (all there are in a smaller
store). Unless the other machine gives the same vector for them, nothing is written.
Only an empty store starts without this proof.

A search asks for the vector of its question the same way (question()). It waits five
seconds and then answers by words only; the model never starts here for it. One line
per question goes to events/question-vectors.log: time, seconds, result, never the text.

Usage: vector_remote.py <index.db> <vectors.db> [seconds]
"""

import base64
import contextlib
import json
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

BIN = os.path.dirname(os.path.abspath(__file__))
if BIN not in sys.path:
    sys.path.insert(0, BIN)
MOST = 400            # texts of one request; the rest goes with the next one
KNOWN = 3
SAME = 0.9999         # cosine; two machines differ in the last digits only
UNAVAILABLE = 75
QUESTION_SECONDS = 5
DIFFERENT = "the other machine gives different vectors for known texts"
QUESTION_LOG = "question-vectors.log"

from embed_worker import REFUSAL, text_key


def known_texts(index_conn, vec_conn, embed):
    """[(text, vector)] of a few chunks picked at random."""
    known = []
    for chunk_id, digest, blob in vec_conn.execute(
            "SELECT chunk_id, content_hash, embedding FROM vectors ORDER BY random() LIMIT ?", (KNOWN * 4,)):
        row = index_conn.execute("SELECT name, description, content, section_heading FROM memory_chunks "
                                 "WHERE id = ?", (chunk_id,)).fetchone()
        if row and embed.content_hash(*row) == digest:
            known.append((embed.embedding_text(*row), blob))
        if len(known) == KNOWN:
            break
    return known


def refusal(done):
    """What went wrong, never in the words of a program there: they may quote a text."""
    if done.returncode == 255:   # ssh itself
        return "the other machine is not reachable"
    for line in reversed(done.stderr.splitlines()):
        if line.startswith(REFUSAL):
            return line[len(REFUSAL):][:80]
    return "exit {} on the other machine".format(done.returncode)


def ask(command, geometry, texts, seconds, kind="passage", patience=60):
    """(exit code, reason, vectors of the first texts in their order)"""
    request = json.dumps({"geometry": geometry, "seconds": seconds, "kind": kind, "texts": texts})
    try:
        done = subprocess.run(shlex.split(command), input=request, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=seconds + patience,
                              # survives exec: ends the command also when this process is killed
                              preexec_fn=lambda: signal.alarm(int(seconds) + 90))
    except subprocess.TimeoutExpired:
        return UNAVAILABLE, "no answer in time", []
    except (OSError, ValueError) as exc:
        return 1, "the command cannot start ({})".format(type(exc).__name__), []
    if done.returncode:
        return (UNAVAILABLE if done.returncode in (75, 255) else 1), refusal(done), []
    try:
        answer = json.loads(done.stdout)
        if answer["geometry"] != geometry:
            return 1, "answer from another embedder", []
        keys = [key for key, _ in answer["vectors"]]
        if not keys or keys != [text_key(text) for text in texts[:len(keys)]]:
            return 1, "the vectors do not belong to the texts", []
        return 0, "", [base64.b64decode(blob, validate=True) for _, blob in answer["vectors"]]
    except (ValueError, KeyError, TypeError):
        return 1, "the answer is not readable", []


def wrong(vectors, known, dim):
    """Why these vectors must not be stored, or ""."""
    import numpy as np
    for blob in vectors:
        if len(blob) != dim * 4:
            return "a vector has the wrong size"
        length = float(np.linalg.norm(np.frombuffer(blob, dtype=np.float32)))
        if not 0.99 < length < 1.01:   # NaN fails too
            return "a vector is not normalized"
    for (_, mine), blob in zip(known, vectors):
        a, b = np.frombuffer(mine, dtype=np.float32), np.frombuffer(blob, dtype=np.float32)
        if a.shape != b.shape or not float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b))) >= SAME:
            return DIFFERENT
    return ""


def doubted(root):
    """True from a failed comparison with known vectors until one that passes; other failures between do not end it."""
    from maintenance_runner import load_state
    return bool(load_state(Path(root)).get("remote", {}).get("doubted"))


def question(command, text, embed, root):
    """(vector, "") for the question of a search, or (None, why there is none)."""
    begin = time.monotonic()
    if doubted(root):
        code, reason, vectors = 1, DIFFERENT, []   # so its vector of a question fits no better
    else:
        code, reason, vectors = ask(command, embed.geometry(), [text], QUESTION_SECONDS, kind="query", patience=0)
    if not code:
        reason = wrong(vectors, [], embed.VECTOR_DIM) if len(vectors) == 1 else "no vector came back"
    try:
        log = os.path.join(str(root), "events", QUESTION_LOG)
        os.makedirs(os.path.dirname(log), exist_ok=True)
        with open(log, "a", encoding="utf-8") as f:
            f.write("{} {:.1f} {}\n".format(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                            time.monotonic() - begin, reason or "answered"))
    except OSError:
        pass   # a count must not cost an answer
    return (None, reason) if reason else (vectors[0], "")


def main(argv):
    if len(argv) < 3:
        print("Usage: vector_remote.py <index.db> <vectors.db> [seconds]", file=sys.stderr)
        return 2
    command = os.environ.get("EIDETIC_VECTOR_COMMAND", "").strip()
    if not command:
        print("EIDETIC_VECTOR_COMMAND is not set", file=sys.stderr)
        return 2
    seconds = float(argv[3]) if len(argv) > 3 else 120
    import embed
    lock = embed._acquire_embed_lock(argv[2])
    if lock is None:
        print("another embed run holds the lock", file=sys.stderr)
        return UNAVAILABLE
    with contextlib.closing(lock), contextlib.closing(embed._wal(argv[1])) as index_conn, \
            contextlib.closing(embed.init_vector_db(argv[2])) as vec_conn:
        missing, counts = embed.keep_known_vectors(index_conn, vec_conn)
        have = counts["kept"] + counts["moved"]
        # A success clears the doubt, so it takes a comparison even with nothing to fetch.
        if not missing and not (have and doubted(os.path.dirname(os.path.dirname(os.path.abspath(argv[1]))))):
            print("Vectors up to date ({} chunks)".format(have))
            return 0
        known = known_texts(index_conn, vec_conn, embed)
        if len(known) < min(KNOWN, have):
            print("too few known texts to compare with")
            return 1
        order = sorted(missing, key=lambda digest: len(missing[digest][0][5]))[:MOST]
        code, reason, vectors = ask(command, embed.geometry(), [text for text, _ in known]
                                    + [missing[digest][0][5] for digest in order], seconds)
        if not code and len(vectors) < len(known) + bool(missing):
            code, reason = UNAVAILABLE, "no time for a new text"
        reason = reason or wrong(vectors, known, embed.VECTOR_DIM)
        if reason:
            print(reason)
            return code or 1
        total = embed.store_vectors(vec_conn, missing, order, vectors[len(known):])
        print("Vectors: {} from the other machine, {} left".format(total, counts["missing"] - total))
        return 0


if __name__ == "__main__":
    from embed import _reexec_under_mlx_venv
    _reexec_under_mlx_venv(os.path.abspath(__file__))   # numpy lives there
    sys.exit(main(sys.argv))
