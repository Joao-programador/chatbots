"""Parser for incoming Evolution API v2 webhook payloads (messages.upsert)."""

import logging
from dataclasses import dataclass

from app.whatsapp.evolution import clean_phone_number

logger = logging.getLogger(__name__)


@dataclass
class ParsedWebhookMessage:
    """Standardized representation of a received WhatsApp message from Evolution API v2."""

    is_valid: bool
    event: str | None = None
    instance: str | None = None
    sender_phone: str | None = None
    from_me: bool = False
    message_id: str | None = None
    push_name: str | None = None
    text: str | None = None
    is_audio: bool = False
    audio_mimetype: str | None = None
    media_id: str | None = None


def parse_evolution_webhook(payload: dict) -> ParsedWebhookMessage:
    """Parse raw Evolution API v2 JSON webhook into a clean ParsedWebhookMessage dataclass.

    Supports:
    - Event: 'messages.upsert' or 'MESSAGES_UPSERT'
    - Text: 'conversation' and 'extendedTextMessage'
    - Audio: 'audioMessage'
    """
    event = payload.get("event") or payload.get("type")
    if not event or event.lower() not in {"messages.upsert", "messages_upsert"}:
        return ParsedWebhookMessage(is_valid=False, event=event)

    instance = payload.get("instance")
    data = payload.get("data", {})
    key = data.get("key", {})

    remote_jid = key.get("remoteJid", "")
    # Ignore status updates or broadcast messages
    if not remote_jid or "status@broadcast" in remote_jid or "@g.us" in remote_jid:
        return ParsedWebhookMessage(is_valid=False, event=event, instance=instance)

    sender_phone = clean_phone_number(remote_jid)
    from_me = bool(key.get("fromMe", False))
    message_id = key.get("id")
    push_name = data.get("pushName")

    message_content = data.get("message", {})
    message_type = data.get("messageType", "")

    # 1. Extract text from simple conversation
    text = message_content.get("conversation")

    # 2. Extract text from extendedTextMessage (messages with emojis, quoted, or links)
    if not text and "extendedTextMessage" in message_content:
        text = message_content["extendedTextMessage"].get("text")

    # 3. Detect audio message
    is_audio = False
    audio_mimetype = None
    if "audioMessage" in message_content or message_type == "audioMessage":
        is_audio = True
        audio_msg = message_content.get("audioMessage", {})
        audio_mimetype = audio_msg.get("mimetype", "audio/ogg; codecs=opus")

    if not text and not is_audio and not from_me:
        # Unsupported message type (sticker, reaction, location, etc.)
        return ParsedWebhookMessage(
            is_valid=False,
            event=event,
            instance=instance,
            sender_phone=sender_phone,
            from_me=from_me,
            message_id=message_id,
        )

    return ParsedWebhookMessage(
        is_valid=True,
        event=event,
        instance=instance,
        sender_phone=sender_phone,
        from_me=from_me,
        message_id=message_id,
        push_name=push_name,
        text=text.strip() if text else None,
        is_audio=is_audio,
        audio_mimetype=audio_mimetype,
    )
