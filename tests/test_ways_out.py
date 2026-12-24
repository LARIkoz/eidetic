"""Text for an outside model leaves this machine redacted; settings of the own model have neutral names."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "bin"))
import embed
import engine
import export_vault
import local_lane
import m3_commission
import translate

KEY = "sk-ant-" + "a1B2" * 12


class WaysOutTest(unittest.TestCase):
    def sent(self, call):
        """Everything the program was given: arguments and prompt files."""
        seen = []

        def run(args, **_):
            seen.extend(args)
            seen.extend(Path(a).read_text(encoding="utf-8") for a in args if os.path.isfile(a) and a.endswith(".txt"))
            return subprocess.CompletedProcess(args, 0, "", "")
        with mock.patch.object(subprocess, "run", run), mock.patch("shutil.which", lambda name: "/bin/" + name):
            call()
        self.assertTrue(seen)
        return "\n".join(seen)

    def test_nothing_secret_leaves(self):
        for call in (lambda: translate._cli_translate("что за ключ " + KEY, "en"),
                     lambda: export_vault.polish_note("---\nname: x\n---\nThe key is {}.\n".format(KEY))):
            text = self.sent(call)
            self.assertIn("[REDACTED", text)
            self.assertNotIn(KEY, text)
        prompt = m3_commission.build_prompt({"claim": "the key is " + KEY, "quote": "q"})
        self.assertIn("[REDACTED", prompt)
        self.assertNotIn(KEY, prompt)

    def test_every_prompt_file_of_the_export_is_redacted(self):
        source = (REPO / "bin/export_vault.py").read_text()
        self.assertEqual(source.count('"claude-batch", "--prompt-file"'), source.count("tmp.write(egress_redact.redact("))

    def test_neutral_names_beside_the_earlier_ones(self):
        with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"EIDETIC_MEMORY_SYSTEM": root}):
            for name in ("EIDETIC_SHARED_ROOT", "SHIMNACHI_LOCAL_URL"):
                os.environ.pop(name, None)
            self.assertFalse(os.path.exists(local_lane.shared_root()))
            Path(root, "local.env").write_text('EIDETIC_SHARED_ROOT="/some/where"\n')
            self.assertEqual(local_lane.shared_root(), "/some/where")
            os.environ["EIDETIC_LOCAL_URL"] = "http://x"
            local_lane.use_names()
            self.assertEqual(os.environ["SHIMNACHI_LOCAL_URL"], "http://x")

    def test_a_store_built_through_the_engine_names_its_engine(self):
        inner = engine._embed()
        with tempfile.TemporaryDirectory() as root, mock.patch.object(inner, "EMBED_ENGINE", "mlx"):
            index = engine.open_index(root + "/vectors.db")
            self.addCleanup(index.close)
            index.upsert([{"chunk_id": 1, "path": "p", "embedding": b"\0" * 4 * inner.VECTOR_DIM}])
            index.stamp()
            self.assertTrue(inner._vector_meta_ok(index._conn))


if __name__ == "__main__":
    unittest.main()
