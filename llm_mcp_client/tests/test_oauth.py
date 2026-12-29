import json
from datetime import timedelta
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.tests.common import TransactionCase, tagged

from odoo.addons.llm_mcp_client.models import llm_mcp_client_server

MCP = "https://mcp.example.test/mcp"
ISSUER = "https://auth.example.test"


def answer(status=200, body=None, headers=None, text=None):
    resp = MagicMock(
        status_code=status,
        ok=status < 400,
        headers=headers or {"Content-Type": "application/json"},
    )
    resp.json.return_value = body or {}
    resp.text = text if text is not None else json.dumps(body or {})
    resp.raise_for_status.side_effect = None if status < 400 else Exception(status)
    return resp


class FakeServer:
    """OpenArt's shape (2026-12-29): resource metadata, dynamic registration, PKCE, refresh, sessions."""

    def __init__(self):
        self.posts = []
        self.tokens = {"access-1"}
        self.next_access = 1

    def get(self, url, **kwargs):
        if url == "https://mcp.example.test/.well-known/oauth-protected-resource/mcp":
            return answer(
                body={
                    "resource": MCP,
                    "authorization_servers": [ISSUER],
                    "scopes_supported": ["full_access"],
                }
            )
        if url == f"{ISSUER}/.well-known/oauth-authorization-server":
            return answer(
                body={
                    "issuer": ISSUER,
                    "authorization_endpoint": f"{ISSUER}/authorize",
                    "token_endpoint": f"{ISSUER}/token",
                    "registration_endpoint": f"{ISSUER}/register",
                }
            )
        return answer(404)

    def post(self, url, json=None, data=None, headers=None, **kwargs):
        self.posts.append((url, json or data, headers or {}))
        if url == f"{ISSUER}/register":
            return answer(201, {"client_id": "client-1"})
        if url == f"{ISSUER}/token":
            self.next_access += 1
            token = f"access-{self.next_access}"
            self.tokens.add(token)
            return answer(
                body={
                    "access_token": token,
                    "refresh_token": "refresh-1",
                    "expires_in": 3600,
                }
            )
        if url == MCP:
            if (headers or {}).get("Authorization", "").removeprefix(
                "Bearer "
            ) not in self.tokens:
                return answer(401)
            if json.get("method") == "initialize":
                return answer(
                    body={"jsonrpc": "2.0", "id": 1, "result": {}},
                    headers={
                        "Content-Type": "application/json",
                        "Mcp-Session-Id": "session-9",
                    },
                )
            if json.get("method") == "tools/call":
                message = {
                    "jsonrpc": "2.0",
                    "id": json["id"],
                    "result": {
                        "content": [{"type": "text", "text": '{"historyId": "h-1"}'}],
                        "structuredContent": {
                            "historyId": "h-1",
                            "session": headers.get("Mcp-Session-Id"),
                        },
                    },
                }
                return answer(
                    headers={"Content-Type": "text/event-stream"},
                    text=f"event: message\ndata: {__import__('json').dumps(message)}\n\n",
                )
            return answer(202)
        return answer(404)


