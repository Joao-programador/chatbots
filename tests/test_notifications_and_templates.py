"""Automated tests for Phase 14: active reception notifications, Meta templates, and 131047 fallback."""

import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.bot.clinic_config import (
    ClinicConfig,
    ClinicInfo,
    ServiceItem,
    parse_notification_phones,
    validate_notification_phones,
)
from app.bot.orchestrator import ConversationOrchestrator
from app.bot.schemas import LeadFields
from app.config import settings
from app.db.database import init_db
from app.db.models import NotificationLogModel
from app.db.repository import ChatbotRepository
from app.llm.base import MockLLMProvider
from app.whatsapp.debouncer import MessageDebouncer
from app.whatsapp.evolution import MockWhatsAppGateway
from app.whatsapp.meta import MetaCloudGateway
from tests.conftest import build_isolated_auth_app


def _sign_meta(raw_body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


def _meta_inbound_text(*, phone_number_id: str, from_phone: str, body: str, msg_id: str) -> dict:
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


def _meta_status_webhook(*, phone_number_id: str, msg_id: str, status: str, recipient_id: str, errors: list | None = None) -> dict:
    status_obj: dict = {
        "id": msg_id,
        "status": status,
        "recipient_id": recipient_id,
        "timestamp": "1765800000",
    }
    if errors:
        status_obj["errors"] = errors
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
                            "statuses": [status_obj],
                        },
                    }
                ],
            }
        ],
    }


@pytest.mark.anyio
async def test_meta_gateway_send_template_message_payload_and_131030_fallback():
    """MetaCloudGateway.send_template_message sanitizes parameters and supports BR 9th-digit 131030 fallback."""
    sent_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sent_payloads.append(body)
        if body["to"] == "551199991111":
            return httpx.Response(
                400,
                json={"error": {"message": "Recipient not in allowed list", "code": 131030}},
            )
        return httpx.Response(200, json={"messages": [{"id": "wamid.tpl.br.ok"}]})

    gw = MetaCloudGateway(
        access_token="perm_token",
        phone_number_id="100000000000001",
        transport=httpx.MockTransport(handler),
    )

    result = await gw.send_template_message(
        to_phone="551199991111",
        template_name="alerta_transbordo_clinica",
        language_code="pt_BR",
        body_params=[
            "Clínica   Sorriso",
            "",
            "5511988887777",
            "Urgência ou dor",
            "Estou com\nmuita\tdor     aqui",
        ],
    )

    assert result.success is True
    assert result.message_id == "wamid.tpl.br.ok"
    assert len(sent_payloads) == 2
    assert sent_payloads[0]["to"] == "551199991111"
    assert sent_payloads[1]["to"] == "5511999991111"
    tpl = sent_payloads[1]["template"]
    assert tpl["name"] == "alerta_transbordo_clinica"
    assert tpl["language"] == {"code": "pt_BR"}
    params = [p["text"] for p in tpl["components"][0]["parameters"]]
    assert params == [
        "Clínica Sorriso",
        "Não informado",
        "5511988887777",
        "Urgência ou dor",
        "Estou com muita dor aqui",
    ]


def test_multiple_reception_phones_parsing_validation_and_clinic_crud(monkeypatch):
    """Multiple reception phones and notification/template toggles persist cleanly via Clinic CRUD UI."""
    assert parse_notification_phones("5511999991111; (11) 98888-2222\n5511999991111") == [
        "5511999991111",
        "11988882222",
    ]
    assert validate_notification_phones("+55 (11) 99999-1111, 5511988882222") == "5511999991111, 5511988882222"
    with pytest.raises(ValueError):
        validate_notification_phones("123")

    client, TestingSession, _ = build_isolated_auth_app(monkeypatch)
    resp = client.post(
        "/dashboard/clinics",
        data={
            "name": "Clínica Multi Alerta",
            "slug": "clinica_multi_alerta",
            "phone": "5511999990000",
            "notification_phone": "5511999991111, 5511988882222",
            "address": "Av. Brasil, 500",
            "business_hours": "Seg a Sex 08h-18h",
            "tone_of_voice": "Cordial",
            "cancellation_policy": "24h",
            "payment_methods_text": "Pix",
            "prohibited_topics_text": "Diagnósticos",
            "meta_phone_number_id": "555666777",
            "notification_form_submitted": "1",
            "notify_on_handoff": "true",
            "allow_simulator_notifications": "true",
            "notification_use_template_always": "true",
            "handoff_template_name": "custom_handoff_tpl",
            "lead_template_name": "custom_lead_tpl",
            "template_language": "pt_BR",
            "is_active": "true",
            "service_name": ["Limpeza"],
            "service_price_mode": ["fixed"],
            "service_price": ["200.00"],
            "service_description": ["Limpeza completa."],
        },
    )
    assert resp.status_code == 200
    assert "Alerta Transbordo: ON" in resp.text
    assert "Alerta Lead: OFF" in resp.text
    assert "Simulador Dispara Real: ON" in resp.text
    assert "Sempre Template" in resp.text

    db = TestingSession()
    try:
        saved = ChatbotRepository(db).get_clinic_by_slug("clinica_multi_alerta")
        assert saved is not None
        assert saved.notification_phone == "5511999991111, 5511988882222"
        assert saved.notify_on_handoff is True
        assert saved.notify_on_qualified_lead is False
        assert saved.allow_simulator_notifications is True
        assert saved.notification_use_template_always is True
        assert saved.handoff_template_name == "custom_handoff_tpl"
        assert saved.lead_template_name == "custom_lead_tpl"
    finally:
        db.close()


