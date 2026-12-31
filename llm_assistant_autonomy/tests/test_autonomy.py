from unittest.mock import patch

from odoo.exceptions import AccessError
from odoo.tests.common import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestAssistantAutonomy(TransactionCase):
    def setUp(self):
        super().setUp()
        prompt = self.env["llm.prompt"].create(
            {"name": "Autonomy test", "template": "Use tools as needed."}
        )
        self.tools = self.env["llm.tool"].create(
            [
                {"name": "autonomy_read", "description": "read", "implementation": "function", "read_only_hint": True},
                {"name": "autonomy_write", "description": "write", "implementation": "function", "read_only_hint": False},
            ]
        )
        provider_model = self.env["llm.provider"]
        with patch.object(type(provider_model), "_get_available_services", return_value=[("test", "Test")]):
            provider = provider_model.create({"name": "Autonomy provider", "service": "test"})
        model = self.env["llm.model"].create(
            {"name": "autonomy-model", "provider_id": provider.id, "model_use": "chat"}
        )
        self.assistant = self.env["llm.assistant"].create(
            {"name": "Autonomy assistant", "prompt_id": prompt.id, "autonomy": "act"}
        )
        self.thread = self.env["llm.thread"].create(
            {"name": "Autonomy thread", "assistant_id": self.assistant.id,
             "provider_id": provider.id, "model_id": model.id,
             "tool_ids": [(6, 0, self.tools.ids)]}
        )
        self.calls = []

    def _tool_call(self, name, call_id="call", args='{"value": 9}'):
        return {"id": call_id, "type": "function", "function": {"name": name, "arguments": args}}

    def _execute_patch(self):
        calls = self.calls

        def fake_execute(tool, parameters):
            calls.append((tool.env.context["message"].get_tool_data()["tool_name"], parameters))
            return {"ok": True}

        return fake_execute

    def _response(self, calls):
        return (yield from self.thread._handle_non_streaming_response({"tool_calls": calls}))

    def _run(self, responses):
        remaining = iter(responses)
        generated = []

        def generate(thread):
            generated.append(True)
            return (yield from thread._handle_non_streaming_response(next(remaining)))

        with patch.object(type(self.thread), "_generate_assistant_response", generate), \
             patch.object(type(self.tools), "execute", self._execute_patch()), \
             patch.object(self.env.cr, "commit"):
            message = self.thread.message_post(body="go", llm_role="user")
            events = list(self.thread.generate_messages(message))
        return events, generated

    def test_act_runs_write_tool_immediately(self):
        self.assistant.autonomy = "act"
        self._run([{"tool_calls": [self._tool_call("autonomy_write")]}, {"content": "done"}])
        self.assertEqual(len(self.calls), 1)

    def test_suggest_filters_tools_and_rejects_write_call(self):
        self.assistant.autonomy = "suggest"
        kwargs = self.thread._prepare_chat_kwargs([], False)
        self.assertEqual(kwargs["tools"], self.tools.filtered("read_only_hint"))
        self._run([{"tool_calls": [self._tool_call("autonomy_write")]}, {"content": "done"}])
        result = self.thread.message_ids.filtered(lambda m: m.llm_role == "tool")[-1]
        self.assertEqual(result.body_json["status"], "error")
        self.assertFalse(self.calls)

    def test_confirm_pending_approval_decline_and_batch(self):
        self.assistant.autonomy = "confirm"
        events, generated = self._run([{"tool_calls": [self._tool_call("autonomy_read", "r"), self._tool_call("autonomy_write", "w"), self._tool_call("autonomy_write", "w2")] }])
        pending = self.thread.message_ids.filtered(lambda m: m.llm_role == "tool" and m.body_json.get("status") == "pending")
        self.assertEqual(len(pending), 2)
        self.assertEqual(len(generated), 1)
        self.assertEqual(self.calls, [("autonomy_read", {"value": 9})])
        pending[0].autonomy_decide("approve")
        pending[1].autonomy_decide("decline")
        self.assertEqual(pending[1].body_json["result"], {"declined": "The user declined this tool call."})
        continued = []

        def generate_again(thread):
            continued.append(True)
            return (yield from thread._handle_non_streaming_response({"content": "done"}))

        with patch.object(type(self.thread), "_generate_assistant_response", generate_again), patch.object(type(self.tools), "execute", self._execute_patch()), patch.object(self.env.cr, "commit"):
            list(self.thread.generate_messages())
        self.assertEqual(continued, [True])
        self.assertEqual(self.calls, [
            ("autonomy_read", {"value": 9}),
            ("autonomy_write", {"value": 9}),
        ])
        pending[0].autonomy_decide("approve")
        self.assertEqual(len(self.calls), 2)

    def test_confirm_unknown_tool_returns_error_without_execution(self):
        self.assistant.autonomy = "confirm"
        self._run([{"tool_calls": [self._tool_call("not_attached")]}, {"content": "done"}])
        tool_message = self.thread.message_ids.filtered(lambda message: message.llm_role == "tool")[-1]
        self.assertEqual(tool_message.body_json["status"], "error")
        self.assertIn("not available", tool_message.body_json["error"])
        self.assertFalse(self.calls)

    def _approve_then_continue(self, tool_call, autonomy_after_approval=None):
        self.assistant.autonomy = "confirm"
        self._run([{"tool_calls": [tool_call]}])
        pending = self.thread.message_ids.filtered(
            lambda message: message.llm_role == "tool"
            and message.body_json.get("status") == "pending"
        )
        pending.autonomy_decide("approve")
        if autonomy_after_approval:
            self.assistant.autonomy = autonomy_after_approval
        with patch.object(
            type(self.thread),
            "_generate_assistant_response",
            lambda thread: (yield from thread._handle_non_streaming_response({"content": "done"})),
        ), patch.object(type(self.tools), "execute", self._execute_patch()), patch.object(
            self.env.cr, "commit"
        ):
            list(self.thread.generate_messages())

    def test_approved_call_uses_full_original_arguments(self):
        full_value = "x" * 9001
        call = self._tool_call("autonomy_write", args='{"value": "' + full_value + '"}')
        self._approve_then_continue(call)
        self.assertEqual(self.calls, [("autonomy_write", {"value": full_value})])

    def test_suggest_policy_is_rechecked_after_approval(self):
        self._approve_then_continue(
            self._tool_call("autonomy_write"), autonomy_after_approval="suggest"
        )
        self.assertFalse(self.calls)
        errors = self.thread.message_ids.filtered(
            lambda message: message.llm_role == "tool"
            and message.body_json.get("status") == "error"
        )
        self.assertTrue(errors)

    def _approved_write_call(self, call_id="tamper"):
        self.assistant.autonomy = "confirm"
        self._run([{"tool_calls": [self._tool_call("autonomy_write", call_id)]}])
        pending = self.thread.message_ids.filtered(
            lambda message: message.llm_role == "tool"
            and message.body_json.get("status") == "pending"
        )
        pending.autonomy_decide("approve")
        assistant_message = self.thread.message_ids.filtered(
            lambda message: message.llm_role == "assistant"
            and message.has_tool_calls()
        )[-1]
        return pending, assistant_message

    def _continue_approved(self):
        with patch.object(
            type(self.thread),
            "_generate_assistant_response",
            lambda thread: (yield from thread._handle_non_streaming_response({"content": "done"})),
        ), patch.object(type(self.tools), "execute", self._execute_patch()), patch.object(
            self.env.cr, "commit"
        ):
            list(self.thread.generate_messages())

    def test_approved_call_rejects_altered_original(self):
        _, assistant_message = self._approved_write_call()
        calls = assistant_message.get_tool_calls()
        calls[0]["function"]["arguments"] = '{"value": 10}'
        assistant_message.write({"body_json": dict(assistant_message.body_json, tool_calls=calls)})
        self._continue_approved()
        self.assertFalse(self.calls)

    def test_approved_call_rejects_duplicate_original_id(self):
        _, assistant_message = self._approved_write_call("duplicate")
        calls = assistant_message.get_tool_calls()
        duplicate = dict(calls[0], function=dict(calls[0]["function"]))
        calls.append(duplicate)
        assistant_message.write({"body_json": dict(assistant_message.body_json, tool_calls=calls)})
        self._continue_approved()
        self.assertFalse(self.calls)

    def test_confirm_write_waits_and_read_only_runs(self):
        self.assistant.autonomy = "confirm"
        _, generated = self._run([{"tool_calls": [self._tool_call("autonomy_read"), self._tool_call("autonomy_write")] }])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(generated), 1)

    def test_reader_cannot_approve(self):
        self.assistant.autonomy = "confirm"
        message = self.env["mail.message"].post_tool_call(self._tool_call("autonomy_write"), thread_model=self.thread)
        message.write({"body_json": dict(message.body_json, status="pending")})
        user = self.env["res.users"].create({"name": "Read only", "login": "autonomy-readonly", "groups_id": [(6, 0, self.env.ref("base.group_user").ids)]})
        owner = self.env["res.users"].create({
            "name": "Thread owner",
            "login": "autonomy-owner",
            "groups_id": [(6, 0, self.env.ref("base.group_user").ids)],
        })
        self.thread.user_id = owner
        with self.assertRaises(AccessError):
            message.with_user(user).autonomy_decide("approve")
