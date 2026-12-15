"""Evolution API v2 WhatsApp gateway implementation using httpx with retries."""

import asyncio
import base64
import logging
import re

import httpx

from app.services.lead_service import mask_phone
from app.whatsapp.base import SendMessageResult, WhatsAppGateway

logger = logging.getLogger(__name__)


def clean_phone_number(phone: str) -> str:
    """Extract only digits from a phone number string and remove JID suffixes."""
    phone_clean = phone.split("@")[0]
    return re.sub(r"\D", "", phone_clean)


class EvolutionGateway(WhatsAppGateway):
    """WhatsApp gateway implementation connecting to Evolution API v2."""

    def __init__(
        self,
        api_url: str,
        api_key: str,
        instance_name: str,
        timeout: float = 10.0,
        max_retries: int = 2,
    ):
        self.api_url = api_url.rstrip("/")
        self.api_key = api_key
        self.instance_name = instance_name
        self.timeout = timeout
        self.max_retries = max_retries

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "apikey": self.api_key,
        }

    async def send_text_message(self, to_phone: str, text: str) -> SendMessageResult:
        """Send plain text message via Evolution API v2 POST /message/sendText/{instance}."""
        phone_digits = clean_phone_number(to_phone)
        url = f"{self.api_url}/message/sendText/{self.instance_name}"
        payload = {
            "number": phone_digits,
            "text": text,
            "delay": 1200,
            "linkPreview": True,
        }

        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    response = await client.post(url, json=payload, headers=self._headers())
                    response.raise_for_status()
                    data = response.json()
                    message_id = data.get("key", {}).get("id") or data.get("id") or data.get("messageId")
                    return SendMessageResult(success=True, message_id=message_id)
            except Exception as e:
                last_error = e
                logger.warning(
                    "Falha ao enviar mensagem via Evolution API (tentativa %d/%d): %s",
                    attempt + 1,
                    self.max_retries + 1,
                    e,
                )
                if attempt < self.max_retries:
                    await asyncio.sleep(1.0)

        error_msg = str(last_error) if last_error else "Erro desconhecido ao enviar mensagem"
        logger.error("Erro fatal ao enviar mensagem para %s: %s", mask_phone(phone_digits), error_msg)
        return SendMessageResult(success=False, error=error_msg)

    async def fetch_media_bytes(self, message_id: str) -> bytes:
        """Fetch media Base64 from Evolution API v2 and decode to bytes."""
        url = f"{self.api_url}/chat/getBase64FromMediaMessage/{self.instance_name}"
        payload = {
            "message": {
                "key": {
                    "id": message_id,
                }
            },
            "convertToMp4": False,
        }

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(url, json=payload, headers=self._headers())
            response.raise_for_status()
            data = response.json()

            base64_data = data.get("base64")
            if not base64_data:
                raise ValueError(f"No base64 data returned for message_id={message_id}")

            # Strip data URI prefix if present (e.g. 'data:audio/ogg;base64,')
            if "," in base64_data:
                base64_data = base64_data.split(",", 1)[1]

            return base64.b64decode(base64_data)


class MockWhatsAppGateway(WhatsAppGateway):
    """Mock gateway recording outgoing messages and templates for unit testing without network calls."""

    def __init__(self, should_fail: bool = False, simulate_131047_on_text: bool = False):
        self.sent_messages: list[tuple[str, str]] = []
        self.sent_templates: list[dict] = []
        self.mock_media: dict[str, bytes] = {}
        self.should_fail = should_fail
        self.simulate_131047_on_text = simulate_131047_on_text
        self._seq = 0

    async def send_text_message(self, to_phone: str, text: str) -> SendMessageResult:
        if self.should_fail:
            return SendMessageResult(success=False, error="Mock gateway simulated error.")
        if self.simulate_131047_on_text:
            return SendMessageResult(
                success=False,
                error="Meta Graph Error (code=131047, subcode=None): Re-engagement message",
                error_code=131047,
            )
        self._seq += 1
        self.sent_messages.append((clean_phone_number(to_phone), text))
        return SendMessageResult(success=True, message_id=f"mock_msg_{self._seq}")

    async def send_template_message(
        self,
        to_phone: str,
        template_name: str,
        language_code: str = "pt_BR",
        body_params: list[str] | None = None,
    ) -> SendMessageResult:
        if self.should_fail:
            return SendMessageResult(success=False, error="Mock template simulated error.")
        self._seq += 1
        cleaned_phone = clean_phone_number(to_phone)
        self.sent_templates.append(
            {
                "to_phone": cleaned_phone,
                "template_name": template_name,
                "language_code": language_code,
                "body_params": list(body_params or []),
            }
        )
        return SendMessageResult(success=True, message_id=f"mock_tpl_{self._seq}")

    async def fetch_media_bytes(self, message_id: str) -> bytes:
        if self.should_fail:
            raise RuntimeError("Mock media download failure.")
        return self.mock_media.get(message_id, b"mock_audio_bytes")
