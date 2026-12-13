from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestAnthropicClient(TransactionCase):
    def _provider(self, **values):
        return self.env["llm.provider"].create(
            dict({"name": "Claude", "service": "anthropic", "api_key": "k"}, **values))

    def test_the_client_calls_anthropic_by_default(self):
        client = self._provider().anthropic_get_client()
        self.assertEqual(str(client.base_url).rstrip("/"), "https://api.anthropic.com")

    def test_the_client_calls_the_address_set_on_the_provider(self):
        client = self._provider(api_base="https://gateway.example/ai/anthropic").anthropic_get_client()
        self.assertEqual(str(client.base_url).rstrip("/"), "https://gateway.example/ai/anthropic")
