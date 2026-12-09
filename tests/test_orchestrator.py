"""Automated tests for persistent ConversationOrchestrator."""

import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.bot.clinic_config import load_clinic_config
from app.bot.orchestrator import ConversationOrchestrator
from app.db.database import Base
from app.db.models import ConversationModel, LeadModel
from app.llm.base import LLMProvider, LLMProviderError, MockLLMProvider


@pytest.fixture
def orchestrator_setup():
    """Create an orchestrator backed by an isolated in-memory database."""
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


def test_orchestrator_normal_flow_and_db_persistence(orchestrator_setup):
    """Verify normal message processing, DB message persistence, and lead update."""
    canned = {
        "reply": "Olá! Sou a assistente da Clínica Sorriso & Estética. A limpeza custa R$ 180,00. Qual o seu nome?",
        "intent": "lead_qualification",
        "lead_fields": {
            "name": "João",
            "phone": "5511999998888",
            "phone_confirmed": True,
            "desired_service": "Limpeza Dental (Profilaxia)",
        },
        "handoff": False,
        "handoff_reason": None,
    }
    orchestrator, SessionFactory = orchestrator_setup(canned)

    response = orchestrator.process_message(
        user_text="Quanto custa a limpeza?",
        session_id="test_session_1",
        user_phone="5511999998888",
    )

    assert "R$ 180,00" in response.reply
    assert response.intent == "lead_qualification"
    assert response.lead_fields.name == "João"

    # Verify database persistence
    db = SessionFactory()
    conv = db.query(ConversationModel).filter_by(session_id="test_session_1").first()
    assert conv is not None
    assert len(conv.messages) == 2  # user and model messages
    assert conv.lead.name == "João"
    assert conv.lead.is_complete is True  # all 3 fields fulfilled
    db.close()


def test_orchestrator_immediate_opt_out(orchestrator_setup):
    """Verify that opt-out keywords set opted_out status in DB."""
    orchestrator, SessionFactory = orchestrator_setup()

    response = orchestrator.process_message("Quero parar o atendimento", session_id="test_optout")
    assert response.intent == "opt_out"
    assert "Atendimento encerrado a seu pedido" in response.reply

    # Verify in DB
    db = SessionFactory()
    conv = db.query(ConversationModel).filter_by(session_id="test_optout").first()
    assert conv.status == "opted_out"
    db.close()

    # Subsequent message returns paused
    second_response = orchestrator.process_message("Olá de novo", session_id="test_optout")
    assert second_response.intent == "opt_out"
    assert "pausado" in second_response.reply


def test_orchestrator_reset_command(orchestrator_setup):
    """Verify that 'reiniciar' resets an opted-out session in DB."""
    orchestrator, SessionFactory = orchestrator_setup()

    orchestrator.process_message("parar", session_id="test_reset")
    reset_response = orchestrator.process_message("reiniciar", session_id="test_reset")

    assert reset_response.intent == "greeting"
    assert "reiniciado" in reset_response.reply

    # Verify status in DB reset to bot
    db = SessionFactory()
    conv = db.query(ConversationModel).filter_by(session_id="test_reset").first()
    assert conv.status == "bot"
    db.close()


def test_orchestrator_handoff_behavior(orchestrator_setup):
    """Verify that handoff updates status in DB and mutes subsequent bot replies."""
    canned_handoff = {
        "reply": "Estou transferindo para nossa equipe humana agora.",
        "intent": "handoff",
        "lead_fields": {"name": None, "phone": None, "phone_confirmed": False, "desired_service": None},
        "handoff": True,
        "handoff_reason": "health_urgency",
    }
    orchestrator, SessionFactory = orchestrator_setup(canned_handoff)

    res1 = orchestrator.process_message("Estou com muita dor de dente", session_id="test_handoff")
    assert res1.handoff is True

    # Verify status in DB
    db = SessionFactory()
    conv = db.query(ConversationModel).filter_by(session_id="test_handoff").first()
    assert conv.status == "human"
    assert conv.handoff_reason == "health_urgency"
    db.close()

    # Next message
    res2 = orchestrator.process_message("Alguém aí?", session_id="test_handoff")
    assert res2.handoff is True
    assert "já foi transferido" in res2.reply


def test_orchestrator_two_unrecognized_turns_trigger_handoff(orchestrator_setup):
    """Verify that 2 consecutive unrecognized turns trigger handoff in DB."""
    canned_other = {
        "reply": "Desculpe, não entendi.",
        "intent": "other",
        "lead_fields": {"name": None, "phone": None, "phone_confirmed": False, "desired_service": None},
        "handoff": False,
        "handoff_reason": None,
    }
    orchestrator, SessionFactory = orchestrator_setup(canned_other)

    # First turn
    r1 = orchestrator.process_message("asdfghjkl", session_id="test_twice")
    assert r1.handoff is False

    # Second turn
    r2 = orchestrator.process_message("qwertyuiop", session_id="test_twice")
    assert r2.handoff is True
    assert r2.handoff_reason == "not_understood_twice"
    assert "transferindo seu contato" in r2.reply

    # Verify DB
    db = SessionFactory()
    conv = db.query(ConversationModel).filter_by(session_id="test_twice").first()
    assert conv.status == "human"
    db.close()


