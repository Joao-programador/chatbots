"""Adversarial security regression tests covering the top 10 findings in .planning/SECURITY_AUDIT.md.

These tests are expected to FAIL against the current unpatched codebase (proving each vulnerability)
and PASS once the corresponding tasks in .planning/SECURITY_FIXES.md are implemented.
"""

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
from app.bot.clinic_config import ClinicConfig, ClinicInfo, ServiceItem, load_clinic_config
from app.bot.guardrails import enforce_price_guardrail
from app.bot.orchestrator import ConversationOrchestrator
from app.bot.prompt_builder import build_system_prompt
from app.bot.rate_limiter import InMemoryRateLimiter
from app.bot.schemas import LeadFields
from app.config import Settings, settings
from app.db.models import Base, ConversationModel
from app.db.repository import ChatbotRepository
from app.llm.base import MockLLMProvider
from app.whatsapp.debouncer import MessageDebouncer
from app.whatsapp.evolution import MockWhatsAppGateway
from app.whatsapp.meta import MetaCloudGateway
from app.whatsapp.meta_parser import verify_meta_signature


def _sign_meta_body(raw_body: bytes, secret: str) -> str:
    """Compute a valid Meta X-Hub-Signature-256 header for test payloads."""
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _meta_text_payload(
    *,
    phone_number_id: str = "100000000000001",
    from_phone: str = "5511999990001",
    body: str = "Olá, quero informações",
    msg_id: str = "wamid.sec.test.1",
) -> dict:
    """Build a standard Meta WhatsApp Cloud API inbound text webhook payload."""
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "900000000000001",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"phone_number_id": phone_number_id},
                            "messages": [
                                {
                                    "from": from_phone,
                                    "id": msg_id,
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


def _setup_isolated_app(monkeypatch, llm_provider=None):
    """Create an isolated in-memory SQLite DB wired into FastAPI app and orchestrator."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    monkeypatch.setattr(main_module, "SessionLocal", TestingSession)
    monkeypatch.setattr(main_module, "engine", engine)

    orch = ConversationOrchestrator(
        clinic_config=load_clinic_config(),
        llm_provider=llm_provider or MockLLMProvider(),
        session_factory=TestingSession,
    )
    monkeypatch.setattr(main_module, "web_orchestrator", orch)
    monkeypatch.setattr(main_module, "_clinic_orchestrators", {"clinica_exemplo": orch})

    return TestClient(main_module.app), TestingSession, orch


def _setup_isolated_orchestrator(llm_provider=None, rate_limiter=None):
    """Create an isolated ConversationOrchestrator backed by in-memory SQLite."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    orch = ConversationOrchestrator(
        clinic_config=load_clinic_config(),
        llm_provider=llm_provider or MockLLMProvider(),
        session_factory=TestingSession,
        rate_limiter=rate_limiter,
    )
    return orch, TestingSession


def test_finding01_unauthenticated_dashboard_leads_and_admin_must_be_blocked(monkeypatch):
    """Finding #1: Dashboard, leads, CSV export, metrics, admin, and /docs must block unauthenticated access."""
    client, TestingSession, _ = _setup_isolated_app(monkeypatch)
    monkeypatch.setattr(settings, "environment", "production")

    db = TestingSession()
    try:
        repo = ChatbotRepository(db)
        conv = repo.get_or_create_conversation("5511988887777", "Clínica Sorriso & Estética", "5511988887777")
        repo.add_message(conv.id, "user", "Tenho dor intensa pós-procedimento")
        repo.upsert_lead(
            conv.id,
            "Clínica Sorriso & Estética",
            LeadFields(name="Paciente Confidencial", phone="5511988887777", phone_confirmed=True, desired_service="Botox"),
        )
        conv_id = conv.id
    finally:
        db.close()

    protected_gets = [
        "/",
        "/dashboard/conversations",
        f"/dashboard/conversations/{conv_id}",
        "/leads",
        "/leads/export.csv",
        "/metrics",
        "/docs",
    ]
    for path in protected_gets:
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code in {302, 303, 307, 401, 403, 404}, f"{path} returned {resp.status_code}"
        assert "Paciente Confidencial" not in resp.text
        assert "5511988887777" not in resp.text

    reactivate_resp = client.post(f"/dashboard/conversations/{conv_id}/reactivate", follow_redirects=False)
    assert reactivate_resp.status_code in {302, 303, 307, 401, 403, 404}

    admin_schema_resp = client.get("/admin/init-evolution-schema", follow_redirects=False)
    assert admin_schema_resp.status_code in {302, 303, 307, 401, 403, 404, 405}


def test_finding02_meta_webhook_must_fail_closed_without_app_secret(monkeypatch):
    """Finding #2: Meta webhook signature verification must fail closed when META_APP_SECRET is empty."""
    assert verify_meta_signature(b"{}", None, "") is False

    client, _, _ = _setup_isolated_app(monkeypatch)
    mock_gw = MockWhatsAppGateway()
    monkeypatch.setattr(main_module, "whatsapp_gateway", mock_gw)
    monkeypatch.setattr(main_module, "debouncer", MessageDebouncer(delay_seconds=0))
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "meta_app_secret", "")

    resp = client.post("/webhook/meta", json=_meta_text_payload())
    assert resp.status_code in {401, 403, 500, 503}
    assert len(mock_gw.sent_messages) == 0


