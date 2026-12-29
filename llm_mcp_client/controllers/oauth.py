from werkzeug.exceptions import Forbidden

from odoo import http
from odoo.http import request

from ..models.llm_mcp_client_oauth import CALLBACK_PATH


class McpClientOAuth(http.Controller):
    @http.route(CALLBACK_PATH, type="http", auth="user", methods=["GET"], sitemap=False)
    def oauth_callback(self, state=None, code=None, error=None, **kwargs):
        if not request.env.user.has_group("base.group_system"):
            raise Forbidden()
        Server = request.env["llm.mcp.client.server"].sudo()
        server = (
            Server.search([("oauth_state", "=", state)], limit=1) if state else Server
        )
        if not server:
            raise Forbidden()
        if error or not code:
            server.write(
                {
                    "oauth_state": False,
                    "oauth_code_verifier": False,
                    "sync_status": "error",
                    "sync_error": f"Sign-in refused: {error or 'no code'}",
                }
            )
        else:
            server._oauth_finish(code)
        return request.redirect(
            f"/odoo/action-llm_mcp_client.action_llm_mcp_client_server/{server.id}"
        )
