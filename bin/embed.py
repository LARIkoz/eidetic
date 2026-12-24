#!/usr/bin/env python3
"""Eidetic v2.0 — Vector embeddings for hybrid search.

Generates embeddings for all memory chunks using fastembed (ONNX).
Stores in vectors.db alongside index.db. Used as fallback when FTS5 returns < 3 results.

v5.2: switched to multilingual model for cross-language search (RU queries → EN memories).
v6:   multilingual-e5-large (1024d). RU/fuzzy recall@3 25%->67% vs MiniLM-384 (measured).
      e5 REQUIRES "query: "/"passage: " prefixes — added in search() and embed_texts().
"""

import json
import hashlib
import os
import sqlite3
import sys
import time
from resource_budget import apply_background_policy, compute_slot, cpu_checkpoint, settings

# --- Embedding profiles: model + dim + retrieval prefixes ---------------------
# The embedder is config-driven so an English-only corpus can opt into a smaller,
# faster model. Selection order: env EIDETIC_EMBED_PROFILE, else the
# `.embed_profile` file at the memory-system root, else "multilingual" (the
# default — zero behaviour change vs the hardcoded e5 setup).
#
# Switching profiles changes model+dim, so the vectors.db model/dim stamp
# mismatches on the next run: search degrades LOUDLY to FTS and the guard/doctor
# prompt `index.sh --full`, which rebuilds + restamps under the new profile.
#
# Prefixes are model-specific and getting them wrong quietly halves recall, so
# each profile carries its own: e5 needs "query: "/"passage: "; bge-en uses an
# asymmetric query instruction and no passage prefix.
PROFILES = {
    "multilingual": {
        "model": "intfloat/multilingual-e5-large", "dim": 1024,
        "query_prefix": "query: ", "passage_prefix": "passage: ",
    },
    "english": {
        "model": "BAAI/bge-small-en-v1.5", "dim": 384,
        "query_prefix": "Represent this sentence for searching relevant passages: ",
        "passage_prefix": "",
    },
}


def _active_profile(_config_path=None):
    name = os.environ.get("EIDETIC_EMBED_PROFILE", "").strip()
    if not name:
        cfg = _config_path or os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".embed_profile")
        try:
            with open(cfg, encoding="utf-8") as f:
                name = f.read().strip()
        except OSError:
            name = ""
    return name if name in PROFILES else "multilingual"


EMBED_PROFILE = _active_profile()
MODEL_NAME = PROFILES[EMBED_PROFILE]["model"]
VECTOR_DIM = PROFILES[EMBED_PROFILE]["dim"]
QUERY_PREFIX = PROFILES[EMBED_PROFILE]["query_prefix"]
PASSAGE_PREFIX = PROFILES[EMBED_PROFILE]["passage_prefix"]

# --- Embedding ENGINE: which runtime produces the SAME model's vectors ---------
EMBED_ENGINES = ("fastembed", "mlx")


def _active_engine(_config_path=None):
    name = os.environ.get("EIDETIC_EMBED_ENGINE", "").strip()
    if not name:
        cfg = _config_path or os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".embed_engine")
        try:
            with open(cfg, encoding="utf-8") as f:
                name = f.read().strip()
        except OSError:
            name = ""
    if name not in EMBED_ENGINES:
        return "fastembed"
    if name == "mlx" and EMBED_PROFILE != "multilingual":
        return "fastembed"
    return name


EMBED_ENGINE = _active_engine()

# fastembed defaults its model cache to TMPDIR (/var/folders/.../T), which macOS
# periodically purges — silently evicting the ~2GB e5 weights and breaking all
# vector search until a manual reindex. Pin to a persistent, env-overridable cache.
FASTEMBED_CACHE = os.environ.get("FASTEMBED_CACHE_PATH") or os.path.expanduser("~/.cache/fastembed")

# Bumped whenever content_hash()'s formula changes. Stamped into vectors.db meta
# by run_full; the search-time guard treats a model-stamped db whose hash_scheme
# is missing or different as "stale hashes" and degrades LOUDLY to FTS (suggest
# reindex) instead of silently dropping every vector on a hash mismatch.
HASH_SCHEME = "trunc1500-v3"