def test_finding03_multi_tenant_isolation_chat_hijack_inactive_and_default_switch(monkeypatch):
    """Finding #3: /chat cannot touch real WhatsApp sessions, inactive clinics must not fallback, and default switches cannot collide."""
    client, TestingSession, _ = _setup_isolated_app(monkeypatch)
    secret = "meta_secret_isolation_test"
    monkeypatch.setattr(settings, "meta_app_secret", secret)
    monkeypatch.setattr(main_module, "debouncer", MessageDebouncer(delay_seconds=0))

    mock_gw = MockWhatsAppGateway()
    monkeypatch.setattr(main_module, "whatsapp_gateway", mock_gw)

    db = TestingSession()
    try:
        repo = ChatbotRepository(db)
        repo.sync_yaml_clinics_to_db("clinica_exemplo", default_phone_number_id="111000")
        repo.create_clinic(
            slug="clinica_b",
            config=ClinicConfig(
                clinic=ClinicInfo(
                    name="Clínica B Estética",
                    address="Av. Brasil, 200",
                    phone="5511911112222",
                    notification_phone="5511911113333",
                    business_hours="Seg a Sex 08h-18h",
                    tone_of_voice="Cordial",
                    cancellation_policy="24h",
                    payment_methods=["Pix"],
                ),
                services=[ServiceItem(name="Botox", description="Harmonização", price=None)],
                prohibited_topics=["Diagnósticos"],
            ),
            meta_phone_number_id="222000",
            is_active=False,
            is_default=False,
        )
        real_conv = repo.get_or_create_conversation("5511988887777", "Clínica Sorriso & Estética", "5511988887777")
        repo.add_message(real_conv.id, "user", "Mensagem real do paciente")
    finally:
        db.close()

    # (a) /chat must not write into an existing real patient's session_id
    client.post(
        "/chat",
        data={"message": "Mensagem forjada pelo simulador", "session_id": "5511988887777", "clinic_slug": "clinica_exemplo"},
    )
    db = TestingSession()
    try:
        real_after = db.query(ConversationModel).filter_by(session_id="5511988887777").first()
        assert len(real_after.messages) == 1
    finally:
        db.close()

    # (b) Inactive clinic phone_number_id must NOT fall back to default clinic
    inactive_body = json.dumps(
        _meta_text_payload(phone_number_id="222000", from_phone="5511999990002", msg_id="wamid.inactive.1")
    ).encode("utf-8")
    client.post(
        "/webhook/meta",
        content=inactive_body,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": _sign_meta_body(inactive_body, secret)},
    )
    assert len(mock_gw.sent_messages) == 0

    # (c) Switching default clinic must not cause session_id collision for the same phone across clinics
    db = TestingSession()
    try:
        repo = ChatbotRepository(db)
        repo.toggle_clinic_active("clinica_b")
        repo.set_default_clinic("clinica_b")
    finally:
        db.close()

    body_a = json.dumps(
        _meta_text_payload(phone_number_id="111000", from_phone="5511999990001", msg_id="wamid.iso.a")
    ).encode("utf-8")
    body_b = json.dumps(
        _meta_text_payload(phone_number_id="222000", from_phone="5511999990001", msg_id="wamid.iso.b")
    ).encode("utf-8")
    client.post(
        "/webhook/meta",
        content=body_a,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": _sign_meta_body(body_a, secret)},
    )
    client.post(
        "/webhook/meta",
        content=body_b,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": _sign_meta_body(body_b, secret)},
    )

    db = TestingSession()
    try:
        patient_convs = db.query(ConversationModel).filter_by(user_phone="5511999990001").all()
        assert len(patient_convs) == 2
    finally:
        db.close()


