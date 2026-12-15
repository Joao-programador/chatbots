"""Automated tests for Official Meta WhatsApp Business Cloud API integration."""

import hashlib
import hmac
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.bot.orchestrator import ConversationOrchestrator
from app.config import settings
from app.db.models import Base
from app.llm.base import MockLLMProvider
from app.whatsapp.debouncer import MessageDebouncer
from app.whatsapp.evolution import EvolutionGateway, MockWhatsAppGateway
from app.whatsapp.factory import get_whatsapp_gateway
from app.whatsapp.meta import MetaCloudGateway, _brazilian_9th_digit_variant
from app.whatsapp.meta_parser import extract_meta_statuses, parse_meta_webhook, verify_meta_signature


def _sample_meta_text_payload(
    from_phone: str = "5511972334578",
    body: str = "Oi, quanto custa a limpeza?",
    msg_id: str = "wamid.HBgLMzU1MTE5NzIzMzQ1NzgVAgASGBQzRUIw",
) -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "1476964065498133",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {
                                "display_phone_number": "15551437939",
                                "phone_number_id": "1478067508726815",
                            },
                            "contacts": [
                                {
                                    "profile": {"name": "Joao Teste"},
                                    "wa_id": from_phone,
                                }
                            ],
                            "messages": [
                                {
                                    "from": from_phone,
                                    "id": msg_id,
                                    "timestamp": "1732470000",
                                    "type": "text",
                                    "text": {"body": body},
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


def _sample_meta_audio_payload(
    from_phone: str = "5511972334578",
    msg_id: str = "wamid.audio.msg1",
    media_id: str = "media_ogg_999",
) -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "1476964065498133",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {
                                "display_phone_number": "15551437939",
                                "phone_number_id": "1478067508726815",
                            },
                            "contacts": [
                                {
                                    "profile": {"name": "Maria Paciente"},
                                    "wa_id": from_phone,
                                }
                            ],
                            "messages": [
                                {
                                    "from": from_phone,
                                    "id": msg_id,
                                    "timestamp": "1732470005",
                                    "type": "audio",
                                    "audio": {
                                        "id": media_id,
                                        "mime_type": "audio/ogg; codecs=opus",
                                        "voice": True,
                                    },
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


def test_brazilian_9th_digit_variant_helper():
    assert _brazilian_9th_digit_variant("551172334578") == "5511972334578"
    assert _brazilian_9th_digit_variant("5511972334578") == "551172334578"
    assert _brazilian_9th_digit_variant("15551437939") is None


@pytest.mark.anyio
async def test_meta_gateway_send_text_message_success():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("Authorization")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "messaging_product": "whatsapp",
                "contacts": [{"input": "5511972334578", "wa_id": "5511972334578"}],
                "messages": [{"id": "wamid.out.123"}],
            },
        )

    gateway = MetaCloudGateway(
        access_token="token_abc",
        phone_number_id="1478067508726815",
        api_version="v21.0",
        transport=httpx.MockTransport(handler),
    )

    result = await gateway.send_text_message("5511972334578", "Olá! Como posso ajudar?")
    assert result.success is True
    assert result.message_id == "wamid.out.123"
    assert captured["url"] == "https://graph.facebook.com/v21.0/1478067508726815/messages"
    assert captured["auth"] == "Bearer token_abc"
    assert captured["body"]["to"] == "5511972334578"
    assert captured["body"]["text"]["body"] == "Olá! Como posso ajudar?"


@pytest.mark.anyio
async def test_meta_gateway_br_sandbox_131030_fallback():
    attempted_numbers: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        target = body["to"]
        attempted_numbers.append(target)
        if target == "551172334578":
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": "Recipient phone number not in allowed list",
                        "code": 131030,
                    }
                },
            )
        return httpx.Response(200, json={"messages": [{"id": "wamid.br.ok"}]})

    gateway = MetaCloudGateway(
        access_token="token_abc",
        phone_number_id="1478067508726815",
        transport=httpx.MockTransport(handler),
    )

    result = await gateway.send_text_message("551172334578", "Oi!")
    assert result.success is True
    assert result.message_id == "wamid.br.ok"
    assert attempted_numbers == ["551172334578", "5511972334578"]


@pytest.mark.anyio
async def test_meta_gateway_client_error_does_not_retry():
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            401,
            json={"error": {"message": "Session has expired", "code": 190, "error_subcode": 463}},
        )

    gateway = MetaCloudGateway(
        access_token="expired_token",
        phone_number_id="1478067508726815",
        max_retries=2,
        transport=httpx.MockTransport(handler),
    )

    result = await gateway.send_text_message("5511972334578", "Oi!")
    assert result.success is False
    assert calls == 1
    assert "code=190" in (result.error or "")


