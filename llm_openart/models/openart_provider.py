import base64
import copy
import json
import logging
import mimetypes
import time

import requests

from odoo import _, fields, models
from odoo.exceptions import UserError

from odoo.addons.llm_mcp_client.models.llm_mcp_client_oauth import _public_https

_logger = logging.getLogger(__name__)

RUNNING = ("PENDING", "RUNNING", "QUEUED")
# Starter: $14 for 4 000 credits. Set llm_openart.usd_per_credit to the plan's.
USD_PER_CREDIT = "0.0035"
QUOTE_SECONDS = 3600
_quotes = {}
MAX_UPLOAD_BYTES = 200 * 1024 * 1024
REFERENCE_HINT = (
    "Odoo attachment ids of this conversation (photos, voice clips, videos). "
    "Name them in the prompt by position: image 1, image 2, the audio."
)


def _is_reference(spec):
    """A field holding OpenArt media references ({type, id, url, label})."""
    spec = spec.get("items", spec) if spec.get("type") == "array" else spec
    for option in spec.get("anyOf", [spec]):
        props = option.get("properties") or {}
        if "id" in props and ("url" in props or "type" in props):
            return True
    return False


class LLMProvider(models.Model):
    _inherit = "llm.provider"

    openart_server_id = fields.Many2one(
        "llm.mcp.client.server",
        string="OpenArt MCP server",
        help="OpenArt's MCP server, signed in by OAuth.",
    )

    def _get_available_services(self):
        return super()._get_available_services() + [("openart", "OpenArt")]

    def _openart(self, tool, **arguments):
        self.ensure_one()
        if not self.openart_server_id:
            raise UserError(_("Provider '%s' has no OpenArt MCP server.", self.name))
        return self.openart_server_id.sudo()._call_tool_data(tool, arguments)

    # ── Models ────────────────────────────────────────────────────────────────

    def openart_models(self, model_id=None):
        """One llm.model per (OpenArt model, mode); its form is read when first used."""
        listing = self._openart(
            "openart_model_list",
            **({"models": [model_id.split("/")[0]]} if model_id else {}),
        )
        for raw in listing.get("models", []):
            for media, modes in (raw.get("modes") or {}).items():
                for mode in modes:
                    name = f"{raw['id']}/{mode['mode']}"
                    if model_id and name != model_id:
                        continue
                    yield {
                        "id": name,
                        "name": name,
                        "details": {
                            "openart_model": raw["id"],
                            "openart_mode": mode["mode"],
                            "media": media,
                            "description": raw.get("summary", ""),
                            "display_name": f"{raw.get('displayName', raw['id'])} ({mode['mode']})",
                            "credits_default": mode.get("totalCredits"),
                            "capabilities": [
                                "image_generation" if media == "image" else "generation"
                            ],
                        },
                    }

    def _determine_model_use(self, name, capabilities):
        if self.service == "openart":
            return (
                "image_generation"
                if "image_generation" in capabilities
                else "generation"
            )
        return super()._determine_model_use(name, capabilities)

    def openart_should_generate_io_schema(self, model_record):
        return False

    def openart_should_generate_transcription_schema(self, model_record):
        return False

    def openart_get_input_schema(self, model):
        """The model's form, with media references asked as Odoo attachment ids. Cached on the model."""
        details = dict(model.details or {})
        if not details.get("openart_schema"):
            form = self._openart(
                "openart_model_form_get",
                model=details["openart_model"],
                mode=details["openart_mode"],
            )
            details["openart_schema"] = form["jsonSchema"]
            details["input_schema"] = self._openart_input_schema(form["jsonSchema"])
            model.sudo().details = details
        return details.get("input_schema") or self._openart_input_schema(
            details["openart_schema"]
        )

    def _openart_input_schema(self, schema):
        schema = copy.deepcopy(schema)
        for key, spec in (schema.get("properties") or {}).items():
            if not _is_reference(spec):
                continue
            item = {
                "anyOf": [{"type": "integer"}, {"type": "string"}],
                "description": REFERENCE_HINT,
            }
            if spec.get("type") == "array":
                schema["properties"][key] = {
                    "type": "array",
                    "items": item,
                    "description": REFERENCE_HINT,
                    **{k: spec[k] for k in ("minItems", "maxItems") if k in spec},
                }
            else:
                schema["properties"][key] = item
        return schema

    # ── Generation ────────────────────────────────────────────────────────────

    def openart_generate(self, input_data, model=None, stream=False, **kwargs):
        raise UserError(
            _(
                "OpenArt generations take minutes: they run only where results are sent later."
            )
        )

    def openart_queue_generation(self, input_data, model=None):
        """Upload the media it names, submit, and return OpenArt's historyId."""
        self.ensure_one()
        details = model.details or {}
        self.openart_get_input_schema(model)
        params = self._openart_resolve_inputs(
            dict(input_data or {}), model.details["openart_schema"]
        )
        tool = (
            "openart_generate_video"
            if details.get("media") == "video"
            else "openart_generate_image"
        )
        answer = self._openart(
            tool,
            model=details["openart_model"],
            mode=details["openart_mode"],
            params=params,
        )
        history_id = answer.get("historyId") or next(
            (
                item.get("historyId")
                for item in answer.get("items") or []
                if item.get("historyId")
            ),
            None,
        )
        if not history_id:
            raise UserError(
                _("OpenArt did not start the generation: %s", str(answer)[:300])
            )
        return history_id

    def openart_queued_generation_result(self, request_id, model=None):
        """None while OpenArt is on it, else (output_data, urls); raises when it failed."""
        status = self._openart("openart_creation_get", historyId=request_id)
        state = (status.get("status") or "").upper()
        if state in RUNNING:
            return None
        if state != "COMPLETED":
            raise UserError(
                _(
                    "OpenArt generation %(state)s: %(error)s",
                    state=state.lower() or "unknown",
                    error=status.get("error") or status.get("message") or "",
                )
            )
        urls = [
            {
                "url": item["url"],
                "content_type": mimetypes.guess_type(item["url"].split("?")[0])[0]
                or f"{item.get('mediaType', 'application')}/octet-stream",
            }
            for item in status.get("resources") or []
            if item.get("url")
        ]
        return {
            "raw_response": status,
            "model_name": model.name,
            "provider": "openart",
        }, urls

    # ── Price ─────────────────────────────────────────────────────────────────

    def openart_generation_cost_usd(self, model, inputs):
        """OpenArt's quote for these settings, in USD; quotes are kept an hour."""
        self.ensure_one()
        self.openart_get_input_schema(model)
        details = model.details
        props = details["openart_schema"].get("properties") or {}
        params = {
            k: v
            for k, v in (inputs or {}).items()
            if k in props and not _is_reference(props[k])
        }
        key = (
            self.env.cr.dbname,
            self.id,
            self.openart_server_id.id,
            model.name,
            json.dumps(params, sort_keys=True, default=str),
        )
        cached = _quotes.get(key)
        if cached and cached[0] > time.time():
            credits = cached[1]
        else:
            quote = self._openart(
                "openart_model_cost",
                model=details["openart_model"],
                mode=details["openart_mode"],
                params=params,
            )
            items = quote.get("items") or []
            if not items:
                return None
            credits = items[0]["totalCredits"]
            _quotes[key] = (time.time() + QUOTE_SECONDS, credits)
        rate = float(
            self.env["ir.config_parameter"]
            .sudo()
            .get_param("llm_openart.usd_per_credit", USD_PER_CREDIT)
        )
        return credits * rate

    # ── References ────────────────────────────────────────────────────────────

    def _openart_resolve_inputs(self, inputs, schema):
        for key, spec in (schema.get("properties") or {}).items():
            if key not in inputs or not _is_reference(spec):
                continue
            value = inputs[key]
            refs = [
                self._openart_reference(item)
                for item in (value if isinstance(value, list) else [value])
            ]
            inputs[key] = refs if spec.get("type") == "array" else refs[0]
        return inputs

    def _openart_reference(self, value):
        """Only the conversation's own files: an OpenArt handle could name another customer's media."""
        raw = (
            value.split(":", 1)[-1]
            if isinstance(value, str) and value.startswith("attachment:")
            else value
        )
        try:
            attachment_id = int(raw)
        except (TypeError, ValueError):
            raise UserError(
                _("Not an attachment of this conversation: %s", value)
            ) from None
        return self._openart_upload(self._openart_allowed_attachment(attachment_id))

    def _openart_allowed_attachment(self, attachment_id):
        """Only the conversation's own files go to OpenArt, or, outside one, files the user may read."""
        attachment = self.env["ir.attachment"].sudo().browse(attachment_id).exists()
        message = self.env.context.get("message")
        if attachment and message and message.model and message.res_id:
            messages = (
                self.env["mail.message"]
                .sudo()
                .search(
                    [("model", "=", message.model), ("res_id", "=", message.res_id)]
                )
            )
            # A video part's last frame hangs on the tool message that made it.
            if (
                attachment in messages.attachment_ids
                or (attachment.res_model, attachment.res_id)
                == (message.model, message.res_id)
                or (
                    attachment.res_model == "mail.message"
                    and attachment.res_id in messages.ids
                )
            ):
                return attachment
        elif attachment:
            attachment.with_env(self.env).check_access("read")
            return attachment
        raise UserError(
            _("Attachment %s is not part of this conversation.", attachment_id)
        )

    def _openart_download(self, url):
        """A public https file, no redirects, no compression, at most MAX_UPLOAD_BYTES."""
        answer = requests.get(
            _public_https(url),
            timeout=(10, 120),
            stream=True,
            allow_redirects=False,
            headers={"Accept-Encoding": "identity"},
        )
        answer.raise_for_status()
        if (
            answer.headers.get("Content-Encoding", "identity") != "identity"
            or int(answer.headers.get("Content-Length") or 0) > MAX_UPLOAD_BYTES
        ):
            raise UserError(_("%s cannot be sent to OpenArt.", url))
        data = bytearray()
        for chunk in answer.raw.stream(1 << 20, decode_content=False):
            if len(data) + len(chunk) > MAX_UPLOAD_BYTES:
                raise UserError(_("%s is too big to send to OpenArt.", url))
            data += chunk
        return bytes(data)

    def _openart_upload(self, attachment):
        """Send a file to OpenArt (sign, PUT, confirm) and return its visual reference."""
        if attachment.type == "url":
            data = self._openart_download(attachment.url)
        else:
            data = base64.b64decode(attachment.datas or b"")
        mimetype = attachment.mimetype or "application/octet-stream"
        media = mimetype.split("/")[0]
        if media not in ("image", "audio", "video"):
            raise UserError(
                _(
                    "%(name)s is %(type)s: OpenArt takes images, audio and video.",
                    name=attachment.name,
                    type=mimetype,
                )
            )
        signed = self._openart(
            "openart_upload_sign",
            mediaType=media,
            size=len(data),
            contentType=mimetype,
            filename=attachment.name or f"file.{mimetype.split('/')[-1]}",
            purpose="create-video",
            label=attachment.name or media,
        )
        headers = dict(signed.get("headers") or {}, **{"Content-Type": mimetype})
        requests.put(
            signed["signURL"], data=data, headers=headers, timeout=(10, 300)
        ).raise_for_status()
        meta = self._openart(
            "openart_upload_metadata_get",
            mediaUrl=signed["accessURL"],
            mediaType=media,
            uploadId=signed.get("uploadId") or signed["accessURL"],
            label=attachment.name or media,
        )
        _logger.info(
            "openart: uploaded attachment %s (%s, %s bytes)",
            attachment.id,
            mimetype,
            len(data),
        )
        return meta.get("visualReference") or meta