def test_webhook_handoff_sends_active_alerts_and_handles_sync_131047_fallback(monkeypatch):
    """Handoff via /webhook/meta notifies multiple reception phones and falls back to template on sync 131047."""
    client, TestingSession, _ = build_isolated_auth_app(monkeypatch)
    secret = "meta_secret_phase14_sync"
    monkeypatch.setattr(settings, "meta_app_secret", secret)
    monkeypatch.setattr(main_module, "debouncer", MessageDebouncer(delay_seconds=0))
    main_module._recent_meta_events.clear()

    dispatched: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        dispatched.append(body)
        if body["type"] == "text" and body["to"] == "5511999991111":
            return httpx.Response(
                400,
                json={"error": {"message": "Re-engagement message", "code": 131047}},
            )
        return httpx.Response(200, json={"messages": [{"id": f"wamid.out.{len(dispatched)}"}]})

    meta_gw = MetaCloudGateway(
        access_token="perm_token_123",
        phone_number_id="111000",
        transport=httpx.MockTransport(handler),
    )
    monkeypatch.setattr(main_module, "whatsapp_gateway", meta_gw)

    db = TestingSession()
    try:
        repo = ChatbotRepository(db)
        repo.create_clinic(
            slug="clinica_alerta",
            config=ClinicConfig(
                clinic=ClinicInfo(
                    name="Clínica Alerta",
                    address="Rua A, 10",
                    phone="5511900000000",
                    notification_phone="5511999991111, 5511988882222",
                    business_hours="08h-18h",
                    tone_of_voice="Cordial",
                    cancellation_policy="24h",
                    payment_methods=["Pix"],
                ),
                services=[ServiceItem(name="Consulta", description="Avaliação", price=150.0)],
                prohibited_topics=["Diagnóstico"],
            ),
            meta_phone_number_id="111000",
            is_active=True,
            is_default=True,
        )
    finally:
        db.close()

    raw_body = json.dumps(
        _meta_inbound_text(
            phone_number_id="111000",
            from_phone="5511977770001",
            body="Estou com dor aguda e sangramento no siso!",
            msg_id="wamid.in.handoff.1",
        )
    ).encode("utf-8")
    resp = client.post(
        "/webhook/meta",
        content=raw_body,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": _sign_meta(raw_body, secret)},
    )
    assert resp.status_code == 200

    # 1 patient reply + 1 failed text (131047) for phone 1 + 1 template fallback for phone 1 + 1 text for phone 2
    assert len(dispatched) == 4
    assert dispatched[0]["to"] == "5511977770001"
    assert dispatched[0]["type"] == "text"
    assert dispatched[1]["to"] == "5511999991111"
    assert dispatched[1]["type"] == "text"
    assert dispatched[2]["to"] == "5511999991111"
    assert dispatched[2]["type"] == "template"
    assert dispatched[2]["template"]["name"] == "alerta_transbordo_clinica"
    assert len(dispatched[2]["template"]["components"][0]["parameters"]) == 5
    assert dispatched[3]["to"] == "5511988882222"
    assert dispatched[3]["type"] == "text"

    # Verify DB notification logs and LGPD masking in _recent_meta_events
    db = TestingSession()
    try:
        logs = db.query(NotificationLogModel).order_by(NotificationLogModel.id.asc()).all()
        assert len(logs) == 3
        assert logs[0].status == "retried_template"
        assert logs[0].error_code == 131047
        assert logs[1].delivery_mode == "template"
        assert logs[1].status == "sent"
        assert logs[1].fallback_from_log_id == logs[0].id
        assert logs[2].delivery_mode == "text"
        assert logs[2].status == "sent"
    finally:
        db.close()

    serialized_debug = json.dumps(list(main_module._recent_meta_events), ensure_ascii=False)
    assert "5511977770001" not in serialized_debug
    assert "5511999991111" not in serialized_debug
    assert "sangramento" not in serialized_debug


