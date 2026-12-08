"""Factory module to instantiate the active LLM provider."""

from app.config import settings
from app.llm.base import LLMProvider, MockLLMProvider
from app.llm.gemini_provider import GeminiProvider


def get_llm_provider(provider_name: str | None = None) -> LLMProvider:
    """Instantiate and return the configured LLM provider.

    Args:
        provider_name: Override provider name ("gemini", "mock", "claude").
                       Defaults to settings.llm_provider.

    Returns:
        Configured LLMProvider instance.
    """
    selected = (provider_name or settings.llm_provider).lower()

    if selected == "mock":
        return MockLLMProvider()

    if selected == "gemini":
        return GeminiProvider(
            api_key=settings.gemini_api_key,
            model=settings.gemini_model,
            fallback_models=settings.gemini_fallback_list,
            thinking_level=settings.gemini_thinking_level,
            max_retries=settings.gemini_max_retries,
            timeout_seconds=settings.gemini_timeout_seconds,
        )

    if selected == "claude":
        raise NotImplementedError("O provedor Claude será disponibilizado em uma fase futura.")

    raise ValueError(f"Provedor de LLM não reconhecido: {selected}")