# The exact fastembed release the vectors were built with. A fastembed bump can
# silently change a model's pooling (e5 switched CLS->mean in 0.6+), producing a
# DIFFERENT embedding geometry under the SAME model/dim — so model+dim+hash_scheme
# cannot detect it and cosines across the two builds are meaningless. Stamped by
# run_full; the search-time guard degrades LOUDLY to FTS (suggest --full) when the
# live fastembed differs from the stamped one, instead of silently corrupting
# every cosine. Keep FASTEMBED_PIN in sync with install.sh + doctor.sh.
FASTEMBED_PIN = "0.8.0"


def _fastembed_version():
    """Live fastembed version, or None if fastembed is absent/unimportable."""
    try:
        import fastembed
        return getattr(fastembed, "__version__", None)
    except Exception:
        return None


def _engine_stamp():
    if EMBED_ENGINE == "mlx":
        import mlx_embed
        return f"mlx:{mlx_embed.MLX_ENGINE_VERSION}"
    return "fastembed"


_model = None
_model_kind = None


def _sweep_orphan_coreml_caches(max_age_s=7200, cap=500):
    """Self-heal the CoreML EP temp leak.

    onnxruntime's CoreMLExecutionProvider compiles the model to a
    ~1 GB `$TMPDIR/onnxruntime-*.mlmodelc` bundle on every process and never
    removes it — a killed embed (OOM on --full) leaks it for sure, and macOS's
    own tmp-reaper only runs on reboot after 3 idle days. On a box that embeds
    per-prompt this piled up to tens of thousands of dirs / hundreds of GB.

    Sweep orphans (not touched for >max_age_s, so an in-flight compile in a
    sibling worker is never hit) once per process, best-effort — embedding must
    never fail because cleanup did. Capped so a large backlog drains over
    several runs instead of blocking one embed on hundreds of rmtrees."""
    import shutil
    import tempfile
    now = time.time()
    removed = 0
    try:
        for entry in os.scandir(tempfile.gettempdir()):
            if removed >= cap:
                break
            name = entry.name
            if not (name.startswith("onnxruntime-") and name.endswith(".mlmodelc")):
                continue
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                if now - entry.stat().st_mtime <= max_age_s:
                    continue
                shutil.rmtree(entry.path, ignore_errors=True)
                removed += 1
            except OSError:
                continue
    except OSError:
        pass
    return removed


def _embed_providers():
    """ONNX execution providers for fastembed. On Apple Silicon, CoreML (GPU/ANE)
    embeds e5-large ~5-10x faster than the CPU default — the difference between a
    slow Mac taking ~45 min and ~1 min for a full re-embed. Env-overridable
    (EIDETIC_EMBED_PROVIDERS, comma-separated); returns None elsewhere (CPU default)."""
    env = os.environ.get("EIDETIC_EMBED_PROVIDERS")
    if env is not None:
        return [p.strip() for p in env.split(",") if p.strip()] or None
    try:
        if sys.platform == "darwin" and os.uname().machine == "arm64":
            return ["CoreMLExecutionProvider", "CPUExecutionProvider"]
    except Exception:
        pass
    return None


def _compute_kind():
    if _model is not None and _model_kind is not None:
        return _model_kind
    providers = _embed_providers() or []
    return "gpu" if any(p != "CPUExecutionProvider" for p in providers) else "cpu"


def get_model():
    global _model, _model_kind
    if _model is None:
        from model_gate import allow_model
        allow_model()
        apply_background_policy()
        # Cold imports/model-file I/O are CPU work, not a GPU occupancy window.
        with compute_slot("cpu"):
            from fastembed import TextEmbedding
            providers = _embed_providers()
            policy = settings()
            kwargs = {"threads": policy["threads"]} if policy["enabled"] else {}
            try:
                _model = (TextEmbedding(MODEL_NAME, cache_dir=FASTEMBED_CACHE,
                                       providers=providers, **kwargs)
                          if providers else TextEmbedding(MODEL_NAME, cache_dir=FASTEMBED_CACHE,
                                                         **kwargs))
                _model_kind = ("gpu" if any(p != "CPUExecutionProvider" for p in (providers or []))
                               else "cpu")
            except Exception:
                # Preserve the CPU fallback, including the thread budget.
                _model = TextEmbedding(MODEL_NAME, cache_dir=FASTEMBED_CACHE,
                                       providers=["CPUExecutionProvider"], **kwargs)
                _model_kind = "cpu"
    return _model