def test_async_webhook_131047_status_triggers_single_template_fallback_and_updates_delivery(monkeypatch):
    """Async statuses[] failure with code=131047 triggers single template resend; delivered/read update log status."""
    canned = json.dumps(
        {
            "reply": "Perfeito Maria, anotei seu interesse em Limpeza!",
            "intent": "lead_qualification",
            "lead_fields": {
                "name": "Maria Clara",
                "phone": "5511977770002",
                "phone_confirmed": True,
                "desired_service": "Limpeza Dental",
            },
            "handoff": False,
            "handoff_reason": None,
        }
    )
    client, TestingSession, _ = build_isolated_auth_app(monkeypatch)
    orch = ConversationOrchestrator(llm_provider=MockLLMProvider(canned_response=canned), session_factory=TestingSession)
    monkeypatch.setattr(main_module, "web_orchestrator", orch)
    monkeypatch.setitem(main_module._clinic_orchestrators, "clinica_async", orch)
    monkeypatch.setattr(main_module, "debouncer", MessageDebouncer(delay_seconds=0))

    secret = "meta_secret_phase14_async"
    monkeypatch.setattr(settings, "meta_app_secret", secret)

    dispatched: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        dispatched.append(body)
        return httpx.Response(200, json={"messages": [{"id": f"wamid.async.{len(dispatched)}"}]})

    meta_gw = MetaCloudGateway(
        access_token="perm_token_123",
        phone_number_id="111000",
        transport=httpx.MockTransport(handler),
    )
    monkeypatch.setattr(main_module, "whatsapp_gateway", meta_gw)

    db = TestingSession()
    try:
        repo = ChatbotRepository(db)
        repo.create_clinic(
            slug="clinica_async",
            config=ClinicConfig(
                clinic=ClinicInfo(
                    name="Clínica Async",
                    address="Rua B, 20",
                    phone="5511900000001",
                    notification_phone="5511966661111",
                    business_hours="08h-18h",
                    tone_of_voice="Cordial",
                    cancellation_policy="24h",
                    payment_methods=["Pix"],
                ),
                services=[ServiceItem(name="Limpeza Dental", description="Profilaxia", price=180.0)],
                prohibited_topics=["Diagnóstico"],
            ),
            meta_phone_number_id="222000",
            is_active=True,
            is_default=True,
        )
    finally:
        db.close()

    # 1. Patient qualifies lead -> text alert sent initially with HTTP 200 (wamid.async.2)
    in_body = json.dumps(
        _meta_inbound_text(
            phone_number_id="222000",
            from_phone="5511977770002",
            body="Sim, meu nome é Maria Clara e quero Limpeza Dental, meu zap é esse mesmo",
            msg_id="wamid.in.lead.1",
        )
    ).encode("utf-8")
    resp_in = client.post(
        "/webhook/meta",
        content=in_body,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": _sign_meta(in_body, secret)},
    )
    assert resp_in.status_code == 200
    assert len(dispatched) == 2
    assert dispatched[1]["type"] == "text"

    # 2. Async Meta webhook reports 131047 failure for wamid.async.2
    fail_body = json.dumps(
        _meta_status_webhook(
            phone_number_id="222000",
            msg_id="wamid.async.2",
            status="failed",
            recipient_id="5511966661111",
            errors=[{"code": 131047, "title": "Re-engagement message"}],
        )
    ).encode("utf-8")
    resp_fail = client.post(
        "/webhook/meta",
        content=fail_body,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": _sign_meta(fail_body, secret)},
    )
    assert resp_fail.status_code == 200
    assert len(dispatched) == 3
    assert dispatched[2]["type"] == "template"
    assert dispatched[2]["template"]["name"] == "alerta_novo_lead_clinica"
    assert dispatched[2]["template"]["components"][0]["parameters"][1]["text"] == "Maria Clara"

    # 3. Replay of same 131047 webhook must NOT resend duplicate template
    resp_replay = client.post(
        "/webhook/meta",
        content=fail_body,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": _sign_meta(fail_body, secret)},
    )
    assert resp_replay.status_code == 200
    assert len(dispatched) == 3

    # 4. Delivery status update for template wamid.async.3 marks log as delivered
    delivered_body = json.dumps(
        _meta_status_webhook(
            phone_number_id="222000",
            msg_id="wamid.async.3",
            status="delivered",
            recipient_id="5511966661111",
        )
    ).encode("utf-8")
    resp_deliv = client.post(
        "/webhook/meta",
        content=delivered_body,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": _sign_meta(delivered_body, secret)},
    )
    assert resp_deliv.status_code == 200

    db = TestingSession()
    try:
        logs = db.query(NotificationLogModel).order_by(NotificationLogModel.id.asc()).all()
        assert len(logs) == 2
        assert logs[0].status == "retried_template"
        assert logs[0].error_code == 131047
        assert logs[1].delivery_mode == "template"
        assert logs[1].status == "delivered"
        assert logs[1].fallback_from_log_id == logs[0].id
    finally:
        db.close()


