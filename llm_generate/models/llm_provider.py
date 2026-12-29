from odoo import models


class LLMProvider(models.Model):
    """Extension of llm.provider to support I/O schema generation for media generation models."""

    _inherit = "llm.provider"

    def generate_io_schema(self, model_record):
        """Generate input/output schema for a media generation model.

        Dispatches to {service}_generate_io_schema() implementation.
        """
        return self._dispatch("generate_io_schema", model_record)

    def should_generate_io_schema(self, model_record):
        """Check if I/O schema should be generated for the model.

        Dispatches to {service}_should_generate_io_schema() implementation.
        """
        return self._dispatch("should_generate_io_schema", model_record)

    def can_queue_generation(self):
        """Whether {service}_queue_generation exists: a request that returns at once, read later."""
        self.ensure_one()
        return bool(self.service) and hasattr(self, f"{self.service}_queue_generation")

    def queue_generation(self, input_data, model):
        """Submit a generation and return the provider's request id."""
        return self._dispatch("queue_generation", input_data, model=model)

    def queued_generation_result(self, request_id, model):
        """None while the provider is still on it, else (output_data, urls); raises when it failed."""
        return self._dispatch("queued_generation_result", request_id, model=model)

    def generation_cost_usd(self, model, inputs):
        """What one request costs at a provider that prices per request, in USD; None for the others."""
        if self.service and hasattr(self, f"{self.service}_generation_cost_usd"):
            return self._dispatch("generation_cost_usd", model, inputs)
        return None