def init_vector_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS vectors (
            chunk_id INTEGER PRIMARY KEY,
            path TEXT NOT NULL,
            name TEXT,
            section_heading TEXT DEFAULT '',
            content_hash TEXT DEFAULT '',
            embedding BLOB NOT NULL,
            mtime INTEGER
        )
    """)
    existing = {row[1] for row in conn.execute("PRAGMA table_info(vectors)")}
    for column, statement in {
        "section_heading": "ALTER TABLE vectors ADD COLUMN section_heading TEXT DEFAULT ''",
        "content_hash": "ALTER TABLE vectors ADD COLUMN content_hash TEXT DEFAULT ''",
    }.items():
        if column not in existing:
            conn.execute(statement)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_vectors_path ON vectors(path)")
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    return conn


def _vector_meta_ok(vec_conn):
    """Guard against silent model/dim drift.

    Vectors built by a different model or dimension produce meaningless cosines,
    and a dimension mismatch is skipped row-by-row in search() (shape guard) so
    the whole result set silently collapses to empty with no signal. Compare the
    vectors.db stamp (written by run_full) against this module's MODEL_NAME /
    VECTOR_DIM and warn loudly on mismatch instead of failing silently.

    Returns True when the stamp matches OR is absent (pre-stamp db — cannot
    verify, stay backward-compatible); False on a real mismatch.
    """
    try:
        meta = dict(vec_conn.execute("SELECT key, value FROM meta").fetchall())
    except sqlite3.Error:
        return True  # no meta table (old db) → cannot verify, do not block
    stored_model = meta.get("model")
    stored_dim = meta.get("dim")
    if not stored_model and not stored_dim:
        return True  # unstamped db → cannot verify
    mismatch = []
    if stored_model and stored_model != MODEL_NAME:
        mismatch.append(f"model {stored_model!r} != expected {MODEL_NAME!r}")
    if stored_dim and str(stored_dim) != str(VECTOR_DIM):
        mismatch.append(f"dim {stored_dim} != expected {VECTOR_DIM}")
    stored_scheme = meta.get("hash_scheme")
    # A model-stamped db with no/old hash_scheme carries content hashes from the
    # previous content_hash() formula; after the formula change they won't match
    # the query-time recompute and every vector would be silently dropped. Treat
    # it as a real mismatch so we degrade loudly and prompt a reindex.
    if stored_model and (not stored_scheme or stored_scheme != HASH_SCHEME):
        mismatch.append(
            f"hash_scheme {stored_scheme or 'none'} != expected {HASH_SCHEME} "
            "(content_hash formula changed — run index.sh --full)"
        )
    stored_engine = meta.get("embed_engine")
    live_engine = _engine_stamp()
    effective_stored = stored_engine or ("fastembed" if stored_model else None)
    if effective_stored and effective_stored != live_engine:
        mismatch.append(
            f"embed_engine {effective_stored} != live {live_engine} "
            "(different embedding runtime — run index.sh --full)"
        )
    stored_fev = meta.get("fastembed_version")
    live_fev = _fastembed_version()
    if (live_engine == "fastembed" and effective_stored == "fastembed"
            and stored_model and stored_fev and live_fev and stored_fev != live_fev):
        mismatch.append(
            f"fastembed {stored_fev} != live {live_fev} "
            "(embedder pooling/geometry may differ — run index.sh --full)"
        )
    if mismatch:
        print(
            "WARNING: vectors.db built by a different embedder ("
            + "; ".join(mismatch)
            + "); vector search suppressed (degrading to FTS). Reindex: "
            "~/.claude/memory-system/bin/index.sh --full",
            file=sys.stderr,
        )
        return False
    return True


# Embedded-content window (spec-chunker FR-5). Raised 500 → 1500 so the vector
# represents a real slice of the chunk (~375 EN tokens, within e5's 512-token
# window after name/desc/breadcrumb overhead; RU may exceed it → the model's own
# tokenizer truncation handles the tail). embedding_text() and content_hash()
# MUST cut at the SAME length (the file's own invariant) or the query-time guard
# drops otherwise-valid vectors. A FIXED constant, never env-overridable — an env
# override would desync content_hash across boxes sharing vectors.db semantics.
EMBED_CONTENT_CHARS = 1500


def embedding_text(name, desc, content, heading):
    parts = [name or "", desc or "", heading or ""]
    body = (content or "")[:EMBED_CONTENT_CHARS]
    return " ".join(p for p in parts + [body] if p).strip() or "empty"


def content_hash(name, desc, content, heading):
    # Hash exactly what embedding_text() feeds the model (content truncated to
    # EMBED_CONTENT_CHARS) — NOT the full content. Otherwise an edit BEYOND that
    # cut, which does not change the embedding, changes the hash and the
    # query-time guard (search_impl) silently drops an otherwise-valid vector.
    # Keep this in lockstep with embedding_text(). Version tracked by HASH_SCHEME.
    body = (content or "")[:EMBED_CONTENT_CHARS]
    payload = "\0".join([name or "", desc or "", heading or "", body])
    return hashlib.sha256(payload.encode("utf-8", errors="replace")).hexdigest()


def _embed_prefixed(texts):
    if not texts:
        return []
    if EMBED_ENGINE == "mlx":
        import mlx_embed
        return mlx_embed.embed_texts(texts)

    apply_background_policy()
    import numpy as np
    policy = settings()
    batch_size = policy["batch_size"] if policy["enabled"] else max(1, len(texts))
    model = get_model()
    blobs = []
    for offset in range(0, len(texts), batch_size):
        with compute_slot(_compute_kind()):
            batch = texts[offset:offset + batch_size]
            embeddings = model.embed(batch, batch_size=batch_size)
            blobs.extend(np.array(e, dtype=np.float32).tobytes() for e in embeddings)
    return blobs


def embed_texts(texts):
    return _embed_prefixed([PASSAGE_PREFIX + t for t in texts])


# M1 and M2 often ask for the same card's neighbors in one ingest. Reuse only
# vectors, never search results (the database can change between those passes).
_query_cache = {}


def embed_query_texts(texts):
    """Query-side embedding (asymmetric retrieval prefix).

    e5-family cosines are calibrated for query:/passage: pairs; embedding both
    sides as passage: inflates similarity and un-discriminates any gate built
    on it (compound._vector_gate). Callers comparing a QUERY-like text against
    stored/candidate passages must use this path, not embed_texts."""
    result = []
    for text in texts:
        key = (EMBED_ENGINE, EMBED_PROFILE, MODEL_NAME, HASH_SCHEME, QUERY_PREFIX, text)
        blob = _query_cache.get(key)
        if blob is None:
            blobs = _embed_prefixed([QUERY_PREFIX + text])
            if not blobs:
                return []
            blob = blobs[0]
            if len(text) <= 16384:
                if len(_query_cache) >= 128:
                    _query_cache.pop(next(iter(_query_cache)))
                _query_cache[key] = blob
        result.append(blob)
    return result


def _stamp_geometry(vec_conn):
    """Which embedder built this store. The fastembed release is part of it: a
    full rebuild embeds every chunk under the current one, and the search-time
    guard degrades to FTS the moment the live release differs."""
    for key, setting in (("model", MODEL_NAME), ("dim", str(VECTOR_DIM)), ("hash_scheme", HASH_SCHEME),
                         ("fastembed_version", _fastembed_version()), ("embed_engine", _engine_stamp())):
        vec_conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, setting))


def geometry():
    """What two machines must have in common before one may use the other's vectors."""
    common = {"model": MODEL_NAME, "dim": VECTOR_DIM, "embed_engine": _engine_stamp()}
    if EMBED_ENGINE == "fastembed":
        common["fastembed_version"] = _fastembed_version()
    return common


