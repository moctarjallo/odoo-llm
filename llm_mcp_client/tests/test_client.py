import os
import sys
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase, tagged

from odoo.addons.llm_mcp_client.models import llm_mcp_client_server

from .test_oauth import answer

FAKE = os.path.join(os.path.dirname(__file__), "fake_stdio_server.py")
MCP = "https://mcp.example.test/mcp"


@tagged("post_install", "-at_install")
class TestStdioServer(TransactionCase):
    """A real stdio MCP process: sync over pages, calls through llm.tool."""

    def setUp(self):
        super().setUp()
        self.server = self.env["llm.mcp.client.server"].create(
            {
                "name": "Fake",
                "transport": "stdio",
                "command": sys.executable,
                "args": FAKE,
                "timeout": 20,
            }
        )

    def _tools(self):
        return (
            self.env["llm.tool"]
            .with_context(active_test=False)
            .search([("mcp_server_id", "=", self.server.id)])
        )

    def test_every_page_of_tools_is_synced_and_long_names_stay_apart(self):
        self.server.action_sync_tools()
        tools = self._tools()
        self.assertEqual(len(tools), 4, "two pages of two")
        long_names = tools.filtered(
            lambda t: t.mcp_tool_name.startswith("a_tool")
        ).mapped("name")
        self.assertEqual(len(set(long_names)), 2)
        self.assertTrue(all(len(n) <= 64 for n in long_names))

    def test_a_tool_gone_from_the_server_is_deactivated(self):
        self.server.action_sync_tools()
        self.server.env_vars = "FAKE_TOOLS=echo"
        self.server.action_sync_tools()
        self.assertEqual(
            self._tools().filtered("active").mapped("mcp_tool_name"), ["echo"]
        )

    def test_a_call_through_llm_tool_reads_text_and_describes_media(self):
        self.server.action_sync_tools()
        echo = self._tools().filtered(lambda t: t.mcp_tool_name == "echo")
        text = echo.execute({"word": "salam"})
        self.assertIn('{"word": "salam"}', text)
        self.assertIn("[image image/png, 6 bytes]", text)

    def test_a_tool_error_is_raised(self):
        with self.assertRaisesRegex(UserError, "it broke"):
            self.server._call_tool_text("fail", {})


@tagged("post_install", "-at_install")
class TestHttpSession(TransactionCase):
    """One session per server, reused, and renewed when the server forgets it."""

    def setUp(self):
        super().setUp()
        llm_mcp_client_server._sessions.clear()
        self.addCleanup(llm_mcp_client_server._sessions.clear)
        self.server = self.env["llm.mcp.client.server"].create(
            {"name": "Remote", "transport": "http", "url": MCP}
        )
        self.sent = []
        self.forgotten = False

        def post(url, json=None, headers=None, **kwargs):
            self.sent.append((json.get("method"), headers.get("Mcp-Session-Id")))
            if json.get("method") == "initialize":
                number = sum(1 for m, _s in self.sent if m == "initialize")
                return answer(
                    body={"result": {}},
                    headers={
                        "Content-Type": "application/json",
                        "Mcp-Session-Id": f"s{number}",
                    },
                )
            if self.forgotten and headers.get("Mcp-Session-Id") == "s1":
                return answer(404)
            if "id" not in json:
                return answer(202)
            return answer(
                body={
                    "jsonrpc": "2.0",
                    "id": json["id"],
                    "result": {"content": [{"type": "text", "text": "ok"}]},
                }
            )

        patch("requests.post", side_effect=post).start()
        self.addCleanup(patch.stopall)

    def _initializes(self):
        return sum(1 for m, _s in self.sent if m == "initialize")

    def test_two_calls_share_one_session(self):
        self.server._call_tool_text("a", {})
        self.server._call_tool_text("b", {})
        self.assertEqual(self._initializes(), 1)
        self.assertEqual([s for m, s in self.sent if m == "tools/call"], ["s1", "s1"])

    def test_a_forgotten_session_is_renewed_once(self):
        self.server._call_tool_text("a", {})
        self.forgotten = True
        self.assertEqual(self.server._call_tool_text("b", {}), "ok")
        self.assertEqual(self._initializes(), 2)
        self.assertEqual(
            [s for m, s in self.sent if m == "tools/call"], ["s1", "s1", "s2"]
        )

    def test_a_new_address_starts_a_new_session(self):
        self.server._call_tool_text("a", {})
        self.server.url = "https://mcp.example.test/other"
        self.server._call_tool_text("b", {})
        self.assertEqual(self._initializes(), 2)

    def test_a_resource_link_is_described(self):
        text = self.server._content_text(
            {"type": "resource_link", "uri": "https://x.test/f.mp4", "name": "scene"}
        )
        self.assertEqual(text, "[scene: https://x.test/f.mp4]")

    def test_a_structured_only_answer_reaches_the_assistant_as_json(self):
        with patch.object(
            type(self.server),
            "_jsonrpc_call",
            return_value={"content": [], "structuredContent": {"n": 1}},
        ):
            self.assertEqual(self.server._call_tool_text("a", {}), '{"n": 1}')

    def test_new_credentials_reach_every_worker(self):
        self.server._call_tool_text("a", {})
        # Another worker signed in again: only the stored version changed.
        self.env.cr.execute(
            "UPDATE llm_mcp_client_server SET mcp_credential_version = mcp_credential_version + 1 WHERE id = %s",
            [self.server.id],
        )
        self.server.invalidate_recordset()
        self.server._call_tool_text("b", {})
        self.assertEqual(self._initializes(), 2)
