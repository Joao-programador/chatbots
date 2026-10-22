"""Automated tests for LLM providers and factory."""

import pytest

from app.bot.parser import parse_bot_response
from app.bot.schemas import BotResponse
from app.llm.base import LLMMessage, MockLLMProvider
from app.llm.factory import get_llm_provider
from app.llm.gemini_provider import GeminiProvider


def test_mock_llm_provider_generation():
    """Verify that MockLLMProvider returns valid JSON conforming to BotResponse."""
    provider = MockLLMProvider()
    messages = [LLMMessage(role="user", content="Olá!")]

    raw_output = provider.generate_response(
        system_instruction="System prompt",
        messages=messages,
        response_schema=BotResponse,
    )

    response = parse_bot_response(raw_output)
    assert isinstance(response, BotResponse)
    assert response.intent == "greeting"
    assert "Sorriso & Estética" in response.reply
    assert provider.last_messages == messages


def test_factory_returns_mock_provider():
    """Verify that factory instantiates MockLLMProvider when requested."""
    provider = get_llm_provider("mock")
    assert isinstance(provider, MockLLMProvider)


def test_gemini_provider_empty_key_raises_error():
    """Verify that initializing GeminiProvider without an API key raises ValueError."""
    with pytest.raises(ValueError, match="Chave de API do Gemini não configurada"):
        GeminiProvider(api_key="")

    with pytest.raises(ValueError, match="Chave de API do Gemini não configurada"):
        GeminiProvider(api_key="coloque_sua_chave_aqui")


def test_factory_unknown_provider_raises_error():
    """Verify that factory raises ValueError for unknown provider."""
    with pytest.raises(ValueError, match="Provedor de LLM não reconhecido"):
        get_llm_provider("desconhecido")


def test_factory_claude_raises_not_implemented():
    """Verify that requesting Claude provider raises NotImplementedError."""
    with pytest.raises(NotImplementedError):
        get_llm_provider("claude")
