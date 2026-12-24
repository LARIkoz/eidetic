"""Vectors from another machine: nothing wrong is stored, and the model here stays the spare way."""

import base64
import fcntl
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "bin"))
import embed
import embed_worker
import maintenance_runner as runner
import vector_remote

try:
    import numpy as np
except ImportError:
    np = None


def vector(text):
    """A normalized vector that depends on the text only."""
    import hashlib
    seed = np.frombuffer(hashlib.sha256(text.encode()).digest() * (embed.VECTOR_DIM // 32), dtype=np.uint8)
    v = seed.astype(np.float32) - 127
    return (v / np.linalg.norm(v)).astype(np.float32).tobytes()


@unittest.skipIf(np is None, "numpy is not installed")
class RemoteTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="eidetic-remote-")
        self.addCleanup(temp.cleanup)
        env = mock.patch.dict(os.environ, {"EIDETIC_RESOURCE_ROOT": temp.name, "EIDETIC_VECTOR_COMMAND": "other"})
        env.start()
        self.addCleanup(env.stop)
        self.index, self.vectors = temp.name + "/index.db", temp.name + "/vectors.db"
        self.write_index(["one", "two", "three", "four"])
        with mock.patch.object(embed, "embed_texts", lambda texts: [vector(t) for t in texts]):
            embed.run_incremental(self.index, self.vectors)
        self.write_index(["one", "two", "three", "FOUR", "FIVE"])
        self.asked = []
        self.change = lambda answer: answer
        self.code, self.stderr = 0, ""

    def write_index(self, texts):
        with sqlite3.connect(self.index) as conn:
            conn.execute("DROP TABLE IF EXISTS memory_chunks")
            conn.execute("CREATE TABLE memory_chunks (id INTEGER PRIMARY KEY, path, name, description,"
                         " content, section_heading, mtime)")
            conn.executemany("INSERT INTO memory_chunks VALUES (?,'p','n','d',?,'h',1)", enumerate(texts))
        conn.close()

    def rows(self):
        conn = sqlite3.connect(self.vectors)
        try:
            return dict(conn.execute("SELECT chunk_id, embedding FROM vectors"))
        finally:
            conn.close()

    def run_remote(self):
        def run(command, input, **_):
            self.assertEqual(command, ["other"])
            request = json.loads(input)
            self.asked = request["texts"]
            answer = self.change({"geometry": request["geometry"], "vectors": [
                [embed_worker.text_key(t), base64.b64encode(vector(t)).decode()] for t in self.asked]})
            return subprocess.CompletedProcess(command, self.code, json.dumps(answer), self.stderr)
        with mock.patch.object(vector_remote.subprocess, "run", run), \
                mock.patch.object(embed, "embed_texts", side_effect=AssertionError("no model here")), \
                mock.patch("builtins.print") as said:
            code = vector_remote.main(["", self.index, self.vectors])
        self.said = " ".join(str(call.args[0]) for call in said.call_args_list)
        return code

    def test_new_texts_get_their_vectors(self):
        self.assertEqual(self.run_remote(), 0)
        self.assertEqual(len(self.asked), 5)   # three known ones and two new ones
        rows = self.rows()
        self.assertEqual((rows[3], rows[4]), (vector("n d h FOUR"), vector("n d h FIVE")))
        self.asked = []
        self.assertEqual((self.run_remote(), self.asked), (0, []))   # nothing new asks nobody
        with mock.patch.object(vector_remote, "doubted", return_value=True):   # only a comparison ends the doubt
            self.assertEqual((self.run_remote(), len(self.asked)), (0, 3))
            self.change = lambda answer: dict(answer, vectors=[
                [key, base64.b64encode(vector("other")).decode()] for key, _ in answer["vectors"]])
            self.assertEqual(self.run_remote(), 1)
        self.assertIn(vector_remote.DIFFERENT, self.said)

    def test_a_given_vector_never_loads_the_model(self):
        with mock.patch.object(embed, "embed_query_texts", side_effect=AssertionError("no model here")):
            embed.search(self.vectors, "x", 3, blob=vector("n d h one"))
            self.assertEqual(embed.search(self.vectors, "x", 3, blob=b""), [])

    def test_a_part_of_the_answer_is_a_part_of_the_work(self):
        self.change = lambda a: dict(a, vectors=a["vectors"][:4])
        self.assertEqual(self.run_remote(), 0)
        self.assertEqual(len(self.rows()), 4)
        self.assertIn("1 left", self.said)

    def test_wrong_answers_store_nothing(self):
        def other(blobs, i, blob):
            return blobs[:i] + [[blobs[i][0], base64.b64encode(blob).decode()]] + blobs[i + 1:]
        near = {t: (np.frombuffer(vector(t), dtype=np.float32) + np.float32(0.004)).tobytes()
                for t in ("n d h one", "n d h two", "n d h three")}
        nan = np.full(embed.VECTOR_DIM, np.nan, dtype=np.float32).tobytes()
        for name, change in {
                "known text differs": lambda a: dict(a, vectors=other(a["vectors"], 1, vector("x"))),
                "size": lambda a: dict(a, vectors=other(a["vectors"], 4, b"1234")),
                "zero": lambda a: dict(a, vectors=other(a["vectors"], 4, bytes(embed.VECTOR_DIM * 4))),
                "nan": lambda a: dict(a, vectors=other(a["vectors"], 4, nan)),
                "known text differs a little": lambda a: dict(a, vectors=other(a["vectors"], 1, near[self.asked[1]])),
                "too many": lambda a: dict(a, vectors=a["vectors"] * 2),
                "one left out": lambda a: dict(a, vectors=a["vectors"][:3] + a["vectors"][4:]),
                "changed places": lambda a: dict(a, vectors=a["vectors"][:3] + a["vectors"][:2:-1]),
                "none": lambda a: dict(a, vectors=[]),
                "other embedder": lambda a: dict(a, geometry={"model": "x"}),
                "no answer": lambda a: ["?"]}.items():
            before = self.rows()
            self.change = change
            self.assertEqual(self.run_remote(), 1, name)
            after = self.rows()
            self.assertEqual({k: v for k, v in before.items() if k < 3}, after, name)

    def test_only_known_texts_answered_is_a_later_try(self):
        self.change = lambda a: dict(a, vectors=a["vectors"][:3])
        self.assertEqual(self.run_remote(), 75)

    def test_small_and_empty_stores(self):
        for kept in (1, 0):
            conn = sqlite3.connect(self.vectors)
            conn.execute("DELETE FROM vectors WHERE chunk_id >= ?", (kept,))
            conn.commit()
            conn.close()
            self.assertEqual(self.run_remote(), 0)
            self.assertEqual((len(self.asked), len(self.rows())), (5, 5))

    def test_machine_away_or_busy_is_told_apart_from_a_defect(self):
        self.stderr = "eidetic: busy, load 9\nTraceback: secret words of a note"
        for given, code, said in ((255, 75, "the other machine is not reachable"), (75, 75, "busy, load 9"),
                                  (78, 1, "busy, load 9")):
            self.code = given
            self.assertEqual(self.run_remote(), code)
            self.assertEqual(self.said, said)
        self.stderr = "secret words of a note"
        self.code = 1
        self.assertEqual((self.run_remote(), self.said), (1, "exit 1 on the other machine"))
        with mock.patch.object(vector_remote.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired("other", 1)):
            self.assertEqual(vector_remote.ask("other", {}, [], 1)[0], 75)
        self.assertEqual(vector_remote.ask("/no/such/command", {}, [], 1)[0], 1)


class WorkerTest(unittest.TestCase):
    def ask(self, busy="", geometry=None, seconds=60, kind="passage", loses=0, pressure=(1, 50, 99)):
        program = ("import sys; sys.path.insert(0, {bin!r})\n"
                   "import embed, maintenance_runner, model_run, embed_worker\n"
                   "maintenance_runner.busy_reason = lambda model=False: {busy!r}\n"
                   "maintenance_runner.pressure = lambda: {pressure!r}\n"
                   "embed_worker.QUESTION_WAIT = 0.2\n"
                   "model_run.memory_critical = lambda: False\n"
                   "def fake(texts):\n    print('noise'); return [t.encode() for t in texts][{loses}:]\n"
                   "embed.embed_texts = fake\nembed.embed_query_texts = lambda t: [b'q' for _ in t]\n"
                   "sys.exit(embed_worker.main())\n").format(bin=str(REPO / "bin"), busy=busy, loses=loses,
                                                                      pressure=pressure)
        request = {"geometry": geometry or embed.geometry(), "seconds": seconds, "kind": kind,
                   "texts": list("abcdefghij")}
        return subprocess.run([sys.executable, "-c", program], input=json.dumps(request), text=True,
                              capture_output=True, timeout=60)

    def test_answers_with_clean_output(self):
        answer = json.loads(self.ask().stdout)
        self.assertEqual([(k, base64.b64decode(v).decode()) for k, v in answer["vectors"]],
                         [(embed_worker.text_key(t), t) for t in "abcdefghij"])
        self.assertEqual(answer["geometry"], embed.geometry())
        query = json.loads(self.ask(kind="query").stdout)
        self.assertEqual({base64.b64decode(v) for _, v in query["vectors"]}, {b"q"})

    def test_a_question_is_refused_only_for_memory_or_other_questions(self):
        self.assertEqual(self.ask(kind="query", busy="load 9 per core").returncode, 0)
        for pressure in ((4, 50, 1), (2, 5, 1)):
            short = self.ask(kind="query", pressure=pressure)
            self.assertEqual(short.returncode, 75)
            self.assertIn("eidetic: busy, short of memory", short.stderr)
        with open(os.path.join(tempfile.gettempdir(), "eidetic-question-{}.lock".format(os.getuid())), "a") as turn:
            fcntl.flock(turn, fcntl.LOCK_EX)
            waited = self.ask(kind="query")
            self.assertEqual(waited.returncode, 75)
            self.assertIn("other questions first", waited.stderr)
            self.assertEqual(self.ask().returncode, 0)      # texts of notes do not wait for it

    def check(self, gate="", free=50, seconds=30, scores="[1.5 for t in docs]"):
        program = ("import sys, time; sys.path.insert(0, {!r})\n"
                   "import maintenance_runner, rerank, embed_worker\n"
                   "maintenance_runner.pressure = lambda: (1, {}, 99)\n"
                   "rerank.scores = lambda query, docs: {}\n"
                   "sys.exit(embed_worker.main())\n").format(str(REPO / "bin"), free, scores)
        request = {"geometry": {"check": "jinaai/jina-reranker-v2-base-multilingual"}, "seconds": seconds,
                   "kind": "check", "question": "q", "texts": ["a", "b"]}
        return subprocess.run([sys.executable, "-c", program], input=json.dumps(request), text=True,
                              capture_output=True, timeout=60, env=dict(os.environ, EIDETIC_CHECK_GATE=gate))

    def test_the_second_check_stays_out_of_the_way(self):
        answer = json.loads(self.check(gate="true").stdout)
        self.assertEqual(answer["scores"], [[embed_worker.text_key(t), 1.5] for t in "ab"])
        for reason, how in (("reserved for other work", {"gate": "false"}), ("nobody says", {"gate": "/no/such/gate"}),
                            ("nobody says", {"gate": "sleep 5"}), ("short of memory", {"free": 24})):
            done = self.check(**how)
            self.assertEqual((done.returncode, done.stdout), (75, ""), how)
            self.assertIn(reason, done.stderr)
        begin = time.time()
        self.assertLess(self.check(seconds=2, scores="time.sleep(30)").returncode, 0)   # ended, not asked to end
        self.assertLess(time.time() - begin, 15)
        self.assertEqual(self.check(scores="[]").returncode, 1)

    def test_a_lost_text_is_no_answer(self):
        lost = self.ask(loses=1)
        self.assertEqual((lost.returncode, lost.stdout), (1, ""))

    def test_time_is_up_after_the_first_batch(self):
        self.assertEqual(len(json.loads(self.ask(seconds=0).stdout)["vectors"]), 8)

    def test_busy_or_another_embedder(self):
        busy = self.ask(busy="load 9 per core")
        self.assertEqual((busy.returncode, busy.stdout), (75, ""))
        self.assertIn("eidetic: busy, load 9 per core", busy.stderr)
        self.assertEqual(self.ask(geometry={"model": "x"}).returncode, 78)


@unittest.skipIf(np is None, "numpy is not installed")
class QuestionTest(unittest.TestCase):
    """A whole search in its own process; the other machine is a small program."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="eidetic-question-")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.root = self.home / ".claude/memory-system"
        shutil.copytree(REPO / "bin", self.root / "bin")
        (self.root / "docs").mkdir()
        (self.root / ".eidetic-base.json").write_text(json.dumps({"corpus_dirs": ["docs"]}))
        for name in ("zebra", "lizard"):
            (self.root / "docs" / (name + ".md")).write_text(
                "---\nname: {0}\ndescription: {0}\ntype: reference\n---\n\nThe {0} text.\n".format(name))
        # a model here would leave this trace, an answer of the other machine that one
        (self.root / "bin/embed.py").write_text((REPO / "bin/embed.py").read_text().replace(
            "def _embed_prefixed(texts):", "def _embed_prefixed(texts):\n    open({!r}, 'w').close()\n    return []\n\n"
            "def _unused(texts):".format(str(self.home / "model-here"))))
        (self.root / "bin/rerank.py").write_text("MODEL_NAME = 'm'\ndef scores(query, docs):\n    open({!r}, 'w').close()\n    return [9.0] * len(docs)\n"
                                                 .format(str(self.home / "model-here")))
        self.answer("json.dump({{'geometry': r['geometry'], 'vectors': [[text_key(t), base64.b64encode("
                    "np.eye(1, {}, dtype=np.float32).tobytes()).decode()] for t in r['texts']]}}, sys.stdout)".format(
                        embed.VECTOR_DIM))
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("EIDETIC_")}
        self.env.update(HOME=str(self.home), EIDETIC_USAGE_LOG="off", EIDETIC_NO_MLX_REEXEC="1")
        (self.root / ".resource-budget.json").write_text('{"enabled": false}')
        db = self.root / "db/index.db"
        subprocess.run([sys.executable, str(self.root / "bin/index_impl.py"), "--lexical-only", str(db)],
                       env=self.env, check=True, capture_output=True, timeout=60)
        rows = sqlite3.connect(db).execute("SELECT id, path, name, description, content, section_heading, mtime "
                                           "FROM memory_chunks WHERE name = 'zebra'").fetchall()
        vectors = embed.init_vector_db(str(self.root / "db/vectors.db"))
        for cid, path, name, desc, content, heading, mtime in rows:
            vectors.execute("INSERT INTO vectors (chunk_id, path, name, section_heading, content_hash, embedding, mtime)"
                            " VALUES (?,?,?,?,?,?,?)", (cid, path, name, heading or "",
                            embed.content_hash(name, desc, content, heading),
                            np.eye(1, embed.VECTOR_DIM, dtype=np.float32).tobytes(), mtime))
        embed._stamp_geometry(vectors)
        vectors.commit()
        vectors.close()
        (self.root / "local.env").write_text("EIDETIC_VECTOR_COMMAND={} {}\n".format(sys.executable, self.home / "other.py"))

    def answer(self, code):
        (self.home / "other.py").write_text(
            "import base64, json, sys, time\nimport numpy as np\nsys.path.insert(0, {!r})\n"
            "from embed_worker import text_key\nr = json.load(sys.stdin)\n{}\n".format(str(REPO / "bin"), code))

    def search(self, question):
        done = subprocess.run([sys.executable, str(self.root / "bin/search_impl.py"), str(self.root / "db/index.db"),
                               question, "--json-object"], env=self.env, capture_output=True, text=True, timeout=40)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse((self.home / "model-here").exists(), "the model was asked for here")
        payload = json.loads(done.stdout)
        return [r["name"] for r in payload["results"]], payload["degraded_reason"]

    def test_the_other_machine_answers(self):
        self.assertEqual(self.search("полосатая лошадь"), (["zebra"], ""))
        log = (self.root / "events/question-vectors.log").read_text()
        self.assertRegex(log, r"^\S+Z \d+\.\d answered\n$")

    def test_no_model_here_whatever_way_a_search_starts(self):
        # A hit too weak to stand alone (0.83) is what the cross-encoder is asked about.
        self.answer("v = np.eye(1, {}, dtype=np.float32)[0] * 0.83; v[1] = (1 - 0.83 ** 2) ** 0.5\n"
                    "json.dump({{'geometry': r['geometry'], 'vectors': [[text_key(t), base64.b64encode("
                    "v.tobytes()).decode()] for t in r['texts']]}}, sys.stdout)".format(embed.VECTOR_DIM))
        db, question, trace = str(self.root / "db/index.db"), "полосатая лошадь", self.home / "model-here"
        direct = ("import sys; sys.path.insert(0, {!r}); import search_impl\n"
                  "print([r['confidence'] for r in search_impl._run_query({!r}, {!r}, 5, None)])").format(
                      str(self.root / "bin"), db, question)
        ways = ([str(self.root / "bin/search_impl.py"), db, question], ["-c", direct],
                [str(self.root / "bin/embed.py"), db, str(self.root / "db/vectors.db"), "--search", question])

        def start(way):
            return subprocess.run([sys.executable, *way], env=self.env, capture_output=True, text=True, timeout=40)
        self.assertEqual(self.search(question)[0], ["zebra"])
        for way, says in zip(ways, ("confident", "['low']", "0.830  zebra")):
            done = start(way)
            self.assertFalse(trace.exists(), done.stdout + done.stderr)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn(says, done.stdout)
        (self.root / "local.env").unlink()   # the same traps do catch a load
        for way in ways:
            start(way)
            self.assertTrue(trace.exists(), way)
            trace.unlink()

    def test_the_second_check_is_done_by_the_other_machine(self):
        self.answer("if r['kind'] == 'check':\n"
                    "    assert r['question'] == 'полосатая лошадь' and r['seconds'] == 5\n"
                    "    json.dump({{'geometry': r['geometry'], 'scores': [[text_key(t), SCORE] for t in r['texts']]}}, sys.stdout)\n"
                    "    sys.exit()\n"
                    "v = np.eye(1, {}, dtype=np.float32)[0] * 0.83; v[1] = (1 - 0.83 ** 2) ** 0.5\n"
                    "json.dump({{'geometry': r['geometry'], 'vectors': [[text_key(t), base64.b64encode("
                    "v.tobytes()).decode()] for t in r['texts']]}}, sys.stdout)".format(embed.VECTOR_DIM))
        program = (self.home / "other.py").read_text()

        def plain():
            done = subprocess.run([sys.executable, str(self.root / "bin/search_impl.py"), str(self.root / "db/index.db"),
                                   "полосатая лошадь"], env=self.env, capture_output=True, text=True, timeout=40)
            self.assertFalse((self.home / "model-here").exists())
            self.assertIn("zebra", done.stdout, done.stderr)
            return done.stdout
        self.assertIn("could not be checked", plain())        # not set up: no request for it
        with open(self.root / "local.env", "a") as f:
            f.write("EIDETIC_CHECK_COMMAND={} {}\n".format(sys.executable, self.home / "other.py"))
        for score, said in (("0.5", "a second check confirms it"), ("-3.0", "probably about something else"),
                            ("float('nan')", "could not be checked"), ("sys.exit(75)", "could not be checked")):
            (self.home / "other.py").write_text(program.replace("SCORE", score))
            self.assertIn(said, plain(), score)
        log = (self.root / "events/question-checks.log").read_text().splitlines()
        self.assertEqual([line.split(" ", 2)[2] for line in log],
                         ["answered", "answered", "the answer is not readable", "exit 75 on the other machine"])
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertIn("second checks: 4 asked, 2 refused (", runner.status(self.root)[0])

    def test_no_answer_means_words_only_and_says_so(self):
        for code, why in (("print('eidetic: busy, short of memory', file=sys.stderr); sys.exit(75)", "short of memory"),
                          ("time.sleep(60)", "no answer in time"), ("sys.exit(255)", "not reachable"),
                          ("print('?')", "not readable")):
            self.answer(code)
            begin = time.time()
            names, reason = self.search("полосатая lizard")
            self.assertLess(time.time() - begin, 20)
            self.assertEqual(names, ["lizard"], why)
            self.assertIn(why, reason)
            self.assertIn("ask again", reason)
        with mock.patch.dict(os.environ, self.env, clear=True):
            asked, refused = runner.questions(self.root, time.time())
            line = runner.status(self.root)[0]
        self.assertEqual((asked, sum(refused.values())), (4, 4))
        self.assertIn("questions in 24 h: 4 asked, 0 answered by the other machine, 4 refused (", line)

    def test_no_question_to_a_machine_that_gives_other_vectors(self):
        (self.root / ".maintenance-state.json").write_text(json.dumps({"remote": {
            "failures": 1, "error": "exit 75: busy", "doubted": True}}))
        names, reason = self.search("полосатая lizard")
        self.assertEqual(names, ["lizard"])
        self.assertIn("different vectors", reason)

    def test_many_refusals_are_a_concern(self):
        now = time.time()
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60))
        old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 90000))
        (self.root / "events").mkdir(exist_ok=True)
        log = self.root / "events/question-vectors.log"
        for bad, warned in ((1, False), (2, True)):
            log.write_text((old + " 5.0 no answer in time\n") * 9 + (stamp + " 1.0 answered\n") * (20 - bad)
                           + (stamp + " 5.0 no answer in time\n") * bad)
            with mock.patch.dict(os.environ, self.env, clear=True):
                said = [text for level, text in runner.concerns(self.root, now) if "searches" in text]
            self.assertEqual(bool(said), warned, said)


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="eidetic-remote-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        clean = {k: v for k, v in os.environ.items() if not k.startswith("EIDETIC_")}
        clean.update(EIDETIC_VECTOR_COMMAND="other", HOME=temp.name, EIDETIC_CONFIDENCE_EVENTS="on")
        self.calls, self.result, self.gap, self.queue = [], (0, ""), (100, 2), 0

        def step(name):
            return lambda *_: self.calls.append(name) or (self.result if name == "remote" else (0, ""))
        patches = [mock.patch.dict(os.environ, clean, clear=True),
                   mock.patch.object(runner, "busy_reason", lambda model=False: ""),
                   mock.patch.object(runner, "vector_gap", lambda root: self.gap),
                   mock.patch.object(runner, "semantic_queue", lambda root: self.queue)]
        patches += [mock.patch.object(runner, "run_" + name, step(name))
                    for name in ("index", "drift", "vault", "reuse", "model", "remote")]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.now = time.time()

    def at(self, hours):
        self.calls.clear()
        with mock.patch.object(runner.time, "time", lambda: self.now + hours * 3600):
            runner.run_all(self.root)
        return [name for name in self.calls if name in ("model", "remote")]

    def test_every_three_hours_and_no_model_here(self):
        self.assertEqual([self.at(h) for h in (0, 1, 2.9, 3.1)], [["remote"], [], [], ["remote"]])
        self.gap = (100, 0)
        self.assertEqual(self.at(9), [])
        self.assertIn("on the other machine", runner.status(self.root, self.now + 9 * 3600)[0])

    def test_model_here_only_after_a_day_of_silence(self):
        self.result = (75, "busy, load 9 per core")
        self.assertEqual(self.at(0), ["remote"])
        self.assertEqual(self.at(0.1), [])
        for tenth in range(2, 240, 2):
            self.assertEqual(self.at(tenth / 10), ["remote"], tenth)   # every 10 minutes or so
        text, warn = runner.status(self.root, self.now + 23.9 * 3600)
        self.assertFalse(warn)
        self.assertIn("refuses since 23.9 h (busy, load 9 per core)", text)
        self.assertEqual(self.at(25), ["remote", "model"])
        text, warn = runner.status(self.root, self.now + 25 * 3600)
        self.assertTrue(warn)
        self.assertIn("on this machine", text)
        self.result = (0, "")
        self.assertEqual(self.at(29), ["remote"])
        self.assertFalse(runner.status(self.root, self.now + 29 * 3600)[1])

    def test_a_defect_waits_longer_and_longer(self):
        self.result = (1, "the other machine gives different vectors for known texts")
        self.assertEqual([self.at(h) for h in (0, 0.2, 0.3, 0.5)], [["remote"], ["remote"], [], ["remote"]])
        self.assertTrue(runner.status(self.root, self.now + 1800)[1])
        self.assertTrue(vector_remote.doubted(self.root))
        self.result = (75, "busy")
        self.at(9)
        self.assertTrue(vector_remote.doubted(self.root))
        self.result = (0, "")
        self.at(12)
        self.assertFalse(vector_remote.doubted(self.root))

    def test_a_doubt_is_checked_again_by_time_and_needs_no_new_text(self):
        self.result = (1, vector_remote.DIFFERENT)
        self.at(0)
        self.gap = (100, 0)
        self.assertEqual([self.at(h) for h in (0.05, 0.1)], [[], ["remote"]])
        self.result = (0, "")
        self.assertEqual(self.at(0.5), ["remote"])
        self.assertFalse(vector_remote.doubted(self.root))
        self.assertEqual(self.at(9), [])

    def test_a_store_that_is_missing_or_far_behind_goes_on_soon(self):
        self.gap = (9000, 8000)
        self.assertEqual([self.at(h) for h in (0, 0.1, 0.2)], [["remote"], [], ["remote"]])
        self.gap = None
        self.assertEqual(self.at(9), [])                       # nothing to index yet
        (self.root / "db").mkdir()
        (self.root / "db/index.db").touch()
        self.result = (75, "busy")
        self.assertEqual(self.at(9), ["remote"])
        (self.root / "db/vectors.db").touch()                  # one that was never finished is as good as none
        self.assertEqual(self.at(34), ["remote", "model"])     # no store after a day: the model here makes one
        self.assertIn("All texts are without", runner.concerns(self.root, self.now + 34 * 3600)[0][1])
        del os.environ["EIDETIC_VECTOR_COMMAND"]               # search by words only is no fault
        self.assertEqual([c for c in runner.concerns(self.root, self.now + 34 * 3600) if c[0] == "warn"], [])

    def test_quiet_ranges_hold_for_the_model_here(self):
        self.queue = 1   # semantic checks need it
        os.environ["EIDETIC_VECTOR_QUIET"] = "07:00-23:00, 03:00-03:45"

        def hour(text):
            return (time.mktime(time.strptime("2026-01-15 " + text, "%Y-%m-%d %H:%M")) - self.now) / 3600
        self.assertEqual([self.at(hour(t)) for t in ("03:10", "12:00", "23:30")],
                         [["remote"], ["remote"], ["remote", "model"]])

    def test_without_the_setting_all_is_as_before(self):
        del os.environ["EIDETIC_VECTOR_COMMAND"]
        self.assertEqual(self.at(0), ["model"])


if __name__ == "__main__":
    unittest.main()
