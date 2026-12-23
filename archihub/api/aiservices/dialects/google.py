"""Google's native Generative Language API.

Google also publishes an OpenAI-compatible endpoint, and for plain chat the
compatible dialect is the better choice — fewer moving parts. This adapter
exists because the native API is the only one that **lists models with their
real limits**: ``/v1beta/models`` returns ``inputTokenLimit``,
``outputTokenLimit`` and ``supportedGenerationMethods`` for every model, so a
catalogue built from it needs no hardcoded table.

Keeping a hand-written table of Gemini and Gemma token limits would mean
maintaining numbers the endpoint already returns, and being wrong about every
model released since the table was written.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator

from archihub.api.aiservices import errors, transport
from archihub.api.aiservices.dialects.base import (
    ChatChunk,
    ChatResult,
    ImageResult,
    ModelInfo,
    decode_image_payload,
    first_int,
    normalise_capabilities,
)
from archihub.core.i18n import gettext as _

logger = logging.getLogger(__name__)

#: Generation methods that mean "this model can hold a conversation".
CHAT_METHODS = ("generateContent", "streamGenerateContent")
#: Generation methods that mean "this model can generate images via :predict".
IMAGE_METHODS = ("predict", "generateImages")


class GoogleDialect:
    """Chat over Google's native ``generateContent`` API."""

    name = "google"
    label = "Google (native)"
    requires_base_url = False

    default_base_url = "https://generativelanguage.googleapis.com/v1beta"

    def __init__(self, *, api_key: str | None = None, base_url: str | None = None,
                 headers: dict | None = None, **_ignored) -> None:
        self.api_key = api_key
        self.base_url = (base_url or self.default_base_url).rstrip("/")
        self.extra_headers = headers or {}

    def _headers(self) -> dict:
        headers = {"Content-Type": "application/json", **self.extra_headers}
        if self.api_key:
            # The header form, rather than a query parameter, so the credential
            # does not end up in access logs or proxy caches.
            headers.setdefault("x-goog-api-key", self.api_key)
        return headers

    def _url(self, path: str) -> str:
        return f"{self.base_url}/{path.lstrip('/')}"

    # -- discovery --------------------------------------------------------

    def list_models(self) -> list[ModelInfo]:
        models: list[ModelInfo] = []
        page_token = None

        while True:
            url = self._url("models?pageSize=200")
            if page_token:
                url = f"{url}&pageToken={page_token}"

            payload = transport.request_json(
                "GET", url, headers=self._headers(),
                timeout=transport.DISCOVERY_TIMEOUT, attempts=2,
            )

            for entry in payload.get("models") or []:
                model = self._model(entry)
                if model is not None:
                    models.append(model)

            page_token = payload.get("nextPageToken")
            if not page_token:
                break

        return sorted(models, key=lambda m: m.id)

    def _model(self, entry: dict) -> ModelInfo | None:
        if not isinstance(entry, dict):
            return None
        raw_name = entry.get("name") or ""
        identifier = raw_name.split("/")[-1]
        if not identifier:
            return None

        methods = entry.get("supportedGenerationMethods") or []
        has_chat = any(method in methods for method in CHAT_METHODS)
        has_embed = any("embed" in str(m).lower() for m in methods)
        has_image_gen = any(method in methods for method in IMAGE_METHODS)
        if not (has_chat or has_embed or has_image_gen):
            return None

        capabilities = list(normalise_capabilities(methods))
        if has_chat:
            capabilities.append("chat")
        if has_embed:
            capabilities.append("embedding")
        if has_image_gen:
            capabilities.append("image_generation")

        return ModelInfo(
            id=identifier,
            name=entry.get("displayName") or identifier,
            context_length=first_int(entry.get("inputTokenLimit")),
            max_output_tokens=first_int(entry.get("outputTokenLimit")),
            capabilities=tuple(dict.fromkeys(capabilities)),
            metadata={
                "description": entry.get("description"),
                "version": entry.get("version"),
                "methods": methods,
                # The listing says how a model is called, not what it accepts.
                "unstated": ["image", "audio"],
            },
        )

    # -- calling ----------------------------------------------------------

    def _body(self, messages: list[dict], options: dict) -> dict:
        contents, system = [], []

        for message in messages:
            role = message.get("role", "user")
            parts = _parts(message.get("content"))
            if not parts:
                continue
            if role == "system":
                system.extend(parts)
                continue
            contents.append({"role": "model" if role == "assistant" else "user", "parts": parts})

        body: dict = {"contents": contents}
        if system:
            # A first-class field, not a fake user turn that would leave the
            # instruction visible as dialogue.
            body["systemInstruction"] = {"parts": system}

        config = {}
        if options.get("temperature") is not None:
            config["temperature"] = options["temperature"]
        if options.get("max_tokens") is not None:
            config["maxOutputTokens"] = options["max_tokens"]
        if options.get("top_p") is not None:
            config["topP"] = options["top_p"]
        if options.get("thinking"):
            # No budget given: the model chooses one dynamically. Gemini's
            # thinking models reason by default already - this only asks that
            # the summary come back so `reasoning` on the chunk has something
            # to carry.
            config["thinkingConfig"] = {"includeThoughts": True}
        if config:
            body["generationConfig"] = config

        tools = list(options.get("tools") or [])
        if options.get("web_search"):
            # Grounding with Google Search - the model issues the search
            # itself, the same way `web_search` does for other dialects.
            tools.append({"google_search": {}})
        if tools:
            body["tools"] = tools

        return body

    def chat(self, messages: list[dict], **options) -> ChatResult:
        payload = transport.request_json(
            "POST",
            self._url(f"models/{options['model']}:generateContent"),
            headers=self._headers(),
            json_body=self._body(messages, options),
        )
        _raise_if_refused(payload)
        candidate = (payload.get("candidates") or [{}])[0]

        return ChatResult(
            content=_text(candidate),
            finish_reason=candidate.get("finishReason"),
            usage=_usage(payload.get("usageMetadata")),
            model=options.get("model"),
            raw=payload,
        )

    def stream(self, messages: list[dict], **options) -> Iterator[ChatChunk]:
        lines = transport.stream_lines(
            "POST",
            self._url(f"models/{options['model']}:streamGenerateContent?alt=sse"),
            headers=self._headers(),
            json_body=self._body(messages, options),
        )

        for payload in transport.parse_sse_data(lines):
            _raise_if_refused(payload)
            candidate = (payload.get("candidates") or [{}])[0]
            yield ChatChunk(
                delta=_text(candidate),
                reasoning=_thought_text(candidate),
                finish_reason=candidate.get("finishReason"),
                usage=_usage(payload.get("usageMetadata")),
            )

    def generate_image(self, prompt: str, **options) -> ImageResult:
        """Generate an image via ``:predict`` or ``:generateContent``."""
        model = options["model"]
        methods = options.get("generation_methods") or ()
        if any(method in methods for method in IMAGE_METHODS) or options.get("use_predict"):
            return self._generate_via_predict(model, prompt, options)
        return self._generate_via_content(model, prompt, options)

    def _generate_via_predict(self, model: str, prompt: str, options: dict) -> ImageResult:
        parameters: dict = {"sampleCount": 1}
        if options.get("aspect_ratio"):
            parameters["aspectRatio"] = options["aspect_ratio"]

        payload = transport.request_json(
            "POST",
            self._url(f"models/{model}:predict"),
            headers=self._headers(),
            json_body={
                "instances": [{"prompt": prompt}],
                "parameters": parameters,
            },
        )
        predictions = payload.get("predictions") or []
        first = predictions[0] if predictions and isinstance(predictions[0], dict) else {}
        encoded = first.get("bytesBase64Encoded")
        if not encoded:
            raise errors.ProviderError(
                errors.Reason.INVALID_REQUEST,
                _("The provider did not return image bytes"),
            )
        image_bytes, mime_type = decode_image_payload(
            encoded, default_mime=first.get("mimeType") or "image/png"
        )
        return ImageResult(
            data=image_bytes,
            mime_type=mime_type,
            revised_prompt=first.get("prompt"),
            model=model,
            raw=payload,
        )

    def _generate_via_content(self, model: str, prompt: str, options: dict) -> ImageResult:
        generation_config: dict = {"responseModalities": ["TEXT", "IMAGE"]}
        if options.get("aspect_ratio"):
            generation_config["imageConfig"] = {"aspectRatio": options["aspect_ratio"]}

        payload = transport.request_json(
            "POST",
            self._url(f"models/{model}:generateContent"),
            headers=self._headers(),
            json_body={
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": generation_config,
            },
        )
        candidate = (payload.get("candidates") or [{}])[0]
        parts = ((candidate.get("content") or {}).get("parts")) or []
        text_parts: list[str] = []
        for part in parts:
            if not isinstance(part, dict):
                continue
            if part.get("text") and not part.get("thought"):
                text_parts.append(str(part["text"]))
            inline = part.get("inlineData") or part.get("inline_data")
            if isinstance(inline, dict) and inline.get("data"):
                mime_hint = inline.get("mimeType") or inline.get("mime_type") or "image/png"
                image_bytes, mime_type = decode_image_payload(inline["data"], default_mime=mime_hint)
                return ImageResult(
                    data=image_bytes,
                    mime_type=mime_type,
                    revised_prompt="\n".join(text_parts) or None,
                    model=model,
                    raw=payload,
                )

        raise errors.ProviderError(
            errors.Reason.INVALID_REQUEST,
            _("The provider did not return an image"),
        )


