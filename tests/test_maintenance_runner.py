"""One runner per machine: hooks only mark, failures wait, pressure defers."""

import fcntl
import json
import os
from pathlib import Path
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


class ScheduleTest(Base):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.results = {}

        def step(name):
            def run(*_):
                self.calls.append(name)
                return self.results.get(name, (0, ""))
            return run
        for name in ("index", "drift", "vault"):
            patch = mock.patch.object(runner, "run_" + name, step(name))
            patch.start()
            self.addCleanup(patch.stop)
        self.reason = ""
        patch = mock.patch.object(runner, "busy_reason", lambda: self.reason)
        patch.start()
        self.addCleanup(patch.stop)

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


class LimitsTest(Base):
    def reason(self, level, free, load, **settings):
        with mock.patch.object(runner, "pressure", lambda: (level, free, load)), \
                mock.patch.dict(os.environ, settings):
            return runner.busy_reason()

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
        self.assertEqual(self.rules.read_text(), "project memory")
        self.assertEqual(len(list(self.rules.parent.iterdir())), 1)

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
    def test_foreign_home_never_reaches_launchd(self):
        with mock.patch.object(runner, "launchctl", side_effect=AssertionError("launchctl called")):
            self.assertEqual(runner.main(["install-agent"]), 0)
            self.assertEqual(runner.main(["remove-agent"]), 0)
        self.assertFalse(runner.agent_path().exists())

    def test_definition(self):
        d = runner.agent_definition(self.root)
        self.assertEqual(d["ProgramArguments"][-1], "run")
        self.assertEqual(d["StartInterval"], 300)
        self.assertNotIn("ProcessType", d)   # Background would throttle file reads


if __name__ == "__main__":
    unittest.main()
