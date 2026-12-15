"""Parser and signature verifier for Official Meta WhatsApp Cloud API webhooks."""

import hashlib
import hmac
import logging

from app.config import settings
from app.whatsapp.evolution import clean_phone_number
from app.whatsapp.parser import ParsedWebhookMessage

logger = logging.getLogger(__name__)


def verify_meta_signature(raw_body: bytes, signature_header: str | None, app_secret: str) -> bool:
    """Validate Meta X-Hub-Signature-256 HMAC-SHA256 signature (fail-closed)."""
    secret = (app_secret or "").strip()
    if not secret:
        return False
    if not signature_header or not signature_header.lower().startswith("sha256="):
        return False

    expected_digest = hmac.new(
        secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest().lower()
    received_digest = signature_header.split("=", 1)[1].strip().lower()
    return bool(received_digest) and hmac.compare_digest(expected_digest, received_digest)


def _extract_message_content(msg: dict) -> tuple[str | None, bool, str | None, str | None]:
    """Extract text or audio info from a Meta message object.

    Returns:
        (text, is_audio, audio_mimetype, media_id)
    """
    msg_type = (msg.get("type") or "").lower()

    if msg_type == "text":
        body = msg.get("text", {}).get("body")
        return (body.strip() if body else None), False, None, None

    if msg_type == "button":
        body = msg.get("button", {}).get("text")
        return (body.strip() if body else None), False, None, None

    if msg_type == "interactive":
        interactive = msg.get("interactive", {})
        reply_obj = interactive.get("button_reply") or interactive.get("list_reply") or {}
        title = reply_obj.get("title")
        return (title.strip() if title else None), False, None, None

    if msg_type == "audio":
        audio_obj = msg.get("audio", {})
        media_id = audio_obj.get("id")
        raw_mime = audio_obj.get("mime_type") or "audio/ogg"
        # Strip codec parameters (e.g. "audio/ogg; codecs=opus" -> "audio/ogg") for Gemini
        clean_mime = raw_mime.split(";")[0].strip() or "audio/ogg"
        return None, True, clean_mime, media_id

    return None, False, None, None


def _build_contacts_map(value: dict) -> dict[str, str]:
    """Map wa_id (normalized and raw) to profile display name."""
    contacts_map: dict[str, str] = {}
    for contact in value.get("contacts", []):
        wa_id = contact.get("wa_id")
        name = contact.get("profile", {}).get("name")
        if wa_id and name:
            contacts_map[wa_id] = name
            contacts_map[clean_phone_number(wa_id)] = name
    return contacts_map


def parse_meta_webhook(payload: dict) -> list[ParsedWebhookMessage]:
    """Parse Meta WhatsApp Business Cloud API webhook payload into standardized messages.

    Supports:
    - Field 'messages': inbound patient text, button/interactive replies, and audio.
    - Field 'smb_message_echoes': optional coexistence staff outbound messages (from_me=True).
    - Cleanly skips status updates (sent, delivered, read, failed).
    """
    if payload.get("object") != "whatsapp_business_account":
        return []

    parsed_messages: list[ParsedWebhookMessage] = []

    for entry in payload.get("entry", []):
        configured_waba = (settings.meta_waba_id or "").strip()
        entry_id = str(entry.get("id") or "").strip()
        if configured_waba and entry_id != configured_waba:
            logger.warning("Ignorando evento Meta de WABA não autorizada (entry_id=%s).", entry_id)
            continue

        for change in entry.get("changes", []):
            field = change.get("field")
            if field not in {"messages", "smb_message_echoes"}:
                continue

            value = change.get("value", {})
            metadata = value.get("metadata", {})
            phone_number_id = metadata.get("phone_number_id")
            contacts_map = _build_contacts_map(value)

            if field == "smb_message_echoes":
                raw_items = value.get("message_echoes", [])
                from_me = True
                event_name = "meta.smb_message_echoes"
            else:
                raw_items = value.get("messages", [])
                from_me = False
                event_name = "meta.messages"

            if not raw_items:
                # Status receipts (statuses[]) arrive without messages[] and should be ignored
                continue

            for msg in raw_items:
                raw_phone = msg.get("to") if from_me else msg.get("from", "")
                sender_phone = clean_phone_number(raw_phone or "")
                if not sender_phone:
                    continue

                message_id = msg.get("id")
                push_name = contacts_map.get(raw_phone or "") or contacts_map.get(sender_phone)
                text, is_audio, audio_mimetype, media_id = _extract_message_content(msg)

                if not text and not is_audio and not from_me:
                    logger.info(
                        "Ignorando mensagem não suportada da Meta (tipo=%s, id=%s).",
                        msg.get("type"),
                        message_id,
                    )
                    continue

                parsed_messages.append(
                    ParsedWebhookMessage(
                        is_valid=True,
                        event=event_name,
                        instance=phone_number_id,
                        sender_phone=sender_phone,
                        from_me=from_me,
                        message_id=message_id,
                        push_name=push_name,
                        text=text,
                        is_audio=is_audio,
                        audio_mimetype=audio_mimetype,
                        media_id=media_id,
                    )
                )

    return parsed_messages


def extract_meta_statuses(payload: dict) -> list[dict]:
    """Extract delivery, read, or failed status callbacks from Meta Cloud API webhooks."""
    if payload.get("object") != "whatsapp_business_account":
        return []

    statuses: list[dict] = []
    configured_waba = (settings.meta_waba_id or "").strip()
    for entry in payload.get("entry", []):
        entry_id = str(entry.get("id") or "").strip()
        if configured_waba and entry_id != configured_waba:
            continue
        for change in entry.get("changes", []):
            value = change.get("value", {})
            phone_number_id = value.get("metadata", {}).get("phone_number_id")
            for st in value.get("statuses", []):
                statuses.append(
                    {
                        "id": st.get("id"),
                        "status": st.get("status"),
                        "recipient_id": st.get("recipient_id"),
                        "timestamp": st.get("timestamp"),
                        "phone_number_id": phone_number_id,
                        "errors": st.get("errors", []),
                    }
                )
    return statuses