def test_finding04_lgpd_prompt_minimizes_phone_and_cleanup_endpoint_exists(monkeypatch):
    """Finding #4: System prompt must minimize raw phone PII and /admin/lgpd-cleanup endpoint must exist."""
    config = load_clinic_config()
    prompt = build_system_prompt(
        clinic_config=config,
        current_lead=LeadFields(name="Maria", phone="5511988887777"),
        is_first_message=True,
        user_phone="5511988887777",
    )
    assert "5511988887777" not in prompt

    client, _, _ = _setup_isolated_app(monkeypatch)
    resp = client.post("/admin/lgpd-cleanup")
    assert resp.status_code != 404


def test_finding05_patient_cannot_reactivate_and_urgency_beats_optout():
    """Finding #5: Patients (from_me=False) cannot reactivate paused chats and clinical urgency must beat opt-out."""
    orch, SessionFactory = _setup_isolated_orchestrator()

    orch.process_message("Quero falar com atendente", session_id="sec05_human", user_phone="5511999990005")
    orch.process_message("#reativar", session_id="sec05_human", user_phone="5511999990005", from_me=False)

    db = SessionFactory()
    try:
        conv = db.query(ConversationModel).filter_by(session_id="sec05_human").first()
        assert conv.status == "human"
    finally:
        db.close()

    orch.process_message("reiniciar", session_id="sec05_human", user_phone="5511999990005", from_me=False)
    db = SessionFactory()
    try:
        conv = db.query(ConversationModel).filter_by(session_id="sec05_human").first()
        assert conv.status == "human"
    finally:
        db.close()

    urgent_res = orch.process_message(
        "Socorro, estou com muita dor e não consigo parar o sangramento, começou a sair pus!",
        session_id="sec05_urgency",
        user_phone="5511999990006",
    )
    assert urgent_res.handoff is True
    assert urgent_res.handoff_reason == "health_urgency"
    assert urgent_res.intent == "handoff"


def test_finding06_evolution_webhook_rejects_default_query_secret_and_meta_mode(monkeypatch):
    """Finding #6: Remove hardcoded default webhook_secret, block Evolution webhook in Meta mode, and fail closed when empty."""
    assert Settings.model_fields["webhook_secret"].default != "segredo_para_validar_webhook"

    client, _, _ = _setup_isolated_app(monkeypatch)
    monkeypatch.setattr(main_module, "debouncer", MessageDebouncer(delay_seconds=0))

    monkeypatch.setattr(settings, "whatsapp_provider", "meta")
    monkeypatch.setattr(settings, "webhook_secret", "segredo_forte_123")
    resp_meta_mode = client.post(
        "/webhook/evolution?secret=segredo_forte_123",
        json={"event": "messages.upsert", "data": {}},
    )
    assert resp_meta_mode.status_code in {401, 403, 404, 410}

    monkeypatch.setattr(settings, "whatsapp_provider", "evolution")
    monkeypatch.setattr(settings, "webhook_secret", "")
    resp_empty_secret = client.post(
        "/webhook/evolution",
        json={"event": "messages.upsert", "data": {}},
    )
    assert resp_empty_secret.status_code in {401, 403, 503}