@pytest.mark.anyio
async def test_meta_gateway_fetch_media_bytes():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == "Bearer token_abc"
        if "graph.facebook.com/v21.0/media_ogg_999" in str(request.url):
            return httpx.Response(200, json={"url": "https://lookaside.fbsbx.com/audio/999"})
        if "lookaside.fbsbx.com/audio/999" in str(request.url):
            return httpx.Response(200, content=b"OGG_BINARY_AUDIO_DATA")
        return httpx.Response(404)

    gateway = MetaCloudGateway(
        access_token="token_abc",
        phone_number_id="1478067508726815",
        transport=httpx.MockTransport(handler),
    )

    audio_bytes = await gateway.fetch_media_bytes("media_ogg_999")
    assert audio_bytes == b"OGG_BINARY_AUDIO_DATA"


def test_parse_meta_webhook_text_and_audio_and_statuses(monkeypatch):
    monkeypatch.setattr(settings, "meta_waba_id", "")
    # 1. Text
    parsed_text = parse_meta_webhook(_sample_meta_text_payload())
    assert len(parsed_text) == 1
    msg = parsed_text[0]
    assert msg.is_valid is True
    assert msg.sender_phone == "5511972334578"
    assert msg.push_name == "Joao Teste"
    assert msg.text == "Oi, quanto custa a limpeza?"
    assert msg.instance == "1478067508726815"
    assert msg.is_audio is False

    # 2. Audio (keeps distinct message_id and media_id, strips codecs)
    parsed_audio = parse_meta_webhook(_sample_meta_audio_payload())
    assert len(parsed_audio) == 1
    audio_msg = parsed_audio[0]
    assert audio_msg.is_audio is True
    assert audio_msg.message_id == "wamid.audio.msg1"
    assert audio_msg.media_id == "media_ogg_999"
    assert audio_msg.audio_mimetype == "audio/ogg"

    # 3. Interactive reply
    interactive_payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "metadata": {"phone_number_id": "1478067508726815"},
                            "messages": [
                                {
                                    "from": "5511972334578",
                                    "id": "wamid.btn1",
                                    "type": "interactive",
                                    "interactive": {
                                        "type": "button_reply",
                                        "button_reply": {"id": "btn_1", "title": "Agendar limpeza"},
                                    },
                                }
                            ],
                        },
                    }
                ]
            }
        ],
    }
    parsed_btn = parse_meta_webhook(interactive_payload)
    assert len(parsed_btn) == 1
    assert parsed_btn[0].text == "Agendar limpeza"

    # 4. Delivery/read status receipt should be ignored
    status_payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "statuses": [{"id": "wamid.1", "status": "delivered"}],
                        },
                    }
                ]
            }
        ],
    }
    assert parse_meta_webhook(status_payload) == []


def test_verify_meta_signature():
    raw_body = b'{"object":"whatsapp_business_account"}'
    secret = "app_secret_123"
    valid_sig = "sha256=" + hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()

    assert verify_meta_signature(raw_body, valid_sig, secret) is True
    assert verify_meta_signature(raw_body, "sha256=deadbeef", secret) is False
    assert verify_meta_signature(raw_body, None, secret) is False
    assert verify_meta_signature(raw_body, None, "") is False


def test_factory_provider_selection(monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "whatsapp_provider", "auto")
    monkeypatch.setattr(settings, "meta_access_token", "EAAtest")
    monkeypatch.setattr(settings, "meta_phone_number_id", "1478067508726815")
    monkeypatch.setattr(settings, "evolution_api_key", "evo_key")

    gw_auto = get_whatsapp_gateway()
    assert isinstance(gw_auto, MetaCloudGateway)

    monkeypatch.setattr(settings, "whatsapp_provider", "evolution")
    gw_evo = get_whatsapp_gateway()
    assert isinstance(gw_evo, EvolutionGateway)

    monkeypatch.setattr(settings, "whatsapp_provider", "mock")
    gw_mock = get_whatsapp_gateway()
    assert isinstance(gw_mock, MockWhatsAppGateway)


def _setup_test_orchestrator():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    canned = json.dumps(
        {
            "reply": "Olá! A limpeza custa R$ 180,00. Qual é o seu nome?",
            "intent": "faq",
            "lead_fields": {
                "name": None,
                "phone": None,
                "phone_confirmed": False,
                "desired_service": "Limpeza Dental",
            },
            "handoff": False,
            "handoff_reason": None,
        }
    )
    mock_llm = MockLLMProvider(canned_response=canned)
    return ConversationOrchestrator(
        llm_provider=mock_llm,
        session_factory=session_factory,
    )