def store_vectors(vec_conn, missing, digests, blobs):
    """One transaction; returns the number of chunks that now have a vector."""
    total = 0
    for digest, blob in zip(digests, blobs):
        for chunk_id, path, name, heading, mtime, _ in missing[digest]:
            vec_conn.execute(
                """INSERT OR REPLACE INTO vectors
                   (chunk_id, path, name, section_heading, content_hash, embedding, mtime)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (chunk_id, path, name, heading, digest, blob, mtime))
            total += 1
    vec_conn.commit()
    return total


def run_full(index_db_path, vector_db_path):
    apply_background_policy()
    index_conn = None
    vec_conn = None
    total = 0
    t0 = time.time()

    try:
        index_conn = sqlite3.connect(index_db_path)
        index_conn.execute("PRAGMA journal_mode=WAL")
        index_conn.execute("PRAGMA busy_timeout=5000")

        vec_conn = init_vector_db(vector_db_path)

        rows = index_conn.execute("""
            SELECT id, path, name, description, content, section_heading, mtime
            FROM memory_chunks
        """)

        # Publish replacement vectors and their geometry stamps atomically.
        # Readers retain the previous committed index throughout the rebuild.
        vec_conn.execute("BEGIN IMMEDIATE")
        vec_conn.execute("DELETE FROM vectors")

        batch_size = 64
        while True:
            batch = rows.fetchmany(batch_size)
            if not batch:
                break
            cpu_checkpoint()
            texts = []
            for _, path, name, desc, content, heading, mtime in batch:
                texts.append(embedding_text(name, desc, content, heading))

            blobs = embed_texts(texts)

            for j, (chunk_id, path, name, desc, content, heading, mtime) in enumerate(batch):
                digest = content_hash(name, desc, content, heading)
                vec_conn.execute(
                    """INSERT OR REPLACE INTO vectors
                       (chunk_id, path, name, section_heading, content_hash, embedding, mtime)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (chunk_id, path, name, heading or "", digest, blobs[j], mtime)
                )
            total += len(batch)
        # Stamp which model/dim built this db -> detect silent model drift on next run.
        _stamp_geometry(vec_conn)
        vec_conn.commit()
    except Exception as e:
        if vec_conn is not None:
            vec_conn.rollback()
        print(f"ERROR: vector reindex failed; previous index preserved: {e}", file=sys.stderr)
        raise
    finally:
        if vec_conn is not None:
            vec_conn.close()
        if index_conn is not None:
            index_conn.close()
        cpu_checkpoint(force=True, wait=os.environ.get("EIDETIC_RETURN_COMPLETED_COMPUTE") != "1")

    elapsed = time.time() - t0
    print(f"Embedded {total} chunks in {elapsed:.1f}s ({total/elapsed:.0f} chunks/s)")


