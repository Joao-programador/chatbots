"""Official Meta WhatsApp Business Cloud API gateway implementation using httpx."""

import asyncio
import logging
import re
from collections.abc import Callable
from urllib.parse import urlparse

import httpx

from app.services.lead_service import mask_phone
from app.whatsapp.base import SendMessageResult, WhatsAppGateway, sanitize_template_parameter
from app.whatsapp.evolution import clean_phone_number

logger = logging.getLogger(__name__)

VALID_PHONE_NUMBER_ID_RE = re.compile(r"^\d{5,30}$")
VALID_MEDIA_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,128}$")
ALLOWED_META_MEDIA_HOST_SUFFIXES = (".fbsbx.com", ".facebook.com", ".whatsapp.net")
MAX_META_MEDIA_BYTES = 5 * 1024 * 1024


def _brazilian_9th_digit_variant(phone_digits: str) -> str | None:
    """Toggle the 9th mobile digit on Brazilian numbers (55 + DDD) for sandbox fallback."""
    if not phone_digits.startswith("55"):
        return None
    if len(phone_digits) == 12:
        return f"{phone_digits[:4]}9{phone_digits[4:]}"
    if len(phone_digits) == 13 and phone_digits[4] == "9":
        return f"{phone_digits[:4]}{phone_digits[5:]}"
    return None


def _extract_meta_error(response: httpx.Response) -> tuple[int | None, str]:
    """Extract Graph API error code and message for clear diagnostics."""
    try:
        data = response.json()
        err = data.get("error", {})
        if isinstance(err, dict):
            raw_code = err.get("code")
            code = int(raw_code) if raw_code is not None and str(raw_code).lstrip("-").isdigit() else None
            subcode = err.get("error_subcode")
            msg = err.get("message") or response.text
            return code, f"Meta Graph Error (code={code}, subcode={subcode}): {msg}"
    except Exception:
        pass
    return None, f"HTTP {response.status_code}: {response.text}"


