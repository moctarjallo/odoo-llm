import base64
import logging

import numpy as np
from odoo import api, fields, models

_logger = logging.getLogger(__name__)


class LLMFaissChunkEmbedding(models.Model):
    _name = "llm.faiss.chunk.embedding"
    _description = "FAISS Vector Embedding for Knowledge Chunks"
    _rec_name = "chunk_id"

    chunk_id = fields.Many2one(
        "llm.knowledge.chunk",
        string="Chunk",
        required=True,
        ondelete="cascade",
        index=True,
    )
    collection_ids = fields.Many2many(
        "llm.knowledge.collection",
        string="Collections",
        related="chunk_id.collection_ids",
        store=False,
        readonly=True,
    )
    embedding_model_id = fields.Many2one(
        "llm.model",
        string="Embedding Model",
        domain="[('model_use', '=', 'embedding')]",
        required=True,
        ondelete="restrict",
        index=True,
    )
    embedding = fields.Binary(
        string="Vector Embedding (float32)",
        help="Embedding stored as raw float32 bytes; source of truth for FAISS rebuilds",
    )
    dimension = fields.Integer(string="Dimension", readonly=True)
    resource_id = fields.Many2one(
        related="chunk_id.resource_id", store=True, readonly=True, index=True
    )

    _sql_constraints = [
        (
            "unique_chunk_embedding_model",
            "UNIQUE(chunk_id, embedding_model_id)",
            "A chunk can only have one FAISS embedding per embedding model",
        ),
    ]

    def name_get(self):
        return [
            (
                r.id,
                f"{r.chunk_id.name or 'Chunk'} [{r.embedding_model_id.name or 'Model'}]",
            )
            for r in self
        ]

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            vector = vals.pop("vector", None)
            if vector is not None:
                arr = np.asarray(vector, dtype="float32")
                vals["embedding"] = base64.b64encode(arr.tobytes())
                vals["dimension"] = int(arr.shape[0])
            if not vals.get("embedding_model_id") and vals.get("chunk_id"):
                chunk = self.env["llm.knowledge.chunk"].browse(vals["chunk_id"])
                if chunk.collection_ids and chunk.collection_ids[0].embedding_model_id:
                    vals["embedding_model_id"] = chunk.collection_ids[
                        0
                    ].embedding_model_id.id
        return super().create(vals_list)

    def get_vector(self):
        self.ensure_one()
        if not self.embedding:
            return None
        return np.frombuffer(base64.b64decode(self.embedding), dtype="float32").copy()
