import base64
import json
import logging
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from .fal_ai_model_use import derive_model_use

_logger = logging.getLogger(__name__)

try:
    import fal_client
except ImportError:
    _logger.warning(
        "Could not import fal_client. Install the package with pip: pip install fal_client"
    )
    fal_client = None


class LLMProvider(models.Model):
    _inherit = "llm.provider"

    FAL_TRANSCRIPTION_FIELD_CANDIDATES = (
        "audio_url",
        "audio",
        "file_url",
        "file",
        "media_url",
        "input_audio",
    )

    FAL_PROMPT_FIELD_CANDIDATES = (
        "prompt",
        "initial_prompt",
    )

    FAL_LANGUAGE_FIELD_CANDIDATES = (
        "language",
        "language_code",
    )

    webhook_url = fields.Char(
        string="Webhook URL", help="URL where FAL.AI will send completion notifications"
    )

    @api.model
    def _get_available_services(self):
        services = super()._get_available_services()
        services.append(("fal_ai", "Fal.ai"))
        return services

    def fal_ai_get_client(self):
        """Initializes and returns the fal.ai client."""
        if not fal_client:
            raise UserError(
                _(
                    "The fal_client package is not installed. Install it with pip: pip install fal_client"
                )
            )

        # A client per call, so a key changed on the provider is used at once
        # (the module-level client reads FAL_KEY once per process).
        return fal_client.SyncClient(key=self.api_key)

    def fal_ai_chat(self, messages, model=None, stream=False, **kwargs):
        """FAL AI doesn't support chat directly"""
        raise UserError(_("FAL AI provider does not support chat functionality"))

    def fal_ai_embedding(self, texts, model=None):
        """FAL AI doesn't support embeddings directly"""
        raise UserError(_("FAL AI provider does not support embedding functionality"))

    def fal_ai_transcribe_audio(
        self,
        data,
        filename,
        mimetype,
        model=None,
        prompt=None,
        language=None,
        **kwargs,
    ):
        """Transcribe audio with a Fal.ai transcription model."""
        self.ensure_one()
        client = self.fal_ai_get_client()

        model = self.get_model(model, "transcription")
        inputs = self._fal_ai_build_transcription_inputs(
            model=model,
            data=data,
            filename=filename,
            mimetype=mimetype,
            prompt=prompt,
            language=language,
        )

        try:
            result = client.run(model.name, arguments=inputs)
        except Exception as e:
            _logger.error(f"Error in FAL AI transcription: {e}")
            raise UserError(_(f"FAL AI transcription failed: {str(e)}")) from e

        parsed = self._fal_ai_parse_transcription_output(result)
        return {
            "text": parsed.get("text", ""),
            "language": parsed.get("language"),
            "duration": parsed.get("duration"),
            "model": model.name,
        }

    def fal_ai_generate(self, input_data, model=None, stream=False, **kwargs):
        """Generate content using FAL AI

        Returns:
            tuple: (output_dict, urls_list) where:
                - output_dict: Dictionary containing provider-specific output data
                - urls_list: List of dictionaries with URL metadata
        """
        self.ensure_one()
        client = self.fal_ai_get_client()

        # Get the model name
        model_name = model.name if model else None
        if not model_name:
            raise ValueError("Model name is required")

        input_data = (
            json.loads(input_data) if isinstance(input_data, str) else input_data
        )
        input_data = self._fal_ai_resolve_inputs(input_data, model)
        self._fal_ai_validate_inputs(input_data, model)

        try:
            if stream:
                return self._fal_ai_generate_stream(client, model_name, input_data)
            else:
                return self._fal_ai_generate_sync(client, model_name, input_data)
        except Exception as e:
            _logger.error(f"Error in FAL AI generate: {e}")
            raise UserError(_(f"FAL AI generation failed: {str(e)}")) from e

    def fal_ai_queue_generation(self, input_data, model=None):
        """Submit to fal's queue and return its request id at once."""
        self.ensure_one()
        input_data = (
            json.loads(input_data) if isinstance(input_data, str) else input_data
        )
        input_data = self._fal_ai_resolve_inputs(input_data, model)
        self._fal_ai_validate_inputs(input_data, model)
        try:
            handle = self.fal_ai_get_client().submit(model.name, arguments=input_data)
        except Exception as e:
            raise UserError(_("FAL AI generation failed: %s", e)) from e
        return handle.request_id

    def fal_ai_queued_generation_result(self, request_id, model=None):
        """None while fal is still on it, else (output_data, urls); raises when it failed."""
        self.ensure_one()
        client = self.fal_ai_get_client()
        status = client.status(model.name, request_id)
        if not isinstance(status, fal_client.Completed):
            return None
        if status.error:
            raise UserError(_("FAL AI generation failed: %s", status.error))
        try:
            result = client.result(model.name, request_id)
        except Exception as e:
            raise UserError(_("FAL AI generation failed: %s", e)) from e
        output_data = {
            "raw_response": result,
            "model_name": model.name,
            "provider": "fal_ai",
        }
        return output_data, self._fal_ai_extract_urls_with_metadata(result)

    def _fal_ai_generate_sync(self, client, model_name, input_data):
        """Generate content synchronously"""
        _logger.info(f"FAL.AI SYNC GENERATION - Model: {model_name}")
        _logger.info(
            f"FAL.AI SYNC GENERATION - Input data: {json.dumps(input_data, indent=2)}"
        )

        result = client.run(model_name, arguments=input_data)

        _logger.info(f"FAL.AI SYNC GENERATION - Raw result type: {type(result)}")
        _logger.info(
            f"FAL.AI SYNC GENERATION - Raw result: {json.dumps(result, indent=2) if isinstance(result, (dict, list)) else str(result)}"
        )

        # Extract URLs with metadata from the result
        urls = self._fal_ai_extract_urls_with_metadata(result)

        _logger.info(f"FAL.AI SYNC GENERATION - Extracted URLs count: {len(urls)}")
        for i, url_data in enumerate(urls):
            _logger.info(
                f"FAL.AI SYNC GENERATION - URL {i+1}: {json.dumps(url_data, indent=2)}"
            )

        # Create output data
        output_data = {
            "raw_response": result,
            "model_name": model_name,
            "inputs": input_data,
            "provider": "fal_ai",
        }

        _logger.info(
            f"FAL.AI SYNC GENERATION - Final output data keys: {list(output_data.keys())}"
        )

        return (output_data, urls)

    def _fal_ai_generate_stream(self, client, model_name, input_data):
        """Stream generation results"""
        try:
            stream = client.stream(model_name, arguments=input_data)
            for event in stream:
                if hasattr(event, "data"):
                    urls = self._fal_ai_extract_urls_with_metadata(event.data)
                    output_data = {
                        "raw_response": event.data,
                        "model_name": model_name,
                        "inputs": input_data,
                        "provider": "fal_ai",
                    }
                    yield {"content": (output_data, urls)}
                else:
                    output_data = {
                        "raw_response": event,
                        "model_name": model_name,
                        "inputs": input_data,
                        "provider": "fal_ai",
                    }
                    yield {"content": (output_data, [])}
        except Exception as e:
            _logger.error(f"Error in FAL AI stream: {e}")
            raise UserError(_(f"FAL AI streaming failed: {str(e)}")) from e

    # Schema field → generic keys the assistant may pass for it, in priority order.
    # Edit models disagree on names (image_url / image_urls / instruction), so the
    # schema decides; a key the schema already declares is never moved.
    _FAL_INPUT_FIELD_SOURCES = {
        "image_url": ["image", "image_urls", "images"],
        "image_urls": [
            "image", "images", "image_url",
            "reference_image", "reference_image_url", "reference_images",
        ],
        "reference_image_url": ["reference_image", "reference_images"],
        "reference_image_urls": ["reference_image", "reference_images", "reference_image_url"],
        "audio_url": ["audio", "voice_sample", "ref_audio"],
        "ref_audio_url": ["voice_sample", "ref_audio", "audio", "audio_url"],
        "video_url": ["video"],
        "mask_url": ["mask"],
        "instruction": ["prompt"],
        "prompt": ["instruction"],
    }

    def _fal_ai_resolve_inputs(self, inputs, model):
        """Resolve attachment IDs → data URIs, then fill the model's schema fields
        from the generic keys the assistant used (e.g. "image" → "image_urls": [...])."""
        if not inputs or not isinstance(inputs, dict):
            return inputs

        # Only media fields hold attachment IDs: `duration: 90` was sent as attachment 90's
        # PNG (smartacus, 2026-09-15).
        resolved = {
            key: self._fal_ai_resolve_attachment_value(value) if self._fal_ai_is_media_key(key) else value
            for key, value in inputs.items()
        }
        schema_props = (self._fal_ai_get_input_schema(model) or {}).get("properties", {})
        if not schema_props:
            return resolved

        for field, sources in self._FAL_INPUT_FIELD_SOURCES.items():
            if field not in schema_props or resolved.get(field) not in (None, "", []):
                continue
            values, used = [], []
            for source in sources:
                if source in schema_props or resolved.get(source) in (None, "", []):
                    continue
                value = resolved[source]
                for item in value if isinstance(value, list) else [value]:
                    if item not in values:
                        values.append(item)
                used.append(source)
            if not values:
                continue
            is_array = self._fal_ai_is_array_field(schema_props[field])
            resolved[field] = values if is_array else values[0]
            for source in used:
                resolved.pop(source, None)
            _logger.info("fal_ai: filled input %s from %s", field, used)
        return resolved

    def _fal_ai_resolve_attachment_value(self, value):
        """An attachment reference (569, "569", "attachment:569", or a list) → data URI."""
        if isinstance(value, list):
            return [self._fal_ai_resolve_attachment_value(item) for item in value]
        att_id = None
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            att_id = value
        elif isinstance(value, str):
            raw = value.split(":", 1)[-1] if value.startswith("attachment:") else value
            if raw.isdigit():
                att_id = int(raw)
        if not att_id:
            return value
        att = self.env["ir.attachment"].sudo().browse(att_id)
        if not (att.exists() and att.datas):
            return value
        mimetype = att.mimetype or "application/octet-stream"
        _logger.info("fal_ai: resolved attachment %s (%s)", att_id, mimetype)
        return f"data:{mimetype};base64,{att.datas.decode()}"

    _FAL_MEDIA_KEYS = frozenset({
        "image", "images", "audio", "video", "mask", "voice_sample", "ref_audio",
        "reference_image", "reference_images", "attachment", "attachments",
    })

    @classmethod
    def _fal_ai_is_media_key(cls, key):
        return key in cls._FAL_MEDIA_KEYS or key.endswith(("_url", "_urls"))

    @staticmethod
    def _fal_ai_is_array_field(spec):
        if spec.get("type") == "array":
            return True
        return any(
            isinstance(option, dict) and option.get("type") == "array"
            for option in spec.get("anyOf", [])
        )

    def fal_ai_get_input_schema(self, model):
        return self._fal_ai_get_input_schema(model)

    def _fal_ai_get_input_schema(self, model):
        """Return the normalized input schema, falling back to OpenAPI refs."""
        if not model:
            return {}

        details = model.details or {}
        input_schema = details.get("input_schema")
        if input_schema:
            return input_schema

        openapi_schema = details.get("openapi")
        if not openapi_schema:
            return {}

        extracted_input_schema, _output_schema = self._fal_ai_extract_openapi_io_schemas(
            openapi_schema
        )
        return extracted_input_schema or {}

    def _fal_ai_validate_inputs(self, inputs, model):
        """Fail fast for missing required fal.ai fields before making the API call."""
        if not inputs or not isinstance(inputs, dict):
            raise UserError(_("Generation inputs are required."))

        input_schema = self._fal_ai_get_input_schema(model)
        required = input_schema.get("required", []) if input_schema else []
        missing = [field for field in required if inputs.get(field) in (None, "")]
        if missing:
            # Name every field so the assistant's retry uses the right ones.
            raise UserError(
                _(
                    "Missing required generation input(s): %(missing)s. "
                    "This model takes: %(fields)s (required: %(required)s)."
                )
                % {
                    "missing": ", ".join(sorted(missing)),
                    "fields": ", ".join(sorted(input_schema.get("properties", {}))) or "-",
                    "required": ", ".join(sorted(required)),
                }
            )

    _FAL_MODELS_PER_FETCH = 200  # max models per button click (20 pages × 10)

    def fal_ai_models(self, model_id=None):
        """Fetch up to _FAL_MODELS_PER_FETCH models per call, resuming from stored cursor.

        On each call the cursor is advanced. When the API signals no more pages the
        cursor is cleared so the next call starts over from page 1.
        """
        self.ensure_one()
        start_cursor = self.models_fetch_cursor or None
        raw_models, next_cursor = self._fal_ai_fetch_models_batched(
            model_id=model_id,
            start_cursor=start_cursor,
            max_items=None if model_id else self._FAL_MODELS_PER_FETCH,
        )
        if not model_id:
            self.sudo().models_fetch_cursor = next_cursor or False
        for raw_model in raw_models:
            parsed = self._fal_ai_parse_model(raw_model)
            if parsed:
                yield parsed

    def _fal_ai_fetch_models_batched(self, model_id=None, start_cursor=None, max_items=None):
        """Fetch fal.ai models up to max_items starting from start_cursor.

        Returns (raw_models_list, next_cursor).
        next_cursor is False when all pages are exhausted (caller should reset).
        """
        base_url = (self.api_base or "https://api.fal.ai/v1").rstrip("/")
        models_url = base_url if base_url.endswith("/models") else f"{base_url}/models"

        params = [("status", "active")]
        if model_id:
            params.append(("endpoint_id", model_id))
        else:
            params.append(("limit", "10"))
        params.append(("expand", "openapi-3.0"))

        cursor = start_cursor
        raw_models = []
        next_cursor = False

        while True:
            if max_items is not None and len(raw_models) >= max_items:
                next_cursor = cursor  # resume here on next call
                break

            current_params = list(params)
            if cursor:
                current_params.append(("cursor", cursor))

            url = f"{models_url}?{urlencode(current_params, doseq=True)}"
            request = Request(
                url,
                headers={
                    "Authorization": f"Key {self.api_key}",
                    "Accept": "application/json",
                },
            )

            try:
                with urlopen(request, timeout=30) as response:
                    payload = json.loads(response.read().decode("utf-8"))
            except HTTPError as e:
                body = e.read().decode("utf-8", errors="ignore")
                raise UserError(
                    _("Fal.ai model fetch failed with HTTP %s: %s") % (e.code, body or e.reason)
                ) from e
            except URLError as e:
                raise UserError(
                    _("Fal.ai model fetch failed: %s") % (e.reason or str(e))
                ) from e

            for raw_model in payload.get("models", []):
                raw_models.append(raw_model)
                if max_items is not None and len(raw_models) >= max_items:
                    break

            if model_id:
                break

            cursor = payload.get("next_cursor")
            if not cursor or not payload.get("has_more"):
                next_cursor = False  # exhausted — next call starts from page 1
                break

        return raw_models, next_cursor

    def _fal_ai_parse_model(self, raw_model):
        """Normalize a Fal platform model record into the Odoo import format."""
        endpoint_id = raw_model.get("endpoint_id")
        if not endpoint_id:
            return None

        metadata = raw_model.get("metadata") or {}
        category = (metadata.get("category") or "").lower()

        details = self.serialize_model_data(raw_model)
        details["category"] = category
        details["description"] = metadata.get("description", "")

        openapi_schema = raw_model.get("openapi")
        if openapi_schema:
            input_schema, output_schema = self._fal_ai_extract_openapi_io_schemas(
                openapi_schema
            )
            if input_schema:
                details["input_schema"] = input_schema
            if output_schema:
                details["output_schema"] = output_schema

        # After the schemas: what the model returns decides, not the category.
        details["capabilities"] = [derive_model_use(endpoint_id, details)[0]]

        return {
            "id": endpoint_id,
            "name": endpoint_id,
            "details": details,
        }

    def _determine_model_use(self, name, capabilities):
        # A Fal capability is the model_use derived at import; the base rules would
        # turn generation and image_generation into chat.
        if self.service == "fal_ai" and capabilities:
            usages = dict(self.env["llm.model"]._get_available_model_usages())
            if capabilities[0] in usages:
                return capabilities[0]
        return super()._determine_model_use(name, capabilities)

    def fal_ai_should_generate_transcription_schema(self, model_record):
        return False

    def fal_ai_generate_transcription_schema(self, model_record):
        return model_record.details

    def _fal_ai_extract_openapi_io_schemas(self, openapi_schema):
        """Extract fal.ai input/output schemas from OpenAPI, including named refs."""
        schemas = openapi_schema.get("components", {}).get("schemas", {})
        input_schema = schemas.get("Input")
        output_schema = schemas.get("Output")

        input_ref = self._fal_ai_find_request_body_ref(openapi_schema)
        if input_ref:
            input_schema = self._fal_ai_resolve_schema_ref(openapi_schema, input_ref)

        output_ref = self._fal_ai_find_success_response_ref(openapi_schema)
        if output_ref:
            output_schema = self._fal_ai_resolve_schema_ref(openapi_schema, output_ref)

        return input_schema, output_schema

    def _fal_ai_find_request_body_ref(self, openapi_schema):
        for path_data in openapi_schema.get("paths", {}).values():
            for operation in path_data.values():
                if not isinstance(operation, dict):
                    continue
                schema = (
                    operation.get("requestBody", {})
                    .get("content", {})
                    .get("application/json", {})
                    .get("schema", {})
                )
                ref = schema.get("$ref")
                if ref:
                    return ref
        return None

    def _fal_ai_find_success_response_ref(self, openapi_schema):
        for path_data in openapi_schema.get("paths", {}).values():
            for operation in path_data.values():
                if not isinstance(operation, dict):
                    continue
                responses = operation.get("responses", {})
                for status in ("200", 200):
                    schema = (
                        responses.get(status, {})
                        .get("content", {})
                        .get("application/json", {})
                        .get("schema", {})
                    )
                    ref = schema.get("$ref")
                    if ref and not ref.endswith("/QueueStatus"):
                        return ref
        return None

    def _fal_ai_resolve_schema_ref(self, openapi_schema, ref):
        prefix = "#/components/schemas/"
        if not isinstance(ref, str) or not ref.startswith(prefix):
            return None
        return (
            openapi_schema.get("components", {})
            .get("schemas", {})
            .get(ref[len(prefix):])
        )

    def _fal_ai_build_transcription_inputs(
        self,
        model,
        data,
        filename,
        mimetype,
        prompt=None,
        language=None,
    ):
        schema = ((model.details or {}).get("input_schema") or {}).get("properties", {})
        inputs = {}
        # WhatsApp voice notes arrive as "audio/ogg; codecs=opus"; parameters break the data URL.
        media_type = (mimetype or "application/octet-stream").split(";", 1)[0].strip()
        data_uri = f"data:{media_type};base64,{base64.b64encode(data).decode()}"

        for field_name in self.FAL_TRANSCRIPTION_FIELD_CANDIDATES:
            if field_name in schema:
                inputs[field_name] = data_uri
                break
        else:
            inputs["audio_url"] = data_uri

        if "filename" in schema:
            inputs["filename"] = filename
        elif "file_name" in schema:
            inputs["file_name"] = filename

        if prompt:
            for field_name in self.FAL_PROMPT_FIELD_CANDIDATES:
                if field_name in schema:
                    inputs[field_name] = prompt
                    break
            else:
                inputs["prompt"] = prompt

        if language:
            for field_name in self.FAL_LANGUAGE_FIELD_CANDIDATES:
                if field_name in schema:
                    inputs[field_name] = language
                    break
            else:
                inputs["language"] = language

        return inputs

    def _fal_ai_parse_transcription_output(self, result):
        if isinstance(result, str):
            return {"text": result, "language": None, "duration": None}

        if isinstance(result, list):
            if len(result) == 1:
                return self._fal_ai_parse_transcription_output(result[0])
            return {
                "text": "\n".join(str(item) for item in result if item is not None),
                "language": None,
                "duration": None,
            }

        if isinstance(result, dict):
            text = self._fal_ai_extract_transcription_text(result)
            return {
                "text": text or "",
                "language": result.get("language") or result.get("detected_language"),
                "duration": result.get("duration") or result.get("audio_duration"),
            }

        return {"text": str(result), "language": None, "duration": None}

    def _fal_ai_extract_transcription_text(self, payload):
        for key in (
            "text",
            "transcript",
            "transcription",
            "output",
            "result",
            "prediction",
        ):
            value = payload.get(key)
            if isinstance(value, str):
                return value
            if isinstance(value, dict):
                nested = self._fal_ai_extract_transcription_text(value)
                if nested:
                    return nested
            if isinstance(value, list):
                parts = [str(item) for item in value if isinstance(item, (str, int, float))]
                if parts:
                    return "\n".join(parts)
        return ""

    def fal_ai_format_generation_response(self, raw_response, output_schema):
        """Format the raw generation response according to the output processing config

        Args:
            raw_response: The raw response from the provider (e.g., fal_ai client.run()).
                          Typically a list of URLs or a single URL string for images.
            output_schema (dict): Schema of the output.

        Returns:
            list: A list of strings (e.g., URLs) extracted from the raw_response.
                  Returns an empty list if no suitable strings are found or
                  if the raw_response format is unexpected.
        """
        extracted_strings = []

        if isinstance(raw_response, list):
            for item in raw_response:
                if isinstance(item, str):
                    extracted_strings.append(item)
                else:
                    _logger.warning(
                        f"FAL AI: Item in raw_response list is not a string: {item} (type: {type(item)}). Output schema: {output_schema}"
                    )
        elif isinstance(raw_response, str):
            extracted_strings.append(raw_response)
        elif raw_response is None:
            _logger.info(
                f"FAL AI: Raw response is None for schema {output_schema}. Returning empty list."
            )
        else:
            _logger.warning(
                f"FAL AI: Unexpected raw_response type: {type(raw_response)}. Full response: {raw_response}. Output schema: {output_schema}"
            )

        _logger.info(f"FAL AI: Extracted strings: {extracted_strings}")
        return extracted_strings

    def _fal_ai_extract_urls_with_metadata(self, result):
        """Extract URLs with metadata from fal_ai result"""
        urls = []

        _logger.info(f"FAL.AI URL EXTRACTION - Input result type: {type(result)}")
        _logger.info(
            f"FAL.AI URL EXTRACTION - Input result: {json.dumps(result, indent=2) if isinstance(result, (dict, list)) else str(result)}"
        )

        if result is None:
            _logger.info("FAL.AI URL EXTRACTION - Result is None, returning empty list")
            return urls

        # Handle both training outputs and standard image generation
        if isinstance(result, dict):
            # First, check if this looks like a training output
            training_file_keys = [key for key in result.keys() if key.endswith("_file")]

            _logger.info(
                f"FAL.AI URL EXTRACTION - Training file keys found: {training_file_keys}"
            )

            if training_file_keys:
                # This is a training output, extract file URLs
                for key, value in result.items():
                    if isinstance(value, dict) and "url" in value:
                        url_data = {
                            "url": value["url"],
                            "filename": key,  # Use the key as filename for attachment identification
                            "content_type": value.get(
                                "content_type", "application/octet-stream"
                            ),
                            "original_filename": value.get("file_name", "unknown"),
                            "file_type": key,
                        }

                        # Add file size if available
                        if "file_size" in value:
                            url_data["file_size"] = value["file_size"]

                        urls.append(url_data)
                        _logger.info(
                            f"FAL.AI URL EXTRACTION - Training file extracted: {json.dumps(url_data, indent=2)}"
                        )

                _logger.info(
                    f"FAL.AI URL EXTRACTION - Training output processed, total URLs: {len(urls)}"
                )
                return urls

            # If not training output, check for standard media generation patterns
            elif "images" in result:
                _logger.info(
                    "FAL.AI URL EXTRACTION - Processing standard image generation with 'images' key"
                )
                # Standard image generation with 'images' key
                for i, item in enumerate(result["images"]):
                    url_data = self._fal_ai_extract_single_url_with_metadata(item)
                    if url_data:
                        urls.append(url_data)
                        _logger.info(
                            f"FAL.AI URL EXTRACTION - Image {i+1} extracted: {json.dumps(url_data, indent=2)}"
                        )
            elif any(key in result for key in ("image", "audio", "video")):
                media_keys = [key for key in ("image", "audio", "video") if key in result]
                _logger.info(
                    f"FAL.AI URL EXTRACTION - Processing media container keys: {media_keys}"
                )
                for key in media_keys:
                    value = result[key]
                    items = value if isinstance(value, list) else [value]
                    for i, item in enumerate(items):
                        url_data = self._fal_ai_extract_single_url_with_metadata(item)
                        if url_data:
                            url_data.setdefault("filename", f"{key}_{i + 1}")
                            urls.append(url_data)
                            _logger.info(
                                f"FAL.AI URL EXTRACTION - {key} {i+1} extracted: {json.dumps(url_data, indent=2)}"
                            )
            else:
                _logger.info(
                    "FAL.AI URL EXTRACTION - No 'images' key found, checking for other URL fields"
                )
                # Check for other potential URL fields in the dictionary
                url_data = self._fal_ai_extract_single_url_with_metadata(result)
                if url_data:
                    urls.append(url_data)
                    _logger.info(
                        f"FAL.AI URL EXTRACTION - Direct URL extracted: {json.dumps(url_data, indent=2)}"
                    )

        elif isinstance(result, list):
            _logger.info(
                f"FAL.AI URL EXTRACTION - Processing list with {len(result)} items"
            )
            # If result is a list, extract URLs from each item
            for i, item in enumerate(result):
                url_data = self._fal_ai_extract_single_url_with_metadata(item)
                if url_data:
                    urls.append(url_data)
                    _logger.info(
                        f"FAL.AI URL EXTRACTION - List item {i+1} extracted: {json.dumps(url_data, indent=2)}"
                    )

        else:
            _logger.info(
                "FAL.AI URL EXTRACTION - Processing single item (not list or dict)"
            )
            # If result is a single item (not a list or dict), extract URL directly
            url_data = self._fal_ai_extract_single_url_with_metadata(result)
            if url_data:
                urls.append(url_data)
                _logger.info(
                    f"FAL.AI URL EXTRACTION - Single item extracted: {json.dumps(url_data, indent=2)}"
                )

        _logger.info(f"FAL.AI URL EXTRACTION - Final URLs count: {len(urls)}")
        return urls

    def _fal_ai_extract_single_url_with_metadata(self, item):
        """Extract URL with metadata from a single result item"""
        if isinstance(item, dict):
            if "url" in item:
                url_data = {
                    "url": item["url"],
                    "content_type": item.get(
                        "content_type", "application/octet-stream"
                    ),
                    "filename": item["url"].split("/")[-1]
                    if item["url"]
                    else "generated_content",
                }

                # Add dimensions if available
                if "width" in item:
                    url_data["width"] = item["width"]
                if "height" in item:
                    url_data["height"] = item["height"]

                return url_data
            elif "content" in item and isinstance(item["content"], str):
                return {
                    "url": item["content"],
                    "content_type": "application/octet-stream",
                    "filename": item["content"].split("/")[-1]
                    if item["content"]
                    else "generated_content",
                }
        elif isinstance(item, str):
            return {
                "url": item,
                "content_type": "application/octet-stream",
                "filename": item.split("/")[-1] if item else "generated_content",
            }
        return None

    # ============================================================================
    # GENERATION JOB METHODS
    # ============================================================================

    def fal_ai_create_generation_job(self, job_record):
        """Submit a generation job to FAL.AI with webhook support"""
        self.ensure_one()

        _logger.info(f"FAL.AI JOB CREATION - Job ID: {job_record.id}")

        # Generate webhook URL dynamically (don't store on provider to avoid permission issues)
        webhook_url = self.webhook_url
        if not webhook_url:
            base_url = self.env["ir.config_parameter"].sudo().get_param("web.base.url")
            webhook_url = f"{base_url}/llm/generate_job/webhook/{job_record.id}"

        _logger.info(f"FAL.AI JOB CREATION - Webhook URL: {webhook_url}")

        fal_client = self.fal_ai_get_client()

        # Get the model name
        model_name = job_record.model_id.name
        if not model_name:
            raise UserError(_("Model name is required"))

        _logger.info(f"FAL.AI JOB CREATION - Model: {model_name}")

        # Prepare inputs at execution time (not at job creation time)
        # This ensures fresh context, proper template rendering, and matches synchronous flow
        inputs = job_record.get_prepared_inputs()
        if not inputs:
            raise UserError(_("Generation inputs are required"))

        _logger.info(
            f"FAL.AI JOB CREATION - Raw inputs: {json.dumps(inputs, indent=2) if isinstance(inputs, dict) else str(inputs)}"
        )

        try:
            # Convert inputs to dictionary if needed
            if isinstance(inputs, str):
                inputs = json.loads(inputs)

            inputs = self._fal_ai_resolve_inputs(inputs, job_record.model_id)

            # Extract prompt from inputs (following standard generation pattern)
            arguments = {
                "prompt": inputs.get("prompt", ""),
            }

            # Add any additional arguments from inputs
            for key, value in inputs.items():
                if key != "prompt" and key not in arguments:
                    arguments[key] = value

            _logger.info(
                f"FAL.AI JOB CREATION - Final arguments sent to FAL.AI: {json.dumps(arguments, indent=2)}"
            )

            # Submit to FAL.AI queue with webhook
            result = fal_client.submit(
                model_name, arguments=arguments, webhook_url=webhook_url
            )

            _logger.info(
                f"FAL.AI JOB CREATION - Submitted job with request_id: {result.request_id}"
            )

            return json.dumps({"request_id": result.request_id, "status": "queued"})

        except Exception as e:
            _logger.error(f"FAL.AI JOB CREATION - Error submitting job: {e}")
            raise UserError(_(f"Failed to submit job to FAL.AI: {str(e)}")) from e

    def fal_ai_check_generation_job_status(self, job_record):
        """Check the status of a generation job with FAL.AI"""
        self.ensure_one()

        if not job_record.external_job_id:
            raise UserError(_("No external job ID found"))

        try:
            # Parse external job ID
            external_data = job_record.external_job_id
            if isinstance(external_data, str):
                external_data = external_data.replace("'", '"')
                external_data = json.loads(external_data)

            request_id = external_data.get("request_id")
            if not request_id:
                raise UserError(_("No request ID found in external job data"))

            fal_client = self.fal_ai_get_client()

            # Check status with FAL.AI
            status = fal_client.status(
                job_record.model_id.name, request_id=request_id, with_logs=True
            )

            class_name = status.__class__.__name__
            _logger.info(f"FAL.AI job status for {request_id}: {class_name}")

            if class_name == "Queued":
                return {
                    "state": "queued",
                    "position": getattr(status, "position", None),
                }
            elif class_name == "InProgress":
                return {"state": "running", "logs": getattr(status, "logs", [])}
            elif class_name == "Completed":
                _logger.info(f"FAL.AI job {request_id} is completed")

                # Check if job is already completed (to avoid re-processing)
                if job_record.state == "completed":
                    _logger.info(
                        f"Job {job_record.id} already marked as completed, skipping processing"
                    )
                    return {"state": "completed"}

                # Get the result and process it
                _logger.info(f"Fetching result for completed job {request_id}")
                result = fal_client.result(
                    job_record.model_id.name,
                    request_id=request_id,
                )

                _logger.info(f"Got result for job {request_id}: {type(result)}")

                # Process as webhook data
                webhook_data = {
                    "request_id": request_id,
                    "status": "OK",
                    "payload": result,
                }
                self.process_webhook_result(webhook_data, job_record)

                return {"state": "completed"}
            else:
                _logger.error(f"Unknown FAL.AI status type: {class_name}")
                return {
                    "state": "failed",
                    "error": f"Unknown status type: {class_name}",
                }

        except Exception as e:
            _logger.error(f"Error checking FAL.AI job status: {e}", exc_info=True)
            return {"state": "failed", "error": str(e)}

    def fal_ai_cancel_generation_job(self, job_record):
        """Cancel a generation job with FAL.AI

        Note: FAL.AI doesn't provide a direct cancel API in the current client
        """
        self.ensure_one()
        _logger.warning(
            f"FAL.AI job cancellation not supported. Job ID: {job_record.external_job_id}"
        )
        return False

    def process_webhook_result(self, webhook_data, job_record):
        """Process webhook result from FAL.AI following standard generation pattern"""
        status = webhook_data.get("status")
        _logger.info(
            f"FAL.AI WEBHOOK PROCESSING - Job ID: {job_record.id}, Status: {status}"
        )
        _logger.info(
            f"FAL.AI WEBHOOK PROCESSING - Raw webhook data: {json.dumps(webhook_data, indent=2)}"
        )

        if status == "OK":
            payload = webhook_data.get("payload", {})

            _logger.info(f"FAL.AI WEBHOOK PROCESSING - Payload type: {type(payload)}")
            _logger.info(
                f"FAL.AI WEBHOOK PROCESSING - Payload content: {json.dumps(payload, indent=2) if isinstance(payload, (dict, list)) else str(payload)}"
            )

            # Extract URLs from FAL.AI response
            urls = self._fal_ai_extract_urls_from_payload(payload)

            _logger.info(
                f"FAL.AI WEBHOOK PROCESSING - Extracted URLs count: {len(urls)}"
            )
            for i, url_data in enumerate(urls):
                _logger.info(
                    f"FAL.AI WEBHOOK PROCESSING - URL {i+1}: {json.dumps(url_data, indent=2)}"
                )

            # Create output data following standard pattern
            output_data = {
                "raw_response": payload,
                "urls": urls,
                "inputs": job_record.generation_inputs,  # Use raw inputs for output data
                "provider": "fal_ai",
            }

            _logger.info(
                f"FAL.AI WEBHOOK PROCESSING - Output data keys: {list(output_data.keys())}"
            )

            # Create assistant message with structured data
            message = job_record.thread_id.message_post(
                body="",  # Will be updated with markdown content
                llm_role="assistant",
                body_json=output_data,
            )

            _logger.info(
                f"FAL.AI WEBHOOK PROCESSING - Created message ID: {message.id}"
            )

            # Process URLs and create attachments
            markdown_content, attachments = message.process_generation_urls(urls)

            _logger.info(
                f"FAL.AI WEBHOOK PROCESSING - Generated markdown length: {len(markdown_content) if markdown_content else 0}"
            )
            _logger.info(
                f"FAL.AI WEBHOOK PROCESSING - Created attachments count: {len(attachments) if attachments else 0}"
            )

            # Update message with final markdown content
            message.write({"body": markdown_content})

            # Update job record
            job_record.write(
                {
                    "state": "completed",
                    "completed_at": fields.Datetime.now(),
                    "output_message_id": message.id,
                }
            )

            _logger.info(
                f"FAL.AI WEBHOOK PROCESSING - Job {job_record.id} completed successfully"
            )

        elif status == "ERROR":
            error_msg = webhook_data.get("error", "Unknown error")

            # Create error message
            message = job_record.thread_id.message_post(
                body=_("Generation job failed: %s") % error_msg,
                llm_role="assistant",
                message_type="notification",
            )

            # Update job record
            job_record.write(
                {
                    "state": "failed",
                    "completed_at": fields.Datetime.now(),
                    "error_message": error_msg,
                    "output_message_id": message.id,
                }
            )
        else:
            _logger.warning(
                f"Unknown webhook status '{status}' for job {job_record.id}"
            )

    def _fal_ai_extract_urls_from_payload(self, payload):
        """Extract URLs from FAL.AI webhook payload"""
        # Use the main extraction method which handles all formats including training outputs
        return self._fal_ai_extract_urls_with_metadata(payload)

    def fal_ai_should_generate_io_schema(self, model_record):
        """FAL.AI models have predefined schemas, so we don't auto-generate them"""
        return False
