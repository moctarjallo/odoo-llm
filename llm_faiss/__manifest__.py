{
    "name": "LLM FAISS",
    "summary": "Vector search capabilities using FAISS",
    "description": """
        Implements vector storage and search capabilities for Odoo using FAISS.

        Features:
        - In-process FAISS indexes (Flat, IVFFlat, IVFPQ, HNSW)
        - Embeddings kept in PostgreSQL as source of truth; FAISS index
          files are derived, persisted and rebuildable
        - Per-collection indexes keyed by embedding model
        - Cosine similarity search compatible with llm_store API
    """,
    "category": "Technical",
    "version": "18.0.1.0.0",
    "author": "Apexive Solutions LLC",
    "website": "https://github.com/apexive/odoo-llm",
    "depends": ["llm", "llm_knowledge", "llm_store"],
    "external_dependencies": {
        "python": ["faiss", "numpy"],
    },
    "data": [
        "security/ir.model.access.csv",
        "views/llm_faiss_chunk_embedding_views.xml",
        "views/llm_store_views.xml",
        "views/menu_views.xml",
    ],
    "installable": True,
    "application": False,
    "auto_install": False,
    "license": "LGPL-3",
}
