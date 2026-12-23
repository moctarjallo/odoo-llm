from unittest.mock import patch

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

    def _thinking_params(self, model_name, **kwargs):
        provider = self._provider(name="Claude %s" % model_name)
        model = self.env["llm.model"].create(
            {"name": model_name, "provider_id": provider.id, "model_use": "chat"})
        sent = {}
        with patch.object(type(provider), "_anthropic_process_response",
                          lambda self, params, model=None: sent.update(params)):
            provider.anthropic_chat(self.env["mail.message"], model=model, extended_thinking=True, **kwargs)
        return sent

    def test_current_models_think_adaptively(self):
        for name in ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5",
                     "claude-fable-5-2", "claude-opus-4-6"):
            self.assertEqual(self._thinking_params(name)["thinking"], {"type": "adaptive"}, name)

    def test_older_models_get_a_budget_below_the_answer_limit(self):
        for name in ("claude-haiku-4-5", "claude-sonnet-4-5-20250929", "claude-3-7-sonnet-20250219"):
            params = self._thinking_params(name)
            self.assertEqual(params["thinking"]["type"], "enabled", name)
            self.assertLess(params["thinking"]["budget_tokens"], params["max_tokens"], name)

    def test_every_claude_model_reads_images_and_pdfs(self):
        provider = self._provider()
        for name in ("claude-sonnet-5-6", "claude-haiku-5-5", "claude-fable-5-2", "claude-opus-5-5"):
            details = provider._anthropic_parse_model(type("Model", (), {"id": name})())["details"]
            self.assertEqual(provider._determine_model_use(name, details["capabilities"]), "multimodal", name)

    def test_a_multimodal_model_answers_chat_requests(self):
        provider = self._provider()
        model = self.env["llm.model"].create(
            {"name": "claude-sonnet-5-6", "provider_id": provider.id, "model_use": "multimodal"})
        self.assertEqual(provider.get_model(model_use="chat"), model)