class MetaCloudGateway(WhatsAppGateway):
    """WhatsApp gateway implementation connecting to Official Meta Cloud API (Graph API)."""

    def __init__(
        self,
        access_token: str,
        phone_number_id: str,
        api_version: str = "v21.0",
        timeout: float = 10.0,
        max_retries: int = 2,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.access_token = access_token.strip()
        self.phone_number_id = phone_number_id.strip()
        self.api_version = api_version.strip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.transport = transport

    @property
    def _base_url(self) -> str:
        return f"https://graph.facebook.com/{self.api_version}"

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
        }

    def _build_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=self.timeout,
            follow_redirects=False,
            transport=self.transport,
        )

    async def _send_payload_with_retries(
        self,
        to_phone: str,
        payload_builder: Callable[[str], dict],
    ) -> SendMessageResult:
        """Send a Meta /messages payload with selective retries, error code capture, and 131030 BR fallback."""
        if not VALID_PHONE_NUMBER_ID_RE.match(self.phone_number_id):
            raise ValueError("Invalid Meta phone_number_id.")
        phone_digits = clean_phone_number(to_phone)
        if not phone_digits:
            return SendMessageResult(success=False, error="Número de destino inválido.")

        url = f"{self._base_url}/{self.phone_number_id}/messages"
        tried_br_fallback = False
        current_target = phone_digits

        last_error_msg: str = "Erro desconhecido ao enviar mensagem pela Meta Cloud API"
        last_error_code: int | None = None
        for attempt in range(self.max_retries + 1):
            try:
                async with self._build_client() as client:
                    response = await client.post(url, json=payload_builder(current_target), headers=self._headers())

                    # Sandbox resilience: handle Brazilian 9th-digit mismatch (error 131030)
                    if response.status_code == 400 and not tried_br_fallback:
                        code, _ = _extract_meta_error(response)
                        if code == 131030:
                            variant = _brazilian_9th_digit_variant(current_target)
                            if variant:
                                logger.info(
                                    "Meta sandbox erro 131030 para %s; tentando variante BR %s.",
                                    mask_phone(current_target),
                                    mask_phone(variant),
                                )
                                tried_br_fallback = True
                                current_target = variant
                                response = await client.post(
                                    url,
                                    json=payload_builder(current_target),
                                    headers=self._headers(),
                                )

                    if response.is_success:
                        data = response.json()
                        messages = data.get("messages", [])
                        message_id = messages[0].get("id") if messages else None
                        return SendMessageResult(success=True, message_id=message_id)

                    error_code, error_detail = _extract_meta_error(response)
                    last_error_code = error_code
                    last_error_msg = error_detail
                    logger.warning(
                        "Falha ao enviar mensagem via Meta Cloud API (tentativa %d/%d): %s",
                        attempt + 1,
                        self.max_retries + 1,
                        error_detail,
                    )

                    # Do not retry client/auth errors (4xx except 429 rate-limit)
                    if 400 <= response.status_code < 500 and response.status_code != 429:
                        return SendMessageResult(success=False, error=error_detail, error_code=error_code)
            except Exception as e:
                last_error_msg = str(e)
                logger.warning(
                    "Erro de rede ao enviar mensagem via Meta Cloud API (tentativa %d/%d): %s",
                    attempt + 1,
                    self.max_retries + 1,
                    e,
                )

            if attempt < self.max_retries:
                await asyncio.sleep(1.0)

        logger.error("Erro fatal ao enviar mensagem via Meta para %s: %s", mask_phone(phone_digits), last_error_msg)
        return SendMessageResult(success=False, error=last_error_msg, error_code=last_error_code)

    async def send_text_message(self, to_phone: str, text: str) -> SendMessageResult:
        """Send plain text message via Meta Cloud API POST /{version}/{phone_number_id}/messages."""

        def _build_text_payload(target_phone: str) -> dict:
            return {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": target_phone,
                "type": "text",
                "text": {
                    "preview_url": False,
                    "body": text,
                },
            }

        return await self._send_payload_with_retries(to_phone, _build_text_payload)

    async def send_template_message(
        self,
        to_phone: str,
        template_name: str,
        language_code: str = "pt_BR",
        body_params: list[str] | None = None,
    ) -> SendMessageResult:
        """Send an approved WhatsApp Message Template via Meta Graph API v21.0 (handles 131047 re-engagement)."""
        cleaned_template = (template_name or "").strip()
        if not cleaned_template:
            raise ValueError("Meta template_name cannot be empty.")
        cleaned_lang = (language_code or "pt_BR").strip() or "pt_BR"
        sanitized_params = [sanitize_template_parameter(item) for item in (body_params or [])]

        def _build_template_payload(target_phone: str) -> dict:
            template_obj: dict = {
                "name": cleaned_template,
                "language": {"code": cleaned_lang},
            }
            if sanitized_params:
                template_obj["components"] = [
                    {
                        "type": "body",
                        "parameters": [{"type": "text", "text": val} for val in sanitized_params],
                    }
                ]
            return {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": target_phone,
                "type": "template",
                "template": template_obj,
            }

        return await self._send_payload_with_retries(to_phone, _build_template_payload)

    async def fetch_media_bytes(self, media_id: str) -> bytes:
        """Download binary media via Meta Cloud API (two-step: metadata URL lookup + binary fetch)."""
        if not media_id or not VALID_MEDIA_ID_RE.match(media_id):
            raise ValueError("Invalid Meta media_id.")

        metadata_url = f"{self._base_url}/{media_id}"
        auth_headers = {"Authorization": f"Bearer {self.access_token}"}

        async with self._build_client() as client:
            meta_response = await client.get(metadata_url, headers=auth_headers)
            meta_response.raise_for_status()
            meta_data = meta_response.json()

            download_url = meta_data.get("url")
            if not download_url:
                raise ValueError(f"No download URL returned by Meta for media_id={media_id}")

            parsed_url = urlparse(download_url)
            host = (parsed_url.hostname or "").lower()
            if parsed_url.scheme != "https" or not any(
                host == suffix.lstrip(".") or host.endswith(suffix)
                for suffix in ALLOWED_META_MEDIA_HOST_SUFFIXES
            ):
                raise ValueError("Untrusted Meta media download URL.")

            media_response = await client.get(download_url, headers=auth_headers)
            media_response.raise_for_status()
            content_length = (
                media_response.headers.get("Content-Length")
                or media_response.headers.get("content-length")
            )
            if content_length is not None:
                content_length_str = str(content_length).strip()
                if content_length_str.isdigit() and int(content_length_str) > MAX_META_MEDIA_BYTES:
                    raise ValueError("Meta media exceeds maximum allowed size.")
            if len(media_response.content) > MAX_META_MEDIA_BYTES:
                raise ValueError("Meta media exceeds maximum allowed size.")
            return media_response.content
