from odoo import _, models
from odoo.exceptions import UserError


class MailMessage(models.Model):
    _inherit = "mail.message"

    def autonomy_decide(self, decision):
        self.ensure_one()
        if decision not in ("approve", "decline"):
            raise UserError(_("Invalid tool decision."))
        thread = self.env[self.model].browse(self.res_id).exists()
        if not thread or self.model != "llm.thread" or self.llm_role != "tool":
            raise UserError(_("Thread not found."))
        thread.check_access("write")
        data = self.get_tool_data()
        if data.get("status") != "pending":
            pending = self.search(
                [("model", "=", thread._name), ("res_id", "=", thread.id), ("llm_role", "=", "tool")]
            ).filtered(lambda message: message.get_tool_data().get("status") == "pending")
            return {"status": "already_decided", "pending": bool(pending), "message": self.to_store_format()}
        if decision == "approve":
            data.update(status="requested", decision="approved")
            self.write({"body_json": data})
        else:
            data.update(
                status="completed",
                result={"declined": _("The user declined this tool call.")},
                decision="declined",
            )
            self.write({"body_json": data})
        pending = self.search(
            [("model", "=", thread._name), ("res_id", "=", thread.id), ("llm_role", "=", "tool")]
        ).filtered(lambda message: message.get_tool_data().get("status") == "pending")
        return {"status": decision, "pending": bool(pending), "message": self.to_store_format()}
