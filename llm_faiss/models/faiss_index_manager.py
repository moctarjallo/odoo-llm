import hashlib
import json
import logging
import os
import threading

import numpy as np

try:
    import faiss
except ImportError:  # pragma: no cover
    faiss = None

_logger = logging.getLogger(__name__)


def _require_faiss():
    if faiss is None:
        raise ImportError(
            "faiss is not installed. Install faiss-cpu (or faiss-gpu) "
            "to use the llm_faiss vector store."
        )
    return faiss


def normalize_vectors(vectors):
    """Return a float32 C-contiguous copy, L2-normalized in place."""
    faiss_mod = _require_faiss()
    arr = np.array(vectors, dtype="float32", copy=True)
    if arr.ndim == 1:
        arr = arr.reshape(1, -1)
    arr = np.ascontiguousarray(arr)
    faiss_mod.normalize_L2(arr)
    return arr


class FaissIndexHandle:
    def __init__(self, key, path, config):
        self.key = key
        self.path = path
        self.config = dict(config or {})
        self.index = None
        self.dimension = None
        self.lock = threading.RLock()
        self.loaded_mtime = None


class FaissIndexManager:
    """Process-wide registry of FAISS indexes, one per (db, collection, model)."""

    def __init__(self):
        self._handles = {}
        self._lock = threading.RLock()

    # -- paths / config -------------------------------------------------
    @staticmethod
    def index_path(base_dir, dbname, collection_id, embedding_model_id):
        safe_db = "".join(c if c.isalnum() or c in "_.-" else "_" for c in dbname)
        name = f"db_{safe_db}_col_{collection_id}_model_{embedding_model_id}.index"
        return os.path.join(base_dir, name)

    @staticmethod
    def _meta_path(index_file):
        return index_file + ".meta.json"

    @staticmethod
    def _fingerprint(config, dimension):
        payload = json.dumps(
            {"config": config or {}, "dimension": dimension}, sort_keys=True
        )
        return hashlib.sha256(payload.encode()).hexdigest()

    # -- factory ----------------------------------------------------------
    def _effective_pq_m(self, dimension, pq_m):
        m = min(int(pq_m or 8), int(dimension))
        while m > 1 and dimension % m:
            m -= 1
        return max(m, 1)

    def _factory_string(self, dimension, config):
        index_type = (config or {}).get("index_type") or "flat"
        nlist = int((config or {}).get("nlist") or 100)
        if index_type == "ivfflat":
            return f"IDMap,IVF{nlist},Flat"
        if index_type == "ivfpq":
            pq_m = self._effective_pq_m(dimension, (config or {}).get("pq_m"))
            return f"IDMap,IVF{nlist},PQ{pq_m}"
        if index_type == "hnsw":
            hnsw_m = int((config or {}).get("hnsw_m") or 32)
            return f"IDMap,HNSW{hnsw_m}"
        return "IDMap,Flat"

    def _new_index(self, dimension, config):
        faiss_mod = _require_faiss()
        factory = self._factory_string(dimension, config)
        try:
            return faiss_mod.index_factory(
                int(dimension), factory, faiss_mod.METRIC_INNER_PRODUCT
            )
        except Exception:
            if (config or {}).get("index_type") == "hnsw":
                hnsw_m = int((config or {}).get("hnsw_m") or 32)
                base = faiss_mod.IndexHNSWFlat(
                    int(dimension), hnsw_m, faiss_mod.METRIC_INNER_PRODUCT
                )
                return faiss_mod.IndexIDMap(base)
            raise

    @staticmethod
    def _remove_ids(index, ids):
        faiss_mod = _require_faiss()
        arr = np.array(list(ids), dtype="int64")
        if not len(arr):
            return
        try:
            selector = faiss_mod.IDSelectorBatch(arr)
        except TypeError:
            selector = faiss_mod.IDSelectorBatch(len(arr), faiss_mod.swig_ptr(arr))
        index.remove_ids(selector)

    def _maybe_gpu(self, index, config):
        if not (config or {}).get("use_gpu"):
            return index
        faiss_mod = _require_faiss()
        try:
            res = faiss_mod.StandardGpuResources()
            return faiss_mod.index_cpu_to_gpu(res, 0, index)
        except Exception as e:  # pragma: no cover
            _logger.warning("FAISS GPU unavailable, using CPU: %s", e)
            return index

    def _to_cpu(self, index):
        faiss_mod = _require_faiss()
        try:
            return faiss_mod.index_gpu_to_cpu(index)
        except Exception:
            return index

    # -- lifecycle --------------------------------------------------------
    def get_handle(self, base_dir, dbname, collection_id, embedding_model_id, config):
        key = (dbname, int(collection_id), int(embedding_model_id))
        with self._lock:
            handle = self._handles.get(key)
            if handle is None:
                path = self.index_path(
                    base_dir, dbname, collection_id, embedding_model_id
                )
                handle = FaissIndexHandle(key, path, config)
                self._handles[key] = handle
            else:
                handle.config = dict(config or {})
            return handle

    def ensure_loaded(self, handle, dimension=None):
        """Load from disk, or create an empty index. Returns the handle."""
        with handle.lock:
            if handle.index is not None:
                self._reload_if_newer(handle)
                if dimension and handle.dimension and dimension != handle.dimension:
                    raise ValueError(
                        f"Dimension mismatch for {handle.path}: "
                        f"index={handle.dimension} requested={dimension}"
                    )
                return handle
            faiss_mod = _require_faiss()
            meta = self._read_meta(handle)
            file_dim = meta.get("dimension") if meta else None
            wanted_dim = dimension or file_dim
            if os.path.exists(handle.path) and wanted_dim:
                fingerprint = self._fingerprint(handle.config, wanted_dim)
                if meta and meta.get("fingerprint") not in (None, fingerprint):
                    _logger.info("FAISS config changed for %s, rebuilding", handle.path)
                else:
                    try:
                        index = faiss_mod.read_index(handle.path)
                        handle.index = self._maybe_gpu(index, handle.config)
                        handle.dimension = wanted_dim
                        handle.loaded_mtime = os.path.getmtime(handle.path)
                        return handle
                    except Exception as e:
                        _logger.warning("Failed to load %s (%s), recreating", handle.path, e)
            if not wanted_dim:
                return handle  # cannot create yet; caller supplies dimension later
            handle.index = self._maybe_gpu(
                self._new_index(wanted_dim, handle.config), handle.config
            )
            handle.dimension = wanted_dim
            self.persist(handle)
            return handle

    def _reload_if_newer(self, handle):
        try:
            mtime = os.path.getmtime(handle.path)
        except OSError:
            return
        if handle.loaded_mtime and mtime <= handle.loaded_mtime:
            return
        faiss_mod = _require_faiss()
        try:
            index = faiss_mod.read_index(handle.path)
            handle.index = self._maybe_gpu(index, handle.config)
            handle.loaded_mtime = mtime
            _logger.info("Reloaded FAISS index %s (changed on disk)", handle.path)
        except Exception as e:
            _logger.warning("Reload of %s failed: %s", handle.path, e)

    def _read_meta(self, handle):
        try:
            with open(self._meta_path(handle.path), encoding="utf-8") as fh:
                return json.load(fh)
        except Exception:
            return {}

    def persist(self, handle):
        if handle.index is None:
            return False
        faiss_mod = _require_faiss()
        os.makedirs(os.path.dirname(handle.path) or ".", exist_ok=True)
        tmp = handle.path + ".tmp"
        faiss_mod.write_index(self._to_cpu(handle.index), tmp)
        os.replace(tmp, handle.path)
        meta = {
            "dimension": handle.dimension,
            "config": handle.config,
            "fingerprint": self._fingerprint(handle.config, handle.dimension),
            "ntotal": int(handle.index.ntotal),
        }
        tmp_meta = self._meta_path(handle.path) + ".tmp"
        with open(tmp_meta, "w", encoding="utf-8") as fh:
            json.dump(meta, fh)
        os.replace(tmp_meta, self._meta_path(handle.path))
        try:
            handle.loaded_mtime = os.path.getmtime(handle.path)
        except OSError:
            pass
        return True

    def drop(self, handle):
        with self._lock:
            self._handles.pop(handle.key, None)
        with handle.lock:
            handle.index = None
            for path in (handle.path, self._meta_path(handle.path)):
                try:
                    os.remove(path)
                except OSError:
                    pass

    # -- training / mutation ------------------------------------------------
    def _sub_index(self, handle):
        index = handle.index
        return getattr(index, "index", index)

    def _train_if_needed(self, handle, vectors):
        if handle.index is None or handle.index.is_trained:
            return
        train_vecs = vectors
        # IVF k-means wants a reasonable sample; repeat small sets.
        nlist = int(handle.config.get("nlist") or 100)
        if len(train_vecs) < nlist and len(train_vecs):
            reps = (nlist // max(len(train_vecs), 1)) + 1
            train_vecs = np.tile(train_vecs, (reps, 1))[: max(nlist, len(train_vecs))]
        handle.index.train(np.ascontiguousarray(train_vecs, dtype="float32"))

    def rebuild(self, handle, vectors, ids, dimension=None):
        dim = dimension or (len(vectors[0]) if vectors else handle.dimension)
        if not dim:
            return handle
        with handle.lock:
            handle.index = self._maybe_gpu(
                self._new_index(dim, handle.config), handle.config
            )
            handle.dimension = dim
            if vectors:
                arr = normalize_vectors(vectors)
                self._train_if_needed(handle, arr)
                handle.index.add_with_ids(
                    arr, np.array(ids, dtype="int64")
                )
            self.persist(handle)
            return handle

    def add(self, handle, vectors, ids):
        if not vectors:
            return handle
        arr = normalize_vectors(vectors)
        dimension = arr.shape[1]
        self.ensure_loaded(handle, dimension=dimension)
        if handle.index is None:
            raise ValueError("FAISS index could not be created (no dimension)")
        with handle.lock:
            try:
                self._remove_ids(handle.index, ids)
            except Exception as e:
                _logger.debug("FAISS remove-before-add skipped: %s", e)
            self._train_if_needed(handle, arr)
            handle.index.add_with_ids(arr, np.array(ids, dtype="int64"))
            self.persist(handle)
        return handle

    def remove(self, handle, ids):
        if not ids:
            return True
        self.ensure_loaded(handle)
        if handle.index is None:
            return True
        with handle.lock:
            try:
                self._remove_ids(handle.index, ids)
            except Exception as e:
                _logger.warning(
                    "FAISS remove_ids failed for %s (%s); index rebuild recommended",
                    handle.path,
                    e,
                )
                return False
            self.persist(handle)
        return True

    # -- search -------------------------------------------------------------
    def search(self, handle, query_vector, limit=10, offset=0, min_similarity=0.5):
        self.ensure_loaded(handle)
        if handle.index is None or not handle.index.ntotal:
            return []
        query = normalize_vectors(query_vector)
        if query.shape[1] != handle.dimension:
            raise ValueError(
                f"Query dimension {query.shape[1]} != index dimension {handle.dimension}"
            )
        with handle.lock:
            sub = self._sub_index(handle)
            if hasattr(sub, "nprobe"):
                sub.nprobe = int(handle.config.get("nprobe") or 10)
            k = int(limit) + int(offset)
            scores, ids = handle.index.search(query, k)
        results = []
        for chunk_id, score in zip(ids[0], scores[0]):  # noqa: B905
            if int(chunk_id) == -1:
                continue
            score = float(score)
            if score < min_similarity:
                continue
            results.append({"id": int(chunk_id), "score": score, "metadata": {}})
        return results[int(offset):]


MANAGER = FaissIndexManager()
