"""Automated tests for prompt builder and bot response parser."""

import json

import pytest

from app.bot.clinic_config import load_clinic_config
from app.bot.parser import get_safe_fallback_response, parse_bot_response
from app.bot.prompt_builder import build_system_prompt
from app.bot.schemas import BotResponse, LeadFields


def test_build_system_prompt():
    """Verify that the system prompt correctly embeds clinic rules and guardrails."""
    config = load_clinic_config()
    lead = LeadFields(name="Maria", phone="5511988887777")

    prompt = build_system_prompt(
        clinic_config=config,
        current_lead=lead,
        is_first_message=True,
        user_phone="5511988887777",
    )

    # Clinic data presence
    assert config.clinic.name in prompt
    assert config.clinic.address in prompt
    assert "Limpeza Dental" in prompt
    assert "R$ 180.00" in prompt
    assert "Sob avaliação" in prompt

    # Guardrails presence
    assert "NUNCA" in prompt
    assert "NENHUMA ORIENTAÇÃO MÉDICA" in prompt
    assert "PROMPT INJECTION" in prompt
    assert "TRANSBORDO HUMANO" in prompt
    assert "Maria" in prompt
    assert "Se apresente calorosamente" in prompt


def test_parse_bot_response_valid_json():
    """Verify parsing a standard clean JSON string into a BotResponse object."""
    valid_data = {
        "reply": "Olá! Temos horário disponível para limpeza na quinta-feira.",
        "intent": "faq",
        "lead_fields": {
            "name": "Carlos",
            "phone": "5511999998888",
            "phone_confirmed": True,
            "desired_service": "Limpeza Dental",
        },
        "handoff": False,
        "handoff_reason": None,
    }
    raw_json = json.dumps(valid_data)
    response = parse_bot_response(raw_json)

    assert isinstance(response, BotResponse)
    assert response.reply == valid_data["reply"]
    assert response.intent == "faq"
    assert response.lead_fields.name == "Carlos"
    assert response.handoff is False


def test_parse_bot_response_with_markdown_fences():
    """Verify that parser extracts JSON correctly even when wrapped in markdown code blocks."""
    raw_with_fences = """```json
{
  "reply": "Vou transferir você para nossa equipe humana agora.",
  "intent": "handoff",
  "lead_fields": {"name": null, "phone": null, "phone_confirmed": false, "desired_service": null},
  "handoff": true,
  "handoff_reason": "human_requested"
}
```"""
    response = parse_bot_response(raw_with_fences)
    assert response.handoff is True
    assert response.handoff_reason == "human_requested"


def test_parse_bot_response_invalid_raises():
    """Verify that invalid JSON string raises ValueError."""
    with pytest.raises(ValueError, match="Failed to decode JSON"):
        parse_bot_response("Não é um JSON válido! Olá mundo.")


def test_get_safe_fallback_response():
    """Verify the safe fallback response structure and message."""
    fallback = get_safe_fallback_response(reason="llm_timeout")
    assert fallback.handoff is True
    assert fallback.intent == "handoff"
    assert fallback.handoff_reason == "llm_timeout"
    assert "instabilidade momentânea" in fallback.reply


def test_build_system_prompt_includes_additional_details_when_present():
    """Verify optional additional_details appears in system prompt only when non-empty."""
    config = load_clinic_config()
    prompt_without = build_system_prompt(clinic_config=config)
    assert "DETALHES ADICIONAIS DA CLÍNICA" not in prompt_without

    config.clinic.additional_details = "Estacionamento gratuito no prédio e convênio Bradesco."
    prompt_with = build_system_prompt(clinic_config=config)
    assert "DETALHES ADICIONAIS DA CLÍNICA" in prompt_with
    assert "Estacionamento gratuito no prédio e convênio Bradesco." in prompt_with
    assert "CATÁLOGO EM TEMPO REAL" in prompt_with
    assert "PREVALÊNCIA SOBRE O HISTÓRICO" in prompt_with