def test_meta_webhook_get_verification_and_post_flow(monkeypatch):
    app_secret = "meu_app_secret_meta_teste"
    monkeypatch.setattr(settings, "meta_verify_token", "meu_token_meta_seguro")
    monkeypatch.setattr(settings, "meta_app_secret", app_secret)
    monkeypatch.setattr(settings, "meta_waba_id", "")

    mock_gw = MockWhatsAppGateway()
    mock_gw.mock_media["media_ogg_999"] = b"FAKE_AUDIO_BYTES"
    test_orch = _setup_test_orchestrator()

    monkeypatch.setattr(main_module, "whatsapp_gateway", mock_gw)
    monkeypatch.setattr(main_module, "web_orchestrator", test_orch)
    monkeypatch.setattr(main_module, "debouncer", MessageDebouncer(delay_seconds=0))

    client = TestClient(main_module.app)

    # 1. Valid verification handshake returns raw unquoted plain text challenge
    resp_ok = client.get(
        "/webhook/meta",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "meu_token_meta_seguro",
            "hub.challenge": "1158201444",
        },
    )
    assert resp_ok.status_code == 200
    assert resp_ok.text == "1158201444"

    # 2. Wrong verification token returns 403
    resp_bad = client.get(
        "/webhook/meta",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "errado",
            "hub.challenge": "1158201444",
        },
    )
    assert resp_bad.status_code == 403

    # 3. Inbound text message triggers orchestrator and sends reply via gateway
    text_body = json.dumps(_sample_meta_text_payload()).encode("utf-8")
    text_sig = "sha256=" + hmac.new(app_secret.encode("utf-8"), text_body, hashlib.sha256).hexdigest()
    resp_post = client.post(
        "/webhook/meta",
        content=text_body,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": text_sig},
    )
    assert resp_post.status_code == 200
    assert resp_post.json()["status"] == "ok"
    assert len(mock_gw.sent_messages) == 1
    phone_sent, text_sent = mock_gw.sent_messages[0]
    assert phone_sent == "5511972334578"
    assert "R$ 180,00" in text_sent

    # 4. Inbound audio message downloads by media_id (not wamid), transcribes and replies
    audio_body = json.dumps(_sample_meta_audio_payload()).encode("utf-8")
    audio_sig = "sha256=" + hmac.new(app_secret.encode("utf-8"), audio_body, hashlib.sha256).hexdigest()
    resp_audio = client.post(
        "/webhook/meta",
        content=audio_body,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": audio_sig},
    )
    assert resp_audio.status_code == 200
    assert len(mock_gw.sent_messages) == 2

    # 5. Status update is ignored cleanly
    status_body = json.dumps(
        {
            "object": "whatsapp_business_account",
            "entry": [{"changes": [{"field": "messages", "value": {"statuses": [{"status": "read"}]}}]}],
        }
    ).encode("utf-8")
    status_sig = "sha256=" + hmac.new(app_secret.encode("utf-8"), status_body, hashlib.sha256).hexdigest()
    resp_status = client.post(
        "/webhook/meta",
        content=status_body,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": status_sig},
    )
    assert resp_status.status_code == 200
    assert resp_status.json()["status"] == "ignored"


def test_meta_webhook_rejects_invalid_hmac_signature(monkeypatch):
    monkeypatch.setattr(settings, "meta_app_secret", "super_secret_app_key")
    client = TestClient(main_module.app)

    resp = client.post(
        "/webhook/meta",
        json=_sample_meta_text_payload(),
        headers={"X-Hub-Signature-256": "sha256=invalidsig"},
    )
    assert resp.status_code == 401


def test_extract_meta_statuses_and_meta_debug_endpoint(monkeypatch):
    app_secret = "segredo_app_meta_debug"
    admin_token = "admin_debug_token_123"
    monkeypatch.setattr(settings, "meta_verify_token", "segredo_debug")
    monkeypatch.setattr(settings, "admin_debug_token", admin_token)
    monkeypatch.setattr(settings, "meta_app_secret", app_secret)
    monkeypatch.setattr(settings, "meta_waba_id", "")

    status_payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "metadata": {"phone_number_id": "1478067508726815"},
                            "statuses": [
                                {
                                    "id": "wamid.fail.1",
                                    "status": "failed",
                                    "recipient_id": "5511972334578",
                                    "errors": [{"code": 131030, "title": "Recipient phone number not in allowed list"}],
                                }
                            ],
                        },
                    }
                ]
            }
        ],
    }

    extracted = extract_meta_statuses(status_payload)
    assert len(extracted) == 1
    assert extracted[0]["status"] == "failed"
    assert extracted[0]["errors"][0]["code"] == 131030

    client = TestClient(main_module.app)
    resp_unauth = client.get("/admin/meta-debug")
    assert resp_unauth.status_code == 401

    resp_query = client.get("/admin/meta-debug", params={"secret": admin_token})
    assert resp_query.status_code == 401

    status_bytes = json.dumps(status_payload).encode("utf-8")
    status_sig = "sha256=" + hmac.new(app_secret.encode("utf-8"), status_bytes, hashlib.sha256).hexdigest()
    resp_webhook = client.post(
        "/webhook/meta",
        content=status_bytes,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": status_sig},
    )
    assert resp_webhook.status_code == 200

    resp_debug = client.get("/admin/meta-debug", headers={"X-Admin-Token": admin_token})
    assert resp_debug.status_code == 200
    data = resp_debug.json()
    assert any(ev.get("kind") == "meta_status" and ev.get("status") == "failed" for ev in data["recent_events"])


def test_parse_meta_webhook_ignores_unauthorized_waba(monkeypatch):
    monkeypatch.setattr(settings, "meta_waba_id", "999888777666555")
    assert parse_meta_webhook(_sample_meta_text_payload()) == []
    monkeypatch.setattr(settings, "meta_waba_id", "1476964065498133")
    assert len(parse_meta_webhook(_sample_meta_text_payload())) == 1
