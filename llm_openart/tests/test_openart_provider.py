import base64
from unittest.mock import MagicMock, patch

from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase, tagged

FORM = {
    "type": "object",
    "required": ["visualReferences"],
    "properties": {
        "prompt": {"type": "string"},
        "duration": {"type": "integer", "default": 5},
        "visualReferences": {
            "type": "array",
            "minItems": 1,
            "items": {
                "anyOf": [
                    {
                        "type": "object",
                        "properties": {"type": {}, "id": {}, "url": {}, "label": {}},
                    },
                    {
                        "type": "object",
                        "properties": {
                            "type": {"const": "character"},
                            "id": {},
                            "voice": {},
                        },
                    },
                ]
            },
        },
    },
}
VIDEO = "https://cdn.openart.ai/openart-ai/production/x/scene.mp4"


class FakeOpenArt:
    """The answers OpenArt's MCP tools gave on 2026-12-29."""

    def __init__(self):
        self.calls = []
        self.status = {"status": "RUNNING", "pollAfterSeconds": 20}

    def __call__(self, server, tool, arguments):
        self.calls.append((tool, arguments))
        if tool == "openart_model_list":
            return {
                "models": [
                    {
                        "id": "byte-plus-seedance-2",
                        "displayName": "Seedance 2.0",
                        "summary": "people",
                        "modes": {
                            "video": [{"mode": "element2video", "totalCredits": 400}]
                        },
                    }
                ]
            }
        if tool == "openart_model_form_get":
            return {"jsonSchema": FORM}
        if tool == "openart_upload_sign":
            return {
                "signURL": "https://upload.example/put",
                "accessURL": "https://cdn.openart.ai/u/a.jpg",
                "uploadId": "u-1",
            }
        if tool == "openart_upload_metadata_get":
            return {
                "visualReference": {
                    "type": arguments["mediaType"],
                    "id": "u-1",
                    "url": arguments["mediaUrl"],
                    "label": arguments["label"],
                }
            }
        if tool == "openart_generate_video":
            return {"historyId": "h-1", "status": "PENDING"}
        if tool == "openart_model_cost":
            seconds = arguments["params"].get("duration", 5)
            return {
                "currency": "credits",
                "items": [
                    {"totalCredits": 35 * seconds, "config": arguments["params"]}
                ],
            }
        if tool == "openart_creation_get":
            return self.status
        raise AssertionError(tool)


