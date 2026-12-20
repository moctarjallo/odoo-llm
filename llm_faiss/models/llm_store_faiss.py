import logging
import os

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import config as odoo_config

from .faiss_index_manager import MANAGER

_logger = logging.getLogger(__name__)


class LLMStoreFaiss(models.Model):
    _inherit = "llm.store"
    _description = "FAISS Store Implementation"

    @api.model
    def _get_available_services(self):
        services = super()._get_available_services()
        return services + [("faiss", "FAISS")]

    faiss_index_type = fields.Selection(
        [
            ("flat", "Flat (exact)"),
            ("ivfflat", "IVFFlat (faster search)"),
            ("ivfpq", "IVFPQ (compressed)"),
            ("hnsw", "HNSW (balanced)"),
        ],
        string="FAISS Index Type",
        default="flat",
        help="FAISS index factory to use per collection",
    )
    faiss_nlist = fields.Integer(string="FAISS nlist (IVF)", default=100)
    faiss_nprobe = fields.Integer(string="FAISS nprobe (IVF search)", default=10)
    faiss_pq_m = fields.Integer(string="FAISS PQ sub-quantizers", default=8)
    faiss_hnsw_m = fields.Integer(string="FAISS HNSW M", default=32)
    faiss_use_gpu = fields.Boolean(string="FAISS Use GPU", default=False)
    faiss_index_dir = fields.Char(
        string="FAISS Index Directory",
        help="Override directory for .index files. Default: <data_dir>/llm_faiss/<db>",
    )

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _faiss_config(self):
        self.ensure_one()
        return {
            "index_type": self.faiss_index_type or "flat",
            "nlist": self.faiss_nlist or 100,
            "nprobe": self.faiss_nprobe or 10,
            "pq_m": self.faiss_pq_m or 8,
            "hnsw_m": self.faiss_hnsw_m or 32,
            "use_gpu": bool(self.faiss_use_gpu),
        }

    def _faiss_base_dir(self):
        self.ensure_one()
        if self.faiss_index_dir:
            return self.faiss_index_dir
        data_dir = odoo_config.get("data_dir") or "/tmp/odoo"
        return os.path.join(data_dir, "llm_faiss")

    def _faiss_handle(self, collection):
        return MANAGER.get_handle(
            self._faiss_base_dir(),
            self.env.cr.dbname,
            collection.id,
            collection.embedding_model_id.id,
            self._faiss_config(),
        )

    def _faiss_collection(self, collection_id):
        collection = self.env["llm.knowledge.collection"].browse(collection_id)
        if not collection.exists() or not collection.embedding_model_id:
            return None
        return collection

    def _faiss_embeddings_for_collection(self, collection):
        chunk_ids = collection.chunk_ids.ids
        if not chunk_ids:
            return self.env["llm.faiss.chunk.embedding"]
        return self.env["llm.faiss.chunk.embedding"].search(
            [
                ("chunk_id", "in", chunk_ids),
                ("embedding_model_id", "=", collection.embedding_model_id.id),
            ]
        )

    def _faiss_rebuild(self, collection, dimension=None):
        handle = self._faiss_handle(collection)
        records = self._faiss_embeddings_for_collection(collection)
        vectors, ids = [], []
        for rec in records:
            vec = rec.get_vector()
            if vec is not None:
                vectors.append(vec)
                ids.append(rec.chunk_id.id)
        dim = dimension or (len(vectors[0]) if vectors else None)
        if not dim:
            # Try to infer from a sample embedding, like llm_pgvector does.
            try:
                sample = collection.embedding_model_id.embedding("")[0]
                dim = len(sample) if sample else None
            except Exception as e:
                _logger.warning("FAISS: cannot infer dimension: %s", e)
        if dim:
            MANAGER.rebuild(handle, vectors, ids, dimension=dim)
        return handle

    def _faiss_shared_elsewhere(self, chunk, collection, embedding_model_id):
        others = chunk.collection_ids - collection
        return any(
            c.embedding_model_id.id == embedding_model_id
            and c.store_id.service == "faiss"
            for c in others
        )

    # ------------------------------------------------------------------
    # Store Interface Implementation (faiss_* dispatched by llm.store)
    # ------------------------------------------------------------------
    def faiss_sanitize_collection_name(self, name):
        return name

    def faiss_collection_exists(self, collection_id):
        self.ensure_one()
        collection = self._faiss_collection(collection_id)
        if not collection:
            return False
        handle = self._faiss_handle(collection)
        return bool(os.path.exists(handle.path))

    def faiss_create_collection(self, collection_id, dimension=None, metadata=None, **kwargs):
        self.ensure_one()
        collection = self._faiss_collection(collection_id)
        if not collection:
            _logger.warning("FAISS: collection %s does not exist", collection_id)
            return False
        # Create/rebuild the index; dimension may stay unknown until first insert.
        self._faiss_rebuild(collection, dimension=dimension)
        return True

    def faiss_delete_collection(self, collection_id):
        self.ensure_one()
        collection = self.env["llm.knowledge.collection"].browse(collection_id)
        if not collection.exists():
            return True
        if collection.embedding_model_id:
            embedding_model_id = collection.embedding_model_id.id
            MANAGER.drop(self._faiss_handle(collection))
            chunks = self.env["llm.knowledge.chunk"].search(
                [("collection_ids", "in", [collection_id])]
            )
            to_delete = [
                c.id
                for c in chunks
                if not self._faiss_shared_elsewhere(c, collection, embedding_model_id)
            ]
            if to_delete:
                self.env["llm.faiss.chunk.embedding"].search(
                    [
                        ("chunk_id", "in", to_delete),
                        ("embedding_model_id", "=", embedding_model_id),
                    ]
                ).unlink()
        return True

    def faiss_list_collections(self, **kwargs):
        self.ensure_one()
        base = self._faiss_base_dir()
        if not os.path.isdir(base):
            return []
        prefix = f"db_{self.env.cr.dbname}_col_"
        found = []
        for name in os.listdir(base):
            if name.startswith(prefix) and name.endswith(".index"):
                try:
                    found.append(int(name[len(prefix):].split("_model_")[0]))
                except (ValueError, IndexError):
                    continue
        return sorted(set(found))

    def faiss_create_index(self, collection_id, index_type=None, **kwargs):
        """Rebuild the FAISS index for a collection from stored embeddings."""
        self.ensure_one()
        collection = self._faiss_collection(collection_id)
        if not collection:
            return False
        self._faiss_rebuild(collection)
        return True

    def faiss_insert_vectors(self, collection_id, vectors, metadata=None, ids=None, **kwargs):
        self.ensure_one()
        if not ids or len(ids) != len(vectors):
            raise UserError(_("Must provide chunk IDs matching the vectors"))
        collection = self._faiss_collection(collection_id)
        if not collection:
            return False
        embedding_model_id = collection.embedding_model_id.id

        # Source of truth in Postgres (mirrors llm_pgvector replace-on-update).
        self.env["llm.faiss.chunk.embedding"].search(
            [
                ("chunk_id", "in", list(ids)),
                ("embedding_model_id", "=", embedding_model_id),
            ]
        ).unlink()
        if vectors:
            self.env["llm.faiss.chunk.embedding"].create(
                [
                    {
                        "chunk_id": chunk_id,
                        "embedding_model_id": embedding_model_id,
                        "vector": list(vector),
                    }
                    for chunk_id, vector in zip(ids, vectors)  # noqa: B905
                ]
            )
        handle = self._faiss_handle(collection)
        MANAGER.add(handle, [list(v) for v in vectors], list(ids))
        return True

    def faiss_delete_vectors(self, collection_id, ids, **kwargs):
        self.ensure_one()
        if ids is None:
            return False
        collection = self._faiss_collection(collection_id)
        if not collection:
            return False
        embedding_model_id = collection.embedding_model_id.id
        MANAGER.remove(self._faiss_handle(collection), list(ids))

        chunks = self.env["llm.knowledge.chunk"].browse(list(ids))
        to_delete = [
            c.id
            for c in chunks
            if not self._faiss_shared_elsewhere(c, collection, embedding_model_id)
        ]
        if to_delete:
            self.env["llm.faiss.chunk.embedding"].search(
                [
                    ("chunk_id", "in", to_delete),
                    ("embedding_model_id", "=", embedding_model_id),
                ]
            ).unlink()
        return True

    def faiss_search_vectors(
        self,
        collection_id,
        query_vector,
        limit=10,
        filter=None,
        offset=0,
        query_operator="<=>",
        min_similarity=0.5,
    ):
        """Cosine search; score is cosine similarity (normalized inner product).

        Returns list of dicts with 'id', 'score' and 'metadata', like pgvector.
        """
        self.ensure_one()
        collection = self._faiss_collection(collection_id)
        if not collection:
            return []
        if query_operator not in ("<=>", "<->", "<#>", None):
            _logger.warning("FAISS: unsupported operator %s, using cosine", query_operator)
        handle = self._faiss_handle(collection)
        MANAGER.ensure_loaded(handle, dimension=len(query_vector))
        # First use on this worker / lost file: rebuild from Postgres.
        if handle.index is not None and not handle.index.ntotal:
            records = self._faiss_embeddings_for_collection(collection)
            if records:
                self._faiss_rebuild(collection, dimension=len(query_vector))
        try:
            return MANAGER.search(
                handle,
                query_vector,
                limit=limit or 10,
                offset=offset or 0,
                min_similarity=min_similarity if min_similarity is not None else 0.5,
            )
        except ValueError as e:
            _logger.warning("FAISS search failed for collection %s: %s", collection_id, e)
            return []