def test_finding07_audio_must_not_call_llm_when_paused_duplicate_or_rate_limited():
    """Finding #7: Audio pipeline must enforce status, idempotency, and rate limit before calling Gemini transcription."""

    class _SpyAudioLLM(MockLLMProvider):
        def __init__(self):
            super().__init__()
            self.transcribe_calls = 0

        def transcribe_audio(self, audio_bytes: bytes, mime_type: str = "audio/ogg") -> str:
            self.transcribe_calls += 1
            return "Olá, qual o horário?"

    spy_llm = _SpyAudioLLM()
    limiter = InMemoryRateLimiter(max_requests=1, window_seconds=60)
    orch, _ = _setup_isolated_orchestrator(llm_provider=spy_llm, rate_limiter=limiter)

    # 1. Paused conversation (human) must not trigger transcription
    orch.process_message("Quero atendente", session_id="aud_human", user_phone="5511900001111")
    orch.process_audio_message(b"OggS_fake_1", session_id="aud_human", user_phone="5511900001111", external_message_id="wamid.aud.1")
    assert spy_llm.transcribe_calls == 0

    # 2. Duplicate external_message_id must not trigger transcription again
    orch.process_audio_message(b"OggS_fake_2", session_id="aud_dup", user_phone="5511900002222", external_message_id="wamid.aud.dup")
    assert spy_llm.transcribe_calls == 1
    orch.process_audio_message(b"OggS_fake_2", session_id="aud_dup", user_phone="5511900002222", external_message_id="wamid.aud.dup")
    assert spy_llm.transcribe_calls == 1

    # 3. Rate-limited user must not trigger transcription
    orch.process_audio_message(b"OggS_fake_3", session_id="aud_rate", user_phone="5511900003333", external_message_id="wamid.aud.r1")
    assert spy_llm.transcribe_calls == 2
    orch.process_audio_message(b"OggS_fake_4", session_id="aud_rate", user_phone="5511900003333", external_message_id="wamid.aud.r2")
    assert spy_llm.transcribe_calls == 2


def test_finding08_price_guardrail_blocks_reais_spaced_currency_and_thousands():
    """Finding #8: Output price guardrail must block '450 reais', 'R $ 600,00', and 'R$ 180.000'."""
    cfg = load_clinic_config()

    res_reais = enforce_price_guardrail("O Botox custa cerca de 450 reais.", cfg)
    assert "450" not in res_reais

    res_spaced = enforce_price_guardrail("O Botox sai por R $ 600,00.", cfg)
    assert "600" not in res_spaced

    res_thousand = enforce_price_guardrail("O tratamento completo fica R$ 180.000.", cfg)
    assert "180.000" not in res_thousand


def test_finding09_meta_debug_ring_buffer_must_not_store_raw_pii_or_text(monkeypatch):
    """Finding #9: In-memory Meta debug buffer must mask phone numbers and never store raw clinical text."""
    client, _, _ = _setup_isolated_app(monkeypatch)
    secret = "meta_secret_debug_pii"
    monkeypatch.setattr(settings, "meta_app_secret", secret)
    monkeypatch.setattr(main_module, "whatsapp_gateway", MockWhatsAppGateway())
    monkeypatch.setattr(main_module, "debouncer", MessageDebouncer(delay_seconds=0))
    main_module._recent_meta_events.clear()

    raw_body = json.dumps(
        _meta_text_payload(
            from_phone="5511987654321",
            body="Estou com dor aguda e sangramento no siso",
            msg_id="wamid.pii.1",
        )
    ).encode("utf-8")
    resp = client.post(
        "/webhook/meta",
        content=raw_body,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": _sign_meta_body(raw_body, secret)},
    )
    assert resp.status_code == 200

    serialized_events = json.dumps(list(main_module._recent_meta_events), ensure_ascii=False)
    assert "5511987654321" not in serialized_events
    assert "dor aguda" not in serialized_events
    assert "sangramento" not in serialized_events


@pytest.mark.anyio
async def test_finding10_meta_gateway_blocks_media_id_traversal_and_untrusted_download_url():
    """Finding #10: MetaCloudGateway must validate media_id format and reject untrusted media download hosts."""
    called_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called_urls.append(str(request.url))
        if "graph.facebook.com/v21.0/123456789" in str(request.url):
            return httpx.Response(200, json={"url": "https://untrusted.example/steal"})
        return httpx.Response(200, content=b"evil")

    gw = MetaCloudGateway(
        access_token="perm_token_abc",
        phone_number_id="1478067508726815",
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(ValueError):
        await gw.fetch_media_bytes("../me?fields=id")
    assert called_urls == []

    with pytest.raises(ValueError):
        await gw.fetch_media_bytes("123456789")
    assert all("untrusted.example" not in url for url in called_urls)
