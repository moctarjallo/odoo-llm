import json
from typing import Any

from odoo import api, models
from odoo.exceptions import UserError


class LLMToolGenerate(models.Model):
    _inherit = "llm.tool"

    @api.model
    def _get_available_implementations(self):
        implementations = super()._get_available_implementations()
        return implementations + [("odoo_generate", "Odoo Content Generator")]

    def odoo_generate_execute(
        self, model_id: int, inputs: dict[str, Any]
    ) -> dict[str, Any]:
        """Generate content using the specified model and inputs."""
        self.ensure_one()

        # LLMs sometimes serialize dicts as JSON strings — coerce transparently
        if isinstance(inputs, str):
            try:
                inputs = json.loads(inputs)
            except (ValueError, TypeError):
                pass

        model = self.env["llm.model"].browse(int(model_id))
        if not model.exists():
            raise UserError(f"Model with ID {model_id} not found")

        tool_message = self.env.context.get("message")
        replay = self._generation_replay()
        output = replay.env.context.get("generation_output") if replay else None
        if (
            not replay
            and tool_message
            and self.env.context.get("generation_queue")
            and model.provider_id.can_queue_generation()
        ):
            # The caller cannot wait minutes (a reply job): the result is replayed later.
            request = (
                self.env["llm.generation.request"]
                .sudo()
                ._queue(self, tool_message, model, inputs)
            )
            return request._pending_result()

        # Use model's generate method - returns tuple (output_data, urls)
        output_data, urls = output if replay else model.generate(inputs)

        # Use message method to process URLs and create attachments
        markdown_content, attachments = tool_message.process_generation_urls(urls)

        return {
            "success": True,
            "urls": [
                {"url": att.url, "content_type": att.mimetype, "attachment_id": att.id}
                for att in attachments
            ],
            "content_count": len(urls),
        }

    def _generation_replay(self):
        """The waiting generation being replayed, if this call is its replay. A recordset in
        the context: an RPC caller cannot pass one, so cannot hand in an output to save."""
        request = self.env.context.get("generation_request")
        if (
            isinstance(request, models.BaseModel)
            and request._name == "llm.generation.request"
        ):
            return request
        return self.env["llm.generation.request"]