def test_clinic_toggles_always_template_and_fail_safe_patient_flow(monkeypatch):
    """Per-clinic toggles disable/enable alerts, always-template skips text, and errors never block patient reply."""
    client, TestingSession, _ = build_isolated_auth_app(monkeypatch)
    secret = "meta_secret_phase14_failsafe"
    monkeypatch.setattr(settings, "meta_app_secret", secret)
    monkeypatch.setattr(main_module, "debouncer", MessageDebouncer(delay_seconds=0))

    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls.append(body)
        if body["to"] == "5511955551111":
            return httpx.Response(400, json={"error": {"message": "Blocked", "code": 131026}})
        return httpx.Response(200, json={"messages": [{"id": f"wamid.fs.{len(calls)}"}]})

    meta_gw = MetaCloudGateway(
        access_token="perm_token_123",
        phone_number_id="333000",
        transport=httpx.MockTransport(handler),
    )
    monkeypatch.setattr(main_module, "whatsapp_gateway", meta_gw)

    db = TestingSession()
    try:
        repo = ChatbotRepository(db)
        repo.create_clinic(
            slug="clinica_tpl_always",
            config=ClinicConfig(
                clinic=ClinicInfo(
                    name="Clínica Sempre Template",
                    address="Rua C, 30",
                    phone="5511900000002",
                    notification_phone="5511955551111, 5511955552222",
                    business_hours="08h-18h",
                    tone_of_voice="Cordial",
                    cancellation_policy="24h",
                    payment_methods=["Pix"],
                    notify_on_handoff=True,
                    notify_on_qualified_lead=False,
                    notification_use_template_always=True,
                    handoff_template_name="tpl_urgencia_custom",
                ),
                services=[ServiceItem(name="Consulta", description="Avaliação", price=150.0)],
                prohibited_topics=["Diagnóstico"],
            ),
            meta_phone_number_id="333000",
            is_active=True,
            is_default=True,
        )
    finally:
        db.close()

    # Patient triggers handoff -> phone 1 fails (400), phone 2 still succeeds, patient reply succeeds
    raw_body = json.dumps(
        _meta_inbound_text(
            phone_number_id="333000",
            from_phone="5511977770003",
            body="Quero falar com uma atendente humana",
            msg_id="wamid.in.fs.1",
        )
    ).encode("utf-8")
    resp = client.post(
        "/webhook/meta",
        content=raw_body,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": _sign_meta(raw_body, secret)},
    )
    assert resp.status_code == 200
    assert len(calls) == 3
    assert calls[0]["to"] == "5511977770003"
    assert calls[1]["type"] == "template"
    assert calls[1]["template"]["name"] == "tpl_urgencia_custom"
    assert calls[2]["type"] == "template"
    assert calls[2]["to"] == "5511955552222"

    # Toggle notify_on_handoff=False -> patient reply sent, NO notification dispatched
    db = TestingSession()
    try:
        rec = ChatbotRepository(db).get_clinic_by_slug("clinica_tpl_always")
        rec.notify_on_handoff = False
        db.commit()
    finally:
        db.close()

    raw_body_2 = json.dumps(
        _meta_inbound_text(
            phone_number_id="333000",
            from_phone="5511977770004",
            body="Quero falar com a recepção",
            msg_id="wamid.in.fs.2",
        )
    ).encode("utf-8")
    resp_2 = client.post(
        "/webhook/meta",
        content=raw_body_2,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": _sign_meta(raw_body_2, secret)},
    )
    assert resp_2.status_code == 200
    assert len(calls) == 4  # Only patient reply added


