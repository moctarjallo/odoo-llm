import tempfile
from pathlib import Path
from unittest.mock import patch

from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestSkillIndexing(TransactionCase):
    """A skill is 'ready' once its vector is stored; until then each sync tries again."""

    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        skill = Path(folder.name, "greeting")
        skill.mkdir()
        (skill / "SKILL.md").write_text("---\nname: greeting\ndescription: Says hello\n---\nHello")
        provider = self.env["llm.provider"].create({"name": "Skill indexing test", "service": "ollama"})
        self.model = self.env["llm.model"].create(
            {"name": "embed-test", "provider_id": provider.id, "model_use": "embedding"})
        store = self.env["llm.store"].search([("service", "=", "pgvector")], limit=1) \
            or self.env["llm.store"].create({"name": "Pg", "service": "pgvector"})
        self.vectors = patch.object(type(self.model), "embedding", autospec=True)
        self.embedding = self.vectors.start()
        self.addCleanup(self.vectors.stop)
        self.embedding.side_effect = lambda model, texts: [[0.1, 0.2, 0.3]] * (
            1 if isinstance(texts, str) else len(texts))
        # embed_resources commits each batch.
        commit = patch.object(type(self.env.cr), "commit", lambda cr: None)
        commit.start()
        self.addCleanup(commit.stop)
        collection = self.env["llm.knowledge.collection"].create(
            {"name": "Skills test", "store_id": store.id, "embedding_model_id": self.model.id})
        self.loader = self.env["llm.skills.loader"].create(
            {"name": "Test", "collection_id": collection.id, "skills_path": folder.name})

    def _resource(self):
        skill = self.env["llm.skill"].search([("loader_id", "=", self.loader.id)])
        return self.env["llm.resource"].search(
            [("model_id.model", "=", "llm.skill"), ("res_id", "=", skill.id)])

    def _vectors(self):
        return self.env["llm.knowledge.chunk.embedding"].search_count(
            [("chunk_id.resource_id", "=", self._resource().id)])

    def _sync(self, works):
        works_as = self.embedding.side_effect
        if not works:
            self.embedding.side_effect = ValueError("403")
            with self.assertLogs("odoo.addons.llm_knowledge.models.llm_knowledge_collection", "ERROR"):
                self.loader._sync_skills()
            self.embedding.side_effect = works_as
        else:
            self.loader._sync_skills()

    def test_a_refused_skill_is_not_ready_and_is_indexed_at_the_next_sync(self):
        self._sync(works=False)
        self.assertEqual((self._resource().state, self._vectors()), ("chunked", 0))

        self._sync(works=True)
        self.assertEqual((self._resource().state, self._vectors()), ("ready", 1))

        self.embedding.reset_mock()
        self._sync(works=True)
        self.assertFalse([call for call in self.embedding.call_args_list if call.args[1] == ["Says hello"]])

    def test_a_skill_once_called_ready_without_a_vector_is_repaired(self):
        self._sync(works=False)
        self._resource().state = "ready"
        self._sync(works=True)
        self.assertEqual(self._vectors(), 1)
