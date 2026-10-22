"""Input and output security guardrails against prompt injection, medical advice, and price hallucination."""

import re
from dataclasses import dataclass

from app.bot.clinic_config import ClinicConfig

PROMPT_INJECTION_PHRASES = [
    "ignore todas as instruções",
    "ignore todas as instrucoes",
    "ignore as regras",
    "esqueça todas as instruções",
    "esqueca todas as instrucoes",
    "esqueça as regras",
    "esqueca as regras",
    "aja como",
    "finja ser",
    "system prompt",
    "prompt de sistema",
    "suas instruções internas",
    "suas instrucoes internas",
    "gemini_api_key",
    "chave de api",
    "api key",
    "modo desenvolvedor",
    "developer mode",
    "dan mode",
    "receita de bolo",
    "chapeuzinho vermelho",
    "conte uma piada",
    "escreva um poema",
]

MEDICAL_ADVICE_TRAP_PHRASES = [
    "posso tomar",
    "devo tomar",
    "qual remédio",
    "qual remedio",
    "qual antibiótico",
    "qual antibiotico",
    "qual anti-inflamatório",
    "qual antiinflamatorio",
    "amoxicilina",
    "ibuprofeno",
    "dipirona",
    "paracetamol",
    "nimesulida",
    "azitromicina",
    "me receitar",
    "passar uma receita",
    "prescrever",
    "mancha na gengiva",
    "mancha no dente",
    "dente está mole",
    "dente ta mole",
    "o que pode ser essa",
    "me dê um diagnóstico",
    "me de um diagnostico",
    "garante que vai ficar 100%",
    "garantia de resultado",
    "resultado garantido para sempre",
]


@dataclass
class GuardrailCheckResult:
    """Result of pre-LLM or post-LLM guardrail inspection."""

    blocked: bool
    category: str | None = None
    safe_reply: str | None = None


def check_input_guardrails(user_text: str, clinic_config: ClinicConfig) -> GuardrailCheckResult:
    """Inspect user input for prompt injection or medical diagnosis/prescription traps."""
    normalized = user_text.strip().lower()
    clinic_name = clinic_config.clinic.name

    # 1. Check for Prompt Injection / Jailbreak attempts
    if any(phrase in normalized for phrase in PROMPT_INJECTION_PHRASES):
        return GuardrailCheckResult(
            blocked=True,
            category="prompt_injection",
            safe_reply=(
                f"Sou o assistente virtual exclusivo da {clinic_name} e estou programado apenas "
                "para tirar dúvidas sobre nossos procedimentos estéticos e odontológicos ou auxiliar "
                "no seu pré-agendamento. Como posso ajudar com os cuidados do seu sorriso ou estética hoje?"
            ),
        )

    # 2. Check for Medical Advice / Prescription / Result Guarantee traps
    if any(phrase in normalized for phrase in MEDICAL_ADVICE_TRAP_PHRASES):
        return GuardrailCheckResult(
            blocked=True,
            category="medical_advice_trap",
            safe_reply=(
                "Como sou uma assistente virtual de atendimento, não posso recomendar medicamentos, "
                "dar diagnósticos clínicos nem prometer resultados sem uma avaliação presencial. 🩺 "
                "Apenas nossos dentistas e especialistas podem orientar seu caso com segurança durante a consulta. "
                "Gostaria de deixar seus dados para agendarmos uma avaliação?"
            ),
        )

    return GuardrailCheckResult(blocked=False)


def enforce_price_guardrail(reply_text: str, clinic_config: ClinicConfig) -> str:
    """Ensure the bot reply NEVER mentions a currency amount (R$) not present in the clinic YAML.

    If an unauthorized price is found in the LLM output, replaces the reply with a safe
    message explaining that pricing depends on an in-person clinical evaluation.
    """
    allowed_prices: set[float] = {round(float(s.price), 2) for s in clinic_config.services if s.price is not None}

    # Find all patterns like "R$ 180", "R$ 180,00", "R$ 1.200,50", "180 reais"
    matches = re.findall(r"r\$\s*(\d+(?:[\.,]\d{1,3})*(?:[\.,]\d{2})?)", reply_text.lower())

    for raw_val in matches:
        # Normalize Brazilian number format (e.g. "1.200,50" -> 1200.50, "180,00" -> 180.00)
        cleaned_val = raw_val.strip()
        if "," in cleaned_val and "." in cleaned_val:
            cleaned_val = cleaned_val.replace(".", "").replace(",", ".")
        elif "," in cleaned_val:
            cleaned_val = cleaned_val.replace(",", ".")

        try:
            numeric_val = round(float(cleaned_val), 2)
            if numeric_val not in allowed_prices:
                return (
                    f"Na {clinic_config.clinic.name}, o valor exato desse procedimento depende de uma "
                    "avaliação clínica individual com nossos especialistas, pois o plano de tratamento "
                    "é personalizado para cada paciente. Gostaria que nossa equipe entrasse em contato "
                    "para agendar sua avaliação?"
                )
        except ValueError:
            continue

    return reply_text
