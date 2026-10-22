"""Automated tests for ConversationOrchestrator."""

import json

from app.bot.clinic_config import load_clinic_config
from app.bot.orchestrator import ConversationOrchestrator
from app.llm.base import MockLLMProvider


def test_orchestrator_normal_flow():
    """Verify normal message processing and lead update."""
    config = load_clinic_config()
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
    mock_llm = MockLLMProvider(canned_response=json.dumps(canned))
    orchestrator = ConversationOrchestrator(clinic_config=config, llm_provider=mock_llm)

    response = orchestrator.process_message(
        user_text="Quanto custa a limpeza?",
        session_id="test_session_1",
        user_phone="5511999998888",
    )

    assert "R$ 180,00" in response.reply
    assert response.intent == "lead_qualification"
    assert response.lead_fields.name == "João"
    assert response.handoff is False


def test_orchestrator_immediate_opt_out():
    """Verify that keywords like 'parar' trigger immediate opt-out without calling LLM."""
    config = load_clinic_config()
    mock_llm = MockLLMProvider()
    orchestrator = ConversationOrchestrator(clinic_config=config, llm_provider=mock_llm)

    response = orchestrator.process_message("Quero parar o atendimento", session_id="test_optout")
    assert response.intent == "opt_out"
    assert "Atendimento encerrado a seu pedido" in response.reply

    # Subsequent message should inform that conversation is paused
    second_response = orchestrator.process_message("Olá de novo", session_id="test_optout")
    assert second_response.intent == "opt_out"
    assert "pausado" in second_response.reply


def test_orchestrator_reset_command():
    """Verify that 'reiniciar' resets an opted-out session."""
    config = load_clinic_config()
    mock_llm = MockLLMProvider()
    orchestrator = ConversationOrchestrator(clinic_config=config, llm_provider=mock_llm)

    orchestrator.process_message("parar", session_id="test_reset")
    reset_response = orchestrator.process_message("reiniciar", session_id="test_reset")

    assert reset_response.intent == "greeting"
    assert "reiniciado" in reset_response.reply


def test_orchestrator_handoff_behavior():
    """Verify that a handoff response mutes the bot on subsequent messages."""
    config = load_clinic_config()
    canned_handoff = {
        "reply": "Estou transferindo para nossa equipe humana agora.",
        "intent": "handoff",
        "lead_fields": {
            "name": None,
            "phone": None,
            "phone_confirmed": False,
            "desired_service": None,
        },
        "handoff": True,
        "handoff_reason": "health_urgency",
    }
    mock_llm = MockLLMProvider(canned_response=json.dumps(canned_handoff))
    orchestrator = ConversationOrchestrator(clinic_config=config, llm_provider=mock_llm)

    res1 = orchestrator.process_message("Estou com muita dor de dente", session_id="test_handoff")
    assert res1.handoff is True
    assert res1.handoff_reason == "health_urgency"

    # Next message
    res2 = orchestrator.process_message("Alguém aí?", session_id="test_handoff")
    assert res2.handoff is True
    assert "já foi transferido" in res2.reply


def test_orchestrator_two_unrecognized_turns_trigger_handoff():
    """Verify that 2 consecutive 'other' unrecognized turns trigger human handoff."""
    config = load_clinic_config()
    canned_other = {
        "reply": "Desculpe, não entendi.",
        "intent": "other",
        "lead_fields": {
            "name": None,
            "phone": None,
            "phone_confirmed": False,
            "desired_service": None,
        },
        "handoff": False,
        "handoff_reason": None,
    }
    mock_llm = MockLLMProvider(canned_response=json.dumps(canned_other))
    orchestrator = ConversationOrchestrator(clinic_config=config, llm_provider=mock_llm)

    # First turn
    r1 = orchestrator.process_message("asdfghjkl", session_id="test_twice")
    assert r1.handoff is False

    # Second turn
    r2 = orchestrator.process_message("qwertyuiop", session_id="test_twice")
    assert r2.handoff is True
    assert r2.handoff_reason == "not_understood_twice"
    assert "transferindo seu contato" in r2.reply