@tagged("post_install", "-at_install")
class TestMcpOAuth(TransactionCase):
    """OpenArt's MCP server signs in by OAuth, not a fixed token (SMA-53)."""

    def setUp(self):
        super().setUp()
        llm_mcp_client_server._sessions.clear()
        self.addCleanup(llm_mcp_client_server._sessions.clear)
        self.fake = FakeServer()
        self.addCleanup(patch.stopall)
        patch("requests.get", side_effect=self.fake.get).start()
        patch("requests.post", side_effect=self.fake.post).start()
        # The fake hosts resolve to a public address.
        patch(
            "socket.getaddrinfo",
            return_value=[(None, None, None, None, ("93.184.216.34", 0))],
        ).start()
        self.Server = self.env["llm.mcp.client.server"]
        self.server = self.Server.create(
            {"name": "OpenArt", "transport": "http", "url": MCP, "auth_type": "oauth"}
        )

    def _sign_in(self):
        action = self.server.action_oauth_connect()
        query = parse_qs(urlsplit(action["url"]).query)
        self.Server._oauth_pending_for(query["state"][0], self.env.user)._oauth_finish(
            "code-1"
        )
        return query

    def test_connect_registers_once_and_asks_with_pkce(self):
        query = self._sign_in()
        self.assertEqual(query["client_id"], ["client-1"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(query["resource"], [MCP])
        self.assertEqual(query["scope"], ["full_access"])
        self.server.action_oauth_connect()
        self.assertEqual(
            sum(1 for p in self.fake.posts if p[0].endswith("/register")), 1
        )

    def test_the_code_is_traded_with_its_verifier(self):
        self.server.action_oauth_connect()
        verifier = self.server.sudo().oauth_code_verifier
        self.server._oauth_finish("code-1")
        sent = next(p[1] for p in self.fake.posts if p[0].endswith("/token"))
        self.assertEqual(sent["code_verifier"], verifier)
        self.assertEqual(sent["code"], "code-1")
        server = self.server.sudo()
        self.assertTrue(self.server.oauth_connected)
        self.assertEqual(server.oauth_refresh_token, "refresh-1")
        self.assertFalse(server.oauth_state)

    def test_an_expiring_token_is_refreshed(self):
        self._sign_in()
        self.server.sudo().oauth_expires_at = fields.Datetime.now() + timedelta(
            seconds=10
        )
        old = self.server.sudo().oauth_access_token
        self.assertNotEqual(self.server._oauth_access_token(), old)

    def test_a_refused_token_is_refreshed_once_and_retried(self):
        self._sign_in()
        self.server.sudo().oauth_access_token = "revoked"
        data = self.server._call_tool_data("openart_creation_get", {"historyId": "h-1"})
        self.assertEqual(data["historyId"], "h-1")

    def test_a_tool_answers_through_the_session_in_an_event_stream(self):
        self._sign_in()
        data = self.server._call_tool_data("openart_generate_video", {"model": "m"})
        self.assertEqual(data, {"historyId": "h-1", "session": "session-9"})
        self.assertEqual(
            self.server._call_tool_text("openart_generate_video", {}),
            '{"historyId": "h-1"}',
        )

    def test_without_sign_in_it_says_to_connect(self):
        with self.assertRaisesRegex(UserError, "not signed in"):
            self.server._call_tool_data("openart_creation_get", {"historyId": "h-1"})

    def test_only_the_user_who_started_can_finish_and_only_soon(self):
        action = self.server.action_oauth_connect()
        state = parse_qs(urlsplit(action["url"]).query)["state"][0]
        other = self.env["res.users"].create({"name": "Other", "login": "other-oauth"})
        self.assertFalse(self.Server._oauth_pending_for(state, other))
        self.server.sudo().oauth_state_expires_at = fields.Datetime.now() - timedelta(
            seconds=1
        )
        self.assertFalse(self.Server._oauth_pending_for(state, self.env.user))

    def test_a_private_or_plain_http_address_is_refused(self):
        with (
            patch(
                "socket.getaddrinfo",
                return_value=[(None, None, None, None, ("10.0.0.5", 0))],
            ),
            self.assertRaisesRegex(UserError, "private network"),
        ):
            self.server.action_oauth_connect()
        self.server.url = "http://mcp.example.test/mcp"
        with self.assertRaisesRegex(UserError, "non-https"):
            self.server.action_oauth_connect()

    def test_a_new_address_forgets_the_tokens(self):
        self._sign_in()
        self.server.url = "https://other.example.test/mcp"
        self.assertFalse(self.server.oauth_connected)
        self.assertFalse(self.server.sudo().oauth_token_endpoint)

    def test_refreshes_go_only_to_the_pinned_endpoint(self):
        self._sign_in()
        self.fake.posts.clear()
        self.server.sudo().oauth_expires_at = fields.Datetime.now()
        with patch.object(
            FakeServer, "get", side_effect=AssertionError("no discovery on refresh")
        ):
            self.server._oauth_access_token()
        self.assertEqual([p[0] for p in self.fake.posts], [f"{ISSUER}/token"])

    def test_a_user_without_write_access_cannot_connect(self):
        user = self.env["res.users"].create(
            {
                "name": "Staff",
                "login": "staff-oauth",
                "groups_id": [(6, 0, [self.env.ref("base.group_user").id])],
            }
        )
        with self.assertRaises(AccessError):
            self.server.with_user(user).action_oauth_connect()

    def test_a_backslash_or_user_part_in_an_address_is_refused(self):
        for url in (
            "https://mcp.example.test\\@evil.test/mcp",
            "https://user@mcp.example.test/mcp",
        ):
            self.server.url = url
            with self.assertRaisesRegex(UserError, "malformed"):
                self.server.action_oauth_connect()

    def test_a_new_authorization_server_drops_the_old_tokens(self):
        self._sign_in()
        self.server.sudo().oauth_token_endpoint = "https://old.example.test/token"
        self.server.action_oauth_connect()
        self.assertFalse(self.server.sudo().oauth_refresh_token)

    def test_ipv4_hidden_in_ipv6_is_checked(self):
        import ipaddress

        from odoo.addons.llm_mcp_client.models.llm_mcp_client_oauth import _global_ip

        for address in (
            "64:ff9b::a9fe:a9fe",
            "::ffff:127.0.0.1",
            "2002:0a00:0001::1",
            "::7f00:1",
            "240.0.0.1",
        ):
            self.assertFalse(_global_ip(ipaddress.ip_address(address)), address)
        self.assertTrue(_global_ip(ipaddress.ip_address("93.184.216.34")))
