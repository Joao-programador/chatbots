"""Phase 10: Automated tests for operational dashboard, conversation queue, reactivation, and multi-clinic helpers."""

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.bot.clinic_config import list_available_clinics, load_clinic_by_slug
from app.bot.orchestrator import ConversationOrchestrator
from app.bot.schemas import LeadFields
from app.db.models import Base
from app.db.repository import ChatbotRepository
from app.llm.base import MockLLMProvider


def _isolated_client(monkeypatch):
    """Configure an isolated in-memory SQLite DB and MockLLMProvider for dashboard tests."""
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
        llm_provider=MockLLMProvider(),
        session_factory=TestingSession,
    )
    monkeypatch.setattr(main_module, "web_orchestrator", orch)
    monkeypatch.setitem(main_module._clinic_orchestrators, "clinica_exemplo", orch)

    return TestClient(main_module.app), TestingSession, orch


def test_list_and_load_clinic_by_slug_security():
    """Verify listing available clinics and blocking path traversal slugs."""
    clinics = list_available_clinics()
    assert len(clinics) >= 1
    assert any(c["slug"] == "clinica_exemplo" for c in clinics)

    cfg = load_clinic_by_slug("clinica_exemplo")
    assert cfg.clinic.name == "Clínica Sorriso & Estética"

    import pytest

    with pytest.raises(ValueError):
        load_clinic_by_slug("../secrets")

    with pytest.raises(FileNotFoundError):
        load_clinic_by_slug("clinica_inexistente")


def test_dashboard_overview_and_conversations_sandbox_filtering(monkeypatch):
    """Operational overview and queue exclude sandbox sessions by default and show them when toggled."""
    client, TestingSession, _ = _isolated_client(monkeypatch)

    db = TestingSession()
    try:
        repo = ChatbotRepository(db)
        real_conv = repo.get_or_create_conversation("5511988887777", "Clínica Sorriso & Estética", "5511988887777")
        repo.add_message(real_conv.id, "user", "Estou com muita dor no dente")
        repo.update_conversation_status(real_conv.id, status="human", handoff_reason="health_urgency")
        repo.upsert_lead(
            real_conv.id,
            "Clínica Sorriso & Estética",
            LeadFields(name="Ana Real", phone="5511988887777", phone_confirmed=True, desired_service="Limpeza"),
        )

        sandbox_conv = repo.get_or_create_conversation("web_user", "Clínica Sorriso & Estética", "5511999998888")
        repo.add_message(sandbox_conv.id, "user", "Teste de simulador")
        repo.upsert_lead(
            sandbox_conv.id,
            "Clínica Sorriso & Estética",
            LeadFields(name="Paciente Sandbox", desired_service="Botox"),
        )
    finally:
        db.close()

    # Default dashboard excludes sandbox
    overview_clean = client.get("/dashboard/overview?include_sandbox=false")
    assert overview_clean.status_code == 200
    assert "Apenas contatos reais" in overview_clean.text
    assert "SQLite (Local)" in overview_clean.text

    convs_clean = client.get("/dashboard/conversations?include_sandbox=false")
    assert convs_clean.status_code == 200
    assert "Ana Real" in convs_clean.text
    assert "Paciente Sandbox" not in convs_clean.text

    # Including sandbox displays sandbox conversation and tag
    convs_with_sandbox = client.get("/dashboard/conversations?include_sandbox=true")
    assert convs_with_sandbox.status_code == 200
    assert "Ana Real" in convs_with_sandbox.text
    assert "Paciente Sandbox" in convs_with_sandbox.text
    assert "Sandbox" in convs_with_sandbox.text

    # Leads filter excluding sandbox
    leads_clean = client.get("/leads?include_sandbox=false")
    assert leads_clean.status_code == 200
    assert "Ana Real" in leads_clean.text
    assert "Paciente Sandbox" not in leads_clean.text


def test_dashboard_detail_xss_escape_and_one_click_reactivation(monkeypatch):
    """Detail panel escapes HTML safely and 1-click reactivation returns status to bot."""
    client, TestingSession, orch = _isolated_client(monkeypatch)

    db = TestingSession()
    try:
        repo = ChatbotRepository(db)
        conv = repo.get_or_create_conversation("5511977771234", "Clínica Sorriso & Estética", "5511977771234")
        repo.add_message(conv.id, "user", '<script>alert("xss")</script> Quero atendente')
        repo.update_conversation_status(conv.id, status="human", handoff_reason="human_requested")
        conv_id = conv.id
    finally:
        db.close()

    orch.consecutive_unrecognized["5511977771234"] = 2

    detail_resp = client.get(f"/dashboard/conversations/{conv_id}")
    assert detail_resp.status_code == 200
    assert '<script>alert("xss")</script>' not in detail_resp.text
    assert "&lt;script&gt;alert" in detail_resp.text
    assert "Reativar Bot Agora" in detail_resp.text

    reactivate_resp = client.post(f"/dashboard/conversations/{conv_id}/reactivate")
    assert reactivate_resp.status_code == 200
    assert reactivate_resp.headers.get("HX-Trigger") == "refreshDashboard"
    assert "Bot reativado para este contato" in reactivate_resp.text
    assert orch.consecutive_unrecognized["5511977771234"] == 0

    db = TestingSession()
    try:
        updated = ChatbotRepository(db).get_conversation_detail(conv_id)
        assert updated["conversation"].status == "bot"
        assert updated["conversation"].handoff_reason is None
    finally:
        db.close()

    reset_resp = client.post(f"/dashboard/conversations/{conv_id}/reset-context")
    assert reset_resp.status_code == 200
    assert "Memória da IA zerada" in reset_resp.text
    assert "Zerar Memória da IA" in reset_resp.text

    db = TestingSession()
    try:
        repo = ChatbotRepository(db)
        detail_after_reset = repo.get_conversation_detail(conv_id)
        assert detail_after_reset["conversation"].context_reset_msg_id > 0
        assert len(detail_after_reset["messages"]) == 1
        assert repo.get_recent_messages(conv_id, after_message_id=detail_after_reset["conversation"].context_reset_msg_id) == []
    finally:
        db.close()


def test_dashboard_clinic_inspector_and_chat_xss_protection(monkeypatch):
    """Clinic inspector loads YAML info safely and simulator escapes HTML input."""
    client, _, _ = _isolated_client(monkeypatch)

    res_clinic = client.get("/dashboard/clinic-info?clinic_slug=clinica_exemplo")
    assert res_clinic.status_code == 200
    assert "Clínica Sorriso &amp; Estética" in res_clinic.text or "Clínica Sorriso & Estética" in res_clinic.text
    assert "Limpeza Dental" in res_clinic.text

    res_bad = client.get("/dashboard/clinic-info?clinic_slug=../etc/passwd")
    assert res_bad.status_code == 404

    res_chat = client.post(
        "/chat",
        data={"message": "<img src=x onerror=alert(1)>", "session_id": "web_xss", "clinic_slug": "clinica_exemplo"},
    )
    assert res_chat.status_code == 200
    assert "<img src=x onerror=alert(1)>" not in res_chat.text
    assert "&lt;img src=x onerror=alert(1)&gt;" in res_chat.text