def _wal(path):
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def keep_known_vectors(index_conn, vec_conn):
    """Bring vectors.db in line with the text index without the model.

    Editing one line of a note gives every chunk of that note a new id, and a
    full text rebuild renumbers all of them. content_hash() covers exactly the
    text the model sees, so a vector with the same hash is the right vector for
    the new id. Everything happens in one transaction: a reader or a killed run
    sees the old rows or the new ones.

    Returns ({content_hash: [chunk row, ...]} still without a vector, counts).
    """
    # Rows of two geometries under one stamp cannot be told apart later.
    empty = vec_conn.execute("SELECT 1 FROM vectors LIMIT 1").fetchone() is None
    if not empty:
        if not _vector_meta_ok(vec_conn):
            raise RuntimeError("vectors.db belongs to another embedder; run index.sh --full")
        stamp = dict(vec_conn.execute("SELECT key, value FROM meta"))
        needed = ["model", "dim", "hash_scheme"]
        if EMBED_ENGINE == "fastembed" and _fastembed_version():
            needed.append("fastembed_version")
        if not all(stamp.get(key) for key in needed):
            raise RuntimeError("vectors.db does not say which embedder built it; run index.sh --full")
    missing, moves, kept = {}, [], set()
    vec_conn.execute("BEGIN IMMEDIATE")
    try:
        if empty:
            _stamp_geometry(vec_conn)
        existing, by_hash = {}, {}
        for chunk_id, path, heading, digest, mtime in vec_conn.execute(
                "SELECT chunk_id, path, section_heading, content_hash, mtime FROM vectors"):
            cpu_checkpoint()
            existing[chunk_id] = (path, heading or "", digest or "", mtime)
            if digest:
                by_hash[digest] = chunk_id

        chunks = 0
        for chunk_id, path, name, desc, content, heading, mtime in index_conn.execute(
                "SELECT id, path, name, description, content, section_heading, mtime FROM memory_chunks"):
            cpu_checkpoint()
            chunks += 1
            heading = heading or ""
            digest = content_hash(name, desc, content, heading)
            if existing.get(chunk_id) == (path, heading, digest, mtime):
                kept.add(chunk_id)
            elif digest in by_hash:
                moves.append((chunk_id, path, name, heading, digest, mtime, by_hash[digest]))
            else:
                missing.setdefault(digest, []).append(
                    (chunk_id, path, name, heading, mtime, embedding_text(name, desc, content, heading)))
        if existing and not chunks:
            # An index that is missing or being rebuilt looks like this too, and
            # vectors without a chunk are never returned by search.
            print("The text index is empty; {} vectors kept".format(len(existing)))
            vec_conn.rollback()
            return {}, {"kept": len(existing), "moved": 0, "missing": 0}

        # Copy first: a new id may be the old id of another text.
        vec_conn.execute("DROP TABLE IF EXISTS temp.moved")
        vec_conn.execute("CREATE TEMP TABLE moved AS SELECT chunk_id, path, name, section_heading, "
                         "content_hash, embedding, mtime FROM vectors WHERE 0")
        vec_conn.executemany("INSERT INTO temp.moved SELECT ?, ?, ?, ?, ?, embedding, ? "
                             "FROM vectors WHERE chunk_id = ?", moves)
        stale = [(chunk_id,) for chunk_id in existing if chunk_id not in kept]
        vec_conn.executemany("DELETE FROM vectors WHERE chunk_id = ?", stale)
        vec_conn.execute("INSERT INTO vectors (chunk_id, path, name, section_heading, content_hash, "
                         "embedding, mtime) SELECT * FROM temp.moved")
        rows = vec_conn.execute("SELECT COUNT(*) FROM vectors").fetchone()[0]
        if rows != len(kept) + len(moves):
            raise RuntimeError("vector rows do not add up; previous vectors kept")
        vec_conn.commit()
    except BaseException:
        vec_conn.rollback()
        raise
    vec_conn.execute("DROP TABLE IF EXISTS temp.moved")
    return missing, {"kept": len(kept), "moved": len(moves),
                     "missing": sum(len(rows) for rows in missing.values())}


