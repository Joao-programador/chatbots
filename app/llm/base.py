"""Abstract base class for LLM providers and message models."""

import json
from abc import ABC, abstractmethod
from typing import Literal

from pydantic import BaseModel


class LLMMessage(BaseModel):
    """Represents a single message in a conversation turn."""

    role: Literal["user", "model", "system"]
    content: str


class LLMProvider(ABC):
    """Abstract interface for Language Model providers (Gemini, Claude, Mock)."""

    @abstractmethod
    def generate_response(
        self,
        system_instruction: str,
        messages: list[LLMMessage],
        response_schema: type[BaseModel] | None = None,
    ) -> str:
        """Generate a response from the language model.

        Args:
            system_instruction: System prompt with clinic instructions and guardrails.
            messages: List of prior messages in the conversation (most recent last).
            response_schema: Optional Pydantic model for structured JSON output.

        Returns:
            The raw text string (typically JSON) produced by the model.
        """


class MockLLMProvider(LLMProvider):
    """Mock LLM provider used for automated testing without calling external APIs."""

    def __init__(self, canned_response: str | None = None):
        default_reply = {
            "reply": "Olá! Sou a assistente da Clínica Sorriso & Estética. Como posso te ajudar hoje?",
            "intent": "greeting",
            "lead_fields": {
                "name": None,
                "phone": None,
                "phone_confirmed": False,
                "desired_service": None,
            },
            "handoff": False,
            "handoff_reason": None,
        }
        self.canned_response = canned_response or json.dumps(default_reply)
        self.last_system_instruction: str | None = None
        self.last_messages: list[LLMMessage] = []

    def generate_response(
        self,
        system_instruction: str,
        messages: list[LLMMessage],
        response_schema: type[BaseModel] | None = None,
    ) -> str:
        self.last_system_instruction = system_instruction
        self.last_messages = messages
        return self.canned_response
