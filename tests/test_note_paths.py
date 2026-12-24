"""Notes named by EIDETIC_NOTE_PATHS: found by search line by line, never written, never at the start of a chat."""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "bin"))

import assemble_context  # noqa: E402
import compound  # noqa: E402
import curate  # noqa: E402
import drift_check  # noqa: E402
import evidence  # noqa: E402
import index_impl  # noqa: E402
import note_paths  # noqa: E402
import passive_stats  # noqa: E402

LIST = """# Decisions

One line per decision.
- 2026-03-02 14:05 +07 The amber gateway stays off until May. · from: robot 7
- 2026-03-02 14:05 +07 Second decision of the same minute, supersedes: nothing.
  - its detail
- 2026-03-01 Releases go out on Tuesday.
- an undated remark about the violet queue
"""


class NotesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.root = self.home / ".claude/memory-system"
        self.cards = self.home / ".claude/projects/p/memory"
        self.notes = self.home / "bot/memory"
        for d in (self.root / "db", self.cards, self.notes / "handoff-1"):
            d.mkdir(parents=True)
        (self.cards / "card.md").write_text("---\nname: card\ntype: project\n---\nA card about the teal pump.\n")
        (self.cards / "MEMORY.md").write_text("- an index, never read\n")
        self.list = self.home / "bot/MEMORY.md"
        self.list.write_text(LIST)
        (self.notes / "rule.md").write_text(
            "---\nname: rule\ntype: feedback\nsupersedes: card\nsource: agent-extracted\n---\nNever paint the fence. [[nowhere]]\n")
        (self.notes / "MEMORY.md").write_text("stays out of a folder\n")
        (self.notes / "handoff-1/state.md").write_text("work papers\n")
        clean = {k: v for k, v in os.environ.items() if not k.startswith("EIDETIC_")}
        dirs = [str(self.home / ".claude/projects/*/memory/")]
        for p in (mock.patch.dict(os.environ, dict(clean, HOME=str(self.home), EIDETIC_MEMORY_SYSTEM=str(self.root),
                                                   EIDETIC_CONFIDENCE_EVENTS="1"), clear=True),
                  mock.patch.object(index_impl, "SCAN_DIRS", dirs)):
            p.start()
            self.addCleanup(p.stop)
        self.setting("{}:{}".format(self.list, self.notes), " · from: robot")
        self.db = str(self.root / "db/index.db")
        self.before = self.digest()

    def setting(self, paths, cut=""):
        (self.root / "local.env").write_text('EIDETIC_NOTE_PATHS="{}"\nEIDETIC_NOTE_CUT="{}"\n'.format(paths, cut))

    def digest(self):
        return {str(p): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
                for p in sorted((self.home / "bot").rglob("*")) if p.is_file()}

    def index(self, full=False):
        conn = index_impl.init_db(self.db)
        files = index_impl.collect_files(str(self.root))
        if full:
            index_impl.run_full(conn, files)
        else:
            index_impl.run_incremental(conn, files, defer_semantics=True)
            conn.close()
        conn = sqlite3.connect(self.db)
        self.addCleanup(conn.close)
        return conn

    def rows(self, conn, path):
        return conn.execute("SELECT section_heading, content, last_verified FROM memory_chunks WHERE path = ? ORDER BY id",
                            (str(path),)).fetchall()

    def test_one_piece_per_decision(self):
        for full in (False, True):
            rows = self.rows(self.index(full), self.list)
            self.assertEqual([r[0] for r in rows], ["MEMORY", "2026-03-02 14:05", "2026-03-02 14:05 (2)", "2026-03-01",
                                                    "an undated remark about the violet queue"])
            self.assertTrue(rows[1][1].endswith("until May."))
            self.assertIn("its detail", rows[2][1])
            self.assertEqual([r[2] for r in rows], ["", "2026-03-02", "2026-03-02", "2026-03-01", ""])

    def test_folder_is_not_recursive_and_keeps_the_usual_exceptions(self):
        paths = {r[0] for r in self.index().execute("SELECT DISTINCT path FROM memory_chunks")}
        self.assertEqual(paths, {str(self.cards / "card.md"), str(self.list), str(self.notes / "rule.md")})

    def test_a_line_taken_out_leaves_the_index(self):
        self.index().close()
        self.list.write_text("\n".join(ln for ln in LIST.split("\n") if "amber" not in ln))
        self.assertFalse([r for r in self.rows(self.index(), self.list) if "amber" in r[1]])

    def test_a_changed_setting_counts_without_a_changed_file(self):
        self.index().close()
        self.setting("{}:{}".format(self.list, self.notes))
        self.assertIn("robot 7", self.rows(self.index(), self.list)[1][1])
        self.setting("")
        self.assertEqual(self.rows(self.index(), self.list), [])

    def test_nothing_writes_into_the_notes(self):
        conn = self.index()
        rule = str(self.notes / "rule.md")
        self.assertFalse(evidence.append_event(rule, "confirmed"))
        self.assertFalse(compound.is_compound_candidate(rule))
        self.assertEqual(curate._set_status_archived(rule), "skip")
        self.assertEqual(index_impl.pending_ingest_paths(conn), [str(self.cards / "card.md")])
        self.assertTrue(evidence.append_event(str(self.cards / "card.md"), "confirmed"))   # a card still is one
        self.assertEqual(self.digest(), self.before)

    def test_equal_headings_lose_no_text(self):
        (self.cards / "Ideas.md").write_text("on top\n## Ideas\nbelow\n## Last\nthe end\n")
        self.list.write_text("- foo\n- foo\n- foo (2)\n- end\n")
        for full in (False, True):
            conn = self.index(full)
            self.assertEqual([r[1] for r in self.rows(conn, self.cards / "Ideas.md")], ["on top", "below", "the end"])
            self.assertEqual([r[0] for r in self.rows(conn, self.list)], ["foo", "foo (3)", "foo (2)", "end"])

    def test_an_error_keeps_the_old_rows(self):
        self.index().close()
        self.list.write_text(LIST + "- 2026-03-05 new\n")
        with mock.patch.object(note_paths, "items", side_effect=ValueError):
            self.assertEqual(len(self.rows(self.index(), self.list)), 5)
        self.assertEqual(len(self.rows(self.index(), self.list)), 6)

    def test_a_broken_insert_keeps_the_old_rows_and_commits_nothing(self):
        self.index().close()
        self.list.write_text("- foo\n- foo\n- foo\n")
        with mock.patch.object(index_impl, "_free_headings", lambda headings: headings):
            self.assertEqual(len(self.rows(self.index(), self.list)), 5)
        conn = sqlite3.connect(self.db)
        self.addCleanup(conn.close)
        index_impl.index_file(conn, str(self.cards / "card.md"), *index_impl.parse_frontmatter("changed text"))
        self.assertTrue(conn.in_transaction)             # the caller commits, with its queue
        conn.rollback()
        self.assertIn("teal", self.rows(conn, self.cards / "card.md")[0][1])

    def test_a_note_read_under_another_name_is_there_once(self):
        self.setting(self.notes)
        self.index().close()
        os.symlink(self.notes, self.home / "alias")
        self.setting("{}:{}".format(self.home / "alias", self.notes))
        for full in (False, True):
            conn = self.index(full)
            self.assertEqual([r[0] for r in conn.execute("SELECT path FROM memory_chunks WHERE content LIKE '%fence%'")],
                             [str(self.home / "alias/rule.md")])

    def test_a_full_run_keeps_events_and_queue_of_an_unreadable_card(self):
        card = self.cards / "card.md"
        self.assertTrue(evidence.append_event(str(card), "confirmed"))
        self.index().close()
        os.chmod(card, 0)
        self.addCleanup(os.chmod, card, 0o644)
        if os.access(card, os.R_OK):
            self.skipTest("root reads everything")
        conn = self.index(full=True)
        self.assertTrue(self.rows(conn, card))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM card_events").fetchone()[0], 1)
        self.assertEqual(index_impl.pending_ingest_paths(conn), [str(card)])

    def test_a_folder_that_hangs_stops_nothing_else(self):
        self.index().close()
        (self.cards / "card.md").write_text("The teal pump is new.\n")
        with mock.patch.dict(os.environ, {"EIDETIC_SKIP_LINKED": "1"}), \
                mock.patch.object(note_paths, "files", side_effect=AssertionError("touched")):
            conn = self.index()
        self.assertIn("new", self.rows(conn, self.cards / "card.md")[0][1])
        self.assertEqual((len(self.rows(conn, self.list)), len(self.rows(conn, self.notes / "rule.md"))), (5, 1))
        self.setting("")
        with mock.patch.dict(os.environ, {"EIDETIC_SKIP_LINKED": "1"}):
            self.assertEqual(self.rows(self.index(), self.list), [])

    def test_a_change_while_the_file_is_read_is_not_missed(self):
        real = index_impl.parse_frontmatter

        def slow(text):
            if "Decisions" in text and "late" not in text:
                self.list.write_text(LIST + "- 2026-03-06 late\n")
            return real(text)
        with mock.patch.object(index_impl, "parse_frontmatter", slow):
            self.index().close()
        self.assertIn("late", self.rows(self.index(), self.list)[-1][1])

    def test_a_full_run_beside_an_open_reader_leaves_a_sound_index(self):
        conn = self.index()
        conn.execute("PRAGMA journal_mode=WAL")
        code = "import sqlite3,sys\nc=sqlite3.connect(sys.argv[1]);c.execute('select count(*) from memory_chunks').fetchone();print('open',flush=True);sys.stdin.read()"
        with subprocess.Popen([sys.executable, "-c", code, self.db], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as reader:
            reader.stdout.readline()
            (self.cards / "second.md").write_text("violet " * 3000)
            self.index().close()
            self.index(full=True).close()
            reader.stdin.close()
        for full in (False, True):
            conn = self.index(full)
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual([p.name for p in (self.root / "db").glob("*.tmp.db*")], [])

    def test_a_full_run_gives_up_beside_an_endless_writer(self):
        conn = self.index()
        before = conn.execute("SELECT path, content FROM memory_chunks ORDER BY id").fetchall()
        path = conn.execute("PRAGMA database_list").fetchone()[2]
        conn.close()
        writer = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")
        with mock.patch.object(index_impl, "COPY_WAIT_SECONDS", 0.2), self.assertRaises(index_impl.IndexLockBusy):
            self.index(full=True)
        writer.execute("ROLLBACK")
        self.assertEqual(writer.execute("SELECT path, content FROM memory_chunks ORDER BY id").fetchall(), before)
        self.assertEqual([n for n in os.listdir(os.path.dirname(path)) if ".tmp.db" in n], [])
        self.assertGreater(len(self.rows(self.index(full=True), self.list)), 0)

    def test_a_full_run_repairs_a_damaged_list_of_files(self):
        conn = self.index()
        path = conn.execute("PRAGMA database_list").fetchone()[2]
        page, size = [conn.execute(q).fetchone()[0] for q in
                      ("SELECT rootpage FROM sqlite_master WHERE name = 'index_meta'", "PRAGMA page_size")]
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
        with open(path, "r+b") as f:
            f.seek((page - 1) * size)
            f.write(b"\xa5" * size)
        conn = self.index(full=True)
        self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(len(self.rows(conn, self.list)), 5)

    def test_what_cannot_be_reached_stays_in_the_index(self):
        self.index().close()
        away = self.home / "bot-away"
        os.rename(self.home / "bot", away)
        for full in (False, True):
            self.assertEqual(len(self.rows(self.index(full), self.list)), 5)
        os.rename(away, self.home / "bot")
        os.chmod(self.notes, 0)
        self.addCleanup(os.chmod, self.notes, 0o755)
        if not os.access(self.notes, os.R_OK):         # root reads everything
            for full in (False, True):
                self.assertEqual(len(self.rows(self.index(full), self.notes / "rule.md")), 1)
        os.chmod(self.notes, 0o755)
        os.unlink(self.notes / "rule.md")              # really deleted
        for full in (False, True):
            self.assertEqual(self.rows(self.index(full), self.notes / "rule.md"), [])

    def test_a_changed_setting_waits_for_a_file_that_cannot_be_read(self):
        self.index().close()
        self.setting(self.list)
        os.chmod(self.list, 0)
        self.addCleanup(os.chmod, self.list, 0o644)
        self.index().close()
        os.chmod(self.list, 0o644)
        self.assertIn("robot 7", self.rows(self.index(), self.list)[1][1])

    def test_unreadable_settings_allow_no_write_and_drop_nothing(self):
        self.index().close()
        env = self.root / "local.env"
        os.chmod(env, 0)
        self.addCleanup(os.chmod, env, 0o644)
        if os.access(env, os.R_OK):
            self.skipTest("root reads everything")
        self.assertFalse(evidence.append_event(str(self.notes / "rule.md"), "confirmed"))
        self.assertFalse(compound.is_compound_candidate(str(self.notes / "rule.md")))
        with self.assertRaises(OSError):
            index_impl.collect_files(str(self.root))
        self.assertEqual(self.digest(), self.before)

    def test_a_card_that_is_a_link_to_a_note_changes_no_note(self):
        os.symlink(self.notes / "rule.md", self.cards / "link.md")
        self.index().close()
        evidence.append_event(str(self.cards / "link.md"), "confirmed")
        self.assertEqual(self.digest(), self.before)

    def test_doctor_hears_of_wrong_names(self):
        self.setting("notes:{}:{}/none:{}".format(self.list, self.home, self.notes))
        self.assertEqual(note_paths.wrong(), ["notes", "{}/none".format(self.home)])

    def test_notes_do_not_stand_before_a_card_that_takes_a_lesson(self):
        for i in range(5):
            (self.notes / ("pump%d.md" % i)).write_text("teal pump teal pump\n")
        rows = compound.search_fts5(self.index(), "teal pump", limit=3)
        self.assertEqual([r[0] for r in rows], [str(self.cards / "card.md")])

    def test_notes_change_no_card_and_no_start_of_a_chat(self):
        conn = self.index()
        self.assertEqual(conn.execute("SELECT status FROM memory_chunks WHERE name = 'card'").fetchone()[0], "current")
        self.assertEqual(assemble_context.fetch_feedback(conn, 9999)[0], "")
        self.assertNotIn("fence", assemble_context.fetch_recent(conn, 9999)[0])
        self.assertIn("teal", assemble_context.fetch_recent(conn, 9999)[0])
        self.assertEqual(drift_check.check_wikilink_drift(conn, {"card"}), [])
        conn.execute("UPDATE memory_chunks SET mtime = 1, last_verified = ''")
        self.assertEqual({f[0] for f in drift_check.check_age_drift(conn)}, {str(self.cards / "card.md")})

    def test_own_folder_named_in_the_setting_stays_cards(self):
        self.setting("{}:{}".format(self.cards, self.cards / "MEMORY.md"))
        sources = dict(self.index().execute("SELECT path, source FROM memory_chunks").fetchall())
        self.assertEqual(sources, {str(self.cards / "card.md"): "user-explicit",
                                   str(self.cards / "MEMORY.md"): note_paths.SOURCE})
        self.assertTrue(compound.is_compound_candidate(str(self.cards / "card.md")))

    def test_what_is_a_list(self):
        self.assertIsNone(note_paths.items("text\n- a b\n- c d\n"))
        self.assertEqual([i[2] for i in note_paths.items("- 2026-01-02 a\n- 2026-01-03 b\n")], ["2026-01-02", "2026-01-03"])
        self.assertIsNone(note_paths.items("# T\n- one\n- two\n- three\n## Part\n- four\n"))
        self.assertIsNone(note_paths.items("p\nq\nr\ns\n- one\n- two\n- three\n"))
        self.assertEqual(len(note_paths.items("- one\n- two\n\n- three\n")), 3)

    def test_long_decision_is_split_not_cut(self):
        words = " ".join("word%d" % i for i in range(3000))
        self.list.write_text("- 2026-03-02 " + words + "\n- b b\n- c c\n")
        text = " ".join(r[1] for r in self.rows(self.index(), self.list))
        self.assertTrue(all("word%d" % i in text for i in range(3000)))


class ChatEndTest(unittest.TestCase):
    def test_the_log_is_read_from_the_end(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "log")
            with open(path, "w") as f:
                for i in range(500):
                    f.write(json.dumps({"session_id": "s%d" % i, "project": "p%d" % (i % 3), "é": "ж" * 40}, ensure_ascii=False) + "\n")
                f.write('{"torn')
            want = ["s%d" % i for i in range(499, -1, -1)]
            for block in (7, 100, 1 << 20):
                self.assertEqual([r["session_id"] for r in passive_stats._rows_from_the_end(path, block)], want)
            with mock.patch.object(passive_stats, "INJECT_LOG", path):
                self.assertEqual(passive_stats.find_inject_row("s3", "p1")["session_id"], "s3")
                self.assertEqual(passive_stats.find_inject_row("gone", "p1")["session_id"], "s499")
                self.assertEqual(passive_stats.find_inject_row(None, "p0")["session_id"], "s498")
                self.assertEqual(passive_stats.find_inject_row(None, None)["session_id"], "s499")


if __name__ == "__main__":
    unittest.main()
