"""Google Gemini LLM provider implementation using google-genai SDK."""

import base64
import logging
import random
import time
from typing import Callable

import httpx
from google import genai
from google.genai import types
from pydantic import BaseModel

from app.llm.base import LLMMessage, LLMProvider, LLMProviderError

logger = logging.getLogger(__name__)

DEFAULT_GEMINI_MODEL = "gemini-4-hydrogen"
DEFAULT_FALLBACK_CHAIN = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-4-hydrogen"]
TRANSIENT_STATUS_CODES = {408, 429, 500, 502, 503, 504}
ALLOWED_AUDIO_MIME_TYPES = frozenset(
    {
        "audio/ogg",
        "audio/mpeg",
        "audio/mp4",
        "audio/wav",
        "audio/webm",
        "audio/aac",
        "audio/amr",
        "audio/opus",
    }
)


def _build_model_chain(
    primary_model: str,
    fallback_models: list[str] | None = None,
    fallback_model: str | None = None,
) -> list[str]:
    """Build an ordered, deduplicated list of Gemini models to try."""
    raw_candidates: list[str] = [primary_model]

    if fallback_models is None and fallback_model is None:
        raw_candidates.extend(DEFAULT_FALLBACK_CHAIN)
    else:
        if fallback_models:
            raw_candidates.extend(fallback_models)
        if fallback_model:
            raw_candidates.append(fallback_model)

    chain: list[str] = []
    seen: set[str] = set()
    for candidate in raw_candidates:
        cleaned = (candidate or "").strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            chain.append(cleaned)
    return chain


