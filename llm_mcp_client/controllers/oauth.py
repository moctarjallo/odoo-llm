from werkzeug.exceptions import Forbidden

from odoo import http
from odoo.http import request

from ..models.llm_mcp_client_oauth import CALLBACK_PATH


class McpClientOAuth(http.Controller):
    @http.route(CALLBACK_PATH, type="http", auth="user", methods=["GET"], sitemap=False)
    def oauth_callback(self, state=None, code=None, error=None, iss=None, **kwargs):
        # Only the user who pressed Connect, within minutes, can finish that sign-in.
        server = request.env["llm.mcp.client.server"]._oauth_pending_for(
            state, request.env.user
        )
        if not server:
            raise Forbidden()
        if iss and iss.rstrip("/") != server.sudo().oauth_issuer:
            # RFC 9207: the answer came from another authorization server.
            server._oauth_clear_pending(
                sync_status="error", sync_error="Sign-in answered by another server."
            )
        elif error or not code:
            server._oauth_clear_pending(
                sync_status="error", sync_error=f"Sign-in refused: {error or 'no code'}"
            )
        else:
            server._oauth_finish(code)
        return request.redirect(
            f"/odoo/action-llm_mcp_client.action_llm_mcp_client_server/{server.id}"
        )
