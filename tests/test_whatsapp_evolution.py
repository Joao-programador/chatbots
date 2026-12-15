"""Phase 6: Automated tests for WhatsApp integration, Evolution API v2, Debouncer, and Webhook."""

import asyncio
import base64
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.whatsapp.debouncer import MessageDebouncer
from app.whatsapp.evolution import EvolutionGateway, clean_phone_number
from app.whatsapp.parser import parse_evolution_webhook

client = TestClient(app)


# ============================================================================
# 1. PARSER & GATEWAY UNIT TESTS
# ============================================================================


def test_clean_phone_number():
    """Verify clean_phone_number strips JID suffixes and non-digits."""
    assert clean_phone_number("5511999998888@s.whatsapp.net") == "5511999998888"
    assert clean_phone_number("+55 (11) 98888-7777") == "5511988887777"


def test_parser_valid_text_message():
    """Test parsing a standard conversation text message from Evolution API v2."""
    payload = {
        "event": "messages.upsert",
        "instance": "clinica_instancia",
        "data": {
            "key": {
                "remoteJid": "5511988887777@s.whatsapp.net",
                "fromMe": False,
                "id": "MSG_TEXT_001",
            },
            "pushName": "Juliana",
            "messageType": "conversation",
            "message": {
                "conversation": "Quanto custa o clareamento?",
            },
        },
    }
    parsed = parse_evolution_webhook(payload)
    assert parsed.is_valid is True
    assert parsed.sender_phone == "5511988887777"
    assert parsed.from_me is False
    assert parsed.text == "Quanto custa o clareamento?"
    assert parsed.is_audio is False


def test_parser_extended_text_message():
    """Test parsing extendedTextMessage (links/emojis/quotes) from Evolution API v2."""
    payload = {
        "event": "MESSAGES_UPSERT",
        "instance": "clinica_instancia",
        "data": {
            "key": {
                "remoteJid": "5511988886666@s.whatsapp.net",
                "fromMe": False,
                "id": "MSG_TEXT_002",
            },
            "pushName": "Carlos",
            "messageType": "extendedTextMessage",
            "message": {
                "extendedTextMessage": {
                    "text": "Olá! Gostaria de tirar uma dúvida sobre horários 😊",
                },
            },
        },
    }
    parsed = parse_evolution_webhook(payload)
    assert parsed.is_valid is True
    assert parsed.sender_phone == "5511988886666"
    assert "horários" in parsed.text


def test_parser_audio_message():
    """Test parsing audioMessage voice note from Evolution API v2."""
    payload = {
        "event": "messages.upsert",
        "instance": "clinica_instancia",
        "data": {
            "key": {
                "remoteJid": "5511988885555@s.whatsapp.net",
                "fromMe": False,
                "id": "MSG_AUDIO_001",
            },
            "pushName": "Renata",
            "messageType": "audioMessage",
            "message": {
                "audioMessage": {
                    "mimetype": "audio/ogg; codecs=opus",
                },
            },
        },
    }
    parsed = parse_evolution_webhook(payload)
    assert parsed.is_valid is True
    assert parsed.is_audio is True
    assert parsed.audio_mimetype == "audio/ogg; codecs=opus"


def test_parser_ignore_status_broadcast_and_groups():
    """Test that group chats (@g.us) and status broadcasts are safely ignored."""
    group_payload = {
        "event": "messages.upsert",
        "data": {
            "key": {"remoteJid": "123456789@g.us", "fromMe": False, "id": "1"},
            "message": {"conversation": "Oi no grupo"},
        },
    }
    assert parse_evolution_webhook(group_payload).is_valid is False

    status_payload = {
        "event": "messages.upsert",
        "data": {
            "key": {"remoteJid": "status@broadcast", "fromMe": False, "id": "2"},
            "message": {"conversation": "Meu status"},
        },
    }
    assert parse_evolution_webhook(status_payload).is_valid is False


@pytest.mark.anyio
async def test_evolution_gateway_send_text_success():
    """Test send_text_message constructs correct POST request with apikey header."""
    gateway = EvolutionGateway(
        api_url="http://evolution-fake.local",
        api_key="secret_token_123",
        instance_name="my_clinic",
    )

    mock_response = AsyncMock()
    mock_response.raise_for_status = lambda: None
    mock_response.json = lambda: {"key": {"id": "BAE512345"}}

    with patch("httpx.AsyncClient.post", return_value=mock_response) as mock_post:
        result = await gateway.send_text_message("5511999998888", "Olá paciente!")
        assert result.success is True
        assert result.message_id == "BAE512345"

        mock_post.assert_called_once()
        call_kwargs = mock_post.call_args.kwargs
        assert call_kwargs["headers"]["apikey"] == "secret_token_123"
        assert call_kwargs["json"]["number"] == "5511999998888"
        assert call_kwargs["json"]["text"] == "Olá paciente!"


