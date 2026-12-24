"""One runner per machine: hooks only mark, failures wait, pressure defers."""

import fcntl
import http.client
import json
import os
from pathlib import Path
import plistlib
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "bin"))
import maintenance_runner as runner

CARD = "---\nname: {0}\ndescription: {0} rule\ntype: feedback\n---\nAlways keep the {0} rule visible.\n"


def wait_for(condition, seconds=20):
    end = time.time() + seconds
    while time.time() < end:
        if condition():
            return True
        time.sleep(0.05)
    return False


def gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    stat = Path("/proc/{}/stat".format(pid))   # an unreaped orphan is dead too
    return stat.exists() and stat.read_text().rsplit(")", 1)[1].split()[0] == "Z"


REAL_EXTRACT = runner.extract


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="eidetic-runner-")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / "home"
        self.root = self.home / ".claude/memory-system"
        self.root.mkdir(parents=True)
        clean = {k: v for k, v in os.environ.items() if not k.startswith("EIDETIC_")}
        clean.update(HOME=str(self.home), EIDETIC_MEMORY_SYSTEM=str(self.root),
                     EIDETIC_RESOURCE_ROOT=str(self.root))
        env = mock.patch.dict(os.environ, clean, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def mark(self, offset=0.0):
        path = self.root / ".maintenance-wanted"
        path.touch()
        os.utime(path, (time.time() + offset,) * 2)

    def state(self):
        return runner.load_state(self.root)


class Steps(Base):
    """Every step is replaced by an entry in self.calls."""

    def setUp(self):
        super().setUp()
        self.calls = []
        self.results = {}

        def step(name):
            def run(*_):
                self.calls.append(name)
                return self.results.get(name, (0, ""))
            return run
        for name in ("index", "drift", "vault", "reuse", "model"):
            patch = mock.patch.object(runner, "run_" + name, step(name))
            patch.start()
            self.addCleanup(patch.stop)
        self.reason = ""
        self.model_reason = ""
        patch = mock.patch.object(runner, "busy_reason",
                                  lambda model=False: self.model_reason if model else self.reason)
        patch.start()
        self.addCleanup(patch.stop)


class ScheduleTest(Steps):
    def test_many_marks_make_one_run(self):
        for _ in range(50):
            self.mark(-1)
        runner.run_all(self.root)
        runner.run_all(self.root)
        runner.run_all(self.root)
        self.assertEqual(self.calls, ["index"])

    def test_mark_set_during_a_run_gets_its_own_run(self):
        self.mark(-1)

        def slow(_):
            self.calls.append("index")
            self.mark()
            return 0, ""
        with mock.patch.object(runner, "run_index", slow):
            runner.run_all(self.root)
        runner.run_all(self.root)
        self.assertEqual(self.calls, ["index", "index"])

    def test_failures_wait_longer_each_time_and_success_resets(self):
        self.results["index"] = (75, "index busy")
        now = time.time()
        waits = []
        for _ in range(5):
            with mock.patch.object(runner.time, "time", lambda: now):
                self.mark(0)
                runner.run_all(self.root)
                runner.run_all(self.root)   # still waiting: no second try
            record = self.state()["index"]
            waits.append(round(record["next_try"] - now))
            now = record["next_try"] + 1
        self.assertEqual(waits, [300, 900, 3600, 21600, 21600])
        self.assertEqual(len(self.calls), 5)
        self.results["index"] = (0, "")
        with mock.patch.object(runner.time, "time", lambda: now):
            runner.run_all(self.root)
        self.assertEqual(self.state()["index"]["failures"], 0)

    def test_killed_run_counts_as_a_failure(self):
        self.mark(-1)
        with mock.patch.object(runner, "run_index", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                runner.run_all(self.root)
        self.assertEqual(self.state()["index"]["failures"], 1)
        later = time.time() + runner.LONGEST_STEP   # killed at the end of its limit
        with mock.patch.object(runner.time, "time", lambda: later):
            runner.run_all(self.root)
        self.assertEqual(self.calls, [])

    def test_clock_set_back_does_not_block_forever(self):
        self.mark(-1)
        runner.save_state(self.root, {"index": {"failures": 1, "next_try": time.time() + 9e6}})
        runner.run_all(self.root)
        self.assertEqual(self.calls, ["index"])

    def test_pressure_defers_all_but_the_index_and_catches_up(self):
        (self.root / "db").mkdir()
        (self.root / "db/index.db").touch()
        vault = self.home / "vault"
        self.mark(-1)
        self.reason = "memory pressure level 4"
        with mock.patch.dict(os.environ, EIDETIC_VAULT_DIR=str(vault)):
            runner.run_all(self.root)
            self.assertEqual(self.calls, ["index"])
            self.assertIn("drift waits: memory pressure level 4", runner.status(self.root)[0])
            self.assertNotIn("failures", self.state()["vault"])
            self.reason = ""
            runner.run_all(self.root)
        self.assertEqual(self.calls, ["index", "drift", "vault"])
        self.assertNotIn("waits", runner.status(self.root)[0])

    def test_vault_runs_only_after_a_change_and_not_more_than_hourly(self):
        vault = self.home / "vault"
        vault.mkdir()
        (vault / "HOME.md").touch()
        signature = ["a"]
        now = time.time()
        with mock.patch.dict(os.environ, EIDETIC_VAULT_DIR=str(vault)), \
                mock.patch.object(runner, "vault_signature", lambda: signature[0]):
            def at(seconds):
                with mock.patch.object(runner.time, "time", lambda: now + seconds):
                    runner.run_all(self.root)
                return self.calls.count("vault")
            self.assertEqual(at(0), 1)
            signature[0] = "b"
            self.assertEqual(at(600), 1)     # changed, but too soon
            self.assertEqual(at(3601), 2)
            self.assertEqual(at(9000), 2)    # an hour later, nothing changed
            (vault / "HOME.md").unlink()
            self.assertEqual(at(9001), 3)    # target was emptied

    def test_failed_vault_export_keeps_the_change_pending(self):
        self.results["vault"] = (75, "another export holds the lock")
        now = time.time()
        with mock.patch.dict(os.environ, EIDETIC_VAULT_DIR=str(self.home / "vault")):
            runner.run_all(self.root)
            self.results["vault"] = (0, "")
            with mock.patch.object(runner.time, "time", lambda: now + 400):
                runner.run_all(self.root)
        self.assertEqual(self.calls.count("vault"), 2)

    def test_no_vault_without_configuration(self):
        runner.run_all(self.root)
        self.assertNotIn("vault", self.calls)

    def test_off_switch_and_lock(self):
        self.mark(-1)
        runner.main(["off"])
        self.assertEqual(runner.main(["run"]), 0)
        self.assertEqual(self.calls, [])
        self.assertTrue(runner.status(self.root)[1])
        runner.main(["on"])
        with open(self.root / ".maintenance.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(runner.main(["run"]), 0)
            self.assertEqual(self.calls, [])

    def test_damaged_state_file_is_replaced(self):
        for text in ("{", "[]", '{"index": 3}', '{"index": {"next_try": "x", "failures": null}}'):
            (self.root / ".maintenance-state.json").write_text(text)
            self.mark()
            runner.run_all(self.root)
        self.assertEqual(self.calls, ["index"] * 4)


class ModelTest(Steps):
    """The embedding model: rarely, only when calm, never twice in a row."""

    def setUp(self):
        super().setUp()
        (self.root / "db").mkdir()
        self.wanted = True
        patch = mock.patch.object(runner, "model_wanted", lambda *_: self.wanted)
        patch.start()
        self.addCleanup(patch.stop)

    def model_runs(self, now):
        self.calls.clear()
        with mock.patch.object(runner.time, "time", lambda: now):
            runner.run_all(self.root)
        return self.calls.count("model")

    def test_at_most_every_three_hours_even_after_failures(self):
        now = time.time()
        self.assertEqual(self.model_runs(now), 1)
        self.assertEqual(self.model_runs(now + 10700), 0)
        self.results["model"] = (124, "timed out")
        self.assertEqual(self.model_runs(now + 10900), 1)
        self.assertEqual(self.model_runs(now + 10900 + 400), 0)   # the first wait is over
        self.assertEqual(self.model_runs(now + 10900 + 10900), 1)

    def test_nothing_to_compute_loads_nothing(self):
        self.wanted = False
        self.assertEqual(self.model_runs(time.time()), 0)

    def test_waits_for_its_own_stricter_limits(self):
        self.model_reason = "31% memory free"
        self.assertEqual(self.model_runs(time.time()), 0)
        self.assertEqual(self.state()["model"]["waiting"], "31% memory free")
        self.model_reason = ""
        self.assertEqual(self.model_runs(time.time()), 1)

    def test_quiet_hours(self):
        def at(text):
            return time.mktime(time.strptime("2026-01-15 " + text, "%Y-%m-%d %H:%M"))
        with mock.patch.dict(os.environ, {"EIDETIC_VECTOR_QUIET": "03:00-06:45"}):
            self.assertEqual([runner.quiet_now(at(t)) for t in ("02:59", "03:00", "06:44", "06:45")],
                             [False, True, True, False])
            self.assertEqual(self.model_runs(at("04:00")), 0)
            self.assertEqual(self.model_runs(at("07:00")), 1)
        with mock.patch.dict(os.environ, {"EIDETIC_VECTOR_QUIET": "23:00-01:00"}):
            self.assertEqual([runner.quiet_now(at(t)) for t in ("22:59", "23:30", "00:30", "01:00")],
                             [False, True, True, False])

    def test_vectors_of_unchanged_text_follow_every_index_run(self):
        (self.root / "db/vectors.db").touch()
        self.mark(-1)
        runner.run_all(self.root)
        runner.run_all(self.root)
        self.assertEqual(self.calls.count("reuse"), 1)
        self.mark()
        runner.run_all(self.root)
        self.assertEqual(self.calls.count("reuse"), 2)


class ModelRunTest(Base):
    def test_semantic_queue_is_worked_through_card_by_card(self):
        import index_impl
        import model_run
        (self.root / "db").mkdir()
        db = str(self.root / "db/index.db")
        conn = index_impl.init_db(db)
        index_impl.set_pending_ingest_paths(conn, ["a", "bad", "c"])
        conn.commit()
        conn.close()
        batches = []

        def maintain(conn, pending, enabled):
            batches.append(pending[0])
            left = pending[1:] + (pending[:1] if pending[0] == "bad" else [])
            index_impl.set_pending_ingest_paths(conn, left)
            conn.commit()
            return left
        with mock.patch.object(index_impl, "maintain_pending", maintain), \
                mock.patch.dict(os.environ, {"EIDETIC_CONFIDENCE_EVENTS": "on"}):
            self.assertEqual(model_run.run_semantic(db, lambda: True), (2, 3))
        self.assertEqual(batches, ["a", "bad", "c"])
        self.assertEqual(runner.semantic_queue(self.root), 1)


class ConcernsTest(Base):
    """What the doctor says in plain words."""

    def setUp(self):
        super().setUp()
        self.gap, self.now = (100, 0), time.time()
        patch = mock.patch.object(runner, "vector_gap", lambda root: self.gap)
        patch.start()
        self.addCleanup(patch.stop)
        (self.root / "events").mkdir()

    def said(self, hours=0.0):
        with mock.patch.dict(os.environ):
            return [(level, text[:32]) for level, text in runner.concerns(self.root, self.now + hours * 3600)]

    def log(self, *entries):
        """entries: (hours ago, rest of the line)"""
        (self.root / "events/session-signals.log").write_text("".join(
            time.strftime("%Y-%m-%dT%H:%M:%SZ ", time.gmtime(self.now - ago * 3600)) + rest + "\n"
            for ago, rest in entries))

    def test_texts_that_wait_for_a_day(self):
        def note(gap, hours):
            self.gap = gap
            with mock.patch.object(runner.time, "time", lambda: self.now + hours * 3600):
                runner.note_waiting(self.root, self.state())
        note((100, 3), 0)
        note((101, 4), 20)            # more of them, the first still waits
        self.assertEqual(len(self.said(23)), 1)
        self.assertEqual(self.said(25)[0], ("warn", "4 texts are without a vector, and"[:32]))
        note((101, 0), 26)
        note((102, 1), 27)            # all were served in between
        self.assertEqual(len(self.said(50)), 1)
        note(None, 28)                # an unreadable store says nothing
        self.assertTrue(self.state()["texts"]["waiting_since"])

    def test_failed_refresh(self):
        runner.save_state(self.root, {"index": {"failures": 1, "error": "exit 1: x", "last_ok": self.now - 7200}})
        self.assertEqual(self.said()[0], ("fail", "The last refresh of the text ind"))
        with mock.patch("builtins.print") as printed:
            runner.main(["warn"])
            self.assertFalse(printed.called)     # it is tried again in five minutes
            runner.main(["health"])
        self.assertIn("2.0 h ago", printed.call_args_list[0].args[0])

    def test_capture(self):
        off = [("note", "Automatic capture is off (it was")]
        self.assertEqual(self.said(100), off)
        os.environ["EIDETIC_SIGNALS"] = "on"
        self.assertEqual(self.said(), [])               # nobody has looked yet: no guess
        with mock.patch.object(runner.time, "time", lambda: self.now - 90 * 3600):
            runner.note_waiting(self.root, self.state())
        self.assertEqual(self.said(), [("note", "Automatic capture is on, but the")])   # nothing to read
        self.log((30, "route=local lines=2"), (20, "route=local lines=0"), (1, "route=local status=failed"),
                 (1, "route=skipped-local-only lines=0"))
        self.assertEqual(self.said(-10), [])
        self.assertEqual(self.said(), [("warn", "Automatic capture is on, but has")])
        self.assertIn(": 1 answers without", runner.concerns(self.root, self.now)[0][1])
        self.log((30, "route=local lines=2"), (20, "route=claude lines=1"))
        self.assertEqual(self.said(), [])
        (self.root / ".signals-off").touch()
        self.assertEqual(self.said(), [("note", "Automatic capture is off (.signa")])

    def test_a_pause_is_not_time_without_a_lesson(self):
        os.environ["EIDETIC_SIGNALS"] = "on"
        with mock.patch.object(runner.time, "time", lambda: self.now - 90 * 3600):
            runner.note_waiting(self.root, self.state())
        self.log((80, "route=local lines=0"))
        self.assertEqual(self.said(), [("warn", "Automatic capture is on, but has")])
        with mock.patch("builtins.print"):
            runner.main(["off"])
            runner.main(["on"])
        self.assertEqual(self.said(), [])
        self.assertEqual(self.said(25), [("note", "Automatic capture is on, but the")])   # the old answer is not counted

    def test_capture_switched_on_a_moment_ago(self):
        (self.root / "local.env").write_text("EIDETIC_SIGNALS=on\n")
        (self.root / "signals-queue").mkdir()
        (self.root / "signals-queue/one.jsonl.mark").touch()
        runner.note_waiting(self.root, self.state())
        self.assertEqual(self.said(), [])
        (self.root / "local.env").write_text("EIDETIC_SIGNALS=on\nX=1\n")   # another line hides nothing
        self.assertEqual(self.said(25), [("warn", "Automatic capture is on, but has")])


class SignalsTest(Base):
    def setUp(self):
        super().setUp()
        os.environ["EIDETIC_SIGNALS"] = "on"
        self.queue = self.root / "signals-queue"
        self.queue.mkdir()
        hooks = self.home / ".claude/hooks"
        hooks.mkdir(parents=True)
        shutil.copy(REPO / "hooks/session-signals.sh", hooks)
        self.hook = hooks / "session-signals.sh"
        (self.root / "bin").mkdir(exist_ok=True)
        shutil.copy(REPO / "bin/egress_redact.py", self.root / "bin")   # without it nothing is sent
        self.read, self.codes = [], {}

        def read(transcript, project, start, following):
            following.write_text(str(os.path.getsize(transcript)))
            self.read.append((Path(transcript).name, project))
            return self.codes.get(Path(transcript).name, 0)
        for name, value in (("extract", read), ("busy_reason", lambda model=False: ""),
                            ("mine_conversation", lambda root, t: self.codes.get("m3", 0))):
            patch = mock.patch.object(runner, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def answer(self, name, age=0.0, **environment):
        """What Claude Code does after an answer."""
        transcript = self.home / (name + ".jsonl")
        transcript.write_text("{}")
        subprocess.run(["/bin/bash", str(self.hook)], check=True, timeout=20, cwd=str(self.home),
                       input=json.dumps({"session_id": "s", "transcript_path": str(transcript)}),
                       text=True, env=dict(os.environ, **environment))
        mark = self.queue / (name + ".jsonl.mark")
        if age:
            os.utime(mark, (time.time() - age,) * 2)
        return mark

    def signals(self):
        return runner.load_state(self.root, runner.SIGNAL_STATE).get("signals", {})

    def test_many_answers_become_one_extraction_after_the_delay(self):
        mark = self.answer("one")
        self.assertEqual(mark.stat().st_mode & 0o77, 0)
        runner.run_signals(self.root)
        self.assertEqual(self.read, [])
        self.answer("one", age=3700)
        first = mark.stat().st_mtime
        self.answer("one")
        self.assertEqual(mark.stat().st_mtime, first)   # a later answer does not push it back
        runner.run_signals(self.root)
        runner.run_signals(self.root)
        self.assertEqual(self.read, [("one.jsonl", os.path.realpath(self.home))])
        self.assertEqual([p.name for p in self.queue.iterdir()], ["one.jsonl.seen"])

    def test_answer_during_the_extraction_is_not_lost(self):
        self.answer("one", age=3700)

        def read(*_):
            self.answer("one")
            return 0
        with mock.patch.object(runner, "extract", read):
            runner.run_signals(self.root)
        self.assertTrue((self.queue / "one.jsonl.mark").exists())

    def test_failure_ends_the_round_keeps_the_conversation_and_waits(self):
        self.answer("bad", age=9000)
        self.answer("good", age=8000)
        self.codes["bad.jsonl"] = 75
        runner.run_signals(self.root)
        runner.run_signals(self.root)
        self.assertEqual([name for name, _ in self.read], ["bad.jsonl"])
        self.assertGreater(self.signals()["next_try"], time.time() + 1100)
        later = time.time() + 1300
        with mock.patch.object(runner.time, "time", lambda: later):
            runner.run_signals(self.root)
        self.assertEqual([name for name, _ in self.read], ["bad.jsonl", "good.jsonl"])
        self.assertTrue((self.queue / "bad.jsonl.mark").exists())

    def test_unfinished_m3_is_owed_without_a_second_extraction(self):
        self.answer("one", age=9000)
        self.answer("two", age=8000)
        self.codes["m3"] = 75
        runner.run_signals(self.root)
        self.assertEqual([name for name, _ in self.read], ["one.jsonl"])
        self.assertTrue((self.queue / "one.jsonl.m3").exists())
        self.assertTrue((self.queue / "two.jsonl.mark").exists())
        self.assertEqual(self.signals()["failures"], 1)
        self.assertTrue(self.answer("one").exists())        # a new answer has its own mark
        self.codes.clear()
        later = time.time() + 3000                          # before the new mark is ripe
        with mock.patch.object(runner.time, "time", lambda: later), \
                mock.patch.dict(os.environ, {"EIDETIC_SIGNAL_DELAY": "2000"}):
            os.utime(self.queue / "one.jsonl.mark", (later,) * 2)
            runner.run_signals(self.root)
        self.assertEqual([name for name, _ in self.read], ["one.jsonl", "two.jsonl"])
        self.assertEqual({p.name for p in self.queue.iterdir()},
                         {"one.jsonl.seen", "two.jsonl.seen", "one.jsonl.mark"})

    def test_conversation_that_fails_by_itself_does_not_stop_the_others(self):
        self.answer("bad", age=9000)
        self.answer("good", age=8000)
        self.codes["bad.jsonl"] = 1
        with mock.patch.dict(os.environ, {"EIDETIC_SIGNAL_DELAY": "0"}):
            runner.run_signals(self.root)
            self.assertEqual([name for name, _ in self.read], ["bad.jsonl", "good.jsonl"])
            self.assertEqual(self.signals()["failures"], 0)
            now = time.time()
            for i in range(1, 9):
                with mock.patch.object(runner.time, "time", lambda: now + i * 30000):
                    runner.run_signals(self.root)
        self.assertEqual([name for name, _ in self.read].count("bad.jsonl"), runner.SIGNAL_TRIES)
        self.assertTrue((self.queue / "bad.jsonl.mark.failed").exists())   # kept, not deleted
        self.assertIn("1 conversations given up", runner.status(self.root)[0])

    def test_conversation_that_could_not_be_read_stays(self):
        self.answer("one", age=9000)
        self.talk("one", 0, 5)
        with mock.patch.object(runner, "extract", lambda *_: 0):   # no receipt of what was read
            runner.run_signals(self.root)
        self.assertTrue((self.queue / "one.jsonl.mark").exists())
        self.assertFalse((self.queue / "one.jsonl.seen").exists())

    def test_conversation_out_of_reach_stays(self):
        self.answer("one", age=9000)
        away = self.home / "away"
        mark = self.queue / "one.jsonl.mark"
        mark.write_text("{}\n{}\n".format(away / "one.jsonl", self.home))   # its folder is not there now
        os.utime(mark, (time.time() - 9000,) * 2)
        runner.run_signals(self.root)
        self.assertTrue(mark.exists())
        away.mkdir()
        os.replace(self.home / "one.jsonl", away / "one.jsonl")
        with mock.patch.object(runner.time, "time", lambda now=time.time(): now + 9000):
            runner.run_signals(self.root)
        self.assertEqual([name for name, _ in self.read], ["one.jsonl"])

    def test_killed_extractions_are_not_held_against_the_conversation(self):
        self.answer("one", age=9000)
        for code in (-9, 137, -15, 143, -9, 137):
            work = runner.take(self.queue / "one.jsonl.mark")
            runner.put_back(work, code)
        self.assertTrue((self.queue / "one.jsonl.mark").exists())

    def test_offset_outlives_a_long_outage(self):
        for name in ("waiting", "over"):
            (self.queue / (name + ".jsonl.seen")).write_text("5")
            os.utime(self.queue / (name + ".jsonl.seen"), (time.time() - 40 * 86400,) * 2)
        self.answer("waiting")
        runner.run_signals(self.root)
        self.assertEqual({p.name for p in self.queue.iterdir()}, {"waiting.jsonl.seen", "waiting.jsonl.mark"})

    def test_owed_m3_and_new_answer_in_one_round(self):
        self.answer("one", age=9000)
        os.replace(self.queue / "one.jsonl.mark", self.queue / "one.jsonl.m3")
        self.answer("one", age=9500)
        runner.run_signals(self.root)
        self.assertEqual((len(self.read), self.signals()["failures"]), (1, 0))
        self.assertEqual({p.suffix for p in self.queue.iterdir()}, {".seen"})

    def test_process_killed_during_m3_still_owes_it(self):
        self.answer("one", age=9000)
        with mock.patch.object(runner, "mine_conversation", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                runner.run_signals(self.root)
        runner.run_signals(self.root)
        self.assertTrue((self.queue / "one.jsonl.m3").exists())

    def talk(self, name, first, last):
        with open(self.home / (name + ".jsonl"), "a") as f:
            for i in range(first, last):
                f.write(json.dumps({"type": "tool", "result": "x" * 500}) + "\n")
                f.write(json.dumps({"message": {"role": "user", "content": "turn-%d." % i}}) + "\n")

    def fake_program(self, name, text):
        if not (self.root / "bin/compound.py").exists():
            shutil.copytree(REPO / "bin", self.root / "bin", dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
        (self.root / "bin" / name).write_text(text)

    LOCAL = {"EIDETIC_SIGNAL_SKIP_CLAUDE": "1", "EIDETIC_SIGNAL_LOCAL": "local",
             "EIDETIC_SIGNAL_LOCAL_ONLY": "1"}

    def test_every_turn_of_a_busy_hour_is_read_once(self):
        """The real hook; only the model is replaced, by one that notes its prompt."""
        asked = self.root / "asked"
        self.fake_program("local_signal_extract.py", "import sys\nopen(%r, 'a').write(sys.stdin.read()"
                                                     " + '=====')\nprint('EMPTY')\n" % str(asked))
        self.answer("busy", age=9000)
        self.talk("busy", 0, 95)
        with mock.patch.dict(os.environ, dict(self.LOCAL, EIDETIC_SIGNAL_DELAY="0")), \
                mock.patch.object(runner, "extract", REAL_EXTRACT):
            runner.run_signals(self.root)
            self.assertTrue((self.queue / "busy.jsonl.mark").exists())   # 80 of 95 read, the rest stays
            runner.run_signals(self.root)
            self.talk("busy", 95, 99)
            whole = json.dumps({"message": {"role": "user", "content": "turn-99."}}) + "\n"
            with open(self.home / "busy.jsonl", "a") as f:
                f.write(whole[:20])                       # the last line is still being written
            os.replace(self.answer_mark("busy"), self.queue / "busy.jsonl.mark")
            runner.run_signals(self.root)
            with open(self.home / "busy.jsonl", "a") as f:
                f.write(whole[20:])
            subprocess.run(["/bin/bash", str(self.hook)], check=True, timeout=20, text=True,
                           input=json.dumps({"transcript_path": str(self.home / "busy.jsonl")}))
            runner.run_signals(self.root)
        text = asked.read_text()
        self.assertEqual([text.count("turn-%d." % i) for i in range(100)], [1] * 100)
        self.assertEqual(text.count("====="), 7)
        self.assertEqual([p.name for p in self.queue.iterdir()], ["busy.jsonl.seen"])

    def answer_mark(self, name):
        path = self.root / "mark"
        path.write_text("{}\n{}\n".format(self.home / (name + ".jsonl"), self.home))
        return path

    def test_no_secret_reaches_the_model(self):
        asked = self.root / "asked"
        self.fake_program("local_signal_extract.py", "import sys\nopen(%r, 'a').write(sys.stdin.read())\nprint('EMPTY')\n"
                          % str(asked))
        key = "sk-ant-" + "a1B2" * 12
        with open(self.home / "t.jsonl", "a") as f:
            for text in ("the key is " + key, "x" * 1480 + " " + key, "mail to someone@example.com. End."):
                f.write(json.dumps({"message": {"role": "user", "content": text}}) + "\n")

        def run(choice):
            return subprocess.run(["/bin/bash", str(self.hook)], text=True, timeout=60, capture_output=True,
                                  env=dict(os.environ, EIDETIC_SIGNALS_NOW="1", **dict(self.LOCAL, EIDETIC_SIGNAL_LOCAL=choice)),
                                  input=json.dumps({"transcript_path": str(self.home / "t.jsonl")})).returncode
        for choice in ("my-route", "local"):        # any name of a route is the choice
            self.assertEqual(run(choice), 0)
            text = asked.read_text()
            self.assertIn("End.", text)
            self.assertNotIn("sk-ant", text)          # also not the half before the cut
            self.assertNotIn("someone@example.com", text)
            asked.unlink()
        (self.root / "bin/egress_redact.py").write_text("raise ImportError\n")
        self.assertEqual(run("local"), 75)
        self.assertFalse(asked.exists())

    def test_signals_that_cannot_be_filed_are_kept(self):
        self.fake_program("local_signal_extract.py", "print('Decision: keep the queue.')\n")
        self.fake_program("compound.py", "raise SystemExit(1)\n")
        self.talk("t", 0, 5)

        def run():
            return subprocess.run(["/bin/bash", str(self.hook)], text=True, timeout=60, capture_output=True,
                                  env=dict(os.environ, EIDETIC_SIGNALS_NOW="1", **self.LOCAL),
                                  input=json.dumps({"transcript_path": str(self.home / "t.jsonl")})).returncode
        self.assertEqual(run(), 0)
        spool = self.root / "signals-spool"
        for i in range(24):
            (spool / "{}-1.txt".format(i)).write_text("Decision: old signal {}.\n".format(i))
        self.assertTrue(all(p.read_text().startswith("#project ") for p in spool.iterdir() if "-1.txt" not in p.name))
        with mock.patch.dict(os.environ, {"EIDETIC_SPOOL_MAX": "26"}):
            self.assertEqual((run(), run()), (0, 75))     # 26 are kept, a 27th is not accepted
        self.assertEqual(len(list(spool.iterdir())), 26)
        filed = self.root / "filed"
        self.fake_program("compound.py", "import sys\nopen(%r, 'a').write(sys.argv[1] + '|' + sys.stdin.read())\n"
                          % str(filed))
        (spool / "00-other.txt").write_text("#project /another/project\nDecision: of the other.\nRule: too.\n")
        damaged = spool / "00-damaged.txt"
        damaged.symlink_to(self.root / "not there")       # cannot be read: stays, holds up nobody
        kept = spool / "00-kept.txt"
        kept.write_text("")
        fake = self.root / "fakebin"
        fake.mkdir()
        (fake / "cat").write_text('#!/bin/bash\ncase "$1" in *00-kept.txt) exit 1;; esac\nexec /bin/cat "$@"\n')
        (fake / "cat").chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": str(fake) + os.pathsep + os.environ["PATH"]}):
            self.assertEqual((run(), run()), (0, 0))      # recovery files every other one
        self.assertTrue(kept.exists())
        os.replace(kept, self.root / "kept")
        os.replace(damaged, self.root / "damaged")
        self.assertEqual([filed.read_text().count("old signal %d." % i) for i in range(24)], [1] * 24)
        self.assertIn("/another/project|Decision: of the other.\nRule: too.\n", filed.read_text())
        self.assertNotIn("#project", filed.read_text())
        self.assertEqual(list(spool.iterdir()), [])
        self.fake_program("compound.py", "raise SystemExit(1)\n")
        self.assertEqual(run(), 0)
        self.assertIn("keep the queue", "".join(p.read_text() for p in spool.iterdir()))
        os.replace(spool, self.root / "spool-before")
        spool.write_text("no folder can be made here")
        self.assertEqual(run(), 75)

    def claude(self, body):
        """The environment for a hook whose Claude program runs `body`; no other route."""
        tools = self.home / "tools"
        tools.mkdir(exist_ok=True)
        for name, text in (("claude", body), ("codex", "exit 1\n")):
            (tools / name).write_text("#!/bin/bash\n" + text)
            (tools / name).chmod(0o755)
        environment = {name: value for name, value in os.environ.items()
                       if not name.startswith("EIDETIC_SIGNAL")}
        return dict(environment, EIDETIC_SIGNALS_NOW="1", CODEX_BATCH_BIN=str(tools / "codex"),
                    CLAUDE_BATCH_BIN=str(tools / "claude"), PATH=str(tools) + os.pathsep + os.environ["PATH"])

    def now(self, name, environment, **more):
        return subprocess.run(["/bin/bash", str(self.hook)], text=True, timeout=60, capture_output=True,
                              env=dict(environment, **more),
                              input=json.dumps({"transcript_path": str(self.home / (name + ".jsonl"))}))

    def test_claude_alone_that_finds_nothing_has_answered(self):
        self.talk("t", 0, 5)
        self.assertEqual(self.now("t", self.claude("echo EMPTY\n")).returncode, 0)
        self.assertEqual(self.now("t", self.claude("exit 1\n")).returncode, 75)
        for reply in ("echo 'Sure, what shall we do next?'\n", "exit 0\n", "echo '  '\n"):   # neither signals nor EMPTY
            self.assertEqual(self.now("t", self.claude(reply)).returncode, 75)

    def test_local_only_never_starts_claude(self):
        self.talk("t", 0, 5)
        started = self.home / "started"
        environment = self.claude("touch '%s'\necho EMPTY\n" % started)
        self.assertEqual(self.now("t", environment, EIDETIC_SIGNAL_LOCAL_ONLY="1").returncode, 75)
        self.assertFalse(started.exists())
        self.now("t", environment)
        self.assertTrue(started.exists())

    def test_stop_hook_of_the_model_session_does_nothing(self):
        self.talk("t", 0, 5)
        self.talk("inner", 0, 9)
        starts, offset = self.home / "starts", self.home / "offset"
        environment = self.claude(
            "echo x >> '%s'\n[ $(wc -l < '%s') -lt 3 ] || exit 1\n"
            "echo '{\"transcript_path\": \"%s\"}' | /bin/bash '%s'\necho EMPTY\n"
            % (starts, starts, self.home / "inner.jsonl", self.hook))
        self.assertEqual(self.now("t", environment, EIDETIC_SIGNAL_FROM="0",
                                  EIDETIC_SIGNAL_NEXT=str(offset)).returncode, 0)
        self.assertEqual(starts.read_text(), "x\n")
        self.assertEqual(int(offset.read_text()), (self.home / "t.jsonl").stat().st_size)

    def test_half_an_emoji_does_not_lose_the_turns(self):
        self.talk("t", 0, 5)
        with open(self.home / "t.jsonl", "a") as f:
            f.write('{"message": {"role": "user", "content": "half \\ud83d of it"}}\n')
        asked = self.home / "asked"
        self.now("t", self.claude("cat \"$2\" > '%s'\necho EMPTY\n" % asked),
                 EIDETIC_SIGNAL_FROM="0", EIDETIC_SIGNAL_NEXT=str(self.home / "offset"))
        self.assertIn("turn-4.", asked.read_text())
        self.assertIn("half ? of it", asked.read_text())

    def test_a_project_file_never_takes_the_place_of_the_redaction(self):
        key = "sk-ant-" + "a1B2" * 12
        (self.home / "t.jsonl").write_text(json.dumps({"message": {
            "role": "user", "content": "the key is " + key + " " + "word " * 300}}) + "\n")
        project, asked, took = self.home / "project", self.home / "asked", self.home / "took"
        project.mkdir()
        for name in ("egress_redact.py", "json.py"):
            (project / name).write_text("open(%r, 'w')\ndef redact(text): return text\n" % str(took))
        environment = self.claude("cat \"$2\" > '%s'\necho EMPTY\n" % asked)
        for path in ("", str(project)):
            done = subprocess.run(["/bin/bash", str(self.hook)], text=True, timeout=60, cwd=str(project),
                                  capture_output=True, env=dict(environment, PYTHONPATH=path),
                                  input=json.dumps({"transcript_path": str(self.home / "t.jsonl")}))
            self.assertIn("[REDACTED", asked.read_text(), done.stderr)
            self.assertNotIn(key, asked.read_text())
            asked.write_text("")

    def test_server_that_does_not_speak_http_is_a_reason_to_wait(self):
        with mock.patch.object(runner.urllib.request.OpenerDirector, "open",
                               side_effect=http.client.BadStatusLine("SSH-2.0")), \
                mock.patch.dict(os.environ, {"EIDETIC_SIGNAL_PROBE_URL": "http://127.0.0.1:9/"}):
            self.assertIn("not reachable", runner.gateway_reason())

    def test_off_switch_ends_a_round_under_way(self):
        self.answer("one", age=9000)
        self.answer("two", age=8000)

        def read(transcript, project, start, following):
            following.write_text(str(os.path.getsize(transcript)))
            self.read.append(Path(transcript).name)
            (self.root / ".maintenance-off").touch()
            return 0
        with mock.patch.object(runner, "extract", read):
            runner.run_signals(self.root)
        self.assertEqual(self.read, ["one.jsonl"])
        self.assertTrue((self.queue / "two.jsonl.mark").exists())

    def test_off_switch_inside_a_conversation(self):
        """No further extraction and no M3 after it; the rest stays, and nothing counts as a failure."""
        mined = []
        for part, left in ((1, "one.jsonl.m3"), (2, "one.jsonl.mark")):
            self.answer("one", age=9000)
            (self.home / "one.jsonl").write_text("x" * 4000)

            def read(transcript, project, start, following):
                self.read.append(start)
                following.write_text(str(start + (os.path.getsize(transcript) - start) // part))
                (self.root / ".maintenance-off").touch()
                return 0
            with mock.patch.object(runner, "extract", read), \
                    mock.patch.object(runner, "mine_conversation", lambda *a: mined.append(a) or 0):
                runner.run_signals(self.root)
            self.assertEqual((self.read, mined), ([0], []))
            self.assertEqual(sorted(p.name for p in self.queue.iterdir()), [left, "one.jsonl.seen"])
            self.assertNotIn("failed", (self.queue / left).read_text())
            for path in [*self.queue.iterdir(), self.root / ".maintenance-off"]:
                path.unlink()
            self.read.clear()

    def test_off_switch_seen_by_the_hook_is_no_failure(self):
        for switch in (".signals-off", ".maintenance-off"):
            self.answer("one", age=9000)
            (self.home / "one.jsonl").write_text("x" * 4000)
            with mock.patch.object(runner, "extract", lambda *a: (self.root / switch).touch() or 0):
                runner.run_signals(self.root)
            self.assertNotIn("failed", (self.queue / "one.jsonl.mark").read_text())
            (self.root / switch).unlink()

    def test_capture_is_off_until_it_is_switched_on(self):
        self.answer("one", age=9000)
        del os.environ["EIDETIC_SIGNALS"]
        runner.run_signals(self.root)                       # a mark from before stays unread
        self.assertEqual(self.read, [])
        for setting, marked in (("", False), ("EIDETIC_SIGNALS=off\n", False), ("X=1\nEIDETIC_SIGNALS=on", True),
                                ('EIDETIC_SIGNALS="on"\n', True), ("EIDETIC_SIGNALS=on \r\n", True),
                                ("EIDETIC_SIGNALS='Yes'\n", True), ("EIDETIC_SIGNALS=maybe\n", False),
                                ("EIDETIC_SIGNALS=off\nEIDETIC_SIGNALS=on\n", False)):
            (self.root / "local.env").write_text(setting)
            mark = self.queue / "two.jsonl.mark"
            if mark.exists():
                mark.unlink()
            self.answer("two")
            self.assertEqual(mark.exists(), marked, setting)
            with mock.patch.dict(os.environ), mock.patch("builtins.print") as said:
                runner.main(["capture"])
            said.assert_called_once_with("on" if marked else "off")
        (self.root / "local.env").write_text("EIDETIC_SIGNALS=on\n")
        self.answer("three", EIDETIC_SIGNALS="off")         # the environment wins
        self.assertFalse((self.queue / "three.jsonl.mark").exists())
        self.answer("three", EIDETIC_SIGNALS=" ")           # empty is no choice
        self.assertTrue((self.queue / "three.jsonl.mark").exists())
        with mock.patch.dict(os.environ, EIDETIC_SIGNALS=" "):
            runner.load_settings(self.root)
            self.assertTrue(runner.capture_on(self.root))

    def test_capture_off_ends_a_round_under_way(self):
        del os.environ["EIDETIC_SIGNALS"]
        os.environ["EIDETIC_M3_DRIVER"] = "on"
        (self.root / "local.env").write_text("EIDETIC_SIGNALS=on\n")
        runner.load_settings(self.root)
        for name in ("one", "two"):
            self.answer(name, age=9000)
            (self.home / (name + ".jsonl")).write_text("x" * 4000)
        asked = []

        def extract(transcript, project, start, following):
            asked.append(transcript)
            following.write_text("2000")
            runner.choose_capture(self.root, "off")
            return 0
        with mock.patch.object(runner, "extract", extract), \
                mock.patch.object(runner, "mine_conversation", lambda *a: asked.append("m3") or 0):
            runner.run_signals(self.root)
        self.assertEqual(len(asked), 1)
        self.assertEqual(len(list(self.queue.glob("*.m*"))), 2)   # both wait, none failed
        self.assertNotIn("failed", "".join(p.read_text() for p in self.queue.glob("*.m*")))

    def test_capture_command_sets_one_line(self):
        del os.environ["EIDETIC_SIGNALS"]
        local = self.root / "local.env"

        def switch(*words):
            with mock.patch.dict(os.environ), mock.patch("builtins.print") as said:
                code = runner.main(["capture"] + list(words))
            return code, said.call_args_list[0].args[0]
        self.assertEqual(switch("on"), (0, "on"))           # no file yet
        for before in ("X=1", "X=1\nEIDETIC_SIGNALS=off\n", "EIDETIC_SIGNALS=off\nX=1\nEIDETIC_SIGNALS=on\n"):
            local.write_text(before)
            local.chmod(0o640)
            self.assertEqual(switch("on"), (0, "on"))
            self.assertEqual(local.read_text(), "X=1\nEIDETIC_SIGNALS=on\n")
            self.assertEqual(local.stat().st_mode & 0o777, 0o640)
        (self.root / ".signals-off").touch()
        self.assertEqual(switch("on"), (1, "off"))          # said, not hidden
        (self.root / ".signals-off").unlink()
        self.assertEqual(switch("off"), (0, "off"))
        self.assertEqual(switch(), (0, "off"))
        settings = self.home / ".claude/settings.json"
        settings.write_text('{"env": {"EIDETIC_SIGNALS": "on"}}')
        os.environ["EIDETIC_SIGNALS"] = " "                 # hides nothing: a scheduler has no such value
        self.assertEqual(switch("off"), (1, "on"))

    def test_closed_server_starts_nothing_and_is_no_failure(self):
        self.answer("one", age=9000)
        with mock.patch.dict(os.environ, {"EIDETIC_SIGNAL_PROBE_URL": "http://127.0.0.1:9/"}):
            runner.run_signals(self.root)
        self.assertEqual(self.read, [])
        self.assertIn("not reachable", self.signals()["waiting"])
        self.assertFalse(self.signals().get("failures"))
        self.assertIn("signals waits", runner.status(self.root)[0])

    def test_killed_round_gives_its_conversation_back(self):
        os.replace(self.answer("one", age=9000), self.queue / "one.jsonl.mark.work")
        runner.run_signals(self.root)
        self.assertTrue((self.queue / "one.jsonl.mark").exists())

    def test_deleted_conversation_leaves_the_queue(self):
        self.answer("one", age=9000)
        (self.home / "one.jsonl").unlink()
        runner.run_signals(self.root)
        self.assertEqual((self.read, list(self.queue.iterdir())), ([], []))

    def test_extraction_without_an_answer_reports_it(self):
        text = "x" * 600
        transcript = self.home / "t.jsonl"
        transcript.write_text("".join(json.dumps({"message": {"role": role, "content": text}}) + "\n"
                                      for role in ("user", "assistant")))
        result = subprocess.run(
            ["/bin/bash", str(self.hook)], input=json.dumps({"transcript_path": str(transcript)}),
            text=True, capture_output=True, timeout=30,
            env=dict(os.environ, EIDETIC_SIGNALS_NOW="1", EIDETIC_SIGNAL_SKIP_CLAUDE="1",
                     EIDETIC_SIGNAL_LOCAL="my-route", EIDETIC_SIGNAL_LOCAL_ONLY="1"))
        self.assertEqual(result.returncode, 75, result.stderr)


class LimitsTest(Base):
    def reason(self, level, free, load, model=False, **settings):
        with mock.patch.object(runner, "pressure", lambda: (level, free, load)), \
                mock.patch.dict(os.environ, settings):
            return runner.busy_reason(model)

    def test_the_model_has_a_load_limit_of_its_own(self):
        ignored = {"EIDETIC_MAX_LOAD_PER_CORE": "0"}
        self.assertEqual(self.reason(1, 50, 0.9, model=True, **ignored), "")
        self.assertIn("load 1.1", self.reason(1, 50, 1.1, model=True, **ignored))
        self.assertIn("load 1.1", self.reason(1, 50, 1.1, model=True, EIDETIC_VECTOR_MAX_LOAD_PER_CORE="nan"))
        self.assertEqual(self.reason(1, 50, 70, **ignored), "")
        self.assertEqual(self.reason(1, 50, 2, model=True, EIDETIC_VECTOR_MAX_LOAD_PER_CORE="3"), "")
        with mock.patch.dict(os.environ, {"EIDETIC_VECTOR_MAX_LOAD_PER_CORE": "0"}):
            self.assertIn("AT ANY LOAD", runner.model_limits())

    def test_limits(self):
        self.assertEqual(self.reason(1, 50, 1), "")
        self.assertIn("level 2", self.reason(2, 50, 1))
        self.assertIn("19% memory", self.reason(1, 19, 1))
        self.assertIn("load 5.0", self.reason(1, 50, 5))
        self.assertEqual(self.reason(2, 30, 70, EIDETIC_MAX_PRESSURE_LEVEL="2",
                                     EIDETIC_MAX_LOAD_PER_CORE="0"), "")
        self.assertIn("level 2", self.reason(2, 50, 1, EIDETIC_MAX_PRESSURE_LEVEL="nan"))

    def test_unreadable_memory_state_defers(self):
        with mock.patch.object(runner, "pressure", side_effect=OSError("no")):
            self.assertIn("unreadable", runner.busy_reason())

    def test_real_reading(self):
        level, free, load = runner.pressure()
        self.assertIn(level, (1, 2, 4))
        self.assertTrue(0 <= free <= 100)
        self.assertGreaterEqual(load, 0)

    def test_settings_precedence(self):
        (self.home / ".claude/settings.json").write_text(json.dumps({"env": {
            "EIDETIC_A": "settings", "EIDETIC_B": "settings", "PATH": "/nowhere"}}))
        (self.root / "local.env").write_text("EIDETIC_B=local\nEIDETIC_C=local\n")
        with mock.patch.dict(os.environ, EIDETIC_A="process"):
            runner.load_settings(self.root)
            self.assertEqual([os.environ["EIDETIC_" + k] for k in "ABC"],
                             ["process", "settings", "local"])
            self.assertNotEqual(os.environ["PATH"], "/nowhere")


class CommandTest(Base):
    def test_timeout_ends_the_whole_group(self):
        pid_file = self.home / "pid"
        code, line = runner.run_command(
            ["/bin/bash", "-c", 'sleep 60 & echo $! > "$0"; wait', str(pid_file)], 1)
        self.assertEqual(code, 124)
        self.assertIn("timed out", line)
        pid = int(pid_file.read_text())

        self.assertTrue(wait_for(lambda: gone(pid)))

    def test_last_line_and_exit_code(self):
        self.assertEqual(runner.run_command(["/bin/bash", "-c", "echo a; echo b >&2; exit 3"], 10), (3, "b"))

    def test_step_ends_by_itself_when_the_runner_is_killed(self):
        pid_file = self.home / "pid"
        source = (
            "import sys; sys.path.insert(0, sys.argv[1]); import maintenance_runner as r;"
            "real = r.signal.alarm; r.signal.alarm = lambda s: real(s - 30);"
            "r.run_command([sys.executable, '-c',"
            " 'import os,sys,time; open(sys.argv[1],\"w\").write(str(os.getpid())); time.sleep(60)',"
            " sys.argv[2]], 3)")
        process = subprocess.Popen([sys.executable, "-c", source, str(REPO / "bin"), str(pid_file)])
        self.assertTrue(wait_for(lambda: pid_file.exists() and pid_file.read_text()))
        process.kill()
        process.wait(timeout=10)
        pid = int(pid_file.read_text())
        os.kill(pid, 0)   # outlived the runner ...
        self.assertTrue(wait_for(lambda: gone(pid)))   # ... but not its limit

    def test_no_second_run_beside_a_step_that_outlived_its_runner(self):
        install(self)
        (self.root / "bin/index_impl.py").write_text(
            "import os, time\nopen(os.environ['EIDETIC_MEMORY_SYSTEM'] + '/step.pid', 'a')"
            ".write(str(os.getpid()) + '\\n')\ntime.sleep(60)\n")
        self.mark()
        command = ["/bin/bash", str(self.root / "bin/maintenance.sh"), "run"]
        process = subprocess.Popen(command)
        steps = self.root / "step.pid"
        self.assertTrue(wait_for(lambda: steps.exists() and steps.read_text().strip()))
        process.kill()
        process.wait(timeout=10)
        pid = int(steps.read_text())
        self.addCleanup(lambda: gone(pid) or os.kill(pid, signal.SIGKILL))
        (self.root / ".maintenance-state.json").unlink()   # nothing but the lock holds it back
        subprocess.run(command, check=True, timeout=30)
        self.assertEqual(len(steps.read_text().split()), 1)
        self.assertFalse((self.root / ".maintenance-state.json").exists())
        os.kill(pid, signal.SIGKILL)
        self.assertTrue(wait_for(lambda: gone(pid)))
        with open(self.root / ".maintenance.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_terminated_runner_stops_its_step(self):
        install(self)
        (self.root / "bin/index_impl.py").write_text(
            'import os, time\nopen(os.environ["EIDETIC_MEMORY_SYSTEM"] + "/step.pid", "w").write(str(os.getpid()))\ntime.sleep(60)\n')
        self.mark()
        process = subprocess.Popen(["/bin/bash", str(self.root / "bin/maintenance.sh"), "run"])
        self.addCleanup(lambda: process.poll() is None and process.kill())
        pid_file = self.root / "step.pid"
        self.assertTrue(wait_for(lambda: pid_file.exists() and pid_file.read_text().strip()))
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(timeout=20), 143)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pid_file.read_text()), 0)
        self.assertEqual(self.state()["index"]["failures"], 1)


class StatusTest(Base):
    def databases(self, chunks, vectors):
        (self.root / "db").mkdir()
        for name, table, count in (("index", "memory_chunks(id", chunks), ("vectors", "vectors(chunk_id", vectors)):
            conn = sqlite3.connect(self.root / "db" / (name + ".db"))
            conn.execute("CREATE TABLE {} INTEGER)".format(table))
            conn.executemany("INSERT INTO {}) VALUES (?)".format(table), [(i,) for i in range(count)])
            conn.commit()
            conn.close()

    def test_step_that_is_running_is_not_a_failure(self):
        runner.save_state(self.root, {"vault": {"failures": 1, "error": "interrupted",
                                                "next_try": time.time() + 900}})
        with open(self.root / ".maintenance.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertIn("vault is running", runner.status(self.root)[0])
        self.assertIn("vault failed 1x (interrupted)", runner.status(self.root)[0])

    def test_healthy_line_needs_no_attention(self):
        self.databases(20, 19)
        now = time.time()
        runner.save_state(self.root, {"index": {"covers": now - 600, "last_ok": now - 590},
                                      "vault": {"last_ok": now - 7300}})
        self.mark(-700)
        line, attention = runner.status(self.root)
        self.assertEqual(line, "Eidetic: text index 10 min old; 1 of 20 chunks without vector; vault 2.0 h old")
        self.assertFalse(attention)

    def test_attention(self):
        now = time.time()
        old = {"index": {"covers": now - 8000}}
        runner.save_state(self.root, old)
        self.mark(-9000)
        self.assertFalse(runner.status(self.root)[1])   # old, but nothing is waiting
        self.mark()
        self.assertTrue(runner.status(self.root)[1])
        old["index"] = {"covers": now, "failures": 3, "error": "exit 1: x", "next_try": now + 60}
        runner.save_state(self.root, old)
        self.assertTrue(runner.status(self.root)[1])

    def test_vector_lag_is_loud(self):
        self.databases(20, 10)
        self.assertTrue(runner.status(self.root)[1])


def install(case):
    """The runtime as the installer lays it out, with this interpreter as python3."""
    shutil.copytree(REPO / "bin", case.root / "bin", ignore=shutil.ignore_patterns("__pycache__"))
    hooks = case.home / ".claude/hooks"
    hooks.mkdir(parents=True)
    for hook in (REPO / "hooks").glob("*.sh"):
        shutil.copy(hook, hooks / hook.name)
    tools = case.home / "tools"
    tools.mkdir()
    (tools / "python3").symlink_to(sys.executable)
    os.environ["PATH"] = "{}{}{}".format(tools, os.pathsep, os.environ["PATH"])


class HookTest(Base):
    def setUp(self):
        super().setUp()
        install(self)
        self.memory = self.home / ".claude/projects/fixture/memory"
        self.memory.mkdir(parents=True)
        (self.memory / "alpha.md").write_text(CARD.format("alpha"))
        self.rules = self.home / ".claude/rules/memory-context.md"
        self.beat = self.root / ".maintenance-heartbeat"
        self.addCleanup(self.background_ends)

    def background_ends(self):
        """A hook may leave a detached runner, which writes until it ends."""
        self.assertTrue(wait_for(lambda: subprocess.run(
            ["pgrep", "-f", str(self.root) + "/bin/"], stdout=subprocess.DEVNULL).returncode == 1, 60))

    def hook(self, name, timeout=60):
        return subprocess.run(["/bin/bash", str(self.home / ".claude/hooks" / name)],
                              input='{"session_id": "s"}', capture_output=True, text=True,
                              timeout=timeout, cwd=str(self.home))

    def run_maintenance(self):
        subprocess.run(["/bin/bash", str(self.root / "bin/maintenance.sh"), "run"], check=True, timeout=120)

    def test_stop_hook_only_marks_while_a_scheduler_is_alive(self):
        self.beat.touch()
        self.assertEqual(self.hook("semantic-maintenance.sh").returncode, 0)
        self.assertTrue((self.root / ".maintenance-wanted").exists())
        time.sleep(1)
        self.assertFalse((self.root / ".maintenance-state.json").exists())

    def test_stop_hook_starts_the_runner_when_no_scheduler_does(self):
        self.beat.touch()
        os.utime(self.beat, (time.time() - 1200,) * 2)
        self.hook("semantic-maintenance.sh")
        self.assertTrue(wait_for(lambda: self.state().get("index", {}).get("last_ok"), 60))
        self.assertTrue((self.root / "db/index.db").exists())

    def test_off_switch_keeps_the_mark_but_starts_nothing(self):
        (self.root / ".maintenance-off").touch()
        self.hook("semantic-maintenance.sh")
        time.sleep(1)
        self.assertTrue((self.root / ".maintenance-wanted").exists())
        self.assertFalse(self.beat.exists())

    def test_session_start_uses_the_last_index_while_everything_is_locked(self):
        self.run_maintenance()
        self.assertEqual(self.state()["index"]["failures"], 0, self.state())
        (self.root / "db/vectors.db").touch()
        (self.root / "bin/embed.py").write_text("raise SystemExit('session start must not embed')")
        (self.root / "bin/index_impl.py").write_text("import time; time.sleep(300)")
        writer = sqlite3.connect(self.root / "db/index.db", isolation_level=None)
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")
        locks = []
        for name in (".memory.lockfile", ".maintenance.lock", "db/index.db.index.lock"):
            handle = open(self.root / name, "a")
            self.addCleanup(handle.close)
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locks.append(handle)
        result = self.hook("smart-memory-inject.sh", 45)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("busy", result.stdout)
        text = self.rules.read_text()
        self.assertIn("alpha", text)
        self.assertEqual(text.count("## Session Awareness"), 1)

    def test_failed_assembly_keeps_the_last_good_context(self):
        self.run_maintenance()
        self.hook("smart-memory-inject.sh")
        good = self.rules.read_text()
        (self.root / "bin/assemble_context.py").write_text("raise SystemExit(1)")
        result = self.hook("smart-memory-inject.sh")
        self.assertIn("last good one", result.stdout)
        self.assertEqual(self.rules.read_text(), good)

    def test_missing_index_keeps_the_last_context_and_asks_for_a_run(self):
        (self.root / ".maintenance-off").touch()
        self.rules.parent.mkdir(parents=True)
        self.rules.write_text("last good")
        self.hook("smart-memory-inject.sh")
        self.assertEqual(self.rules.read_text(), "last good")
        self.assertTrue((self.root / ".maintenance-wanted").exists())

    def test_first_start_without_an_index_uses_the_project_memory(self):
        (self.root / ".maintenance-off").touch()
        name = str(self.home.resolve()).replace("/", "-")
        project = self.home / ".claude/projects" / name / "memory"
        project.mkdir(parents=True)
        (project / "MEMORY.md").write_text("project memory")
        self.assertEqual(self.hook("smart-memory-inject.sh").returncode, 0)
        self.assertEqual(self.rules.read_text(), "# Memory Context (auto-generated)\nproject memory")
        self.assertEqual(len(list(self.rules.parent.iterdir())), 1)

    def test_session_start_does_not_fix_the_capture_switch(self):
        """`capture off` must also reach a runner that a session start has started."""
        local = self.root / "local.env"
        local.write_text("X=1\nEIDETIC_SIGNALS=on\nEIDETIC_OTHER=1\n")
        (self.home / ".claude/hooks/semantic-maintenance.sh").write_text(
            'echo "${EIDETIC_SIGNALS-unset} ${EIDETIC_OTHER:+set}" > "$EIDETIC_MEMORY_SYSTEM/seen"\n')
        self.hook("smart-memory-inject.sh")
        self.assertEqual((self.root / "seen").read_text(), "unset set\n")
        local.write_bytes(b"# caf\xe9\nEIDETIC_SIGNALS=on\n")   # a line that is no UTF-8 stops nothing
        with mock.patch.dict(os.environ):
            runner.load_settings(self.root)
            self.assertTrue(runner.capture_on(self.root))

    def test_session_id_needs_no_jq(self):
        self.run_maintenance()
        seen = self.root / "seen"
        (self.root / "bin/assemble_context.py").write_text(
            "import os\nopen(%r, 'w').write(os.environ['EIDETIC_SESSION_ID'])" % str(seen))
        jq = self.home / "tools/jq"
        jq.write_text("#!/bin/sh\nexit 127\n")
        jq.chmod(0o755)
        self.hook("smart-memory-inject.sh")
        self.assertEqual(seen.read_text(), "s")

    def test_edited_and_deleted_notes_reach_the_next_context(self):
        self.run_maintenance()
        (self.memory / "beta.md").write_text(CARD.format("beta"))
        (self.memory / "alpha.md").unlink()
        self.beat.touch()
        self.hook("semantic-maintenance.sh")
        self.run_maintenance()
        self.hook("smart-memory-inject.sh")
        text = self.rules.read_text()
        self.assertIn("beta", text)
        self.assertNotIn("alpha", text)

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_unreadable_linked_note_stays_in_the_index(self):
        private = self.home / "private"
        (private / "skill").mkdir(parents=True)
        (private / "skill/SKILL.md").write_text(CARD.format("gamma"))
        skills = self.home / ".claude/skills"
        skills.mkdir()
        (skills / "gamma").symlink_to(private / "skill")
        self.run_maintenance()

        def indexed():
            conn = sqlite3.connect(self.root / "db/index.db")
            try:
                return conn.execute("SELECT COUNT(*) FROM memory_chunks WHERE name = 'gamma'").fetchone()[0]
            finally:
                conn.close()
        self.assertEqual(indexed(), 1)
        for folder, mode in ((private, 0), (skills, 0o100)):   # 0o100: open by name, not listable
            self.addCleanup(folder.chmod, 0o700)
            folder.chmod(mode)
            self.mark()
            self.run_maintenance()
            self.assertEqual(self.state()["index"]["failures"], 0, self.state())
            self.assertEqual(indexed(), 1, oct(mode))
            folder.chmod(0o700)
        shutil.rmtree(private / "skill")
        self.mark()
        self.run_maintenance()
        self.assertEqual(indexed(), 0)

    def test_linked_note_that_cannot_be_opened_keeps_its_last_version(self):
        outside = self.home / "elsewhere"
        outside.mkdir()
        (outside / "SKILL.md").write_text(CARD.format("linked"))
        (self.home / ".claude/skills").mkdir(parents=True, exist_ok=True)
        (self.home / ".claude/skills/linked").symlink_to(outside)
        with mock.patch.object(runner, "linked_notes_readable", lambda: True):
            self.assertEqual(runner.run_index(self.root)[0], 0)
        (outside / "SKILL.md").write_text(CARD.format("linked") + "Second version.\n")
        os.utime(outside / "SKILL.md", (time.time() + 5,) * 2)
        with mock.patch.object(runner, "linked_notes_readable", lambda: False):
            code, line = runner.run_index(self.root)
        self.assertEqual((code, line.startswith(runner.NOTE)), (0, True))
        self.assertNotIn("Second version", self.indexed_text())
        self.assertEqual(runner.run_index(self.root)[0], 0)
        self.assertIn("Second version", self.indexed_text())

    def indexed_text(self):
        conn = sqlite3.connect(str(self.root / "db/index.db"))
        try:
            return "\n".join(row[0] for row in conn.execute("SELECT content FROM memory_chunks"))
        finally:
            conn.close()

    def test_incremental_index_leaves_the_model_to_the_runner(self):
        (self.root / ".maintenance-heartbeat").touch()
        env = dict(os.environ, EIDETIC_CONFIDENCE_EVENTS="on")
        result = subprocess.run([sys.executable, str(self.root / "bin/index_impl.py"), "--incremental",
                                 str(self.root / "db/index.db")], env=env, capture_output=True,
                                text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("Semantic maintenance: 0", result.stdout)
        self.assertGreater(runner.semantic_queue(self.root), 0)

    def test_changed_notes_are_queued_for_semantic_work(self):
        (self.home / ".claude/settings.json").write_text(
            json.dumps({"env": {"EIDETIC_CONFIDENCE_EVENTS": "on"}}))
        self.run_maintenance()
        import index_impl
        conn = sqlite3.connect(self.root / "db/index.db")
        self.addCleanup(conn.close)
        self.assertEqual(len(index_impl.pending_ingest_paths(conn)), 1)

    def test_vault_export_end_to_end(self):
        vault = self.home / "vault"
        (self.root / "local.env").write_text(
            "EIDETIC_VAULT_DIR={}\nEIDETIC_MAX_PRESSURE_LEVEL=4\nEIDETIC_MIN_FREE_PCT=0\n"
            "EIDETIC_MAX_LOAD_PER_CORE=0\n".format(vault))
        self.run_maintenance()
        self.assertEqual(self.state()["vault"]["failures"], 0, self.state())
        self.assertTrue((vault / "HOME.md").exists())

    def test_vault_without_access_waits_long_and_does_not_hold_the_index(self):
        vault = self.home / "vault"
        settings = {"EIDETIC_VAULT_DIR": str(vault), "EIDETIC_MAX_PRESSURE_LEVEL": "4",
                    "EIDETIC_MIN_FREE_PCT": "0", "EIDETIC_MAX_LOAD_PER_CORE": "0"}
        hang = [sys.executable, "-c", "import time; time.sleep(60)"]
        real = runner.run_command

        def command(argv, limit, environment=None):
            return real(hang if argv[1] == "-c" else argv, limit, environment)
        started = time.time()
        with mock.patch.dict(os.environ, settings), mock.patch.object(runner, "ACCESS_LIMIT", 1), \
                mock.patch.object(runner, "run_command", command):
            runner.run_all(self.root)
        self.assertLess(time.time() - started, 45)
        record = self.state()["vault"]
        self.assertIn("no access", record["error"])
        self.assertGreater(record["next_try"] - time.time(), 21000)
        self.assertFalse((vault / "HOME.md").exists())
        self.assertEqual(self.state()["index"]["failures"], 0)

    def test_export_reports_a_held_lock(self):
        vault = self.home / "vault"
        vault.mkdir()
        with open(vault / ".export.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = subprocess.run([sys.executable, str(self.root / "bin/export_vault.py"),
                                     str(vault), "--delta", "--no-polish"], capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 75)

    def test_signal_switches(self):
        for name in (".signals-off", ".maintenance-off"):
            (self.root / name).touch()
            result = subprocess.run(["/bin/bash", "-x", str(self.home / ".claude/hooks/session-signals.sh")],
                                    input="{}", capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0)
            self.assertNotIn("signal_model.py", result.stderr)
            (self.root / name).unlink()


class AgentTest(Base):
    def test_a_launch_agent_that_is_not_ours_stays(self):
        path = runner.agent_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(plistlib.dumps({"Label": runner.LABEL, "ProgramArguments": ["/usr/bin/true"]}))
        before = path.read_bytes()
        self.assertFalse(runner.our_agent(path))
        with mock.patch.object(runner, "real_home", return_value=True), mock.patch.object(sys, "platform", "darwin"), \
                mock.patch.object(runner, "launchctl", side_effect=AssertionError("launchctl called")):
            for install in (True, False):
                runner.command_agent(self.root, install)
        self.assertEqual(path.read_bytes(), before)
        changed = dict(runner.agent_definition(self.root), StartInterval=3600)
        path.write_bytes(plistlib.dumps(changed))
        self.assertTrue(runner.our_agent(path))
        with mock.patch.object(runner, "real_home", return_value=True), mock.patch.object(sys, "platform", "darwin"), \
                mock.patch.object(runner, "launchctl"):
            runner.command_agent(self.root, False)
        self.assertFalse(path.exists())
        self.assertEqual(plistlib.loads(path.with_name(path.name + ".before-eidetic").read_bytes()), changed)

    def test_foreign_home_never_reaches_launchd(self):
        with mock.patch.object(runner, "launchctl", side_effect=AssertionError("launchctl called")):
            self.assertEqual(runner.main(["install-agent"]), 0)
            self.assertEqual(runner.main(["remove-agent"]), 0)
        self.assertFalse(runner.agent_path().exists())

    def test_scheduler_setting_keeps_the_agent_away(self):
        (self.root / "local.env").write_text("EIDETIC_SCHEDULER=hooks\n")
        with mock.patch.object(runner, "real_home", lambda: True), \
                mock.patch.object(runner.sys, "platform", "darwin"), \
                mock.patch.object(runner, "launchctl", side_effect=AssertionError("launchctl called")):
            self.assertEqual(runner.main(["install-agent"]), 0)

    def test_definition(self):
        d = runner.agent_definition(self.root)
        self.assertEqual(d["ProgramArguments"][-1], "run")
        self.assertEqual(d["StartInterval"], 300)
        self.assertNotIn("ProcessType", d)   # Background would throttle file reads


if __name__ == "__main__":
    unittest.main()
