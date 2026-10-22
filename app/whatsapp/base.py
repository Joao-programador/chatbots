"""Abstract interface for WhatsApp gateways (Evolution API v2, Meta Cloud API, Mock)."""

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass
class SendMessageResult:
    """Result of an outgoing WhatsApp message delivery."""

    success: bool
    message_id: str | None = None
    error: str | None = None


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

    @abstractmethod
    async def fetch_media_bytes(self, message_id: str) -> bytes:
        """Download raw binary media (e.g. audio/ogg) using the message ID.

        Args:
            message_id: WhatsApp message ID.

        Returns:
            Raw media bytes.
        """
