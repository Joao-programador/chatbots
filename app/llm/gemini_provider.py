"""Google Gemini LLM provider implementation using google-genai SDK."""

import logging
import time

from google import genai
from pydantic import BaseModel

from app.llm.base import LLMMessage, LLMProvider

logger = logging.getLogger(__name__)


class GeminiProvider(LLMProvider):
    """LLM provider implementation for Google Gemini models with resilience and fallback."""

    def __init__(
        self,
        api_key: str,
        model: str = "gemini-3.8-flash",
        fallback_model: str = "gemini-3.5-flash-lite",
        max_retries: int = 2,
    ):
        if not api_key or api_key == "coloque_sua_chave_aqui":
            raise ValueError(
                "Chave de API do Gemini não configurada. "
                "Adicione sua chave real no arquivo .env (GEMINI_API_KEY=AIzaSy...)."
            )
        self.api_key = api_key
        self.model = model
        self.fallback_model = fallback_model
        self.max_retries = max_retries
        self.client = genai.Client(api_key=api_key)

    def _call_model(
        self,
        target_model: str,
        input_content: str,
        system_instruction: str,
        response_format: list | None,
    ) -> str:
        interaction = self.client.interactions.create(
            model=target_model,
            input=input_content,
            system_instruction=system_instruction,
            response_format=response_format,
            store=False,
        )
        return interaction.output_text or ""

    def generate_response(
        self,
        system_instruction: str,
        messages: list[LLMMessage],
        response_schema: type[BaseModel] | None = None,
    ) -> str:
        """Generate response from Gemini model with automatic retry and model fallback.

        Args:
            system_instruction: System prompt with instructions and clinic rules.
            messages: Prior conversation messages.
            response_schema: Optional Pydantic model enforcing JSON schema output.

        Returns:
            The raw text string from the model.
        """
        if not messages:
            raise ValueError("No messages provided to generate_response.")

        # If single message, use directly; if multiple, format conversation history
        if len(messages) == 1:
            input_content = messages[0].content
        else:
            turns = []
            for m in messages:
                speaker = "Paciente" if m.role == "user" else "Assistente"
                turns.append(f"{speaker}: {m.content}")
            input_content = "\n".join(turns)

        # Build response_format for structured JSON
        response_format = None
        if response_schema:
            response_format = [
                {
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": response_schema.model_json_schema(),
                }
            ]

        # Attempt with primary model (with retries on 503)
        last_error = None
        for attempt in range(self.max_retries + 1):
            try:
                return self._call_model(
                    target_model=self.model,
                    input_content=input_content,
                    system_instruction=system_instruction,
                    response_format=response_format,
                )
            except Exception as e:
                last_error = e
                error_msg = str(e).lower()
                # If 503 (high demand) or 429, wait and retry
                if "503" in error_msg or "high demand" in error_msg or "429" in error_msg:
                    logger.warning(
                        "Modelo %s temporariamente ocupado (tentativa %d/%d). Aguardando...",
                        self.model,
                        attempt + 1,
                        self.max_retries + 1,
                    )
                    time.sleep(1.5)
                    continue
                # For any other fatal error, break to fallback or raise
                break

        # Fallback to secondary model (e.g. gemini-3.5-flash-lite) if primary was unavailable
        if self.fallback_model and self.fallback_model != self.model:
            logger.info(
                "Acionando modelo de fallback %s para manter atendimento contínuo.",
                self.fallback_model,
            )
            try:
                return self._call_model(
                    target_model=self.fallback_model,
                    input_content=input_content,
                    system_instruction=system_instruction,
                    response_format=response_format,
                )
            except Exception as fallback_error:
                logger.error("Falha no modelo de fallback: %s", fallback_error)
                raise fallback_error from last_error

        raise last_error

    def transcribe_audio(self, audio_bytes: bytes, mime_type: str = "audio/ogg") -> str:
        """Transcribe audio bytes into Portuguese text using Gemini multimodal API."""
        if not audio_bytes:
            raise ValueError("Empty audio_bytes received for transcription.")

        import base64

        encoded_audio = base64.b64encode(audio_bytes).decode("utf-8")
        target = self.fallback_model or self.model
        interaction = self.client.interactions.create(
            model=target,
            input=[
                {
                    "type": "audio",
                    "mime_type": mime_type,
                    "data": encoded_audio,
                },
                {
                    "type": "text",
                    "text": "Transcreva fielmente este áudio em português do Brasil. Retorne apenas o texto falado.",
                },
            ],
            store=False,
        )
        text = (interaction.output_text or "").strip()
        if not text:
            raise RuntimeError("Empty transcription returned by Gemini.")
        return text
