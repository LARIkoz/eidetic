"""Vectors follow the text, not the chunk id; the model is asked only for new text."""

import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "bin"))
import embed


def blob(text):
    return ("<" + text + ">").encode()


class VectorReuseTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="eidetic-reuse-")
        self.addCleanup(temp.cleanup)
        env = mock.patch.dict(os.environ, {"EIDETIC_RESOURCE_ROOT": temp.name})
        env.start()
        self.addCleanup(env.stop)
        self.index, self.vectors = temp.name + "/index.db", temp.name + "/vectors.db"
        self.asked = []

        def fake(texts):
            self.asked.extend(texts)
            return [blob(t) for t in texts]
        patch = mock.patch.object(embed, "embed_texts", fake)
        patch.start()
        self.addCleanup(patch.stop)

    def write_index(self, rows):
        """rows: (id, path, content[, mtime])"""
        with sqlite3.connect(self.index) as conn:
            conn.execute("DROP TABLE IF EXISTS memory_chunks")
            conn.execute("CREATE TABLE memory_chunks (id INTEGER PRIMARY KEY, path, name, description,"
                         " content, section_heading, mtime)")
            conn.executemany("INSERT INTO memory_chunks VALUES (?,?,'n','d',?,'h',?)",
                             [(r[0], r[1], r[2], r[3] if len(r) > 3 else 1) for r in rows])
        conn.close()

    def run_model(self, **options):
        self.asked.clear()
        return embed.run_incremental(self.index, self.vectors, **options)

    def assert_aligned(self, missing=()):
        """Every chunk has the vector of exactly its own text, and nothing else is there."""
        index, vectors = sqlite3.connect(self.index), sqlite3.connect(self.vectors)
        try:
            want = {i: (path, embed.content_hash(n, d, c, h), blob(embed.embedding_text(n, d, c, h)), m)
                    for i, path, n, d, c, h, m in index.execute(
                        "SELECT id, path, name, description, content, section_heading, mtime"
                        " FROM memory_chunks") if i not in missing}
            have = {row[0]: row[1:] for row in vectors.execute(
                "SELECT chunk_id, path, content_hash, embedding, mtime FROM vectors")}
            self.assertEqual(have, want)
        finally:
            index.close()
            vectors.close()

    def test_edited_note_asks_only_for_the_changed_text(self):
        self.write_index([(1, "a", "one"), (2, "a", "two"), (3, "b", "three")])
        self.assertEqual(self.run_model(), 0)
        self.assertEqual(len(self.asked), 3)
        self.write_index([(3, "b", "three"), (4, "a", "one", 2), (5, "a", "TWO", 2)])
        self.assertEqual(self.run_model(), 0)
        self.assertEqual(self.asked, ["n d h TWO"])
        self.assert_aligned()

    def test_ids_that_changed_places(self):
        self.write_index([(1, "a", "one"), (2, "a", "two"), (3, "a", "three")])
        self.run_model()
        self.write_index([(1, "a", "three", 2), (2, "a", "one", 2), (3, "a", "two", 2)])
        self.assertEqual(self.run_model(), 0)
        self.assertEqual(self.asked, [])
        self.assert_aligned()

    def test_moved_file_and_equal_texts(self):
        self.write_index([(1, "old", "same"), (2, "other", "same")])
        self.run_model()
        self.assertEqual(len(self.asked), 1)
        self.write_index([(2, "other", "same"), (7, "new", "same", 5), (8, "new", "same", 5)])
        self.run_model()
        self.assertEqual(self.asked, [])
        self.assert_aligned()

    def test_reuse_alone_leaves_the_new_text_for_the_model(self):
        self.write_index([(1, "a", "one"), (2, "a", "two")])
        self.run_model()
        self.asked.clear()
        self.write_index([(3, "a", "one", 2), (2, "a", "TWO", 2)])
        self.assertEqual(embed.main(["embed.py", self.index, self.vectors, "--reuse"]), 0)
        self.assertEqual(self.asked, [])
        self.assert_aligned(missing={2})   # the old text's vector must not stay under id 2

    def test_other_geometry_is_left_alone(self):
        self.write_index([(1, "a", "one"), (2, "a", "two")])
        self.run_model()
        conn = sqlite3.connect(self.vectors)
        conn.execute("UPDATE meta SET value = 'another-model' WHERE key = 'model'")
        conn.commit()
        before = conn.execute("SELECT * FROM vectors ORDER BY 1").fetchall()
        self.write_index([(1, "a", "one"), (3, "a", "new", 2)])
        self.asked.clear()
        for run in (embed.run_incremental, embed.run_reuse):
            with self.assertRaises(RuntimeError):
                run(self.index, self.vectors)
        self.assertEqual(self.asked, [])
        self.assertEqual(conn.execute("SELECT * FROM vectors ORDER BY 1").fetchall(), before)
        conn.close()

    def test_store_made_by_incremental_runs_knows_its_embedder(self):
        self.write_index([(1, "a", "one")])
        self.run_model()
        self.write_index([(1, "a", "one"), (2, "a", "two")])
        with mock.patch.object(embed, "MODEL_NAME", "later-model"), self.assertRaises(RuntimeError):
            embed.run_incremental(self.index, self.vectors)
        self.run_model()
        self.assert_aligned()

    def test_store_of_unknown_origin_is_refused(self):
        self.write_index([(1, "a", "one")])
        self.run_model()
        with mock.patch.object(embed, "_fastembed_version", lambda: "0.8.0"), \
                mock.patch.object(embed, "EMBED_ENGINE", "fastembed"):
            for missing in ("fastembed_version", "dim", "hash_scheme", "model"):
                with sqlite3.connect(self.vectors) as conn:
                    embed._stamp_geometry(conn)
                conn.close()
                embed.run_reuse(self.index, self.vectors)
                with sqlite3.connect(self.vectors) as conn:
                    conn.execute("DELETE FROM meta WHERE key = ?", (missing,))
                conn.close()
                with self.assertRaises(RuntimeError, msg=missing):
                    embed.run_reuse(self.index, self.vectors)

    def test_empty_index_keeps_the_vectors(self):
        self.write_index([(1, "a", "one")])
        self.run_model()
        self.write_index([])
        self.assertEqual((self.run_model(), self.asked), (0, []))
        conn = sqlite3.connect(self.vectors)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM vectors").fetchone()[0], 1)
        conn.close()

    def test_failure_in_the_middle_changes_nothing(self):
        self.write_index([(1, "a", "one"), (2, "a", "two")])
        self.run_model()
        conn = sqlite3.connect(self.vectors)
        before = conn.execute("SELECT * FROM vectors ORDER BY 1").fetchall()
        conn.execute("CREATE TRIGGER stop BEFORE INSERT ON vectors BEGIN SELECT RAISE(ABORT, 'disk'); END")
        conn.commit()
        self.write_index([(3, "a", "one", 2), (4, "a", "two", 2)])
        with self.assertRaises(sqlite3.Error):
            self.run_model()
        self.assertEqual(conn.execute("SELECT * FROM vectors ORDER BY 1").fetchall(), before)
        conn.close()

    def test_run_that_must_stop_keeps_what_it_has(self):
        self.write_index([(i, "a", "text %d" % i) for i in range(1, 6)])
        answers = iter([True, True, False])
        left = self.run_model(keep_going=lambda: next(answers))
        self.assertEqual((len(self.asked), left), (2, 3))
        self.assertEqual(self.run_model(), 0)
        self.assertEqual(len(self.asked), 3)
        self.assert_aligned()


class BurstTest(unittest.TestCase):
    def test_burst_does_not_wait_but_leaves_the_debt(self):
        import resource_budget as budget
        with tempfile.TemporaryDirectory() as root, mock.patch.dict(
                os.environ, {"EIDETIC_RESOURCE_ROOT": root, "EIDETIC_RESOURCE_WAIT_SECONDS": "0"}):
            Path(root, ".resource-budget.json").write_text('{"gpu_percent": 0.1}')   # debt outlasts a slow machine
            with mock.patch.dict(os.environ, {"EIDETIC_COMPUTE_BURST": "1"}), \
                    mock.patch.object(budget, "_sleep_until", side_effect=AssertionError("waited")):
                for _ in range(3):
                    with budget.compute_slot("gpu"):
                        budget.time.sleep(0.05)
            with self.assertRaises(budget.ResourceBudgetBusy):
                with budget.compute_slot("gpu"):
                    pass


if __name__ == "__main__":
    unittest.main()
