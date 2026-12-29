"""OAuth 2.1 for remote MCP servers (MCP authorization spec): dynamic client
registration, PKCE, refresh. One server-side sign-in; tokens never reach prompts."""

import base64
import hashlib
import ipaddress
import logging
import secrets
import socket
from datetime import timedelta
from urllib.parse import urlencode, urlsplit

import requests

from odoo import _, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

CALLBACK_PATH = "/llm_mcp_client/oauth/callback"
REFRESH_MARGIN = timedelta(seconds=60)
SIGN_IN_LIFETIME = timedelta(minutes=10)
OAUTH_FIELDS = (
    "oauth_client_id",
    "oauth_issuer",
    "oauth_token_endpoint",
    "oauth_resource",
    "oauth_access_token",
    "oauth_refresh_token",
    "oauth_expires_at",
    "oauth_state",
    "oauth_state_uid",
    "oauth_state_expires_at",
    "oauth_code_verifier",
)


NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _global_ip(ip):
    """A public unicast address, including the IPv4 one an IPv6 address may carry."""
    if ip.version == 6:
        if ip in NAT64:
            return _global_ip(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
        embedded = ip.ipv4_mapped or ip.sixtofour or (ip.teredo and ip.teredo[1])
        if embedded:
            return _global_ip(embedded)
    return ip.is_global and not (ip.is_reserved or ip.is_multicast)


def _public_https(url):
    """A remote address we may call: https, and not a private, loopback or link-local host."""
    if (
        not url
        or any(c in url for c in "\\@")
        or any(ord(c) <= 32 or ord(c) == 127 for c in url)
    ):
        raise UserError(_("Refusing a malformed OAuth address: %s", url))
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise UserError(_("Refusing a non-https OAuth address: %s", url))
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(parts.hostname, None)}
    except OSError as e:
        raise UserError(_("Cannot resolve %s", parts.hostname)) from e
    for address in addresses:
        if not _global_ip(ipaddress.ip_address(address.split("%")[0])):
            raise UserError(
                _("Refusing an OAuth address on a private network: %s", url)
            )
    return url


