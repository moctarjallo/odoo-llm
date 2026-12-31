import hashlib
import json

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
            data = message.get_tool_data()
            name = data.get("tool_name")
            tool = self.tool_ids.filtered(lambda item: item.name == name)[:1]
            if not tool:
                yield from self._fail_approved_call(
                    message, _("This tool is not available in this thread.")
                )
                continue
            if self.assistant_id and self.assistant_id.autonomy == "suggest" and not tool.read_only_hint:
                yield from self._fail_approved_call(
                    message, _("Write tool calls are disabled in Suggest mode.")
                )
                continue
            original_calls = []
            assistant_messages = self.env["mail.message"].search(
                [
                    ("model", "=", self._name),
                    ("res_id", "=", self.id),
                    ("llm_role", "=", "assistant"),
                ],
                order="id desc",
            )
            for assistant_message in assistant_messages:
                original_calls.extend(
                    [
                        call
                        for call in assistant_message.get_tool_calls()
                        if call.get("id") == data.get("tool_call_id")
                    ]
                )
            original_call = original_calls[0] if len(original_calls) == 1 else False
            if (
                not original_call
                or original_call.get("function", {}).get("name") != name
                or not data.get("call_hash")
                or self._tool_call_hash(original_call) != data["call_hash"]
            ):
                yield from self._fail_approved_call(
                    message, _("The original tool call is missing or has changed.")
                )
                continue
            yield from message.execute_tool_call(
                thread_model=self, tool_call=original_call
            )
        if approved:
            last_message = self.get_latest_llm_message()
        return (yield from super().generate_messages(last_message))

    @staticmethod
    def _tool_call_hash(tool_call):
        function = tool_call.get("function", {})
        payload = {
            "name": function.get("name"),
            "arguments": function.get("arguments", "{}"),
        }
        serialized = json.dumps(payload, sort_keys=True)
        return hashlib.sha256(serialized.encode()).hexdigest()

    def _fail_approved_call(self, message, reason):
        data = message.get_tool_data()
        data.update(status="error", error=reason)
        message.write({"body_json": data})
        yield {"type": "message_update", "message": message.to_store_format()}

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
                data["call_hash"] = self._tool_call_hash(tool_call)
                msg.write({"body_json": data})
                yield {"type": "message_create", "message": msg.to_store_format()}
                return msg
        return (yield from super()._execute_tool_call(tool_call, assistant_message))