def _extract_status_code(exc: Exception) -> int | None:
    """Extract numeric HTTP status code from SDK exceptions or message text."""
    for attr in ("status_code", "code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)

    msg = str(exc).lower()
    if any(token in msg for token in ("401", "unauthorized", "api key not valid", "invalid api key")):
        return 401
    if any(token in msg for token in ("403", "permission_denied", "permission denied")):
        return 403
    if any(token in msg for token in ("404", "not_found", "not found")):
        return 404
    if any(token in msg for token in ("429", "resource_exhausted", "rate limit", "too many requests")):
        return 429
    if any(token in msg for token in ("503", "high demand", "unavailable", "overloaded")):
        return 503
    if any(token in msg for token in ("504", "gateway timeout")):
        return 504
    if any(token in msg for token in ("502", "bad gateway")):
        return 502
    if any(token in msg for token in ("500", "internal server error")):
        return 500
    if any(token in msg for token in ("400", "invalid_argument", "bad request")):
        return 400
    return None


def _classify_error(exc: Exception) -> tuple[int | None, str, bool]:
    """Classify an exception into (status_code, category, retryable_on_same_model)."""
    status_code = _extract_status_code(exc)
    exc_name = type(exc).__name__
    msg = str(exc).lower()

    if status_code in {401, 403}:
        return status_code, "fatal_auth", False
    if status_code == 404:
        return 404, "model_not_found", False
    if status_code == 400:
        return 400, "bad_request", False
    if status_code in TRANSIENT_STATUS_CODES:
        return status_code, "transient", True
    if (
        isinstance(exc, (httpx.TimeoutException, TimeoutError))
        or exc_name == "APITimeoutError"
        or "timeout" in msg
        or "timed out" in msg
    ):
        return status_code, "timeout", True
    if (
        isinstance(exc, (httpx.TransportError, ConnectionError))
        or exc_name == "APIConnectionError"
    ):
        return status_code, "connection", True

    return status_code, "unknown", False


class GeminiProvider(LLMProvider):
    """LLM provider implementation for Google Gemini models with resilience and fallback."""

    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_GEMINI_MODEL,
        fallback_model: str | None = None,
        fallback_models: list[str] | None = None,
        thinking_level: str | None = "low",
        max_retries: int = 1,
        timeout_seconds: float = 20.0,
        retry_base_delay: float = 0.8,
        client: genai.Client | None = None,
    ):
        if not api_key or api_key == "coloque_sua_chave_aqui":
            raise ValueError(
                "Chave de API do Gemini não configurada. "
                "Adicione sua chave real no arquivo .env (GEMINI_API_KEY=AIzaSy...)."
            )
        self.api_key = api_key
        self.model = (model or DEFAULT_GEMINI_MODEL).strip()
        self.model_chain = _build_model_chain(
            primary_model=self.model,
            fallback_models=fallback_models,
            fallback_model=fallback_model,
        )
        self.fallback_models = self.model_chain[1:]
        self.fallback_model = self.fallback_models[0] if self.fallback_models else ""
        self.thinking_level = (thinking_level or "").strip().lower() or None
        self.max_retries = max(0, max_retries)
        self.timeout_seconds = timeout_seconds
        self.retry_base_delay = max(0.0, retry_base_delay)

        if client is not None:
            self.client = client
        else:
            http_options = types.HttpOptions(
                timeout=max(1000, int(self.timeout_seconds * 1000)),
                retry_options=types.HttpRetryOptions(attempts=0),
            )
            try:
                self.client = genai.Client(api_key=api_key, http_options=http_options)
            except TypeError as err:
                if "http_options" not in str(err):
                    raise
                self.client = genai.Client(api_key=api_key)

    def _call_model(
        self,
        target_model: str,
        input_content: str | list[dict],
        system_instruction: str,
        response_format: dict | None,
    ) -> str:
        kwargs: dict = {
            "model": target_model,
            "input": input_content,
            "system_instruction": system_instruction,
            "response_format": response_format,
            "store": False,
        }
        if self.thinking_level:
            effective_level = (
                "low"
                if (self.thinking_level == "minimal" and target_model.startswith("gemini-4-"))
                else self.thinking_level
            )
            kwargs["generation_config"] = {"thinking_level": effective_level}

        interaction = self.client.interactions.create(**kwargs)
        text = (interaction.output_text or "").strip()
        if not text:
            raise ValueError(f"Resposta vazia retornada pelo modelo {target_model}.")
        return text

    def _execute_with_fallback(
        self,
        operation_name: str,
        call_fn: Callable[[str], str],
    ) -> str:
        """Run a Gemini operation across model_chain with controlled retry and fast 404 skip."""
        last_error: Exception | None = None
        last_status: int | None = None
        last_category = "provider_error"

        for model_index, target_model in enumerate(self.model_chain):
            if model_index > 0:
                logger.info(
                    "Acionando fallback Gemini %s (%s) após indisponibilidade do modelo anterior.",
                    target_model,
                    operation_name,
                )

            for attempt in range(self.max_retries + 1):
                try:
                    result = call_fn(target_model)
                    if model_index > 0 or attempt > 0:
                        logger.info(
                            "Gemini (%s) concluído com modelo %s na tentativa %d.",
                            operation_name,
                            target_model,
                            attempt + 1,
                        )
                    return result
                except Exception as exc:
                    last_error = exc
                    status_code, category, retryable = _classify_error(exc)
                    last_status = status_code
                    last_category = category

                    if category in {"fatal_auth", "bad_request"}:
                        logger.error(
                            "Erro não recuperável no Gemini (%s, modelo=%s, status=%s): %s",
                            operation_name,
                            target_model,
                            status_code,
                            exc,
                        )
                        raise LLMProviderError(
                            f"Falha permanente no Gemini ({category}, status={status_code}): {exc}",
                            status_code=status_code,
                            category=category,
                            retryable=False,
                        ) from exc

                    if category == "model_not_found":
                        logger.warning(
                            "Modelo %s indisponível (404) em %s; avançando imediatamente para próximo fallback.",
                            target_model,
                            operation_name,
                        )
                        break

                    if retryable and attempt < self.max_retries:
                        delay = self.retry_base_delay * (2**attempt)
                        if self.retry_base_delay > 0:
                            delay += random.uniform(0.0, 0.25)
                        logger.warning(
                            "Modelo %s falhou em %s (%s, status=%s, tentativa %d/%d). Tentando novamente em %.2fs.",
                            target_model,
                            operation_name,
                            category,
                            status_code,
                            attempt + 1,
                            self.max_retries + 1,
                            delay,
                        )
                        if delay > 0:
                            time.sleep(delay)
                        continue

                    logger.warning(
                        "Modelo %s esgotado em %s (%s, status=%s): %s",
                        target_model,
                        operation_name,
                        category,
                        status_code,
                        exc,
                    )
                    break

        raise LLMProviderError(
            f"Todos os modelos Gemini falharam em {operation_name} ({', '.join(self.model_chain)}): {last_error}",
            status_code=last_status,
            category=last_category,
            retryable=True,
        ) from last_error

    def generate_response(
        self,
        system_instruction: str,
        messages: list[LLMMessage],
        response_schema: type[BaseModel] | None = None,
    ) -> str:
        """Generate response from Gemini model with automatic retry and model fallback chain."""
        if not messages:
            raise ValueError("No messages provided to generate_response.")

        input_content = [
            {
                "type": "user_input" if m.role == "user" else "model_output",
                "content": [{"type": "text", "text": m.content}],
            }
            for m in messages
        ]

        response_format = None
        if response_schema:
            response_format = {
                "type": "text",
                "mime_type": "application/json",
                "schema": response_schema.model_json_schema(),
            }

        return self._execute_with_fallback(
            operation_name="generate_response",
            call_fn=lambda target_model: self._call_model(
                target_model=target_model,
                input_content=input_content,
                system_instruction=system_instruction,
                response_format=response_format,
            ),
        )

    def transcribe_audio(self, audio_bytes: bytes, mime_type: str = "audio/ogg") -> str:
        """Transcribe audio bytes into Portuguese text using Gemini multimodal API with fallback."""
        if not audio_bytes:
            raise ValueError("Empty audio_bytes received for transcription.")

        base_mime = (mime_type or "").split(";", 1)[0].strip().lower()
        if base_mime not in ALLOWED_AUDIO_MIME_TYPES:
            raise ValueError(f"Unsupported audio mime_type: {mime_type!r}")

        encoded_audio = base64.b64encode(audio_bytes).decode("utf-8")
        audio_input = [
            {
                "type": "audio",
                "mime_type": base_mime,
                "data": encoded_audio,
            },
            {
                "type": "text",
                "text": "Transcreva fielmente este áudio em português do Brasil. Retorne apenas o texto falado.",
            },
        ]

        def _transcribe_with_model(target_model: str) -> str:
            interaction = self.client.interactions.create(
                model=target_model,
                input=audio_input,
                store=False,
            )
            text = (interaction.output_text or "").strip()
            if not text:
                raise RuntimeError(f"Empty transcription returned by Gemini model {target_model}.")
            return text

        return self._execute_with_fallback(
            operation_name="transcribe_audio",
            call_fn=_transcribe_with_model,
        )
