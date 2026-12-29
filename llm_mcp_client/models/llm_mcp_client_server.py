"""
llm.mcp.client.server  —  Remote MCP server connection + tool sync

Supports two transports:
  • http   — JSON-RPC over HTTP POST (bearer token auth optional)
  • stdio  — JSON-RPC over stdin/stdout (local process, e.g. npx @upstash/context7-mcp)
"""

import hashlib
import json
import logging
import re
import subprocess
import time

import requests

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# MCP JSON-RPC constants
JSONRPC_VERSION = "2.0"
MCP_PROTOCOL_VERSION = "2025-06-18"
DEFAULT_TIMEOUT = 30  # seconds
MAX_TOOL_PAGES = 50
SESSION_SECONDS = 600
# (database, server id, url) → (expires at, Mcp-Session-Id or None for a stateless server)
_sessions = {}


class LLMMcpClientServer(models.Model):
    """
    Represents an MCP server that Odoo can consume tools from.

    Two transports are supported:

    HTTP transport
    --------------
    Fill in the URL field.  Optionally add a Bearer token.
    Used for remote servers (SaaS, another Odoo instance, etc.).

    Stdio transport
    ---------------
    Fill in the Command field (e.g. ``npx``) and Args (e.g. ``-y @upstash/context7-mcp``).
    Odoo will spawn the process on every call and communicate over stdin/stdout.
    Used for local MCP servers distributed as npm packages or executables.

    Example — Context7:
        Transport : stdio
        Command   : npx
        Args      : -y @upstash/context7-mcp
    """

    _name = "llm.mcp.client.server"
    _description = "Remote MCP Server (Client)"
    _inherit = ["mail.thread"]
    _order = "name"

    # ── Basic info ────────────────────────────────────────────────────────────

    name = fields.Char(
        required=True,
        tracking=True,
    )
    active = fields.Boolean(default=True, tracking=True)
    description = fields.Text()

    # ── Transport ─────────────────────────────────────────────────────────────

    transport = fields.Selection(
        [
            ("http", "HTTP"),
            ("stdio", "Stdio (local process)"),
        ],
        default="http",
        required=True,
        tracking=True,
        help=(
            "HTTP: connect to a remote MCP server via HTTP POST.\n"
            "Stdio: spawn a local process and communicate via stdin/stdout."
        ),
    )

    # HTTP-specific fields
    url = fields.Char(
        string="MCP Endpoint URL",
        tracking=True,
        help="Full URL of the HTTP MCP endpoint, e.g. https://mcp.example.com/mcp",
    )
    auth_type = fields.Selection(
        [
            ("none", "No Authentication"),
            ("bearer", "Bearer Token"),
        ],
        default="none",
        tracking=True,
    )
    token = fields.Char(
        string="Bearer Token",
        help="Sent as 'Authorization: Bearer <token>'.",
    )

    # Stdio-specific fields
    command = fields.Char(
        string="Command",
        help="Executable to run, e.g. 'npx' or '/usr/local/bin/my-mcp-server'.",
    )
    args = fields.Char(
        string="Arguments",
        help="Space-separated arguments passed to the command, e.g. '-y @upstash/context7-mcp'.",
    )
    env_vars = fields.Text(
        string="Environment Variables",
        help=(
            "Optional KEY=VALUE pairs (one per line) to inject into the process environment.\n"
            "Example:\n  OPENAI_API_KEY=sk-...\n  NODE_ENV=production"
        ),
    )

    # ── Connection ────────────────────────────────────────────────────────────

    timeout = fields.Integer(
        default=DEFAULT_TIMEOUT,
        help="Timeout in seconds for each call.",
    )

    # ── Sync metadata ─────────────────────────────────────────────────────────

    # Raised whenever the credentials change: open sessions are keyed on it.
    mcp_credential_version = fields.Integer(
        groups="base.group_system", copy=False, default=0
    )
    last_sync_date = fields.Datetime(string="Last Synced", readonly=True)
    sync_status = fields.Selection(
        [("never", "Never Synced"), ("ok", "OK"), ("error", "Error")],
        default="never",
        readonly=True,
        tracking=True,
    )
    sync_error = fields.Text(string="Last Sync Error", readonly=True)
    tool_count = fields.Integer(string="Tools", compute="_compute_tool_count")
    tool_ids = fields.One2many(
        "llm.tool",
        "mcp_server_id",
        string="Synced Tools",
        domain=[("implementation", "=", "mcp_client")],
    )

    # ── Computed ──────────────────────────────────────────────────────────────

    def _compute_tool_count(self):
        for server in self:
            server.tool_count = self.env["llm.tool"].search_count(
                [
                    ("mcp_server_id", "=", server.id),
                    ("implementation", "=", "mcp_client"),
                ]
            )

    # ── Constraints ───────────────────────────────────────────────────────────

    @api.constrains("transport", "url", "command")
    def _check_transport_fields(self):
        for rec in self:
            if rec.transport == "http" and not rec.url:
                raise UserError(
                    _("Server '%s': URL is required for HTTP transport.") % rec.name
                )
            if rec.transport == "stdio" and not rec.command:
                raise UserError(
                    _("Server '%s': Command is required for stdio transport.")
                    % rec.name
                )

    # ── JSON-RPC dispatch ─────────────────────────────────────────────────────

    def _jsonrpc_call(self, method, params=None, req_id=1):
        """Dispatch to the correct transport."""
        self.ensure_one()
        if self.transport == "stdio":
            return self._jsonrpc_call_stdio(method, params=params, req_id=req_id)
        return self._jsonrpc_call_http(method, params=params, req_id=req_id)

    def _jsonrpc_session_stdio(self, calls):
        """
        Send multiple JSON-RPC messages in a single stdio process session.

        Args:
            calls: list of (method, params, req_id) tuples to send in order.

        Returns:
            dict mapping req_id -> result for calls that have an id.
            Notifications (no id) are sent but their responses ignored.
        """
        self.ensure_one()
        cmd = [self.command] + (self.args.split() if self.args else [])

        # Build all messages — send as newline-delimited JSON
        messages = []
        ids_with_results = set()
        for method, params, req_id in calls:
            msg = {"jsonrpc": JSONRPC_VERSION, "method": method, "params": params or {}}
            if req_id is not None:
                msg["id"] = req_id
                ids_with_results.add(req_id)
            messages.append(json.dumps(msg))
        payload = "\n".join(messages) + "\n"

        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=self._build_stdio_env(),
            )
        except FileNotFoundError:
            raise UserError(
                _("Command not found for '%(name)s': %(cmd)s")
                % {"name": self.name, "cmd": self.command}
            )

        try:
            stdout, stderr = proc.communicate(input=payload, timeout=self.timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise UserError(
                _("stdio MCP server '%(name)s' timed out after %(t)d seconds.")
                % {"name": self.name, "t": self.timeout}
            )
        finally:
            try:
                proc.kill()
            except Exception:
                pass

        # Parse all response lines, collect by id
        results = {}
        for line in (stdout or "").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
                if "id" in data and data["id"] in ids_with_results:
                    results[data["id"]] = self._extract_jsonrpc_result(data)
            except (ValueError, UserError):
                continue

        return results

    # ── HTTP transport ────────────────────────────────────────────────────────

    def _build_headers(self):
        headers = {
            "Content-Type": "application/json",
            # Streamable HTTP servers may answer with an event stream.
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
        }
        if self.auth_type == "bearer" and self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        elif self.auth_type == "oauth":
            headers["Authorization"] = f"Bearer {self._oauth_access_token()}"
        session = self.env.context.get("mcp_session_id")
        if session:
            headers["Mcp-Session-Id"] = session
        return headers

    def _http_post(self, payload):
        resp = requests.post(
            self.url, json=payload, headers=self._build_headers(), timeout=self.timeout
        )
        if resp.status_code == 401 and self.auth_type == "oauth":
            self._oauth_access_token(force_refresh=True)
            resp = requests.post(
                self.url,
                json=payload,
                headers=self._build_headers(),
                timeout=self.timeout,
            )
        return resp

    def _jsonrpc_call_http(self, method, params=None, req_id=1):
        self.ensure_one()
        payload = {
            "jsonrpc": JSONRPC_VERSION,
            "id": req_id,
            "method": method,
            "params": params or {},
        }
        try:
            resp = self._http_post(payload)
            if resp.status_code == 404 and self.env.context.get("mcp_session_id"):
                # The server dropped our session (MCP spec): start a new one.
                resp = self._mcp_open_session(renew=True)._http_post(payload)
            resp.raise_for_status()
        except requests.exceptions.Timeout:
            raise UserError(
                _("Connection to '%(name)s' timed out after %(t)d seconds.")
                % {"name": self.name, "t": self.timeout}
            )
        except requests.exceptions.ConnectionError as e:
            raise UserError(
                _("Cannot reach '%(name)s': %(err)s")
                % {"name": self.name, "err": str(e)}
            )
        except requests.exceptions.HTTPError as e:
            raise UserError(
                _("HTTP error from '%(name)s': %(err)s")
                % {"name": self.name, "err": str(e)}
            )
        data = self._parse_http_answer(resp, req_id)
        return self._extract_jsonrpc_result(data)

    def _mcp_session_key(self):
        # The version changes with the credentials, in every worker.
        return (
            self.env.cr.dbname,
            self.id,
            self.url,
            self.sudo().mcp_credential_version,
        )

    def _mcp_forget_session(self):
        """New credentials: no worker reuses a session opened with the old ones."""
        for server in self:
            _sessions.pop(server._mcp_session_key(), None)
            server.sudo().mcp_credential_version += 1

    def _mcp_open_session(self, renew=False):
        """Self carrying the server's session id, reused for SESSION_SECONDS."""
        self.ensure_one()
        key = self._mcp_session_key()
        cached = _sessions.get(key)
        if cached and cached[0] > time.time() and not renew:
            return self.with_context(mcp_session_id=cached[1])
        payload = {
            "jsonrpc": JSONRPC_VERSION,
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "clientInfo": {"name": "Odoo LLM MCP Client", "version": "18.0.1.0.0"},
                "capabilities": {},
            },
        }
        try:
            resp = self._http_post(payload)
        except requests.exceptions.RequestException as e:
            raise UserError(
                _("Cannot reach '%(name)s': %(err)s")
                % {"name": self.name, "err": str(e)}
            ) from e
        if not resp.ok:
            # Stateless servers may not implement initialize.
            _logger.debug(
                "MCP initialize failed for %s: %s", self.name, resp.status_code
            )
            return self.with_context(mcp_session_id=None)
        session_id = resp.headers.get("Mcp-Session-Id")
        _sessions[key] = (time.time() + SESSION_SECONDS, session_id)
        server = self.with_context(mcp_session_id=session_id)
        try:
            requests.post(
                self.url,
                json={
                    "jsonrpc": JSONRPC_VERSION,
                    "method": "notifications/initialized",
                },
                headers=server._build_headers(),
                timeout=self.timeout,
            )
        except requests.exceptions.RequestException:
            _logger.debug("MCP initialized notification failed for %s", self.name)
        return server

    def _parse_http_answer(self, resp, req_id):
        """A JSON body, or the matching message of an event stream."""
        if resp.headers.get("Content-Type", "").startswith("text/event-stream"):
            for line in resp.text.splitlines():
                if line.startswith("data:"):
                    try:
                        message = json.loads(line[5:].strip())
                    except ValueError:
                        continue
                    if message.get("id") == req_id:
                        return message
            raise UserError(_("'%s' sent no answer in its event stream.") % self.name)
        try:
            return resp.json()
        except ValueError:
            raise UserError(
                _("'%(name)s' returned non-JSON: %(body)s")
                % {"name": self.name, "body": resp.text[:200]}
            ) from None

    # ── Stdio transport ───────────────────────────────────────────────────────

    def _build_stdio_env(self):
        """
        Build the environment dict for the subprocess.
        Starts from the current OS environment so PATH etc. are inherited,
        then overlays any KEY=VALUE pairs from env_vars.
        """
        import os

        env = os.environ.copy()
        if self.env_vars:
            for line in self.env_vars.splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                env[key.strip()] = value.strip()
        return env

    def _jsonrpc_call_stdio(self, method, params=None, req_id=1):
        """
        Spawn the stdio MCP server process, send one JSON-RPC request,
        read one JSON-RPC response line, then terminate the process.

        stdio MCP servers are persistent — they don't exit after one message.
        We use Popen (not subprocess.run) so we can:
          1. Write the request to stdin
          2. Read exactly one response line from stdout
          3. Kill the process immediately after

        This avoids blocking the Odoo worker thread indefinitely.
        """
        self.ensure_one()

        cmd = [self.command] + (self.args.split() if self.args else [])
        payload = (
            json.dumps(
                {
                    "jsonrpc": JSONRPC_VERSION,
                    "id": req_id,
                    "method": method,
                    "params": params or {},
                }
            )
            + "\n"
        )

        _logger.debug("stdio MCP call to %s: %s", self.name, method)

        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=self._build_stdio_env(),
            )
        except FileNotFoundError:
            raise UserError(
                _(
                    "Command not found for '%(name)s': %(cmd)s\n"
                    "Make sure the executable is installed and on PATH inside the Odoo container."
                )
                % {"name": self.name, "cmd": self.command}
            )

        try:
            # Write request and read response with timeout
            stdout, stderr = proc.communicate(
                input=payload,
                timeout=self.timeout,
            )
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()  # drain to avoid zombie
            raise UserError(
                _("stdio MCP server '%(name)s' did not respond within %(t)d seconds.")
                % {"name": self.name, "t": self.timeout}
            )
        finally:
            # Always clean up the process
            try:
                proc.kill()
            except Exception:
                pass

        stdout = (stdout or "").strip()
        stderr = (stderr or "").strip()

        if not stdout:
            detail = f"\nstderr: {stderr[:500]}" if stderr else ""
            raise UserError(
                _("stdio MCP server '%(name)s' produced no output.%(detail)s")
                % {"name": self.name, "detail": detail}
            )

        # Servers may emit log lines mixed with JSON — find the JSON-RPC response
        data = None
        for line in stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                candidate = json.loads(line)
                if (
                    "jsonrpc" in candidate
                    or "result" in candidate
                    or "error" in candidate
                ):
                    data = candidate
                    break
            except ValueError:
                continue

        if data is None:
            raise UserError(
                _(
                    "No valid JSON-RPC response from stdio server '%(name)s'.\n"
                    "Raw output: %(out)s"
                )
                % {"name": self.name, "out": stdout[:300]}
            )

        return self._extract_jsonrpc_result(data)

    def _extract_jsonrpc_result(self, data):
        """Raise UserError on JSON-RPC error, otherwise return result dict."""
        if "error" in data:
            err = data["error"]
            raise UserError(
                _("MCP server '%(name)s' error %(code)s: %(msg)s")
                % {
                    "name": self.name,
                    "code": err.get("code", "?"),
                    "msg": err.get("message", ""),
                }
            )
        return data.get("result", {})

    # ── Public API ────────────────────────────────────────────────────────────

    def action_test_connection(self):
        self.ensure_one()
        try:
            if self.transport == "stdio":
                results = self._jsonrpc_session_stdio(
                    [
                        (
                            "initialize",
                            {
                                "protocolVersion": MCP_PROTOCOL_VERSION,
                                "clientInfo": {
                                    "name": "Odoo LLM MCP Client",
                                    "version": "18.0.1.0.0",
                                },
                                "capabilities": {},
                            },
                            1,
                        ),
                        ("notifications/initialized", {}, None),
                        ("ping", {}, 2),
                    ]
                )
                if 1 not in results:
                    raise UserError(
                        _("No response to initialize from '%s'.") % self.name
                    )
            else:
                self._mcp_open_session(renew=True)._jsonrpc_call("ping", req_id=2)
            self.write({"sync_status": "ok", "sync_error": False})
            return {
                "type": "ir.actions.client",
                "tag": "display_notification",
                "params": {
                    "title": _("Connection OK"),
                    "message": _("Successfully connected to '%s'.") % self.name,
                    "type": "success",
                    "sticky": False,
                },
            }
        except Exception as e:
            self.write({"sync_status": "error", "sync_error": str(e)})
            return {
                "type": "ir.actions.client",
                "tag": "display_notification",
                "params": {
                    "title": _("Connection Failed"),
                    "message": str(e),
                    "type": "danger",
                    "sticky": True,
                },
            }

    def action_sync_tools(self):
        self.ensure_one()
        try:
            tools = self._fetch_tools_list()
            stats = self._upsert_tools(tools)
            self.write(
                {
                    "last_sync_date": fields.Datetime.now(),
                    "sync_status": "ok",
                    "sync_error": False,
                }
            )
            return {
                "type": "ir.actions.client",
                "tag": "display_notification",
                "params": {
                    "title": _("Sync Complete"),
                    "message": _(
                        "%(created)d created, %(updated)d updated, %(deactivated)d deactivated."
                    )
                    % stats,
                    "type": "success",
                    "sticky": False,
                    "next": {"type": "ir.actions.client", "tag": "reload"},
                },
            }
        except Exception as e:
            _logger.exception("MCP tool sync failed for %s", self.name)
            self.write(
                {
                    "last_sync_date": fields.Datetime.now(),
                    "sync_status": "error",
                    "sync_error": str(e),
                }
            )
            return {
                "type": "ir.actions.client",
                "tag": "display_notification",
                "params": {
                    "title": _("Sync Failed"),
                    "message": str(e),
                    "type": "danger",
                    "sticky": True,
                },
            }

    def action_view_tools(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Tools — %s") % self.name,
            "res_model": "llm.tool",
            "view_mode": "list,form",
            "domain": [
                ("mcp_server_id", "=", self.id),
                ("implementation", "=", "mcp_client"),
            ],
            "context": {"default_mcp_server_id": self.id},
        }

    # ── MCP protocol helpers ──────────────────────────────────────────────────

    def _fetch_tools_page(self, session, params):
        if self.transport == "stdio":
            results = self._jsonrpc_session_stdio(
                [
                    (
                        "initialize",
                        {
                            "protocolVersion": MCP_PROTOCOL_VERSION,
                            "clientInfo": {
                                "name": "Odoo LLM MCP Client",
                                "version": "18.0.1.0.0",
                            },
                            "capabilities": {},
                        },
                        1,
                    ),
                    # notifications/initialized has no id (it's a notification)
                    ("notifications/initialized", {}, None),
                    ("tools/list", params, 3),
                ]
            )
            return results.get(3, {})
        return session._jsonrpc_call("tools/list", params=params, req_id=3)

    def _fetch_tools_list(self):
        """Every page of tools/list."""
        self.ensure_one()
        session = self if self.transport == "stdio" else self._mcp_open_session()
        tools, cursor = [], None
        for _page in range(MAX_TOOL_PAGES):
            result = self._fetch_tools_page(
                session, {"cursor": cursor} if cursor else {}
            )
            page = result.get("tools", [])
            if not isinstance(page, list):
                raise UserError(
                    _("Unexpected tools/list response from '%(name)s': %(data)s")
                    % {"name": self.name, "data": str(result)[:200]}
                )
            tools += page
            cursor = result.get("nextCursor")
            if not cursor:
                return tools
        raise UserError(
            _("'%s' lists more than %d pages of tools.") % (self.name, MAX_TOOL_PAGES)
        )

    def _call_tool(self, tool_name, arguments):
        self.ensure_one()
        if self.transport == "stdio":
            results = self._jsonrpc_session_stdio(
                [
                    (
                        "initialize",
                        {
                            "protocolVersion": MCP_PROTOCOL_VERSION,
                            "clientInfo": {
                                "name": "Odoo LLM MCP Client",
                                "version": "18.0.1.0.0",
                            },
                            "capabilities": {},
                        },
                        1,
                    ),
                    ("notifications/initialized", {}, None),
                    ("tools/call", {"name": tool_name, "arguments": arguments}, 10),
                ]
            )
            result = results.get(10, {})
        else:
            result = self._mcp_open_session()._jsonrpc_call(
                "tools/call",
                params={"name": tool_name, "arguments": arguments},
                req_id=10,
            )
        text = "\n".join(
            filter(
                None, (self._content_text(block) for block in result.get("content", []))
            )
        )
        if not text and isinstance(result.get("structuredContent"), dict):
            text = json.dumps(result["structuredContent"])
        if result.get("isError", False):
            raise UserError(
                _(
                    "Remote MCP tool '%(tool)s' on '%(server)s' returned an error: %(msg)s"
                )
                % {"tool": tool_name, "server": self.name, "msg": text}
            )
        return result, text

    @staticmethod
    def _content_text(block):
        """A content block as text: media and resources are described, not dropped."""
        kind = block.get("type")
        if kind == "text":
            return block.get("text", "")
        if kind in ("image", "audio"):
            size = len(block.get("data") or "") * 3 // 4
            return f"[{kind} {block.get('mimeType', '')}, {size} bytes]"
        if kind == "resource_link":
            return f"[{block.get('name') or 'resource'}: {block.get('uri', '')}]"
        if kind == "resource":
            resource = block.get("resource") or {}
            return resource.get("text") or f"[resource: {resource.get('uri', '')}]"
        return ""

    def _call_tool_text(self, tool_name, arguments):
        """The tool's answer as text, for an assistant to read."""
        return self._call_tool(tool_name, arguments)[1]

    def _call_tool_data(self, tool_name, arguments):
        """The tool's structured answer, for code to read."""
        result, text = self._call_tool(tool_name, arguments)
        if isinstance(result.get("structuredContent"), dict):
            return result["structuredContent"]
        try:
            return json.loads(text)
        except ValueError:
            raise UserError(
                _("'%(tool)s' on '%(server)s' answered no data: %(text)s")
                % {"tool": tool_name, "server": self.name, "text": text[:200]}
            ) from None

    # ── Tool upsert logic ─────────────────────────────────────────────────────

    def _upsert_tools(self, remote_tools):
        self.ensure_one()
        Tool = self.env["llm.tool"]

        existing = Tool.search(
            [("mcp_server_id", "=", self.id), ("implementation", "=", "mcp_client")]
        )
        existing_by_mcp_name = {t.mcp_tool_name: t for t in existing}

        remote_names = set()
        created = updated = 0

        for tool_def in remote_tools:
            mcp_name = tool_def.get("name", "").strip()
            if not mcp_name:
                continue

            remote_names.add(mcp_name)
            description = tool_def.get("description", "") or ""
            input_schema = tool_def.get("inputSchema") or {}

            # Sanitize: MCP tool names must match ^[a-zA-Z0-9_-]{1,64}$
            safe_server = re.sub(r"[^a-zA-Z0-9_-]", "_", self.name)
            safe_name = f"{safe_server}__{mcp_name}"
            if len(safe_name) > 64:
                # Cut names keep a hash of the full one, so two long names never meet.
                safe_name = f"{safe_name[:55]}_{hashlib.sha1(safe_name.encode()).hexdigest()[:8]}"

            vals = {
                "name": safe_name,
                "mcp_tool_name": mcp_name,
                "description": description,
                "implementation": "mcp_client",
                "mcp_server_id": self.id,
                "input_schema": json.dumps(input_schema, indent=2)
                if input_schema
                else False,
                "active": True,
                "read_only_hint": tool_def.get("annotations", {}).get(
                    "readOnlyHint", False
                ),
                "destructive_hint": tool_def.get("annotations", {}).get(
                    "destructiveHint", True
                ),
                "idempotent_hint": tool_def.get("annotations", {}).get(
                    "idempotentHint", False
                ),
                "open_world_hint": tool_def.get("annotations", {}).get(
                    "openWorldHint", True
                ),
            }

            existing_tool = existing_by_mcp_name.get(mcp_name)
            if existing_tool:
                if self._tool_changed(existing_tool, vals):
                    existing_tool.write(vals)
                    updated += 1
            else:
                Tool.create(vals)
                created += 1

        deactivated = 0
        for mcp_name, tool in existing_by_mcp_name.items():
            if mcp_name not in remote_names and tool.active:
                tool.write({"active": False})
                deactivated += 1

        _logger.info(
            "MCP tool sync for '%s': %d created, %d updated, %d deactivated",
            self.name,
            created,
            updated,
            deactivated,
        )
        return {"created": created, "updated": updated, "deactivated": deactivated}

    @staticmethod
    def _tool_changed(tool, vals):
        for f in ("name", "description", "input_schema", "active"):
            if (getattr(tool, f, None) or False) != (vals.get(f) or False):
                return True
        return False
