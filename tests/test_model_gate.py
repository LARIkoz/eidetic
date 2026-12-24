"""EIDETIC_NO_MODEL: every place that loads a model asks first, whoever started it."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "bin"))
import maintenance_runner as runner
import model_gate

LOADS = {"embed": "embed.get_model()", "mlx_embed": "mlx_embed._load()", "rerank": "rerank.get_model()"}


class ModelGateTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="eidetic-gate-")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.root = self.home / ".claude/memory-system"
        self.root.mkdir(parents=True)
        # Whatever would load a model ends the process with 9 instead.
        self.traps = self.home / "traps"
        (self.traps / "mlx").mkdir(parents=True)
        (self.traps / "mlx/__init__.py").write_text("")
        for name in ("fastembed.py", "mlx/core.py", "huggingface_hub.py", "ctranslate2.py"):
            (self.traps / name).write_text("import os; os._exit(9)\n")
        (self.traps / "sentencepiece.py").write_text("")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("EIDETIC_")}
        self.env.update(HOME=str(self.home), PYTHONPATH=str(self.traps), EIDETIC_RESOURCE_ROOT=str(self.home / "budget"))

    def run_python(self, code, **extra):
        return subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(1, {!r}); {}".format(
            str(REPO / "bin"), code)], env=dict(self.env, **extra), capture_output=True, text=True, timeout=60)

    def test_no_place_loads_a_model(self):
        for name, call in LOADS.items():
            code = "import {}; {}".format(name, call)
            self.assertEqual(self.run_python(code).returncode, 9, name + ": the trap does not catch a load")
            done = self.run_python(code, EIDETIC_NO_MODEL="1")
            self.assertEqual(done.returncode, 1, done.stderr)
            self.assertIn("ModelForbidden", done.stderr)
        code = "import translate; print(translate._opusmt_load())"
        self.assertEqual(self.run_python(code).returncode, 9)
        self.assertEqual(self.run_python(code, EIDETIC_NO_MODEL="1").stdout, "False\n")

    def test_every_loader_is_known_here(self):
        found = set()
        for path in (REPO / "bin").glob("*.py"):
            if re.search(r"TextEmbedding\(|TextCrossEncoder\(|mx\.load\(|Translator\(|from mlx_lm import",
                         path.read_text(encoding="utf-8")):
                found.add(path.stem)
                self.assertIn("model_gate", path.read_text(encoding="utf-8"), path.name)
        self.assertEqual(found, set(LOADS) | {"translate", "m3_judge_mlx_worker"})

    def test_one_of_three_places_is_enough(self):
        code = "import model_gate; print(model_gate.no_model())"
        self.assertEqual(self.run_python(code).stdout, "False\n")
        self.assertEqual(self.run_python(code, EIDETIC_NO_MODEL="0").stdout, "False\n")
        self.assertEqual(self.run_python(code, EIDETIC_NO_MODEL="on").stdout, "True\n")
        settings = self.home / ".claude/settings.json"
        settings.write_text(json.dumps({"env": {"EIDETIC_NO_MODEL": 1}}))
        self.assertEqual(self.run_python(code).stdout, "True\n")
        settings.write_text("[]")
        (self.root / "local.env").write_text("EIDETIC_OTHER=1\nEIDETIC_NO_MODEL=1\n")
        self.assertEqual(self.run_python(code).stdout, "True\n")
        # a topic base has a root of its own; the computer is the same
        self.assertEqual(self.run_python(code, EIDETIC_MEMORY_SYSTEM=str(self.home / "base")).stdout, "True\n")
        self.assertEqual(self.run_python(code, EIDETIC_NO_MODEL="0").stdout, "True\n")

    def test_the_runner_starts_no_model_and_the_doctor_says_why(self):
        started = []
        with mock.patch.dict(os.environ, dict(self.env, EIDETIC_NO_MODEL="1"), clear=True), \
                mock.patch.object(runner, "run_index", return_value=(0, "")), \
                mock.patch.object(runner, "vector_gap", return_value=(100, 50)), \
                mock.patch.object(runner, "busy_reason", return_value=""), \
                mock.patch.object(runner, "run_model", side_effect=lambda root: started.append(1) or (0, "")):
            runner.save_state(self.root, {"texts": {"waiting_since": 1}})
            runner.run_all(self.root)
            said = runner.concerns(self.root)
            self.assertIn("search by words only", said[0][1])
            self.assertEqual([c for c in said if c[0] == "warn"], [])
            text, warn = runner.status(self.root)
            self.assertIn("no model on this computer", text)
            self.assertFalse(warn)
            self.assertEqual(started, [])
            del os.environ["EIDETIC_NO_MODEL"]
            runner.run_all(self.root)
            self.assertEqual(started, [1])


if __name__ == "__main__":
    unittest.main()
