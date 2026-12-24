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
from lifecycle_signals import ensure_lifecycle_hook
from maintenance_hooks import SCRIPTS, ensure_maintenance_hook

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
        (self.claude / "rules" / "memory-context.md").write_text("context")
        for name in SCRIPTS:
            (self.claude / "hooks" / name).write_text("#!/bin/bash\n")
        self.settings = self.claude / "settings.json"

    def registered(self, settings, root=""):
        """The entries as install.sh writes them."""
        hooks = settings.setdefault("hooks", {})
        prefix = "EIDETIC_MEMORY_SYSTEM={} ".format(root) if root else ""
        hooks.setdefault("SessionStart", []).append({"hooks": [
            {"type": "command", "command": prefix + "~/.claude/hooks/smart-memory-inject.sh", "timeout": 60}]})
        stop = hooks.setdefault("Stop", [])
        entry = {"type": "command", "command": prefix + "~/.claude/hooks/session-signals.sh", "async": True}
        stop[0]["hooks"].append(entry) if stop else stop.append({"hooks": [entry]})
        ensure_maintenance_hook(settings, root)
        ensure_lifecycle_hook(settings, root)
        return settings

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
        self.assertFalse((self.claude / "rules" / "memory-context.md").exists())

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
        self.assertIn("NOTHING CHANGED", result.stderr)
        self.assertEqual(self.settings.read_text(), "{broken")
        self.assertEqual(self.scripts(), sorted(SCRIPTS))

    def test_a_script_the_user_calls_himself_stays(self):
        own = {"hooks": {"Stop": [{"hooks": [
            {"type": "command", "command": "sleep 1; ~/.claude/hooks/session-signals.sh"}]}]}}
        self.settings.write_text(json.dumps(self.registered(json.loads(json.dumps(own)))))
        result = self.rollback()
        self.assertEqual(json.loads(self.settings.read_text()), own)
        self.assertEqual(self.scripts(), ["session-signals.sh"], result.stdout)

    def test_a_linked_settings_file_stays_a_link(self):
        real = self.home / "dotfiles.json"
        real.write_text(json.dumps(self.registered({"model": "m"})))
        self.settings.symlink_to(real)
        self.assertEqual(self.rollback().returncode, 0)
        self.assertTrue(self.settings.is_symlink())
        self.assertEqual(json.loads(real.read_text()), {"model": "m"})


if __name__ == "__main__":
    unittest.main()
