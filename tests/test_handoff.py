"""Automated tests for Phase 4: Human Handoff triggers, staff auto-pause (fromMe), and reactivation."""

import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.bot.clinic_config import load_clinic_config
from app.bot.orchestrator import ConversationOrchestrator
from app.db.database import Base
from app.db.models import ConversationModel
from app.llm.base import MockLLMProvider


@pytest.fixture
def handoff_setup():
    """Create an orchestrator with an isolated in-memory database for handoff tests."""
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    config = load_clinic_config()

    def get_orchestrator(canned_dict: dict | None = None):
        mock_llm = MockLLMProvider(canned_response=json.dumps(canned_dict) if canned_dict else None)
        orch = ConversationOrchestrator(
            clinic_config=config,
            llm_provider=mock_llm,
            session_factory=TestingSession,
        )
        return orch, TestingSession

    return get_orchestrator


def test_trigger_human_requested(handoff_setup):
    """Trigger 1: Explicit request for a human agent ('human_requested')."""
    orchestrator, SessionFactory = handoff_setup()

    res = orchestrator.process_message(
        user_text="Por favor, quero falar com uma atendente humana.",
        session_id="handoff_human",
        user_phone="5511999990001",
    )

    assert res.handoff is True
    assert res.handoff_reason == "human_requested"
    assert res.intent == "handoff"
    assert "recepção" in res.reply or "atendentes" in res.reply

    db = SessionFactory()
    conv = db.query(ConversationModel).filter_by(session_id="handoff_human").first()
    assert conv.status == "human"
    assert conv.handoff_reason == "human_requested"
    db.close()


def test_trigger_health_urgency(handoff_setup):
    """Trigger 2: Severe pain, bleeding, or medical emergency ('health_urgency')."""
    orchestrator, SessionFactory = handoff_setup()

    res = orchestrator.process_message(
        user_text="Socorro, fiz uma extração ontem e está sangrando muito e com dor insuportável!",
        session_id="handoff_urgency",
        user_phone="5511999990002",
    )

    assert res.handoff is True
    assert res.handoff_reason == "health_urgency"
    assert "pronto-atendimento" in res.reply

    db = SessionFactory()
    conv = db.query(ConversationModel).filter_by(session_id="handoff_urgency").first()
    assert conv.status == "human"
    assert conv.handoff_reason == "health_urgency"
    db.close()


def test_trigger_complaint(handoff_setup):
    """Trigger 3: Customer complaint or dissatisfaction ('complaint')."""
    orchestrator, SessionFactory = handoff_setup()

    res = orchestrator.process_message(
        user_text="Que absurdo! Estou muito insatisfeito, quero fazer uma reclamação sobre o atraso.",
        session_id="handoff_complaint",
        user_phone="5511999990003",
    )

    assert res.handoff is True
    assert res.handoff_reason == "complaint"
    assert "desculpas" in res.reply.lower()

    db = SessionFactory()
    conv = db.query(ConversationModel).filter_by(session_id="handoff_complaint").first()
    assert conv.status == "human"
    assert conv.handoff_reason == "complaint"
    db.close()


def test_trigger_price_negotiation(handoff_setup):
    """Trigger 4: Customer bargaining or asking for discount ('price_negotiation')."""
    orchestrator, SessionFactory = handoff_setup()

    res = orchestrator.process_message(
        user_text="Achei caro esse valor, vocês fazem um desconto à vista no Pix?",
        session_id="handoff_discount",
        user_phone="5511999990004",
    )

    assert res.handoff is True
    assert res.handoff_reason == "price_negotiation"
    assert "condição especial" in res.reply or "equipe comercial" in res.reply

    db = SessionFactory()
    conv = db.query(ConversationModel).filter_by(session_id="handoff_discount").first()
    assert conv.status == "human"
    assert conv.handoff_reason == "price_negotiation"
    db.close()


