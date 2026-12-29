"""OAuth 2.1 for remote MCP servers (MCP authorization spec): dynamic client
registration, PKCE, refresh. One server-side sign-in; tokens never reach prompts."""

import base64
import hashlib
import logging
import secrets
from datetime import timedelta
from urllib.parse import urlencode, urlsplit

import requests

from odoo import _, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

CALLBACK_PATH = "/llm_mcp_client/oauth/callback"
REFRESH_MARGIN = timedelta(seconds=60)


class LLMMcpClientServer(models.Model):
    _inherit = "llm.mcp.client.server"

    auth_type = fields.Selection(
        selection_add=[("oauth", "OAuth (sign in)")], ondelete={"oauth": "set default"}
    )
    oauth_client_id = fields.Char(groups="base.group_system", copy=False)
    oauth_access_token = fields.Char(groups="base.group_system", copy=False)
    oauth_refresh_token = fields.Char(groups="base.group_system", copy=False)
    oauth_expires_at = fields.Datetime(groups="base.group_system", copy=False)
    oauth_state = fields.Char(groups="base.group_system", copy=False)
    oauth_code_verifier = fields.Char(groups="base.group_system", copy=False)
    oauth_connected = fields.Boolean(compute="_compute_oauth_connected")

    def _compute_oauth_connected(self):
        for server in self:
            server.oauth_connected = bool(
                server.sudo().oauth_refresh_token or server.sudo().oauth_access_token
            )

    # ── Discovery ─────────────────────────────────────────────────────────────

    def _oauth_metadata(self):
        """The authorization server's metadata, found from the MCP endpoint's resource metadata."""
        self.ensure_one()
        parts = urlsplit(self.url)
        origin = f"{parts.scheme}://{parts.netloc}"
        resource = {}
        for path in (
            f"/.well-known/oauth-protected-resource{parts.path}",
            "/.well-known/oauth-protected-resource",
        ):
            answer = requests.get(origin + path, timeout=15)
            if answer.ok:
                resource = answer.json()
                break
        issuer = (resource.get("authorization_servers") or [origin])[0].rstrip("/")
        answer = requests.get(
            f"{issuer}/.well-known/oauth-authorization-server", timeout=15
        )
        if not answer.ok:
            raise UserError(
                _("'%s' publishes no OAuth authorization server.") % self.name
            )
        metadata = answer.json()
        metadata["_resource"] = resource.get("resource") or self.url
        metadata["_scope"] = " ".join(
            resource.get("scopes_supported") or metadata.get("scopes_supported") or []
        )
        return metadata

    def _oauth_redirect_uri(self):
        base = (
            self.env["ir.config_parameter"].sudo().get_param("web.base.url").rstrip("/")
        )
        return base + CALLBACK_PATH

    # ── Sign-in ───────────────────────────────────────────────────────────────

    def action_oauth_connect(self):
        """Open the server's sign-in page; the callback stores the tokens."""
        self.ensure_one()
        server = self.sudo()
        metadata = self._oauth_metadata()
        redirect_uri = self._oauth_redirect_uri()
        if not server.oauth_client_id:
            if not metadata.get("registration_endpoint"):
                raise UserError(
                    _("'%s' does not let clients register themselves.") % self.name
                )
            answer = requests.post(
                metadata["registration_endpoint"],
                timeout=15,
                json={
                    "client_name": f"Odoo ({self.env.company.name})",
                    "redirect_uris": [redirect_uri],
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": "none",
                    "scope": metadata["_scope"],
                },
            )
            if not answer.ok:
                raise UserError(
                    _(
                        "Registering with '%(name)s' failed: %(err)s",
                        name=self.name,
                        err=answer.text[:300],
                    )
                )
            server.oauth_client_id = answer.json()["client_id"]
        verifier = secrets.token_urlsafe(64)
        state = secrets.token_urlsafe(32)
        server.write({"oauth_code_verifier": verifier, "oauth_state": state})
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        query = {
            "response_type": "code",
            "client_id": server.oauth_client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
            "resource": metadata["_resource"],
        }
        if metadata["_scope"]:
            query["scope"] = metadata["_scope"]
        return {
            "type": "ir.actions.act_url",
            "url": f"{metadata['authorization_endpoint']}?{urlencode(query)}",
            "target": "self",
        }

    def _oauth_finish(self, code):
        """The callback's half: trade the code for tokens."""
        self.ensure_one()
        server = self.sudo()
        metadata = self._oauth_metadata()
        server._oauth_store(
            self._oauth_token_request(
                metadata,
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": self._oauth_redirect_uri(),
                    "client_id": server.oauth_client_id,
                    "code_verifier": server.oauth_code_verifier,
                    "resource": metadata["_resource"],
                },
            )
        )
        server.write(
            {
                "oauth_state": False,
                "oauth_code_verifier": False,
                "sync_status": "ok",
                "sync_error": False,
            }
        )

    def action_oauth_disconnect(self):
        self.sudo().write(
            {
                "oauth_access_token": False,
                "oauth_refresh_token": False,
                "oauth_expires_at": False,
            }
        )

    # ── Tokens ────────────────────────────────────────────────────────────────

    def _oauth_token_request(self, metadata, data):
        answer = requests.post(metadata["token_endpoint"], data=data, timeout=15)
        if not answer.ok:
            raise UserError(
                _(
                    "'%(name)s' refused the sign-in: %(err)s",
                    name=self.name,
                    err=answer.text[:300],
                )
            )
        return answer.json()

    def _oauth_store(self, tokens):
        values = {"oauth_access_token": tokens["access_token"]}
        if tokens.get("refresh_token"):
            values["oauth_refresh_token"] = tokens["refresh_token"]
        expires_in = tokens.get("expires_in")
        values["oauth_expires_at"] = (
            fields.Datetime.now() + timedelta(seconds=int(expires_in))
            if expires_in
            else False
        )
        self.sudo().write(values)

    def _oauth_access_token(self, force_refresh=False):
        """A valid access token, refreshed when it is about to expire."""
        self.ensure_one()
        server = self.sudo()
        expiring = (
            server.oauth_expires_at
            and server.oauth_expires_at - REFRESH_MARGIN <= fields.Datetime.now()
        )
        if server.oauth_access_token and not expiring and not force_refresh:
            return server.oauth_access_token
        if not server.oauth_refresh_token:
            raise UserError(
                _("'%s' is not signed in: press Connect on the MCP server.") % self.name
            )
        metadata = self._oauth_metadata()
        server._oauth_store(
            self._oauth_token_request(
                metadata,
                {
                    "grant_type": "refresh_token",
                    "refresh_token": server.oauth_refresh_token,
                    "client_id": server.oauth_client_id,
                    "resource": metadata["_resource"],
                },
            )
        )
        return server.oauth_access_token
