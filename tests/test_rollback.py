"""rollback.sh takes out our entries and scripts, and nothing of the user's."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "bin"))
from maintenance_hooks import SCRIPTS
from our_files import shipped

OWN = {"type": "command", "command": "~/bin/my-own.sh"}


class RollbackTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="rollback-"))
        self.addCleanup(shutil.rmtree, self.home)
        self.claude = self.home / ".claude"
        self.root = self.claude / "memory-system"
        shutil.copytree(REPO / "bin", self.root / "bin")
        (self.claude / "hooks").mkdir()
        (self.claude / "rules").mkdir()
        (self.claude / "rules" / "memory-context.md").write_text("# Memory Context (auto-generated)\ncontext")
        for name in SCRIPTS:
            shutil.copy(REPO / "hooks" / name, self.claude / "hooks" / name)
        self.settings = self.claude / "settings.json"

    def tool(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("EIDETIC_")}
        return subprocess.run([sys.executable, str(self.root / "bin/maintenance_hooks.py"), *args], text=True,
                              capture_output=True, env=dict(env, HOME=str(self.home)))

    def registered(self, settings, root=""):
        """The settings after install.sh or update.sh has registered our hooks."""
        before = self.settings.read_bytes() if self.settings.exists() else None
        self.settings.write_text(json.dumps(settings))
        done = self.tool("register", root)
        self.assertEqual(done.returncode, 0, done.stderr)
        result = json.loads(self.settings.read_text())
        self.settings.unlink() if before is None else self.settings.write_bytes(before)
        return result

    def rollback(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("EIDETIC_")}
        return subprocess.run(["bash", str(self.root / "bin" / "rollback.sh")], text=True, capture_output=True,
                              env=dict(env, HOME=str(self.home)))

    def scripts(self):
        return sorted(p.name for p in (self.claude / "hooks").iterdir())

    def test_after_a_second_install_only_the_users_settings_stay(self):
        user = {"model": "имя", "hooks": {"Stop": [{"hooks": [OWN]}]}}
        now = self.registered(json.loads(json.dumps(user)))
        self.settings.write_text(json.dumps(now))
        self.settings.chmod(0o600)
        # what a second install leaves behind: a copy that already holds our hooks
        Path(str(self.settings) + ".pre-memory-system").write_text(json.dumps(now))
        result = self.rollback()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(self.settings.read_text()), user)
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(Path(str(self.settings) + ".before-rollback").read_text()), now)
        self.assertEqual(self.scripts(), [])
        rules, heading = self.claude / "rules", "# Memory Context (auto-generated)\n"
        for text in ("B", "B"):
            (rules / "memory-context.md").write_text(heading + text)
            self.assertEqual(self.rollback().returncode, 0)
        self.assertEqual(sorted((p.name, p.read_text()) for p in rules.iterdir()), [
            ("memory-context.md.before-rollback", heading + "context"),
            ("memory-context.md.before-rollback-2", heading + "B")])

    def test_without_an_earlier_settings_file(self):
        self.settings.write_text(json.dumps(self.registered({})))
        self.assertEqual(self.rollback().returncode, 0)
        self.assertEqual(json.loads(self.settings.read_text()), {})
        self.assertEqual(self.scripts(), [])

    def test_changes_made_after_install_survive(self):
        Path(str(self.settings) + ".pre-memory-system").write_text('{"model": "old"}')
        self.settings.write_text(json.dumps(self.registered({"model": "new"}, "/opt/other/memory")))
        self.assertEqual(self.rollback().returncode, 0)
        self.assertEqual(json.loads(self.settings.read_text()), {"model": "new"})

    def test_unreadable_settings_change_nothing(self):
        self.settings.write_text("{broken")
        result = self.rollback()
        self.assertEqual(result.returncode, 1)
        self.assertIn("NOT DONE", result.stderr)
        self.assertEqual(self.settings.read_text(), "{broken")
        self.assertEqual(self.scripts(), sorted(SCRIPTS))

    def test_a_script_the_user_calls_himself_stays(self):
        own = {"hooks": {"Stop": [{"hooks": [
            {"type": "command", "command": "sleep 1; ~/.claude/hooks/session-signals.sh"}]}]}}
        self.settings.write_text(json.dumps(self.registered(json.loads(json.dumps(own)))))
        result = self.rollback()
        self.assertEqual(json.loads(self.settings.read_text()), own)
        self.assertEqual(self.scripts(), ["session-signals.sh"], result.stdout)

    def test_commands_of_the_user_are_never_touched(self):
        """Neither by install and update nor by the way back."""
        for command, script in (
                ("~/.claude/hooks/session-signals.sh && ~/bin/cleanup.sh", "session-signals.sh"),
                ("~/.claude/hooks/session-signals.sh\n~/bin/cleanup.sh", "session-signals.sh"),
                ("~/.claude/hooks/session-signals.sh & ~/bin/cleanup.sh", "session-signals.sh"),
                ("/bin/bash $HOME/.claude/hooks/semantic-maintenance.sh; ~/bin/cleanup.sh", "semantic-maintenance.sh"),
                ("cd ~/.claude/hooks && ./session-signals.sh", "session-signals.sh"),
                ("~/bin/session-signals-of-mine.sh", None)):
            self.setUp()
            own = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": command, "timeout": 7}]}]}}
            now = self.registered(json.loads(json.dumps(own)))
            commands = [h["command"] for e in now["hooks"]["Stop"] for h in e["hooks"]]
            self.assertIn(command, commands)
            if script:   # it runs once, not twice
                self.assertEqual(sum(script in c for c in commands), 1, commands)
            self.settings.write_text(json.dumps(now))
            result = self.rollback()
            self.assertEqual(json.loads(self.settings.read_text()), own, command)
            self.assertEqual(self.scripts(), [script] if script else [], result.stdout)

    def test_registering_twice_changes_nothing(self):
        once = self.registered({"hooks": {"Stop": [{"hooks": [OWN]}], "PostToolUse": [{"matcher": "X", "hooks": [OWN]}]}})
        self.assertEqual(self.registered(json.loads(json.dumps(once))), once)
        text = json.dumps(once)
        self.assertEqual([text.count(name) for name in SCRIPTS], [1, 1, 1, 3])

    def test_a_script_of_the_user_with_our_name_stops_the_installer(self):
        self.assertEqual(self.tool("check").returncode, 0)
        mine = self.claude / "hooks" / "session-signals.sh"
        mine.write_text("#!/bin/bash\necho mine\n")
        done = self.tool("check")
        self.assertEqual(done.returncode, 1)
        self.assertIn("session-signals.sh", done.stderr)
        mine.write_text("#!/bin/bash\n# companion of Eidetic, works with ~/.claude/memory-system\necho mine\n")
        self.assertEqual(self.tool("check").returncode, 1)
        mine.write_text("#!/bin/bash\necho mine\n")
        shutil.rmtree(self.root)
        env = {k: v for k, v in os.environ.items() if not k.startswith("EIDETIC_")}
        done = subprocess.run(["bash", str(REPO / "install.sh")], cwd=str(REPO), text=True, capture_output=True,
                              stdin=subprocess.DEVNULL, env=dict(env, HOME=str(self.home)))
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("Nothing was changed", done.stderr)
        self.assertEqual(mine.read_text(), "#!/bin/bash\necho mine\n")
        self.assertFalse(self.root.exists() or self.settings.exists())

    def test_what_an_earlier_version_replaced_is_named(self):
        self.settings.write_text("{}")
        hooks = self.claude / "hooks"
        (hooks / "session-signals.sh.bak").write_text("echo mine\n")
        shutil.copy(REPO / "hooks/lifecycle-signals.sh", hooks / "lifecycle-signals.sh.bak")
        done = self.rollback()
        self.assertEqual(done.returncode, 0)
        self.assertEqual(self.scripts(), ["lifecycle-signals.sh.bak", "session-signals.sh.bak"])
        self.assertIn("Kept ~/.claude/hooks/session-signals.sh.bak", done.stdout)
        self.assertNotIn("lifecycle-signals.sh.bak", done.stdout)

    def test_only_what_we_shipped_is_taken_out(self):
        """A script that merely mentions Eidetic, or one of ours that was edited, stays with its entry."""
        hooks = self.claude / "hooks"
        companion = "#!/bin/bash\n# companion of Eidetic, works with ~/.claude/memory-system\necho mine\n"
        edited = (REPO / "hooks/smart-memory-inject.sh").read_text() + "echo added\n"
        absolute = {"type": "command", "command": str(hooks / "session-signals.sh")}
        (hooks / "session-signals.sh").write_text(companion)
        (hooks / "smart-memory-inject.sh").write_text(edited)
        context = self.claude / "rules/memory-context.md"
        context.write_text("my own rules\n")
        for settings in ({}, {"hooks": {"Stop": [{"hooks": [absolute]}]}}):
            self.settings.write_text(json.dumps(settings))
            done = self.rollback()
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(json.loads(self.settings.read_text()), settings)
            self.assertEqual(self.scripts(), ["session-signals.sh", "smart-memory-inject.sh"])
            self.assertEqual((hooks / "session-signals.sh").read_text(), companion)
            self.assertEqual((hooks / "smart-memory-inject.sh").read_text(), edited)
            self.assertEqual(context.read_text(), "my own rules\n")
            for name in ("hooks/session-signals.sh", "hooks/smart-memory-inject.sh", "rules/memory-context.md"):
                self.assertIn("Kept ~/.claude/" + name, done.stdout)

    def test_every_shipped_file_is_on_the_list(self):
        for path in [REPO / "hooks" / name for name in SCRIPTS] + sorted((REPO / "skill").rglob("SKILL.md")):
            self.assertTrue(shipped(path.read_bytes()), "add `shasum -a 256 {}` to bin/our_files.py".format(path))

    def test_a_copy_of_what_install_writes_over(self):
        skill = self.claude / "skills/memory-recall/SKILL.md"
        base = self.claude / "skills/eidetic-base/SKILL.md"
        for path in (skill, base):
            path.parent.mkdir(parents=True)
        skill.write_text("my own skill")
        text = (REPO / "skill/eidetic-base/SKILL.md").read_text()
        base.write_text(text.replace("~/.claude/memory-system", "'/opt/my memory'"))   # as install.sh writes it
        context = self.claude / "rules/memory-context.md"
        context.write_text("my own rules")
        self.assertEqual(self.tool("keep", "/opt/my memory").returncode, 0)
        self.assertEqual(skill.with_name("SKILL.md.before-eidetic").read_text(), "my own skill")
        self.assertEqual(context.with_name("memory-context.md.before-eidetic").read_text(), "my own rules")
        self.assertEqual([p.name for p in base.parent.iterdir()], ["SKILL.md"])
        earlier = self.claude / "hooks/session-signals.sh.pre-update"   # what update.sh of 5.14 leaves of a user's script
        earlier.write_text("echo mine\n")
        shutil.copy(REPO / "hooks/lifecycle-signals.sh", self.claude / "hooks/lifecycle-signals.sh.pre-update")
        self.assertIn(earlier.name, self.tool("keep").stdout)
        self.assertEqual(earlier.with_name(earlier.name + ".before-eidetic").read_text(), "echo mine\n")
        self.assertFalse((self.claude / "hooks/lifecycle-signals.sh.pre-update.before-eidetic").exists())
        for text in ("later", "later", "my own skill"):
            skill.write_text(text)
            self.assertEqual(self.tool("keep").returncode, 0)
        self.assertEqual(sorted((p.name, p.read_text()) for p in skill.parent.iterdir()), [
            ("SKILL.md", "my own skill"), ("SKILL.md.before-eidetic", "my own skill"),
            ("SKILL.md.before-eidetic-2", "later")])

    def test_settings_in_front_of_our_command_stay(self):
        def entry(script):
            return {"hooks": [{"type": "command", "command": "EIDETIC_SIGNALS=0 ~/.claude/hooks/" + script}]}
        now = self.registered({"hooks": {"Stop": [entry("session-signals.sh")],
                                         "SessionStart": [entry("smart-memory-inject.sh")],
                                         "PostToolUse": [dict(entry("lifecycle-signals.sh"), matcher="Bash")]}},
                              "/opt/other/memory")
        commands = [h["command"] for event in now["hooks"].values() for e in event for h in e["hooks"]]
        kept = [c for c in commands if c.startswith("EIDETIC_MEMORY_SYSTEM=/opt/other/memory EIDETIC_SIGNALS=0 ~/")]
        self.assertEqual(len(kept), 5, commands)
        self.assertEqual(self.registered(json.loads(json.dumps(now)), "/opt/other/memory"), now)

    def test_a_longer_command_with_the_lifecycle_script_runs_once(self):
        own = {"matcher": "Bash", "hooks": [{"type": "command", "command": "cd ~/.claude/hooks; ./lifecycle-signals.sh"}]}
        now = self.registered({"hooks": {"PostToolUse": [own]}})
        self.assertEqual([e["matcher"] for e in now["hooks"]["PostToolUse"]], ["Bash", "Write|Edit|MultiEdit"])
        self.assertEqual(now["hooks"]["PostToolUse"][0], own)
        self.assertEqual(len(now["hooks"]["PostToolUseFailure"]), 1)
        everything = dict(own, matcher="*")
        self.assertEqual(self.registered({"hooks": {"PostToolUse": [everything]}})["hooks"]["PostToolUse"], [everything])

    def test_a_linked_settings_file_stays_a_link(self):
        real = self.home / "dotfiles.json"
        real.write_text(json.dumps(self.registered({"model": "m"})))
        self.settings.symlink_to(real)
        self.assertEqual(self.rollback().returncode, 0)
        self.assertTrue(self.settings.is_symlink())
        self.assertEqual(json.loads(real.read_text()), {"model": "m"})


if __name__ == "__main__":
    unittest.main()