@pytest.mark.anyio
async def test_evolution_gateway_fetch_media_bytes():
    """Test fetch_media_bytes requests getBase64FromMediaMessage and decodes base64."""
    gateway = EvolutionGateway(
        api_url="http://evolution-fake.local",
        api_key="secret_token_123",
        instance_name="my_clinic",
    )

    raw_audio = b"OggS_test_bytes"
    b64_audio = base64.b64encode(raw_audio).decode("utf-8")

    mock_response = AsyncMock()
    mock_response.raise_for_status = lambda: None
    mock_response.json = lambda: {"base64": f"data:audio/ogg;base64,{b64_audio}"}

    with patch("httpx.AsyncClient.post", return_value=mock_response):
        downloaded = await gateway.fetch_media_bytes("MSG_123")
        assert downloaded == raw_audio


# ============================================================================
# 2. DEBOUNCER UNIT TESTS
# ============================================================================


@pytest.mark.anyio
async def test_debouncer_burst_aggregation():
    """Test that rapid burst of messages is aggregated into a single concatenated text."""
    debouncer_inst = MessageDebouncer(delay_seconds=0.15)
    flushed_results = []

    async def mock_flush(phone: str, text: str, last_id: str | None):
        flushed_results.append((phone, text, last_id))

    phone = "5511977778888"
    # Send 3 rapid messages within the debounce window
    await debouncer_inst.add_message(phone, "Oi!", "id_1", mock_flush)
    await asyncio.sleep(0.03)
    await debouncer_inst.add_message(phone, "Tudo bem?", "id_2", mock_flush)
    await asyncio.sleep(0.03)
    await debouncer_inst.add_message(phone, "Quanto custa a limpeza?", "id_3", mock_flush)

    # Wait for debounce timer to fire
    await asyncio.sleep(0.25)

    assert len(flushed_results) == 1
    sender, unified_text, last_id = flushed_results[0]
    assert sender == phone
    assert unified_text == "Oi!\nTudo bem?\nQuanto custa a limpeza?"
    assert last_id == "id_3"


    # Duplicate external_message_id within burst is ignored and concatenated cleanly once
    await debouncer_inst.add_message(phone, "Oi!", "id_dup", mock_flush)
    await debouncer_inst.add_message(phone, "Oi!", "id_dup", mock_flush)
    await asyncio.sleep(0.22)
    assert len(flushed_results) == 2
    assert flushed_results[1][1] == "Oi!"


# ============================================================================
# 3. WEBHOOK ENDPOINT INTEGRATION TESTS
# ============================================================================


def test_webhook_unauthorized_without_secret(monkeypatch):
    """Test that POST /webhook/evolution rejects requests without valid secret."""
    monkeypatch.setattr(settings, "whatsapp_provider", "evolution")
    monkeypatch.setattr(settings, "webhook_secret", "segredo_evo_teste")
    response = client.post("/webhook/evolution", json={"event": "messages.upsert"})
    assert response.status_code == 401


def test_webhook_rejects_query_secret_and_accepts_header_secret(monkeypatch):
    """Test that POST /webhook/evolution rejects ?secret= query param and accepts X-Webhook-Secret header."""
    monkeypatch.setattr(settings, "whatsapp_provider", "evolution")
    monkeypatch.setattr(settings, "webhook_secret", "segredo_evo_teste")
    resp_query = client.post(
        f"/webhook/evolution?secret={settings.webhook_secret}",
        json={"event": "messages.upsert", "data": {}},
    )
    assert resp_query.status_code == 401

    response = client.post(
        "/webhook/evolution",
        headers={"X-Webhook-Secret": "segredo_evo_teste"},
        json={"event": "messages.upsert", "data": {}},
    )
    assert response.status_code == 200
    assert response.json()["status"] == "ignored"


def test_webhook_staff_intervention_from_me(monkeypatch):
    """Test that when fromMe=True, webhook records staff message and pauses bot."""
    monkeypatch.setattr(settings, "whatsapp_provider", "evolution")
    monkeypatch.setattr(settings, "webhook_secret", "segredo_evo_teste")
    payload = {
        "event": "messages.upsert",
        "instance": "clinica_instancia",
        "data": {
            "key": {
                "remoteJid": "5511999991234@s.whatsapp.net",
                "fromMe": True,
                "id": "MSG_STAFF_001",
            },
            "message": {
                "conversation": "Olá paciente, aqui é a recepcionista!",
            },
        },
    }
    response = client.post(
        "/webhook/evolution",
        headers={"X-Webhook-Secret": "segredo_evo_teste"},
        json=payload,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "staff_intervention_recorded"
    assert data["paused"] is True
