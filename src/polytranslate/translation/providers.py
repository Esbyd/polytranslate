"""Translation engine adapters (ADR-0012).

* :class:`MockProvider` - deterministic and offline; for tests and local development only
  (configuration refuses it in prod).
* :class:`LibreTranslateProvider` - a self-hosted LibreTranslate instance over its HTTP API.

Paid engines are added only after the product owner explicitly allows paid usage
(SRS appendix B). Adapters never log or raise message text: an error carries a short,
machine-readable code and whether retrying can help.
"""

from __future__ import annotations

import asyncio
from typing import Any, Final

import aiohttp
from pydantic import SecretStr

from polytranslate.translation.base import Price, ProviderError, ProviderOutput, TranslationRequest

_HTTP_CLIENT_ERROR: Final = 400
_HTTP_TOO_MANY_REQUESTS: Final = 429
_HTTP_SERVER_ERROR: Final = 500

def _raise_ollama_http_error(status: int) -> None:
    """Raise a sanitized provider error for an unsuccessful Ollama response."""
    retryable = status == _HTTP_TOO_MANY_REQUESTS or status >= _HTTP_SERVER_ERROR
    raise ProviderError(f"http_{status}", retryable=retryable)



class MockProvider:
    """Answers ``"[<lang>] <text>"`` (or a fixed ``output``). Never touches the network."""

    def __init__(
        self,
        name: str = "mock",
        *,
        model: str = "echo",
        price: Price | None = None,
        max_chars: int = 10_000,
        self_hosted: bool = True,
        error: ProviderError | None = None,
        delay_s: float = 0.0,
        output: str | None = None,
    ) -> None:
        self._name = name
        self._model = model
        self._price = price or Price()
        self._max_chars = max_chars
        self._self_hosted = self_hosted
        self._delay_s = delay_s
        self._output = output
        self.error = error  # tests switch failures on and off
        self.calls: list[TranslationRequest] = []
        self.closed = False

    @property
    def name(self) -> str:
        return self._name

    @property
    def model(self) -> str:
        return self._model

    @property
    def self_hosted(self) -> bool:
        return self._self_hosted

    @property
    def price(self) -> Price:
        return self._price

    @property
    def max_chars(self) -> int:
        return self._max_chars

    async def translate(self, request: TranslationRequest) -> ProviderOutput:
        self.calls.append(request)
        if self._delay_s:
            await asyncio.sleep(self._delay_s)
        if self.error is not None:
            raise self.error
        text = (
            self._output if self._output is not None else f"[{request.target_lang}] {request.text}"
        )
        return ProviderOutput(
            text=text,
            detected_source_lang=request.source_lang,
            input_units=len(request.text),
            output_units=0,
        )

    async def aclose(self) -> None:
        self.closed = True


def libre_lang(code: str) -> str:
    """LibreTranslate expects base ISO 639 codes (``fa``, ``en``); regional tags are dropped."""
    return code.partition("-")[0].lower()


class LibreTranslateProvider:
    """``POST /translate`` of a LibreTranslate server we run ourselves (C-3: official API only)."""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: SecretStr | None = None,
        price: Price | None = None,
        max_chars: int = 5000,
        timeout_s: float = 15.0,
        self_hosted: bool = True,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self._url = base_url.rstrip("/") + "/translate"
        self._api_key = api_key
        self._price = price or Price()
        self._max_chars = max_chars
        self._timeout_s = timeout_s
        self._self_hosted = self_hosted
        self._session = session
        self._owns_session = session is None

    @property
    def name(self) -> str:
        return "libretranslate"

    @property
    def model(self) -> str:
        return "libretranslate"

    @property
    def self_hosted(self) -> bool:
        return self._self_hosted

    @property
    def price(self) -> Price:
        return self._price

    @property
    def max_chars(self) -> int:
        return self._max_chars

    def _client(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self._timeout_s), trust_env=False
            )
            self._owns_session = True
        return self._session

    async def translate(self, request: TranslationRequest) -> ProviderOutput:
        payload: dict[str, str] = {
            "q": request.text,
            "source": libre_lang(request.source_lang) if request.source_lang else "auto",
            "target": libre_lang(request.target_lang),
            "format": "text",
        }
        if self._api_key is not None:
            payload["api_key"] = self._api_key.get_secret_value()
        data: Any = None
        try:
            async with self._client().post(self._url, json=payload) as response:
                status = response.status
                if status < _HTTP_CLIENT_ERROR:
                    data = await response.json(content_type=None)
        except TimeoutError:
            raise ProviderError("timeout", retryable=True) from None
        except aiohttp.ClientError as exc:
            raise ProviderError(f"net_{type(exc).__name__}", retryable=True) from None
        except ValueError:
            raise ProviderError("bad_json", retryable=False) from None
        if status == _HTTP_TOO_MANY_REQUESTS or status >= _HTTP_SERVER_ERROR:
            raise ProviderError(f"http_{status}", retryable=True)
        if status >= _HTTP_CLIENT_ERROR:
            raise ProviderError(f"http_{status}", retryable=False)
        return _parse_libre(data, len(request.text))

    async def aclose(self) -> None:
        if self._owns_session and self._session is not None and not self._session.closed:
            await self._session.close()