@tagged("post_install", "-at_install")
class TestOpenArtProvider(TransactionCase):
    """OpenArt's models through its MCP server, queued like fal's (SMA-53)."""

    def setUp(self):
        super().setUp()
        self.addCleanup(patch.stopall)
        self.fake = FakeOpenArt()
        Server = type(self.env["llm.mcp.client.server"])
        patch.object(
            Server, "_call_tool_data", autospec=True, side_effect=self.fake
        ).start()
        self.put = patch("requests.put", return_value=MagicMock()).start()
        server = self.env["llm.mcp.client.server"].create(
            {
                "name": "OpenArt",
                "transport": "http",
                "url": "https://mcp.openart.ai/mcp",
                "auth_type": "oauth",
            }
        )
        self.provider = self.env["llm.provider"].create(
            {"name": "OpenArt", "service": "openart", "openart_server_id": server.id}
        )
        listed = next(self.provider.openart_models())
        self.model = self.env["llm.model"].create(
            {
                "name": listed["name"],
                "provider_id": self.provider.id,
                "model_use": "generation",
                "details": listed["details"],
            }
        )
        self.partner = self.env["res.partner"].create({"name": "Denise"})
        self.message = self.env["mail.message"].create(
            {"model": "res.partner", "res_id": self.partner.id, "body": "x"}
        )

    def _photo(self, **values):
        return self.env["ir.attachment"].create(
            dict(
                {
                    "name": "denise.jpg",
                    "mimetype": "image/jpeg",
                    "datas": base64.b64encode(b"jpeg-bytes"),
                    "res_model": "res.partner",
                    "res_id": self.partner.id,
                },
                **values,
            )
        )

    def test_a_model_and_mode_is_one_generation_model(self):
        self.assertEqual(self.model.name, "byte-plus-seedance-2/element2video")
        self.assertEqual(
            self.provider._determine_model_use(self.model.name, ["generation"]),
            "generation",
        )

    def test_references_are_asked_as_attachment_ids(self):
        schema = self.model.generation_input_schema()
        refs = schema["properties"]["visualReferences"]
        self.assertEqual(refs["type"], "array")
        self.assertIn("attachment ids", refs["description"])
        self.assertEqual(
            schema["properties"]["duration"], {"type": "integer", "default": 5}
        )

    def test_a_photo_is_uploaded_and_the_generation_queued(self):
        photo = self._photo()
        history = self.provider.with_context(
            message=self.message
        ).openart_queue_generation(
            {
                "prompt": "Denise from image 1 smiles",
                "visualReferences": [photo.id],
            },
            self.model,
        )
        self.assertEqual(history, "h-1")
        self.put.assert_called_once()
        self.assertEqual(self.put.call_args.kwargs["data"], b"jpeg-bytes")
        submitted = next(
            args for tool, args in self.fake.calls if tool == "openart_generate_video"
        )
        self.assertEqual(submitted["model"], "byte-plus-seedance-2")
        self.assertEqual(submitted["mode"], "element2video")
        self.assertEqual(
            submitted["params"]["visualReferences"],
            [
                {
                    "type": "image",
                    "id": "u-1",
                    "url": "https://cdn.openart.ai/u/a.jpg",
                    "label": "denise.jpg",
                },
            ],
        )

    def test_another_conversations_file_is_not_sent(self):
        stranger = self.env["res.partner"].create({"name": "Someone else"})
        theirs = self._photo(res_id=stranger.id)
        with self.assertRaisesRegex(UserError, "not part of this conversation"):
            self.provider.with_context(message=self.message).openart_queue_generation(
                {"prompt": "p", "visualReferences": [theirs.id]}, self.model
            )
        self.put.assert_not_called()

    def test_a_frame_kept_on_one_of_its_messages_is_sent(self):
        frame = self._photo(res_model="mail.message", res_id=self.message.id)
        self.provider.with_context(message=self.message).openart_queue_generation(
            {"prompt": "p", "visualReferences": [frame.id]}, self.model
        )
        self.put.assert_called_once()

    def test_a_frame_on_another_conversations_message_is_not_sent(self):
        stranger = self.env["res.partner"].create({"name": "Someone else"})
        their_message = self.env["mail.message"].create(
            {"model": "res.partner", "res_id": stranger.id, "body": "x"}
        )
        frame = self._photo(res_model="mail.message", res_id=their_message.id)
        with self.assertRaisesRegex(UserError, "not part of this conversation"):
            self.provider.with_context(message=self.message).openart_queue_generation(
                {"prompt": "p", "visualReferences": [frame.id]}, self.model
            )
        self.put.assert_not_called()

    def test_the_result_waits_then_gives_the_video(self):
        self.assertIsNone(
            self.provider.openart_queued_generation_result("h-1", self.model)
        )
        self.fake.status = {
            "status": "COMPLETED",
            "resources": [{"mediaType": "video", "url": VIDEO}],
        }
        _output, urls = self.provider.openart_queued_generation_result(
            "h-1", self.model
        )
        self.assertEqual(urls, [{"url": VIDEO, "content_type": "video/mp4"}])

    def test_a_failed_generation_raises(self):
        self.fake.status = {"status": "FAILED", "error": "content policy"}
        with self.assertRaisesRegex(UserError, "content policy"):
            self.provider.openart_queued_generation_result("h-1", self.model)

    def test_it_only_runs_queued(self):
        self.assertTrue(self.provider.can_queue_generation())
        with self.assertRaises(UserError):
            self.provider.openart_generate({"prompt": "p"}, self.model)

    def test_a_request_is_priced_by_openart_s_quote(self):
        self.env["ir.config_parameter"].sudo().set_param(
            "llm_openart.usd_per_credit", "0.0035"
        )
        cost = self.provider.generation_cost_usd(
            self.model, {"duration": 10, "visualReferences": [1]}
        )
        self.assertAlmostEqual(cost, 350 * 0.0035)
        quoted = [
            args for tool, args in self.fake.calls if tool == "openart_model_cost"
        ]
        self.assertEqual(
            quoted[-1]["params"],
            {"duration": 10},
            "references are not part of the quote",
        )
        self.provider.generation_cost_usd(self.model, {"duration": 10})
        self.assertEqual(
            sum(1 for tool, _a in self.fake.calls if tool == "openart_model_cost"),
            1,
            "kept an hour",
        )

    def test_openart_handles_and_raw_references_are_refused(self):
        for value in (
            "character:abc",
            "upload:x",
            "resource:y",
            {"type": "image", "id": "z", "url": "u"},
        ):
            with self.assertRaisesRegex(UserError, "Not an attachment"):
                self.provider.with_context(
                    message=self.message
                ).openart_queue_generation(
                    {"prompt": "p", "visualReferences": [value]}, self.model
                )

    def test_a_url_file_on_a_private_network_is_not_fetched(self):
        theirs = self._photo(
            type="url", url="https://intranet.example/x.jpg", datas=False
        )
        with (
            patch(
                "socket.getaddrinfo",
                return_value=[(None, None, None, None, ("10.1.2.3", 0))],
            ),
            patch("requests.get") as get,
            self.assertRaisesRegex(UserError, "private network"),
        ):
            self.provider.with_context(message=self.message).openart_queue_generation(
                {"prompt": "p", "visualReferences": [theirs.id]}, self.model
            )
        get.assert_not_called()
