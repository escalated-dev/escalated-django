"""
The provider wire formats (docs/ai-assist.md): ``openai_compatible`` (OpenAI
Chat Completions at any base URL) and ``anthropic`` (the native Messages API).

Both use ``requests``, which Escalated already depends on; there is no
provider SDK. Redirects are not followed, every call has a timeout, and the
API key never appears in an error message.
"""

import hashlib
import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

import requests
from django.conf import settings as django_settings
from django.core.cache import cache

from escalated.services.ai import settings as ai_settings

CONNECT_TIMEOUT = 10
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
TEMPERATURE_MEMORY_SECONDS = 86400
LENGTH_MESSAGE = (
    'The model used up the output token limit before answering. Raise "Max output tokens" in AI assist settings.'
)


class AiProviderError(Exception):
    """
    A provider call failed. The message is safe to show an agent or admin: it
    is the provider's own error text (trimmed), or a plain description of a
    timeout or unreadable answer. It never contains the API key.
    """

    def __init__(self, message, status=None):
        super().__init__(message)
        self.message = message
        self.status = status

    def __str__(self):
        return self.message


@dataclass(frozen=True)
class AiResult:
    """What a provider returned for one completion."""

    text: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    model: str | None = None


def limit(text, length, end="..."):
    """Laravel's Str::limit: the text cut to ``length`` characters, then ``end``."""
    if len(text) <= length:
        return text
    return text[:length].rstrip() + end


def app_name():
    """The help desk's name (settings.ESCALATED_APP_NAME), for the prompt and OpenRouter's X-Title."""
    return str(getattr(django_settings, "ESCALATED_APP_NAME", "") or "")


def app_url():
    """The help desk's address (settings.ESCALATED_APP_URL), for OpenRouter's HTTP-Referer."""
    return str(getattr(django_settings, "ESCALATED_APP_URL", "") or "")


def timeout_seconds():
    try:
        return max(1, int(ai_settings.config("TIMEOUT", 60)))
    except (TypeError, ValueError):
        return 60


def _int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"\s*-?\d+(\.\d+)?\s*", value):
        return int(float(value))
    return None


def _dig(data, *path):
    for step in path:
        if isinstance(data, dict) and isinstance(step, str):
            data = data.get(step)
        elif isinstance(data, list) and isinstance(step, int) and len(data) > step:
            data = data[step]
        else:
            return None
    return data


@dataclass(frozen=True)
class ProviderResponse:
    status_code: int
    text: str

    def json(self):
        return json.loads(self.text)


