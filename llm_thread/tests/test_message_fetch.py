from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestMessageFetch(TransactionCase):
    """Odoo 19 passes the thread to _message_fetch as `thread=`, with no domain."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.channel = cls.env["discuss.channel"].create({"name": "Fetch test"})
        cls.channel.message_post(body="Hello", message_type="comment")
        provider = cls.env["llm.provider"].create({"name": "Test", "service": "anthropic"})
        model = cls.env["llm.model"].create({"name": "test-model", "provider_id": provider.id, "model_use": "chat"})
        cls.thread = cls.env["llm.thread"].create({"name": "Fetch test", "provider_id": provider.id, "model_id": model.id})
        cls.thread.message_post(body="Asked", llm_role="user")
        cls.thread.message_post(body="Thread renamed", message_type="notification")

    def _bodies(self, thread):
        messages = self.env["mail.message"]._message_fetch(domain=None, thread=thread)["messages"]
        return [str(body) for body in messages.mapped("body")]

    def test_a_discuss_channel_still_loads_its_messages(self):
        self.assertTrue(any("Hello" in body for body in self._bodies(self.channel)))

    def test_an_ai_conversation_shows_only_its_llm_messages(self):
        bodies = self._bodies(self.thread)
        self.assertTrue(any("Asked" in body for body in bodies))
        self.assertFalse(any("Thread renamed" in body for body in bodies))