def test_simulator_double_lock_and_feedback_ui(monkeypatch):
    """Simulator /chat only dispatches real notifications when BOTH clinic flag and form checkbox are enabled."""
    client, TestingSession, _ = build_isolated_auth_app(monkeypatch)
    mock_gw = MockWhatsAppGateway(simulate_131047_on_text=True)
    monkeypatch.setattr(main_module, "whatsapp_gateway", mock_gw)

    db = TestingSession()
    try:
        ChatbotRepository(db).sync_yaml_clinics_to_db("clinica_exemplo")
    finally:
        db.close()

    # 1. Clinic flag False + form checkbox False -> no dispatch
    r1 = client.post(
        "/chat",
        data={
            "message": "Quero falar com atendente",
            "session_id": "sim_lock_1",
            "clinic_slug": "clinica_exemplo",
        },
    )
    assert r1.status_code == 200
    assert len(mock_gw.sent_messages) == 0
    assert len(mock_gw.sent_templates) == 0
    assert "Modo Sandbox" in r1.text

    # 2. Clinic flag False + form checkbox True -> blocked explicitly
    r2 = client.post(
        "/chat",
        data={
            "message": "Quero falar com atendente",
            "session_id": "sim_lock_2",
            "clinic_slug": "clinica_exemplo",
            "send_real_notifications": "true",
        },
    )
    assert r2.status_code == 200
    assert len(mock_gw.sent_templates) == 0
    assert "Alerta real bloqueado" in r2.text

    # 3. Enable clinic allow_simulator_notifications=True, checkbox False -> still suppressed
    db = TestingSession()
    try:
        rec = ChatbotRepository(db).get_clinic_by_slug("clinica_exemplo")
        rec.allow_simulator_notifications = True
        db.commit()
    finally:
        db.close()

    r3 = client.post(
        "/chat",
        data={
            "message": "Quero falar com atendente",
            "session_id": "sim_lock_3",
            "clinic_slug": "clinica_exemplo",
        },
    )
    assert r3.status_code == 200
    assert len(mock_gw.sent_templates) == 0
    assert "Disparar alerta real" in r3.text

    # 4. Both clinic flag True and checkbox True -> dispatches (and simulates 131047 -> template fallback)
    r4 = client.post(
        "/chat",
        data={
            "message": "Quero falar com atendente",
            "session_id": "sim_lock_4",
            "clinic_slug": "clinica_exemplo",
            "send_real_notifications": "true",
        },
    )
    assert r4.status_code == 200
    assert len(mock_gw.sent_templates) == 1
    assert mock_gw.sent_templates[0]["template_name"] == "alerta_transbordo_clinica"
    assert "Alerta real enviado" in r4.text
    assert "via Template Meta por janela 24h" in r4.text


