# LLM FAISS Integration

FAISS-backed vector storage for Odoo LLM (in-process, file-persisted).

**Module Type:** Vector Store (FAISS / local files)

## Architecture

```
llm_knowledge / llm_assistant (RAG)
        -> llm_store (Vector Store API, _dispatch by service name)
        -> llm_faiss (this module, service = "faiss")
        -> PostgreSQL (llm.faiss.chunk.embedding, source of truth)
        + FAISS index files (derived, rebuildable, one per collection+model)
```

## Installation

```bash
pip install faiss-cpu  # or faiss-gpu
odoo-bin -d your_db -i llm_knowledge,llm_faiss
```

Auto-installed: `llm`, `llm_knowledge`, `llm_store`. Requirements: Odoo 18.0+, `faiss`, `numpy`. No PostgreSQL extension and no extra server.

## Why FAISS vs pgvector?

| Feature | llm_faiss | llm_pgvector |
|---|---|---|
| Server | None (in-process) | PostgreSQL + pgvector |
| Persistence | .index files + Postgres embeddings | Postgres only |
| Scale | Fits in RAM | Moderate datasets |
| Best for | No-extension installs, fast local search | Simple RAG on existing DB |

## Features

- Flat (exact), IVFFlat, IVFPQ and HNSW indexes, cosine via normalized inner product
- Score semantics match pgvector: higher is more similar, `min_similarity` filter
- Postgres is source of truth; a lost/stale index file is rebuilt automatically
- Per-collection index files: `<data_dir>/llm_faiss/db_<db>_col_<id>_model_<id>.index`
- Multi-worker: a worker reloads its in-memory index when the file changes on disk

## Configuration

1. Install the module.
2. Configure a vector store in **LLM > Configuration > Vector Stores**, service `FAISS`.
3. Pick index type / nlist / nprobe / PQ / HNSW options, optionally an index directory.
4. Use it as the store on a knowledge collection. `create_index` rebuilds from Postgres.

## Caveats

- RAM-bound; each Odoo worker holds its own copy of loaded indexes.
- HNSW `remove_ids` is best-effort in FAISS; rebuild the index if deletes misbehave.
- IVF/PQ indexes are trained on first insert/rebuild vectors.

## License

LGPL-3
