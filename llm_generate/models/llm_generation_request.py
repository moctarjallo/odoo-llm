import logging
from datetime import timedelta

from odoo import api, fields, models

_logger = logging.getLogger(__name__)

POLL_SECONDS = 20
# Kling avatars took 8 minutes (SMA-51); nothing fal makes runs anywhere near this.
GIVE_UP_AFTER = timedelta(minutes=45)


class LLMGenerationRequest(models.Model):
    """A generation the provider is still making: the tool call returned at once and its
    result is replayed through odoo_generate when it is ready (SMA-51)."""

    _name = "llm.generation.request"
    _description = "Generation waiting at its provider"
    _order = "id desc"

    tool_id = fields.Many2one("llm.tool", required=True, ondelete="cascade")
    message_id = fields.Many2one(
        "mail.message", required=True, ondelete="cascade", help="The tool call."
    )
    model_id = fields.Many2one("llm.model", required=True, ondelete="cascade")
    inputs = fields.Json(required=True)
    replay_context = fields.Json(
        help="The context keys odoo_generate ran with, for the replay."
    )
    request_id = fields.Char(required=True, help="The provider's request id.")
    state = fields.Selection(
        [("running", "Running"), ("done", "Done"), ("failed", "Failed")],
        default="running",
        required=True,
        index=True,
    )
    result = fields.Json()
    error = fields.Text()

    @api.model
    def _replay_context_keys(self):
        """Context keys a channel sets before odoo_generate that the replay needs."""
        return []

    @api.model
    def _queue(self, tool, message, model, inputs):
        """The running request for this call: the same one again if it is still being made."""
        same = self.search(
            [
                ("state", "=", "running"),
                ("model_id", "=", model.id),
                ("message_id.model", "=", message.model),
                ("message_id.res_id", "=", message.res_id),
            ]
        ).filtered(lambda r: r.inputs == inputs)
        if same:
            return same[0]
        request = self.create(
            {
                "tool_id": tool.id,
                "message_id": message.id,
                "model_id": model.id,
                "inputs": inputs,
                "replay_context": {
                    key: self.env.context[key]
                    for key in self._replay_context_keys()
                    if key in self.env.context
                },
                "request_id": model.provider_id.queue_generation(inputs, model),
            }
        )
        self._schedule_poll()
        return request

    def _pending_result(self):
        self.ensure_one()
        return {
            "success": True,
            "pending": True,
            "generation_request_id": self.id,
            "message": (
                "The generation has started and can take several minutes. Its result comes "
                "in a later message. Do not call odoo_generate again for it."
            ),
        }

    @api.model
    def _schedule_poll(self):
        cron = self.env.ref(
            "llm_generate.ir_cron_poll_generation_requests", raise_if_not_found=False
        )
        if cron:
            cron._trigger(at=fields.Datetime.now() + timedelta(seconds=POLL_SECONDS))

    @api.model
    def _cron_poll(self):
        for request in self.search([("state", "=", "running")], order="id"):
            try:
                request._poll()
                self.env.cr.commit()
            except Exception:
                self.env.cr.rollback()
                _logger.exception("Generation request %s could not be read", request.id)
        if self.search_count([("state", "=", "running")]):
            self._schedule_poll()

    def _poll(self):
        self.ensure_one()
        try:
            output = self.model_id.provider_id.queued_generation_result(
                self.request_id, self.model_id
            )
        except Exception as e:
            return self._fail(str(e))
        if output is not None:
            return self._finish(output)
        if fields.Datetime.now() - self.create_date > GIVE_UP_AFTER:
            return self._fail("The provider did not finish in time.")

    def _finish(self, output):
        """Replay odoo_generate with the provider's output: every layer records it as usual."""
        message = self.message_id
        replay = self.with_context(generation_output=tuple(output))
        tool = self.tool_id.with_context(
            message=message, generation_request=replay, **(self.replay_context or {})
        )
        try:
            with self.env.cr.savepoint():
                result = tool.odoo_generate_execute(self.model_id.id, self.inputs)
        except Exception as e:
            _logger.exception(
                "Generation request %s: the result could not be saved", self.id
            )
            return self._fail(str(e))
        status = "completed" if result.get("success") else "error"
        self._tell(result, status)
        self.write({"state": "done", "result": result})

    def _fail(self, error):
        _logger.warning("Generation request %s failed: %s", self.id, error)
        result = self._failure_result(error)
        self._tell(result, "error")
        self.write({"state": "failed", "error": error, "result": result})

    def _failure_result(self, error):
        """What the thread is told when the provider failed."""
        return {
            "success": False,
            "error": "generation_failed",
            "message": (
                "The generation failed at the provider and nothing was charged. "
                f"Reason: {error}"
            ),
        }

    def _tell(self, result, status):
        """Put the result on the tool call and tell its thread."""
        message = self.message_id
        message.write(
            {"body_json": dict(message.body_json or {}, status=status, result=result)}
        )
        record = self.env[message.model].browse(message.res_id).exists()
        if record and hasattr(record, "_on_generation_request_done"):
            record._on_generation_request_done(self, result)