def test_multi_tenant_isolation_lgpd_purge_migration_and_guide_templates(monkeypatch):
    """Notification logs obey TenantScope, sandbox filter, LGPD purge, legacy migration, and guide docs."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE clinics (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    slug VARCHAR(80) NOT NULL UNIQUE,
                    name VARCHAR(150) NOT NULL,
                    address VARCHAR(300) NOT NULL,
                    phone VARCHAR(50) NOT NULL,
                    notification_phone VARCHAR(50) NOT NULL,
                    business_hours VARCHAR(250) NOT NULL,
                    tone_of_voice VARCHAR(300) NOT NULL,
                    cancellation_policy VARCHAR(300) NOT NULL,
                    payment_methods JSON NOT NULL,
                    services JSON NOT NULL,
                    prohibited_topics JSON NOT NULL,
                    meta_phone_number_id VARCHAR(100),
                    is_active BOOLEAN NOT NULL DEFAULT 1,
                    is_default BOOLEAN NOT NULL DEFAULT 0,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL
                )
                """
            )
        )
    init_db(engine_override=engine)
    inspector = inspect(engine)
    assert "notification_logs" in inspector.get_table_names()
    clinic_cols = {c["name"] for c in inspector.get_columns("clinics")}
    assert {
        "notify_on_handoff",
        "notify_on_qualified_lead",
        "allow_simulator_notifications",
        "notification_use_template_always",
        "handoff_template_name",
        "lead_template_name",
        "template_language",
    }.issubset(clinic_cols)

    # Now test multi-tenant dashboard isolation & LGPD cleanup
    admin_client, TestingSession, _ = build_isolated_auth_app(monkeypatch, role="agency_admin")
    db = TestingSession()
    try:
        repo = ChatbotRepository(db)
        repo.sync_yaml_clinics_to_db("clinica_exemplo")
        clinic_a = repo.get_clinic_by_slug("clinica_exemplo")
        clinic_b = repo.create_clinic(
            slug="clinica_b_notif",
            config=ClinicConfig(
                clinic=ClinicInfo(
                    name="Clínica B Privada",
                    address="Av. B, 2",
                    phone="5511900000002",
                    notification_phone="5511922223333",
                    business_hours="08h-18h",
                    tone_of_voice="Cordial",
                    cancellation_policy="24h",
                    payment_methods=["Pix"],
                ),
                services=[ServiceItem(name="Botox", description="Estética", price=None)],
                prohibited_topics=["Diagnóstico"],
            ),
            meta_phone_number_id="999000",
        )
        conv_a = repo.get_or_create_conversation(
            "clinica_exemplo:5511911110001",
            clinic_a.name,
            "5511911110001",
            clinic_id=clinic_a.id,
        )
        lead_a = repo.upsert_lead(
            conv_a.id,
            clinic_a.name,
            LeadFields(
                name="Ana Clínica A",
                phone="5511911110001",
                phone_confirmed=True,
                desired_service="Limpeza",
            ),
            clinic_id=clinic_a.id,
        )
        lead_a.is_complete = True
        lead_a.team_notified = True
        db.commit()
        db.refresh(lead_a)

        repo.create_notification_log(
            clinic_name=clinic_a.name,
            clinic_id=clinic_a.id,
            lead_id=lead_a.id,
            event_type="qualified_lead",
            trigger_source="whatsapp",
            recipient_phone="5511999991111",
            delivery_mode="text",
            status="delivered",
            meta_message_id="wamid.tenant.a",
        )
        repo.create_notification_log(
            clinic_name=clinic_a.name,
            clinic_id=clinic_a.id,
            event_type="handoff",
            trigger_source="simulator",
            recipient_phone="5511999991111",
            delivery_mode="text",
            status="sent",
            meta_message_id="wamid.tenant.a.sim",
        )
        old_b_log = repo.create_notification_log(
            clinic_name=clinic_b.name,
            clinic_id=clinic_b.id,
            event_type="handoff",
            trigger_source="whatsapp",
            recipient_phone="5511922223333",
            delivery_mode="template",
            template_name="alerta_transbordo_clinica",
            status="sent",
            meta_message_id="wamid.tenant.b",
        )
        old_b_log.created_at = datetime.now(timezone.utc) - timedelta(days=120)
        db.commit()
        clinic_a_id = clinic_a.id
    finally:
        db.close()

    # Admin guide includes copy-paste Meta templates
    guide_resp = admin_client.get("/dashboard/guide")
    assert guide_resp.status_code == 200
    assert "alerta_transbordo_clinica" in guide_resp.text
    assert "alerta_novo_lead_clinica" in guide_resp.text

    # Operator scoped to Clinic A cannot see Clinic B notification logs, and sandbox filter works
    op_client = TestClient(main_module.app)
    db = TestingSession()
    try:
        from tests.conftest import login_as_test_user

        login_as_test_user(op_client, db, username="op_a_notif", role="clinic_operator", clinic_id=clinic_a_id)
    finally:
        db.close()

    ov_real = op_client.get("/dashboard/overview?include_sandbox=false")
    assert ov_real.status_code == 200
    assert "Clínica Sorriso" in ov_real.text
    assert "Clínica B Privada" not in ov_real.text
    assert "Simulador" not in ov_real.text

    ov_sandbox = op_client.get("/dashboard/overview?include_sandbox=true")
    assert ov_sandbox.status_code == 200
    assert "Simulador" in ov_sandbox.text
    assert "Clínica B Privada" not in ov_sandbox.text

    leads_resp = op_client.get("/leads?include_sandbox=false")
    assert leads_resp.status_code == 200
    assert "Entregue" in leads_resp.text

    # LGPD cleanup purges old notification logs (> 90 days)
    db = TestingSession()
    try:
        deleted_convs = ChatbotRepository(db).delete_data_older_than(90)
        assert deleted_convs == 0
        remaining = db.query(NotificationLogModel).all()
        assert all(row.meta_message_id != "wamid.tenant.b" for row in remaining)
        assert len(remaining) == 2
    finally:
        db.close()
