from odoo import _, models


class LLMThread(models.Model):
    _inherit = "llm.thread"

    def _prepare_chat_kwargs(self, message_history, use_streaming):
        result = super()._prepare_chat_kwargs(message_history, use_streaming)
        assistant = self.assistant_id
        if assistant and assistant.autonomy == "suggest":
            result["tools"] = self.tool_ids.filtered("read_only_hint")
        return result

    def _should_continue(self, last_message):
        messages = self.env["mail.message"].search(
            [
                ("model", "=", self._name),
                ("res_id", "=", self.id),
                ("llm_role", "=", "tool"),
            ]
        )
        if messages.filtered(
            lambda message: message.get_tool_data().get("status") == "pending"
        ):
            return False
        return super()._should_continue(last_message)

    def generate_messages(self, last_message=None):
        self.ensure_one()
        candidates = self.env["mail.message"].search(
            [
                ("model", "=", self._name),
                ("res_id", "=", self.id),
                ("llm_role", "=", "tool"),
            ],
            order="id",
        )
        approved = candidates.filtered(
            lambda message: message.get_tool_data().get("decision") == "approved"
            and message.get_tool_data().get("status") == "requested"
        )
        for message in approved:
            name = message.get_tool_data().get("tool_name")
            tool = self.tool_ids.filtered(lambda item: item.name == name)[:1]
            if not tool:
                data = dict(message.get_tool_data(), status="error")
                message.write({"body_json": data})
                error = self.env["mail.message"].create_tool_error_message(
                    message.get_tool_data().get("tool_call"),
                    _("This tool is not available in this thread."),
                    thread_model=self,
                )
                yield {"type": "message_create", "message": error.to_store_format()}
                continue
            yield from message.execute_tool_call(thread_model=self)
        if approved:
            last_message = self.get_latest_llm_message()
        return (yield from super().generate_messages(last_message))

    def _execute_tool_call(self, tool_call, assistant_message):
        name = tool_call.get("function", {}).get("name")
        autonomy = self.assistant_id.autonomy if self.assistant_id else "act"
        tool = self.tool_ids.filtered(lambda item: item.name == name)[:1]
        if autonomy != "act" and not tool:
            error = self.env["mail.message"].create_tool_error_message(
                tool_call,
                _("This tool is not available in this thread."),
                thread_model=self,
            )
            yield {"type": "message_create", "message": error.to_store_format()}
            return error
        if autonomy == "suggest":
            if tool and not tool.read_only_hint:
                error = self.env["mail.message"].create_tool_error_message(
                    tool_call,
                    _("Write tool calls are disabled in Suggest mode."),
                    thread_model=self,
                )
                yield {"type": "message_create", "message": error.to_store_format()}
                return error
        if autonomy == "confirm":
            if tool and not tool.read_only_hint:
                msg = self.env["mail.message"].post_tool_call(
                    tool_call, thread_model=self
                )
                data = dict(msg.body_json, status="pending")
                msg.write({"body_json": data})
                yield {"type": "message_create", "message": msg.to_store_format()}
                return msg
        return (yield from super()._execute_tool_call(tool_call, assistant_message))