def _raise_if_refused(payload: dict) -> None:
    """A blocked prompt comes back as a success with no candidates."""
    errors.raise_if_reported(payload)
    feedback = payload.get("promptFeedback")
    if isinstance(feedback, dict) and feedback.get("blockReason") and not payload.get("candidates"):
        raise errors.ProviderError(
            errors.Reason.CONTENT_FILTERED,
            _("The provider refused this content"),
            provider_code=str(feedback["blockReason"]),
        )


def _thought_text(candidate: dict) -> str:
    """Reasoning parts of one candidate.

    Google marks them with ``thought: true`` on an otherwise ordinary text part,
    so they must be separated here or the model's private reasoning is rendered
    to the user as part of its answer.
    """
    parts = ((candidate.get("content") or {}).get("parts")) or []
    return "".join(
        part.get("text") or ""
        for part in parts
        if isinstance(part, dict) and part.get("thought")
    )


def _parts(content) -> list[dict]:
    """Message content as Google's parts, keeping inline images inline."""
    if isinstance(content, str):
        return [{"text": content}] if content else []

    parts = []
    for item in content or []:
        if isinstance(item, str):
            parts.append({"text": item})
        elif isinstance(item, dict):
            if item.get("type") == "text":
                parts.append({"text": item.get("text") or ""})
            elif item.get("type") == "image_url":
                url = (item.get("image_url") or {}).get("url", "")
                if url.startswith("data:"):
                    header, _, data = url.partition(",")
                    media_type = header[5:].split(";")[0] or "image/jpeg"
                    parts.append({"inlineData": {"mimeType": media_type, "data": data}})
            elif item.get("type") == "document_url":
                url = (item.get("document_url") or {}).get("url", "")
                if url.startswith("data:"):
                    header, _, data = url.partition(",")
                    media_type = header[5:].split(";")[0] or "application/pdf"
                    parts.append({"inlineData": {"mimeType": media_type, "data": data}})
    return parts


def _text(candidate: dict) -> str:
    """The answer, WITHOUT the model's reasoning.

    Google returns reasoning as an ordinary text part flagged ``thought: true``,
    in the same list as the answer. Concatenating everything renders the model's
    private working out to the user as though it were the reply - and it reads
    as one, because it is fluent prose in the same voice. `_thought_text` picks
    up the other half.
    """
    parts = (candidate.get("content") or {}).get("parts") or []
    return "".join(
        part.get("text") or ""
        for part in parts
        if isinstance(part, dict) and not part.get("thought")
    )


def _usage(metadata) -> dict[str, int]:
    if not isinstance(metadata, dict):
        return {}
    resolved = {}
    for ours, theirs in (
        ("prompt", "promptTokenCount"),
        ("completion", "candidatesTokenCount"),
        ("total", "totalTokenCount"),
    ):
        value = first_int(metadata.get(theirs))
        if value is not None:
            resolved[ours] = value
    return resolved
