from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase, tagged

VIDEO = [
    {"url": "https://v3b.fal.media/files/x/output.mp4", "content_type": "video/mp4"}
]


@tagged("post_install", "-at_install")
class TestGenerationRequest(TransactionCase):
    """A long generation ran inside the WhatsApp reply job: the job crashed after
    fal finished, the video was lost, and the retry paid fal twice (SMA-51)."""

    def setUp(self):
        super().setUp()
        Provider = self.env["llm.provider"]
        services = Provider._fields["service"].get_values(self.env)
        if not services:
            self.skipTest("no provider module installed")
        service = services[0]
        self.provider = Provider.create({"name": "Queue test", "service": service})
        self.model = self.env["llm.model"].create(
            {"name": "test/video", "provider_id": self.provider.id, "model_use": "chat"}
        )
        self.tool = self.env.ref("llm_generate.llm_tool_generate")
        self.partner = self.env["res.partner"].create({"name": "Contact"})
        self.message = self.env["mail.message"].create(
            {"model": "res.partner", "res_id": self.partner.id, "body": "tool call"}
        )
        self.Request = self.env["llm.generation.request"]
        self.addCleanup(patch.stopall)
        provider_class = type(Provider)
        self.queue = patch.object(
            provider_class, "queue_generation", autospec=True, return_value="req-1"
        ).start()
        patch.object(
            provider_class, "can_queue_generation", autospec=True, return_value=True
        ).start()
        self.read_result = patch.object(
            provider_class, "queued_generation_result", autospec=True, return_value=None
        ).start()
        self.told = patch.object(
            type(self.partner), "_on_generation_request_done", create=True
        ).start()

    def _call(self, inputs, **context):
        return self.tool.with_context(
            message=self.message, **context
        ).odoo_generate_execute(self.model.id, inputs)

    def test_the_call_returns_at_once_while_the_provider_works(self):
        result = self._call({"prompt": "Ange"}, generation_queue=True)
        self.assertTrue(result["pending"])
        request = self.Request.browse(result["generation_request_id"])
        self.assertEqual((request.state, request.request_id), ("running", "req-1"))

    def test_a_retry_while_it_runs_pays_nothing_more(self):
        first = self._call({"prompt": "Ange"}, generation_queue=True)
        again = self._call({"prompt": "Ange"}, generation_queue=True)
        self.assertEqual(first["generation_request_id"], again["generation_request_id"])
        self.assertEqual(self.queue.call_count, 1)

    def test_other_inputs_are_another_request(self):
        self._call({"prompt": "Ange"}, generation_queue=True)
        self._call({"prompt": "Denise"}, generation_queue=True)
        self.assertEqual(self.queue.call_count, 2)

    def test_still_running_waits(self):
        request = self.Request.browse(
            self._call({"prompt": "Ange"}, generation_queue=True)[
                "generation_request_id"
            ]
        )
        request._poll()
        self.assertEqual(request.state, "running")
        self.told.assert_not_called()

    def test_a_finished_generation_is_saved_and_told(self):
        request = self.Request.browse(
            self._call({"prompt": "Ange"}, generation_queue=True)[
                "generation_request_id"
            ]
        )
        self.read_result.return_value = ({"raw_response": {}}, VIDEO)
        request._poll()
        self.assertEqual(request.state, "done")
        attachment = self.env["ir.attachment"].browse(
            request.result["urls"][0]["attachment_id"]
        )
        self.assertEqual(attachment.mimetype, "video/mp4")
        self.assertEqual(self.message.body_json["status"], "completed")
        self.told.assert_called_once()
        self.assertTrue(self.told.call_args.args[1]["success"])

    def test_a_failure_is_told_once(self):
        request = self.Request.browse(
            self._call({"prompt": "Ange"}, generation_queue=True)[
                "generation_request_id"
            ]
        )
        self.read_result.side_effect = UserError("Exhausted balance")
        request._poll()
        self.assertEqual(request.state, "failed")
        self.assertEqual(request.result["error"], "generation_failed")
        self.assertEqual(self.message.body_json["status"], "error")
        self.told.assert_called_once()

    def test_without_a_queue_it_generates_in_the_call(self):
        with patch.object(
            type(self.model), "generate", autospec=True, return_value=({}, VIDEO)
        ) as generate:
            result = self._call({"prompt": "Ange"})
        generate.assert_called_once()
        self.queue.assert_not_called()
        self.assertFalse(result.get("pending"))
        self.assertEqual(len(result["urls"]), 1)

    def test_an_output_in_a_plain_context_is_not_saved(self):
        """Only a replay carries an output: an RPC caller cannot hand one in."""
        with patch.object(
            type(self.model), "generate", autospec=True, return_value=({}, [])
        ) as generate:
            result = self._call({"prompt": "Ange"}, generation_output=({}, VIDEO))
        generate.assert_called_once()
        self.assertEqual(result["urls"], [])