class HttpDriver:
    """The parts both drivers share: the HTTP call, timeouts and error text."""

    def headers(self, connection):
        raise NotImplementedError

    def complete(self, connection, system, user, max_tokens, temperature):
        raise NotImplementedError

    def models(self, connection):
        raise NotImplementedError

    def send(self, connection, method, url, body=None):
        """
        One request. Raises AiProviderError on a connection failure or
        timeout; any HTTP status is returned for the caller to judge.
        """
        headers = {"Accept": "application/json", "Content-Type": "application/json", **self.headers(connection)}
        try:
            response = requests.request(
                method,
                url,
                json=body if method != "GET" else None,
                headers=headers,
                timeout=(CONNECT_TIMEOUT, timeout_seconds()),
                allow_redirects=False,
                stream=True,
            )
            try:
                content = bytearray()
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise AiProviderError("The provider response exceeded the size limit.")
                    content.extend(chunk)
                return ProviderResponse(response.status_code, content.decode("utf-8-sig", errors="replace"))
            finally:
                response.close()
        except requests.exceptions.Timeout:
            message = f"The provider did not answer within {timeout_seconds()} seconds."
            raise AiProviderError(self.clean(connection, message)) from None
        except requests.exceptions.RequestException as error:
            raise AiProviderError(self.clean(connection, f"Could not connect to the provider: {error}")) from None

    @staticmethod
    def json(response):
        try:
            return response.json()
        except ValueError:
            return None

    @staticmethod
    def successful(response):
        return 200 <= response.status_code < 300

    def error_message(self, connection, response):
        """The provider's own error text, or a plain description of the status."""
        data = self.json(response)
        candidates = []
        if isinstance(data, (dict, list)):
            first = data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else data
            candidates = [
                _dig(first, "error", "message"),
                _dig(first, "error"),
                _dig(first, "message"),
                _dig(first, "detail"),
                _dig(first, "detail", 0, "msg"),
            ]
        for candidate in candidates:
            if isinstance(candidate, str) and candidate.strip():
                return self.clean(connection, f"The provider answered {response.status_code}: {candidate.strip()}")

        status = response.status_code
        if status in (401, 403):
            return f"The provider refused the API key ({status})."
        if status == 404:
            return "The provider answered 404. Check the base URL and the model name."
        if status == 429:
            return "The provider is rate limiting this key (429). Try again shortly."
        return f"The provider answered {status}."

    def clean(self, connection, message):
        """Shorten provider text and make sure the key can never be echoed back."""
        key = str(connection.api_key or "")
        if key:
            message = message.replace(key, "[api key]")
        return limit(re.sub(r"\s+", " ", message), 300)

    def failure(self, connection, response):
        return AiProviderError(self.error_message(connection, response), response.status_code)

    # Some models refuse a `temperature` (reasoning models, the newest Claude
    # models). After one refusal the connection's model is remembered for a
    # day, so later requests skip the parameter instead of failing first.

    def temperature_unsupported(self, connection):
        return bool(cache.get(self._temperature_key(connection), False))

    def remember_temperature_unsupported(self, connection):
        cache.set(self._temperature_key(connection), True, TEMPERATURE_MEMORY_SECONDS)

    @staticmethod
    def refuses_temperature(response):
        return response.status_code == 400 and "temperature" in (response.text or "").lower()

    @staticmethod
    def _temperature_key(connection):
        digest = hashlib.sha1(f"{connection.driver}|{connection.base_url}|{connection.model}".encode()).hexdigest()
        return f"escalated-ai:no-temperature:{digest}"

    @staticmethod
    def model_ids(data):
        ids = []
        for model in data if isinstance(data, list) else []:
            identifier = model.get("id") if isinstance(model, dict) else None
            if isinstance(identifier, str) and identifier and identifier not in ids:
                ids.append(identifier)
        return sorted(ids, key=_natural_key)


def _natural_key(text):
    """Natural, case-insensitive order (gpt-4 before gpt-10)."""
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", text)]


def host(url):
    try:
        return (urlsplit(str(url or "")).hostname or "").lower()
    except ValueError:
        return ""


class OpenAiCompatibleDriver(HttpDriver):
    """
    The OpenAI Chat Completions wire format at any base URL: OpenAI,
    OpenRouter, Gemini's OpenAI endpoint, Mistral, Groq, DeepSeek, xAI, Azure
    OpenAI, and local servers (Ollama, LM Studio) that need no key.
    """

    def complete(self, connection, system, user, max_tokens, temperature):
        url = self._url(connection, "chat/completions")
        tokens_parameter = "max_completion_tokens" if host(connection.base_url) == "api.openai.com" else "max_tokens"
        with_temperature = not self.temperature_unsupported(connection)
        swapped_tokens = False
        response = None

        # At most one retry for each parameter a model may refuse.
        for _attempt in range(3):
            body = {
                "model": connection.model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                tokens_parameter: max_tokens,
            }
            if with_temperature:
                body["temperature"] = temperature

            response = self.send(connection, "POST", url, body)

            if self.successful(response):
                return self._result(connection, self.json(response))

            if with_temperature and self.refuses_temperature(response):
                with_temperature = False
                self.remember_temperature_unsupported(connection)
                continue

            if not swapped_tokens and response.status_code == 400 and "max_completion_tokens" in (response.text or ""):
                tokens_parameter = "max_completion_tokens" if tokens_parameter == "max_tokens" else "max_tokens"
                swapped_tokens = True
                continue

            raise self.failure(connection, response)

        raise self.failure(connection, response)

    def models(self, connection):
        response = self.send(connection, "GET", self._url(connection, "models"))
        if not self.successful(response):
            raise self.failure(connection, response)
        data = self.json(response)
        listed = _dig(data, "data")
        return self.model_ids(listed if listed is not None else _dig(data, "models"))

    def headers(self, connection):
        headers = {}
        key = str(connection.api_key or "")
        if key:
            headers["Authorization"] = f"Bearer {key}"
            # Azure OpenAI authenticates with api-key instead.
            if ".openai.azure.com" in host(connection.base_url):
                headers["api-key"] = key

        # OpenRouter attributes requests to the app that sends them.
        if host(connection.base_url) == "openrouter.ai":
            url = app_url()
            if url:
                headers["HTTP-Referer"] = url
            headers["X-Title"] = app_name() or "Escalated"
        return headers

    def _result(self, connection, data):
        message = _dig(data, "choices", 0, "message")
        content = _dig(message, "content")
        if isinstance(content, list):
            content = "".join(
                (part.get("text") or "") if isinstance(part, dict) else (part if isinstance(part, str) else "")
                for part in content
            )
        text = str(content or "").strip()

        if not text:
            refusal = _dig(message, "refusal")
            if isinstance(refusal, str) and refusal:
                raise AiProviderError(self.clean(connection, f"The model declined: {refusal}"))
            if _dig(data, "choices", 0, "finish_reason") == "length":
                raise AiProviderError(LENGTH_MESSAGE)
            raise AiProviderError("The provider returned an empty answer.")

        model = _dig(data, "model")
        return AiResult(
            text,
            _int(_dig(data, "usage", "prompt_tokens")),
            _int(_dig(data, "usage", "completion_tokens")),
            model if isinstance(model, str) else None,
        )

    @staticmethod
    def _url(connection, path):
        return str(connection.base_url or "").rstrip("/") + "/" + path


