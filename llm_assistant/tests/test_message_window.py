from unittest.mock import patch

from odoo.tests.common import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestMessageWindow(TransactionCase):
    """A queued generation rewrites its tool message when the result comes: the window must
    keep the call and its result together, else Anthropic answers 400 (SMA-53, 2026-12-29)."""

    def setUp(self):
        super().setUp()
        provider_model = self.env["llm.provider"]
        with patch.object(
            type(provider_model),
            "_get_available_services",
            return_value=[("test", "Test")],
        ):
            provider = provider_model.create(
                {"name": "Window provider", "service": "test"}
            )
        model = self.env["llm.model"].create(
            {"name": "window-model", "provider_id": provider.id, "model_use": "chat"}
        )
        self.thread = self.env["llm.thread"].create(
            {"name": "Window test", "provider_id": provider.id, "model_id": model.id}
        )

    def _call(self, call_id):
        """An assistant tool call and its result, saved in one transaction as a turn is."""
        call = self.thread.message_post(
            body="",
            llm_role="assistant",
            body_json={
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": "probe", "arguments": "{}"},
                    }
                ]
            },
        )
        result = self.thread.message_post(
            body="",
            llm_role="tool",
            body_json={"tool_call_id": call_id, "tool_name": "probe", "result": {}},
        )
        return call, result

    def test_a_rewritten_result_stays_after_its_call(self):
        generate, generated = self._call("generate")
        send, sent = self._call("send")
        # The queue writes the generation's result an instant later.
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE mail_message SET write_date = write_date + interval '1 minute' WHERE id = %s",
            [generated.id],
        )
        self.env.invalidate_all()
        window = self.thread.get_llm_messages(limit=0)
        self.assertEqual(window.ids, [generate.id, generated.id, send.id, sent.id])
        self.assertEqual(self.thread.get_latest_llm_message(), sent)

    def test_a_result_whose_call_is_cut_off_is_dropped_anywhere(self):
        generate, generated = self._call("generate")
        send, sent = self._call("send")
        window = self.thread._sanitize_message_window(send | sent | generated)
        self.assertNotIn(generated, window)
        self.assertEqual(window.ids, [send.id, sent.id])
