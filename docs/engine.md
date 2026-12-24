# Engine API v1

## What this is — and what it is not

The **Engine API** (`bin/engine.py`, `ENGINE_API = "1.1"`) is the versioned
seam over Eidetic's embedding / vector-store / search core. Memory, topic bases,
and your own consumers build on the *same* engine through one small public
surface, instead of reaching into private internals.

It **is** a module inside the installed tree with a stable, versioned contract.
It is **not** a pip package, **not** a network service, and **not** a separate
release cycle — it ships and versions with Eidetic. Everything else under `bin/`
is private and may change without notice; only the names in `engine.py` are the
contract.

## The three floors

```
┌─────────────────────────────────────────────────────────────┐
│  Personal memory (PUSH)   Topic bases (PULL)   Your consumer  │   floor 3: products
│      index.sh / search        base.py            (your skill) │
└───────────────┬───────────────────┬──────────────────┬───────┘
                │                   │                  │
                ▼                   ▼                  ▼
        ┌───────────────────────────────────────────────────┐
        │                  bin/engine.py                     │   floor 2: the door
        │  model_info · configure · embed_passages/query     │   (Engine API v1)
        │  open_index → Index(upsert/search/stamp/…) · rerank │
        └───────────────────────────┬───────────────────────┘
                                     ▼
        ┌───────────────────────────────────────────────────┐
        │        embed.py  ·  rerank.py   (private core)     │   floor 1: internals
        │   e5-large embedder · vectors.db · cross-encoder   │
        └───────────────────────────────────────────────────┘
```

New consumers go through the door and get the same drift guard and content hash as Eidetic's own search. Parts of Eidetic
still call the core directly.

## Quickstart

It needs [semantic search](settings.md#semantic-search). Start Python from the environment that holds the model runtime:

```bash
mkdir -p /tmp/demo && cd ~/.claude/memory-system/bin && ~/.venvs/eidetic-mlx/bin/python3
```

```python
import engine

engine.require("1")                       # guard the major version
engine.configure(provider="cpu", threads=8)   # long-lived-process-safe policy
print(engine.model_info())                # keys: engine_api, model, profile, dim, hash_scheme, fastembed

texts = ["incremental rebuild of the index",
         "политика ротации ключей"]        # any language the model covers
blobs = engine.embed_passages(texts)      # raises EngineUnavailable if the model is absent

idx = engine.open_index("/tmp/demo/vectors.db")
idx.upsert([{"chunk_id": 1, "path": "doc-1", "name": "rebuild-note",
             "section_heading": "note", "embedding": blobs[0],
             "content_hash": engine.content_hash("rebuild-note", "", texts[0], "note")}])
idx.stamp()                               # record model/dim stamps for the drift guard
for hit in idx.search("reindex rebuild", limit=3):
    print(round(hit["score"], 3), hit["path"], hit["name"])
idx.close()
```

Field names are the storage names, unmapped: **`path` = your stable key**,
**`section_heading` = your kind label**, `name` = a display label.

## Contract table

| Function | Promise | On an environment problem |
|---|---|---|
| `require(major)` | no-op if the ENGINE_API major matches | raises `EngineUnavailable` on mismatch |
| `model_info()` | pure metadata; never loads the model | never raises |
| `configure(provider, threads)` | sets provider and threads for the next model loads in this process; `provider` counts only for the fastembed embedder, `threads` is capped by the [resource budget](resource-budget.md) | never raises |
| `embedding_text` / `content_hash` | canonical text composition / the sole hash authority (model-free) | never raises |
| `embed_passages(texts)` | index-time float32 blobs (dim = `model_info()["dim"]`) | **raises `EngineUnavailable`** — a builder must never write nothing |
| `embed_query(text)` | query-time vector (advanced) | **raises `EngineUnavailable`** |
| `acquire_build_lock(path)` | exclusive build lock handle, or `None` if held | never raises |
| `open_index(path)` | opens or creates the index; the parent folder must exist | sqlite errors propagate |
| `Index.upsert/delete/existing_hashes/stamp/stats` | build + doctor primitives | sqlite errors propagate (a build failure is loud) |
| `Index.search(query, limit)` | drift-guarded cosine hits | **SOFT**: `[]` + one stderr reason on a missing model or stamp drift |
| `rerank(query, docs)` | cross-encoder scores aligned with `docs` | **SOFT**: `[]` + one stderr reason (once per process) |

The rule of thumb: **reads degrade, builds shout.** `Index.search` without
a model returns an empty list, so a consumer brings its own fallback; a build
that cannot embed refuses loudly rather than writing an empty index.

## Versioning and drift stamps

`ENGINE_API` is `MAJOR.MINOR`.

- **MAJOR bumps** on any break: a renamed/removed export, a changed signature or
  semantics, or a storage-schema change to the vector store.
- **MINOR bumps** are additive only (new functions/fields that do not disturb
  existing callers).

`Index.stamp()` records the embedder identity (model / dim / hash-scheme /
fastembed version) into the index. `Index.search` compares those stamps against
the live embedder and, on a mismatch (someone changed the model or upgraded
fastembed under a built index), returns no hits with a one-line reason instead of
silently scoring meaningless cosines. To rebuild your own
index, embed every row again and call `stamp()`; `index.sh --full` rebuilds only
Eidetic's.

**Known limit:** `Index.stamp()` does not record the engine `mlx`. With `mlx` as the
active engine, `Index.search` therefore takes the index for a foreign one and
returns no hits. Set `EIDETIC_EMBED_ENGINE=fastembed` for a consumer of this API.

## Limits (v1.1)

The v1.1 surface adds query-side batch embedding, nearest-neighbor lookup, and
the active embedding profile without breaking v1.0 callers. It remains a
low-level in-process Core/legacy API: `open_index(path)` deliberately exposes a
consumer-owned vector-store path and storage-shaped fields. New external SDK
consumers therefore use the logical-index JSONL contract from ADR 0003 instead
of promoting this path-based API across the repository boundary.

## Who uses it

Outside this repository a search over a task tracker uses this API: `configure` → `open_index` → `existing_hashes` for the
incremental difference → `upsert` and `stamp` → `search`, with `rerank` as an optional last pass. Because the default
model is multilingual, a question in one language can find a task written in another.