class AnthropicDriver(HttpDriver):
    """
    Anthropic's native Messages API (https://api.anthropic.com, version
    2023-06-01). A base URL with or without the trailing /v1 both work.
    """

    VERSION = "2023-06-01"
    DEFAULT_BASE_URL = "https://api.anthropic.com"

    def complete(self, connection, system, user, max_tokens, temperature):
        url = self._url(connection, "messages")
        with_temperature = not self.temperature_unsupported(connection)
        response = None

        for _attempt in range(2):
            body = {
                "model": connection.model,
                "max_tokens": max_tokens,
                "system": system,
                "messages": [{"role": "user", "content": user}],
            }
            if with_temperature:
                body["temperature"] = temperature

            response = self.send(connection, "POST", url, body)

            if self.successful(response):
                return self._result(self.json(response))

            if with_temperature and self.refuses_temperature(response):
                with_temperature = False
                self.remember_temperature_unsupported(connection)
                continue

            raise self.failure(connection, response)

        raise self.failure(connection, response)

    def models(self, connection):
        response = self.send(connection, "GET", self._url(connection, "models") + "?limit=1000")
        if not self.successful(response):
            raise self.failure(connection, response)
        return self.model_ids(_dig(self.json(response), "data"))

    def headers(self, connection):
        headers = {"anthropic-version": self.VERSION}
        key = str(connection.api_key or "")
        if key:
            headers["x-api-key"] = key
        return headers

    @staticmethod
    def _result(data):
        # Thinking blocks and any other non-text blocks are skipped.
        blocks = _dig(data, "content")
        text = "".join(
            str(block.get("text") or "")
            for block in (blocks if isinstance(blocks, list) else [])
            if isinstance(block, dict) and block.get("type") == "text"
        ).strip()

        if not text:
            stop = _dig(data, "stop_reason")
            if stop == "refusal":
                raise AiProviderError("The model declined to answer this request.")
            if stop == "max_tokens":
                raise AiProviderError(LENGTH_MESSAGE)
            raise AiProviderError("The provider returned an empty answer.")

        model = _dig(data, "model")
        return AiResult(
            text,
            _int(_dig(data, "usage", "input_tokens")),
            _int(_dig(data, "usage", "output_tokens")),
            model if isinstance(model, str) else None,
        )

    def _url(self, connection, path):
        base = str(connection.base_url or self.DEFAULT_BASE_URL).rstrip("/")
        return (base if base.endswith("/v1") else base + "/v1") + "/" + path


def driver_for(connection):
    """The implementation of a connection's driver."""
    from escalated.models import AiConnection

    if connection.driver == AiConnection.DRIVER_OPENAI_COMPATIBLE:
        return OpenAiCompatibleDriver()
    if connection.driver == AiConnection.DRIVER_ANTHROPIC:
        return AnthropicDriver()
    raise ValueError(f"Unknown AI driver [{connection.driver}].")
