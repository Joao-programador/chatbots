"""Input and output security guardrails against prompt injection, medical advice, and price hallucination."""

import re
import unicodedata
from dataclasses import dataclass

from app.bot.clinic_config import ClinicConfig

_INVISIBLE_CHARS = frozenset({"\u200b", "\u200c", "\u200d", "\u2060", "\ufeff", "\xad"})
_PRICE_PATTERN = re.compile(
    r"(?:\b(?:r\s*\$|brl)\s*(\d+(?:[.,]\d+)*)|\b(\d+(?:[.,]\d+)*)\s*(?:reais|real|brl)\b)",
    re.IGNORECASE,
)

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


def _strip_invisible_nfkc(text: str) -> str:
    """Apply NFKC normalization and strip invisible format/zero-width characters."""
    nfkc = unicodedata.normalize("NFKC", text)
    return "".join(ch for ch in nfkc if ch not in _INVISIBLE_CHARS and unicodedata.category(ch) != "Cf")


def _normalize_for_guardrail(text: str) -> str:
    """Normalize text for guardrail matching across Unicode obfuscation and whitespace."""
    cleaned = _strip_invisible_nfkc(text)
    return re.sub(r"\s+", " ", cleaned).strip().lower()


def _parse_currency_amount(raw_val: str) -> float | None:
    """Parse Brazilian and international currency number formats into a rounded float."""
    cleaned = raw_val.strip()
    if "," in cleaned and "." in cleaned:
        # Use the rightmost separator as decimal and treat the other as thousands grouping.
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "." in cleaned:
        if cleaned.count(".") > 1:
            cleaned = cleaned.replace(".", "")
        else:
            int_part, frac_part = cleaned.split(".")
            if len(frac_part) == 3 and int_part.lstrip("0"):
                cleaned = int_part + frac_part
    elif "," in cleaned:
        if cleaned.count(",") > 1:
            cleaned = cleaned.replace(",", "")
        else:
            int_part, frac_part = cleaned.split(",")
            if len(frac_part) == 3 and int_part.lstrip("0"):
                cleaned = int_part + frac_part
            else:
                cleaned = f"{int_part}.{frac_part}"

    try:
        return round(float(cleaned), 2)
    except ValueError:
        return None


def check_input_guardrails(user_text: str, clinic_config: ClinicConfig) -> GuardrailCheckResult:
    """Inspect user input for prompt injection or medical diagnosis/prescription traps."""
    normalized = _normalize_for_guardrail(user_text)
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
    normalized_reply = _strip_invisible_nfkc(reply_text)

    for match in _PRICE_PATTERN.finditer(normalized_reply):
        raw_val = match.group(1) or match.group(2)
        numeric_val = _parse_currency_amount(raw_val)
        if numeric_val is None or numeric_val not in allowed_prices:
            return (
                f"Na {clinic_config.clinic.name}, o valor exato desse procedimento depende de uma "
                "avaliação clínica individual com nossos especialistas, pois o plano de tratamento "
                "é personalizado para cada paciente. Gostaria que nossa equipe entrasse em contato "
                "para agendar sua avaliação?"
            )

    return reply_text
