from unittest.mock import patch

from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestNomicAddress(TransactionCase):
    def _posted_to(self, name, **values):
        provider = self.env["llm.provider"].create(
            dict({"name": name, "service": "nomic", "api_key": "k"}, **values))
        model = self.env["llm.model"].create(
            {"name": "nomic-embed-text-v1.5", "provider_id": provider.id, "model_use": "embedding"})
        with patch("requests.Session.post") as post:
            post.return_value.json.return_value = {"embeddings": [[0.1]]}
            self.assertEqual(model.embedding(["a"]), [[0.1]])
        return post.call_args.args[0]

    def test_it_asks_nomic_unless_given_another_address(self):
        self.assertEqual(self._posted_to("Direct"), "https://api-atlas.nomic.ai/v1/embedding/text")
        self.assertEqual(self._posted_to("Through a gateway", api_base="https://gateway.test/ai/nomic/"),
                         "https://gateway.test/ai/nomic/v1/embedding/text")