def test_trigger_out_of_scope_via_llm(handoff_setup):
    """Trigger 5: LLM detects an out-of-scope topic ('out_of_scope') and triggers handoff."""
    canned_out_of_scope = {
        "reply": "Não tenho informações sobre parcerias de fornecedores. Vou transferir para a administração.",
        "intent": "handoff",
        "lead_fields": {"name": None, "phone": None, "phone_confirmed": False, "desired_service": None},
        "handoff": True,
        "handoff_reason": "out_of_scope",
    }
    orchestrator, SessionFactory = handoff_setup(canned_out_of_scope)

    res = orchestrator.process_message(
        user_text="Olá, sou representante comercial e gostaria de vender insumos odontológicos para a clínica.",
        session_id="handoff_scope",
        user_phone="5511999990005",
    )

    assert res.handoff is True
    assert res.handoff_reason == "out_of_scope"

    db = SessionFactory()
    conv = db.query(ConversationModel).filter_by(session_id="handoff_scope").first()
    assert conv.status == "human"
    assert conv.handoff_reason == "out_of_scope"
    db.close()


def test_auto_pause_on_staff_from_me_message(handoff_setup):
    """Trigger 6: Clinic staff replies directly from clinic WhatsApp (from_me=True), auto-pausing bot."""
    orchestrator, SessionFactory = handoff_setup()

    # Staff member sends message directly to patient
    staff_res = orchestrator.process_message(
        user_text="Oi Mariana, aqui é a Carla da recepção! Já vi seu exame aqui.",
        session_id="handoff_from_me",
        user_phone="5511999990006",
        from_me=True,
    )

    # Bot must stay silent (empty reply) and mark conversation as human-handled
    assert staff_res.reply == ""
    assert staff_res.handoff is True
    assert staff_res.handoff_reason == "human_intervention_from_me"

    db = SessionFactory()
    conv = db.query(ConversationModel).filter_by(session_id="handoff_from_me").first()
    assert conv.status == "human"
    assert conv.handoff_reason == "human_intervention_from_me"
    db.close()

    # Patient replies to the receptionist -> bot stays in human handoff state
    patient_res = orchestrator.process_message(
        user_text="Oi Carla! Que ótimo, podemos agendar para amanhã?",
        session_id="handoff_from_me",
        user_phone="5511999990006",
        from_me=False,
    )
    assert patient_res.handoff is True
    assert patient_res.handoff_reason == "human_intervention_from_me"


def test_reactivation_command_resumes_bot(handoff_setup):
    """Verify that '#reativar' transitions a paused conversation back to 'bot' mode."""
    orchestrator, SessionFactory = handoff_setup()

    # 1. Trigger handoff first
    orchestrator.process_message(
        user_text="Quero falar com atendente",
        session_id="handoff_reactivate",
    )

    db = SessionFactory()
    conv = db.query(ConversationModel).filter_by(session_id="handoff_reactivate").first()
    assert conv.status == "human"
    db.close()

    # 2. Staff sends reactivation command (#reativar)
    reactivate_res = orchestrator.process_message(
        user_text="#reativar",
        session_id="handoff_reactivate",
        from_me=True,
    )
    assert reactivate_res.handoff is False
    assert "reativado" in reactivate_res.reply.lower()

    db = SessionFactory()
    conv = db.query(ConversationModel).filter_by(session_id="handoff_reactivate").first()
    assert conv.status == "bot"
    assert conv.handoff_reason is None
    db.close()

    # 3. Next patient message is answered normally by the bot
    normal_res = orchestrator.process_message(
        user_text="Qual o horário de funcionamento?",
        session_id="handoff_reactivate",
    )
    assert normal_res.handoff is False
    assert normal_res.intent in {"greeting", "faq"}
    assert len(normal_res.reply) > 0


def test_normal_faq_does_not_false_trigger_handoff(handoff_setup):
    """Ensure normal questions about services and prices do not accidentally trigger handoff."""
    orchestrator, _ = handoff_setup()

    res = orchestrator.process_message(
        user_text="Olá! Vocês fazem limpeza dental e clareamento? Qual o valor?",
        session_id="normal_faq_session",
    )

    assert res.handoff is False
    assert res.handoff_reason is None