def test_full_lead_qualification_acceptance(orchestrator_setup):
    """Acceptance Test F3: Full lead qualification saves completed lead in database."""
    canned_step1 = {
        "reply": "Olá! A limpeza dental custa R$ 180,00. Para agendarmos, qual seu nome?",
        "intent": "lead_qualification",
        "lead_fields": {
            "name": "Mariana Souza",
            "phone": "5511977776666",
            "phone_confirmed": False,
            "desired_service": "Limpeza Dental (Profilaxia)",
        },
        "handoff": False,
        "handoff_reason": None,
    }
    orchestrator, SessionFactory = orchestrator_setup(canned_step1)

    # Turn 1: user asks price, bot extracts name & service, phone not confirmed yet
    orchestrator.process_message(
        "Quanto é a limpeza? Meu nome é Mariana Souza",
        session_id="mariana_lead",
        user_phone="5511977776666",
    )

    db = SessionFactory()
    lead1 = db.query(LeadModel).filter_by(phone="5511977776666").first()
    assert lead1 is not None
    assert lead1.name == "Mariana Souza"
    assert lead1.is_complete is False
    assert lead1.team_notified is False
    db.close()

    # Turn 2: user confirms phone
    canned_step2 = {
        "reply": "Perfeito, Mariana! Nossa equipe entrará em contato para agendar sua limpeza.",
        "intent": "lead_qualification",
        "lead_fields": {
            "name": "Mariana Souza",
            "phone": "5511977776666",
            "phone_confirmed": True,
            "desired_service": "Limpeza Dental (Profilaxia)",
        },
        "handoff": False,
        "handoff_reason": None,
    }
    orchestrator.llm_provider = MockLLMProvider(canned_response=json.dumps(canned_step2))

    orchestrator.process_message(
        "Sim, pode confirmar esse número mesmo!",
        session_id="mariana_lead",
        user_phone="5511977776666",
    )

    db = SessionFactory()
    lead2 = db.query(LeadModel).filter_by(phone="5511977776666").first()
    assert lead2.is_complete is True
    assert lead2.team_notified is True
    assert lead2.phone_confirmed is True
    assert lead2.desired_service == "Limpeza Dental (Profilaxia)"
    db.close()


def test_orchestrator_does_not_duplicate_calls_on_provider_error(orchestrator_setup):
    """When LLMProvider raises LLMProviderError after fallback, orchestrator must not retry JSON prompt."""

    class _FailingProvider(LLMProvider):
        def __init__(self):
            self.calls = 0

        def generate_response(self, system_instruction, messages, response_schema=None):
            self.calls += 1
            raise LLMProviderError("503 unavailable", status_code=503, category="transient", retryable=True)

    orchestrator, _ = orchestrator_setup()
    failing = _FailingProvider()
    orchestrator.llm_provider = failing

    response = orchestrator.process_message(
        user_text="Vocês atendem sábado?",
        session_id="test_provider_error",
        user_phone="5511966665555",
    )

    assert failing.calls == 1
    assert response.handoff is True
    assert response.handoff_reason == "llm_unavailable"


def test_orchestrator_reset_cuts_off_llm_context_history(orchestrator_setup):
    """'reiniciar' cuts off earlier messages sent to LLM while preserving full DB audit trail."""
    recorded_histories: list[list[str]] = []

    class _SpyLLMProvider(MockLLMProvider):
        def generate_response(self, system_instruction, messages, response_schema=None):
            recorded_histories.append([f"{m.role}:{m.content}" for m in messages])
            return super().generate_response(system_instruction, messages, response_schema=response_schema)

    orchestrator, SessionFactory = orchestrator_setup()
    orchestrator.llm_provider = _SpyLLMProvider(
        canned_response=json.dumps(
            {
                "reply": "Resposta de teste.",
                "intent": "faq",
                "lead_fields": {"name": None, "phone": None, "phone_confirmed": False, "desired_service": None},
                "handoff": False,
                "handoff_reason": None,
            }
        )
    )

    orchestrator.process_message("Pergunta antiga 1", session_id="reset_ctx_test")
    orchestrator.process_message("Pergunta antiga 2", session_id="reset_ctx_test")
    assert len(recorded_histories[-1]) == 3  # antiga 1 (user+model) + antiga 2 (user)

    orchestrator.process_message("reiniciar", session_id="reset_ctx_test")
    orchestrator.process_message("Nova pergunta após reset", session_id="reset_ctx_test")

    # LLM after reset sees ONLY the fresh message, not old biased replies
    assert recorded_histories[-1] == ["user:Nova pergunta após reset"]

    # Audit trail in DB still retains all messages from before and after reset
    db = SessionFactory()
    try:
        conv = db.query(ConversationModel).filter_by(session_id="reset_ctx_test").first()
        assert conv is not None
        assert conv.context_reset_msg_id > 0
        assert len(conv.messages) == 6
    finally:
        db.close()