def run_reuse(index_db_path, vector_db_path):
    """The part of an incremental run that needs no model."""
    apply_background_policy()
    index_conn = _wal(index_db_path)
    vec_conn = init_vector_db(vector_db_path)
    try:
        _, counts = keep_known_vectors(index_conn, vec_conn)
    finally:
        vec_conn.close()
        index_conn.close()
    print("Vectors: {kept} unchanged, {moved} moved to new ids, {missing} to compute".format(**counts))


def run_incremental(index_db_path, vector_db_path, keep_going=None):
    """`keep_going` is asked before every batch; finished batches stay."""
    apply_background_policy()
    index_conn = None
    vec_conn = None
    try:
        index_conn = _wal(index_db_path)
        vec_conn = init_vector_db(vector_db_path)
        missing, counts = keep_known_vectors(index_conn, vec_conn)
        if not missing:
            print("Vectors up to date ({} chunks, {} moved)".format(
                counts["kept"] + counts["moved"], counts["moved"]))
            return 0

        # Commit each governed microbatch so a short deadline makes durable
        # progress instead of repeatedly discarding an entire 64-row batch.
        policy = settings()
        batch_size = min(64, policy["batch_size"]) if policy["enabled"] else 64
        total = 0
        t0 = time.time()
        # Similar lengths together: a batch is padded to its longest text.
        order = sorted(missing, key=lambda digest: len(missing[digest][0][5]))
        for i in range(0, len(order), batch_size):
            if keep_going is not None and not keep_going():
                break
            cpu_checkpoint()
            batch = order[i:i + batch_size]
            blobs = embed_texts([missing[digest][0][5] for digest in batch])
            total += store_vectors(vec_conn, missing, batch, blobs)

        left = counts["missing"] - total
        print("Embedded {} new/changed chunks in {:.1f}s, {} moved, {} left".format(
            total, time.time() - t0, counts["moved"], left))
        return left
    finally:
        if vec_conn is not None:
            vec_conn.close()
        if index_conn is not None:
            index_conn.close()
        cpu_checkpoint(force=True, wait=os.environ.get("EIDETIC_RETURN_COMPLETED_COMPUTE") != "1")


def search(vector_db_path, query, limit=5, blob=None):
    """`blob`: the query's vector when somebody else has computed it."""
    import numpy as np

    vec_conn = init_vector_db(vector_db_path)
    try:
        if not _vector_meta_ok(vec_conn):
            return []  # drift detected + warned; fail safe to FTS-only
        blobs = [blob] if blob is not None else embed_query_texts([query])
        if not blobs:
            return []
        q_vec = np.frombuffer(blobs[0], dtype=np.float32)

        rows = vec_conn.execute(
            "SELECT chunk_id, path, name, section_heading, content_hash, embedding FROM vectors"
        )

        scores = []
        for chunk_id, path, name, heading, digest, blob in rows:
            cpu_checkpoint()
            vec = np.frombuffer(blob, dtype=np.float32)
            if vec.shape != q_vec.shape:
                continue
            sim = float(np.dot(q_vec, vec) / (np.linalg.norm(q_vec) * np.linalg.norm(vec) + 1e-8))
            scores.append((sim, chunk_id, path, name, heading or "", digest or ""))

        scores.sort(reverse=True)
        return scores[:limit]
    finally:
        vec_conn.close()


