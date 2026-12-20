import tempfile

from odoo.tests import TransactionCase

from ..models.faiss_index_manager import FaissIndexManager


class TestFaissManager(TransactionCase):
    def _manager_with_vectors(self, index_type="flat"):
        manager = FaissIndexManager()
        tmp = tempfile.mkdtemp()
        config = {"index_type": index_type, "nlist": 4, "nprobe": 2}
        handle = manager.get_handle(tmp, "testdb", 1, 1, config)
        vectors = [
            [1.0, 0.0, 0.0, 0.0],
            [0.9, 0.1, 0.0, 0.0],
            [0.0, 1.0, 0.0, 0.0],
        ]
        manager.rebuild(handle, vectors, [10, 11, 12], dimension=4)
        return manager, handle

    def test_search_ranks_nearest_first(self):
        manager, handle = self._manager_with_vectors()
        results = manager.search(handle, [1.0, 0.0, 0.0, 0.0], limit=2, min_similarity=0.5)
        self.assertEqual([r["id"] for r in results], [10, 11])
        self.assertGreater(results[0]["score"], results[1]["score"])

    def test_min_similarity_filters(self):
        manager, handle = self._manager_with_vectors()
        # cos([0.9,0.1,0,0],[1,0,0,0]) ~= 0.994, so 0.995 keeps only the exact match
        results = manager.search(handle, [1.0, 0.0, 0.0, 0.0], limit=10, min_similarity=0.995)
        self.assertEqual([r["id"] for r in results], [10])

    def test_remove_then_search(self):
        manager, handle = self._manager_with_vectors()
        manager.remove(handle, [10])
        results = manager.search(handle, [1.0, 0.0, 0.0, 0.0], limit=10, min_similarity=0.0)
        self.assertNotIn(10, [r["id"] for r in results])

    def test_persist_and_reload_in_new_manager(self):
        manager, handle = self._manager_with_vectors()
        fresh = FaissIndexManager()
        reloaded = fresh.get_handle(
            handle.path.rsplit("/", 1)[0], "testdb", 1, 1, handle.config
        )
        fresh.ensure_loaded(reloaded, dimension=4)
        results = fresh.search(reloaded, [0.0, 1.0, 0.0, 0.0], limit=1, min_similarity=0.5)
        self.assertEqual(results[0]["id"], 12)

    def test_ivfflat_search(self):
        manager, handle = self._manager_with_vectors(index_type="ivfflat")
        results = manager.search(handle, [1.0, 0.0, 0.0, 0.0], limit=1, min_similarity=0.5)
        self.assertEqual(results[0]["id"], 10)