def _parse_libre(data: Any, input_chars: int) -> ProviderOutput:
    if not isinstance(data, dict) or not isinstance(data.get("translatedText"), str):
        raise ProviderError("bad_response", retryable=False)
    detected = data.get("detectedLanguage")
    language = detected.get("language") if isinstance(detected, dict) else None
    return ProviderOutput(
        text=data["translatedText"],
        detected_source_lang=language if isinstance(language, str) else None,
        input_units=input_chars,
        output_units=0,
    )


class OllamaProvider:
    """Self-hosted Ollama chat API adapter (no cloud account or API key required)."""

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        price: Price | None = None,
        max_chars: int = 6000,
        num_ctx: int = 8192,
        timeout_s: float = 120.0,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self._url = base_url.rstrip("/") + "/api/chat"
        self._model = model
        self._price = price or Price()
        self._max_chars = max_chars
        self._num_ctx = num_ctx
        self._timeout_s = timeout_s
        self._session = session
        self._owns_session = session is None

    @property
    def name(self) -> str:
        return "ollama"

    @property
    def model(self) -> str:
        return self._model

    @property
    def self_hosted(self) -> bool:
        return True

    @property
    def price(self) -> Price:
        return self._price

    @property
    def max_chars(self) -> int:
        return self._max_chars

    def _client(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self._timeout_s), trust_env=False
            )
            self._owns_session = True
        return self._session

    async def translate(self, request: TranslationRequest) -> ProviderOutput:
        source = request.source_lang or "auto-detect"
        payload = {
            "model": self._model,
            "stream": False,
            "think": False,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are a professional translation engine. Translate the user's text "
                        "faithfully and naturally into the requested target language. Preserve "
                        "meaning, tone, formatting, line breaks, names, URLs, placeholders and "
                        "numbers. Do not summarize, explain, add notes, or answer questions in "
                        "the text. Return only the translated text."
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        f"Source language: {source}\n"
                        f"Target language: {request.target_lang}\n"
                        "Translate the following text:\n"
                        f"{request.text}"
                    ),
                },
            ],
            "options": {"temperature": 0, "num_ctx": self._num_ctx},
        }
        try:
            async with self._client().post(self._url, json=payload) as response:
                status = response.status
                if status >= _HTTP_CLIENT_ERROR:
                    _raise_ollama_http_error(status)
                data: Any = await response.json(content_type=None)
        except ProviderError:
            raise
        except TimeoutError:
            raise ProviderError("timeout", retryable=True) from None
        except aiohttp.ClientError as exc:
            raise ProviderError(f"net_{type(exc).__name__}", retryable=True) from None
        except ValueError:
            raise ProviderError("bad_json", retryable=False) from None

        message = data.get("message") if isinstance(data, dict) else None
        translated = message.get("content") if isinstance(message, dict) else None
        if not isinstance(translated, str) or not translated.strip():
            raise ProviderError("bad_response", retryable=False)
        return ProviderOutput(
            text=translated.strip(),
            detected_source_lang=request.source_lang,
            input_units=len(request.text),
            output_units=len(translated),
        )

    async def aclose(self) -> None:
        if self._owns_session and self._session is not None and not self._session.closed:
            await self._session.close()
