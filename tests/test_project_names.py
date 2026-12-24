"""A session gets the notes of its own project: names as Claude Code makes them, one project per repository."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "bin"))
import assemble_context as ac
import compound
import index_impl
import project_names


class ProjectNamesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="eidetic-names-")
        self.addCleanup(temp.cleanup)
        self.tmp = os.path.realpath(temp.name)
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("EIDETIC_", "GIT_"))}
        patch = mock.patch.dict(os.environ, dict(clean, HOME=self.tmp), clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.repo = self.folder("my.app_v2")
        self.git("init", "-q")
        self.git("-c", "user.name=t", "-c", "user.email=t@t.invalid", "commit", "-q", "--allow-empty", "-m", "x")
        self.tree = os.path.join(self.tmp, "trees", "line one")
        self.git("worktree", "add", "-q", self.tree, "-b", "side")
        self.sub = self.folder("my.app_v2", "src", "deep")
        self.main = project_names.folder_name(self.repo)

    def folder(self, *parts):
        path = os.path.join(self.tmp, *parts)
        os.makedirs(path, exist_ok=True)
        return path

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True)

    def memory(self, name):
        return self.folder(".claude", "projects", name, "memory")

    def test_names_as_claude_code_makes_them(self):
        self.assertEqual(project_names.folder_name("/Users/me/.tools/my app_v2.1/имя/"), "-Users-me--tools-my-app-v2-1----")
        for cwd in (self.repo, self.sub, self.tree):
            self.assertEqual(project_names.names(cwd)[0], self.main)
        self.assertTrue(self.main.endswith("-my-app-v2"))
        self.assertIn(project_names.folder_name(self.tree), project_names.names(self.tree))
        self.assertIn(self.repo.replace("/", "-"), project_names.names(self.tree))   # an earlier spelling
        plain = self.folder("no.repo")
        self.assertEqual(project_names.names(plain)[0], project_names.folder_name(plain))
        self.assertEqual(project_names.names("/no/such.dir")[0], "-no-such-dir")

    def test_where_new_notes_go(self):
        self.assertIsNone(project_names.memory_dir(self.tree))
        own = self.memory(project_names.folder_name(self.tree))
        self.assertEqual(compound.resolve_memory_dir(self.tree), own)
        shared = self.memory(self.main)
        for cwd in (self.repo, self.sub, self.tree):
            self.assertEqual(compound.resolve_memory_dir(cwd), shared)

    def test_submodule_is_a_project_of_its_own(self):
        self.git("-c", "protocol.file.allow=always", "-c", "user.name=t", "-c", "user.email=t@t.invalid",
                 "submodule", "add", "-q", self.repo, "part")
        part = os.path.join(self.repo, "part")
        self.assertEqual(project_names.names(part)[0], project_names.folder_name(part))
        self.assertNotIn(self.main, project_names.names(part))

    def test_session_start_reads_the_project_and_no_other(self):
        conn = index_impl.init_db(self.folder("db") + "/index.db")
        self.addCleanup(conn.close)
        tree_name = project_names.folder_name(self.tree)
        for project, kind in ((self.main, "project"), (tree_name, "project"), (self.main + "-two", "project"),
                              (self.main, "feedback"), (self.main + "-two", "feedback")):
            name = "{}-of-{}".format(kind, project[-9:])
            conn.execute("INSERT INTO memory_chunks (path, project, name, type, evidence, source, last_verified, card_kind,"
                         " status, section_heading, content, description, mtime) VALUES (?,?,?,?,'observed',"
                         "'user-explicit','','finding','current','','text','d',?)",
                         ("/m/{}/{}.md".format(project, kind), project, name, kind, int(time.time())))
        conn.commit()
        for cwd in (self.repo, self.sub, self.tree):
            own = project_names.names(cwd)
            text = ac.fetch_project(conn, cwd, 10 ** 6)[0]
            recent = ac.fetch_recent(conn, 10 ** 6, own)[0]
            self.assertIn("/{}/".format(self.main), text)
            self.assertNotIn(self.main + "-two", text)
            self.assertIn(self.main + "-two", recent)
            self.assertNotIn("/{}/".format(self.main), recent)
            self.assertEqual("/{}/".format(tree_name) in text, cwd == self.tree)
            rules = ac.fetch_feedback(conn, 10 ** 6, own)[0]
            self.assertLess(rules.index("feedback-of-" + self.main[-9:] + "*"),
                            rules.index("feedback-of-" + (self.main + "-two")[-9:] + "*"))   # own rules first

    def test_fresh_handoff_of_the_project_only(self):
        for project in (self.main + "-two", self.main):
            card = Path(self.memory(project), "handoff-x", "state.md")
            card.parent.mkdir()
            card.write_text("state of " + project)
            if project != self.main:
                self.assertEqual(ac.fetch_fresh_handoff(self.tree, project_names.names(self.tree)), ("", 0))
        self.assertIn("state of " + self.main, ac.fetch_fresh_handoff(self.tree, project_names.names(self.tree))[0])

    def test_memory_md_of_the_project_for_the_hook(self):
        def said(cwd):
            return subprocess.run([sys.executable, str(REPO / "bin/project_names.py"), "memory-md", cwd],
                                  capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(said(self.sub), "")
        card = Path(self.memory(self.main), "MEMORY.md")
        card.write_text("x")
        self.assertEqual([said(c) for c in (self.sub, self.tree)], [str(card)] * 2)


if __name__ == "__main__":
    unittest.main()
