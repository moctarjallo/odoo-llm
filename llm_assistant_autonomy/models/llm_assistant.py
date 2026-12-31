from odoo import fields, models


class LLMAssistant(models.Model):
    _inherit = "llm.assistant"

    autonomy = fields.Selection(
        [("suggest", "Suggest"), ("confirm", "Confirm"), ("act", "Act")],
        default="act",
        required=True,
        help="Choose whether tools can run automatically or require approval.",
    )
