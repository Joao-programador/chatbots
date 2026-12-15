"""Abstract interface for WhatsApp gateways (Evolution API v2, Meta Cloud API, Mock)."""

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass


def sanitize_template_parameter(value: str | None, *, fallback: str = "Não informado", max_length: int = 240) -> str:
    """Normalize text for Meta template body parameters (no newlines, tabs, >4 spaces, or empty strings)."""
    collapsed = re.sub(r"\s+", " ", str(value or "")).strip()
    if not collapsed:
        return fallback
    if len(collapsed) > max_length:
        return collapsed[: max_length - 3].rstrip() + "..."
    return collapsed


@dataclass
class SendMessageResult:
    """Result of an outgoing WhatsApp message delivery."""

    success: bool
    message_id: str | None = None
    error: str | None = None
    error_code: int | None = None


class WhatsAppGateway(ABC):
    """Abstract gateway enabling easy swapping between WhatsApp providers without touching bot logic."""

    @abstractmethod
    async def send_text_message(self, to_phone: str, text: str) -> SendMessageResult:
        """Send a plain text message to a WhatsApp phone number.

        Args:
            to_phone: Recipient phone in E.164 without symbols (e.g. 5511999998888).
            text: Message body text.

        Returns:
            SendMessageResult with delivery status.
        """

    async def send_template_message(
        self,
        to_phone: str,
        template_name: str,
        language_code: str = "pt_BR",
        body_params: list[str] | None = None,
    ) -> SendMessageResult:
        """Send an approved WhatsApp Message Template (overridden by providers that support templates)."""
        return SendMessageResult(
            success=False,
            error="Envio de Message Template não suportado pelo provedor WhatsApp ativo.",
        )

    @abstractmethod
    async def fetch_media_bytes(self, message_id: str) -> bytes:
        """Download raw binary media (e.g. audio/ogg) using the message ID.

        Args:
            message_id: WhatsApp message ID.

        Returns:
            Raw media bytes.
        """