class LLMMcpClientServer(models.Model):
    _inherit = "llm.mcp.client.server"

    auth_type = fields.Selection(
        selection_add=[("oauth", "OAuth (sign in)")], ondelete={"oauth": "set default"}
    )
    oauth_client_id = fields.Char(groups="base.group_system", copy=False)
    oauth_issuer = fields.Char(groups="base.group_system", copy=False)
    oauth_token_endpoint = fields.Char(groups="base.group_system", copy=False)
    oauth_resource = fields.Char(groups="base.group_system", copy=False)
    oauth_access_token = fields.Char(groups="base.group_system", copy=False)
    oauth_refresh_token = fields.Char(groups="base.group_system", copy=False)
    oauth_expires_at = fields.Datetime(groups="base.group_system", copy=False)
    oauth_state = fields.Char(groups="base.group_system", copy=False)
    oauth_state_uid = fields.Many2one(
        "res.users", groups="base.group_system", copy=False
    )
    oauth_state_expires_at = fields.Datetime(groups="base.group_system", copy=False)
    oauth_code_verifier = fields.Char(groups="base.group_system", copy=False)
    oauth_connected = fields.Boolean(compute="_compute_oauth_connected")

    def _compute_oauth_connected(self):
        for server in self:
            server.oauth_connected = bool(
                server.sudo().oauth_refresh_token or server.sudo().oauth_access_token
            )

    def write(self, vals):
        if "url" in vals or vals.get("auth_type", "oauth") != "oauth":
            # Another server must not receive this one's tokens.
            vals = dict(vals, **dict.fromkeys(OAUTH_FIELDS, False))
        result = super().write(vals)
        if {"url", "auth_type", "token"} & set(vals):
            self._mcp_forget_session()
        return result

    # ── Discovery ─────────────────────────────────────────────────────────────

    def _oauth_discover(self):
        """The authorization server's metadata, found from the MCP endpoint's resource metadata."""
        self.ensure_one()
        parts = urlsplit(_public_https(self.url))
        origin = f"{parts.scheme}://{parts.netloc}"
        resource = {}
        for path in (
            f"/.well-known/oauth-protected-resource{parts.path}",
            "/.well-known/oauth-protected-resource",
        ):
            answer = requests.get(origin + path, timeout=15, allow_redirects=False)
            if answer.ok:
                resource = answer.json()
                break
        issuer = _public_https(
            (resource.get("authorization_servers") or [origin])[0].rstrip("/")
        )
        answer = requests.get(
            f"{issuer}/.well-known/oauth-authorization-server",
            timeout=15,
            allow_redirects=False,
        )
        if not answer.ok:
            raise UserError(
                _("'%s' publishes no OAuth authorization server.", self.name)
            )
        if resource.get("resource") and resource["resource"].rstrip(
            "/"
        ) != self.url.rstrip("/"):
            raise UserError(
                _("'%s' describes another resource than its address.", self.name)
            )
        metadata = answer.json()
        if (metadata.get("issuer") or "").rstrip("/") != issuer:
            raise UserError(
                _(
                    "'%s' names an authorization server that does not answer for itself.",
                    self.name,
                )
            )
        for key in (
            "authorization_endpoint",
            "token_endpoint",
            "registration_endpoint",
        ):
            if metadata.get(key):
                _public_https(metadata[key])
        metadata["issuer"] = issuer
        metadata["_resource"] = self.url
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
        self.check_access("write")
        server = self.sudo()
        metadata = self._oauth_discover()
        redirect_uri = self._oauth_redirect_uri()
        if not server.oauth_client_id or server.oauth_issuer != metadata["issuer"]:
            if not metadata.get("registration_endpoint"):
                raise UserError(
                    _("'%s' does not let clients register themselves.", self.name)
                )
            answer = requests.post(
                metadata["registration_endpoint"],
                timeout=15,
                allow_redirects=False,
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
                        "Registering with '%(name)s' failed (HTTP %(code)s).",
                        name=self.name,
                        code=answer.status_code,
                    )
                )
            server.oauth_client_id = answer.json()["client_id"]
        verifier = secrets.token_urlsafe(64)
        state = secrets.token_urlsafe(32)
        pinned = {}
        if (server.oauth_issuer, server.oauth_token_endpoint) != (
            metadata["issuer"],
            metadata["token_endpoint"],
        ):
            # Tokens from another authorization server must never be sent to this one.
            pinned = {
                "oauth_access_token": False,
                "oauth_refresh_token": False,
                "oauth_expires_at": False,
            }
            self._mcp_forget_session()
        # The endpoints are pinned now: the exchange and refreshes go nowhere else.
        super(LLMMcpClientServer, server).write(
            {
                **pinned,
                "oauth_issuer": metadata["issuer"],
                "oauth_token_endpoint": metadata["token_endpoint"],
                "oauth_resource": metadata["_resource"],
                "oauth_code_verifier": verifier,
                "oauth_state": state,
                "oauth_state_uid": self.env.uid,
                "oauth_state_expires_at": fields.Datetime.now() + SIGN_IN_LIFETIME,
            }
        )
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

    def _oauth_pending_for(self, state, user):
        """The server whose sign-in this user started with this state, still fresh."""
        if not state:
            return self.browse()
        server = self.sudo().search([("oauth_state", "=", state)], limit=1)
        if (
            not server
            or server.oauth_state_uid != user
            or server.oauth_state_expires_at < fields.Datetime.now()
        ):
            return self.browse()
        return server

    def _oauth_finish(self, code):
        """The callback's half: trade the code for tokens."""
        self.ensure_one()
        server = self.sudo()
        server._oauth_store(
            self._oauth_token_request(
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": self._oauth_redirect_uri(),
                    "client_id": server.oauth_client_id,
                    "code_verifier": server.oauth_code_verifier,
                    "resource": server.oauth_resource,
                }
            )
        )
        self._oauth_clear_pending(sync_status="ok", sync_error=False)
        self._mcp_forget_session()

    def _oauth_clear_pending(self, **values):
        super(LLMMcpClientServer, self.sudo()).write(
            dict(
                values,
                oauth_state=False,
                oauth_state_uid=False,
                oauth_state_expires_at=False,
                oauth_code_verifier=False,
            )
        )

    def action_oauth_disconnect(self):
        self.check_access("write")
        self._mcp_forget_session()
        super(LLMMcpClientServer, self.sudo()).write(
            {
                "oauth_access_token": False,
                "oauth_refresh_token": False,
                "oauth_expires_at": False,
            }
        )

    # ── Tokens ────────────────────────────────────────────────────────────────

    def _oauth_token_request(self, data):
        endpoint = _public_https(self.sudo().oauth_token_endpoint)
        answer = requests.post(endpoint, data=data, timeout=15, allow_redirects=False)
        if not answer.ok:
            raise UserError(
                _(
                    "'%(name)s' refused the sign-in (HTTP %(code)s): sign in again.",
                    name=self.name,
                    code=answer.status_code,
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
        super(LLMMcpClientServer, self.sudo()).write(values)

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
        if not server.oauth_refresh_token or not server.oauth_token_endpoint:
            raise UserError(
                _("'%s' is not signed in: press Connect on the MCP server.", self.name)
            )
        server._oauth_store(
            self._oauth_token_request(
                {
                    "grant_type": "refresh_token",
                    "refresh_token": server.oauth_refresh_token,
                    "client_id": server.oauth_client_id,
                    "resource": server.oauth_resource,
                }
            )
        )
        return server.oauth_access_token