def _acquire_embed_lock(vector_db):
    """Serialize concurrent embed writers (run_full / run_incremental).

    The session-start hook (smart-memory-inject.sh) and a manual/cron reindex can
    both invoke embed.py against the same vectors.db; with no lock they race and
    SQLite raises 'database is locked', leaving a half-written index. Take a
    non-blocking exclusive lock so a second writer cleanly no-ops instead of
    corrupting the run. The returned fd must stay open for the writer's lifetime
    (flock auto-releases on process exit — no stale-lock cleanup needed).
    """
    import fcntl

    lock_path = os.path.join(
        os.path.dirname(os.path.abspath(vector_db)) or ".", ".eidetic-embed.lock"
    )
    fd = open(lock_path, "w")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fd.close()
        return None
    return fd


def main(argv=None):
    argv = argv or sys.argv
    if len(argv) < 3:
        print("Usage: embed.py <index.db> <vectors.db> [--full|--reuse|--search <query>]")
        return 1

    index_db = argv[1]
    vector_db = argv[2]

    # --search is a read-only path; never block it behind a running reindex.
    if len(argv) > 4 and argv[3] == "--search":
        from search_impl import _other_machine
        given, command = {}, _other_machine()
        if command:
            import embed
            import maintenance_runner
            import vector_remote
            given["blob"], reason = vector_remote.question(command, argv[4], embed, maintenance_runner.memory_root())
            if reason:
                print("No vector for the question: " + reason, file=sys.stderr)
                return 75
        results = search(vector_db, argv[4], **given)
        for sim, cid, path, name, *_ in results:
            print(f"  {sim:.3f}  {name or path}")
        return 0

    from model_gate import no_model, WHY
    if no_model() and argv[3:4] != ["--reuse"]:
        print("Vectors are not computed: " + WHY)
        return 0
    lock_fd = _acquire_embed_lock(vector_db)
    if lock_fd is None:
        print(
            "embed.py: another embed run holds the lock; request not indexed, retry later.",
            file=sys.stderr,
        )
        return 75

    try:
        if len(argv) > 3 and argv[3] == "--full":
            run_full(index_db, vector_db)
        elif len(argv) > 3 and argv[3] == "--reuse":
            run_reuse(index_db, vector_db)
        else:
            run_incremental(index_db, vector_db)
        return 0
    finally:
        lock_fd.close()


def _reexec_under_mlx_venv(target=None):
    """mlx lives ONLY in the py3.12 `eidetic-mlx` venv. The shell entrypoints
    prepend the venv to PATH, but callers that invoke embed.py with a bare
    `python3` (session hooks after an update SNAPs them, update.sh refresh)
    crash on `import mlx.core`. Same guard as base.py: when the selected
    engine is mlx and we are not already the venv interpreter, re-exec under
    it. No-ops off-mlx or without the venv. Opt out: EIDETIC_NO_MLX_REEXEC=1.

    `target` lets OTHER entrypoints reuse this guard for themselves
    (m3_door_probe, FR-6) instead of forking it — defaults to embed.py."""
    if os.environ.get("EIDETIC_MLX_REEXEC") or os.environ.get("EIDETIC_NO_MLX_REEXEC"):
        return  # already re-exec'd (loop guard) or explicitly opted out
    engine = os.environ.get("EIDETIC_EMBED_ENGINE", "").strip()
    if not engine:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        try:
            with open(os.path.join(root, ".embed_engine"), encoding="utf-8") as f:
                engine = f.read().strip()
        except OSError:
            return  # no engine file -> default (fastembed/CPU); nothing to route
    if engine != "mlx":
        return
    venv_py = os.path.expanduser("~/.venvs/eidetic-mlx/bin/python3")
    if not os.path.exists(venv_py) or os.path.realpath(venv_py) == os.path.realpath(sys.executable):
        return  # venv absent (other machines) or already the venv interpreter
    os.environ["EIDETIC_MLX_REEXEC"] = "1"
    os.execv(venv_py, [venv_py, target or os.path.abspath(__file__), *sys.argv[1:]])


if __name__ == "__main__":
    _reexec_under_mlx_venv()
    sys.exit(main())
