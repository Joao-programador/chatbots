"""Response parser and safety fallback handler for bot outputs."""

import json
import re

from app.bot.schemas import BotResponse, LeadFields

SAFE_FALLBACK_REPLY = (
    "Olá! Tive uma instabilidade momentânea no meu sistema. "
    "Já notifiquei a nossa equipe e um de nossos atendentes humanos vai "
    "continuar o atendimento por aqui em instantes!"
)


def extract_json_str(raw_text: str) -> str:
    """Extract a JSON string, stripping markdown code fences if present."""
    text = raw_text.strip()

    # Match ```json ... ``` or ``` ... ```
    match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text)
    if match:
        return match.group(1).strip()

    # Match outermost curly braces { ... }
    first_brace = text.find("{")
    last_brace = text.rfind("}")
    if first_brace != -1 and last_brace != -1 and last_brace > first_brace:
        return text[first_brace : last_brace + 1]

    return text


def parse_bot_response(raw_text: str) -> BotResponse:
    """Parse and validate raw LLM text into a BotResponse schema.

    Args:
        raw_text: Raw string output from the LLM.

    Returns:
        Validated BotResponse instance.

    Raises:
        ValueError: If JSON is invalid or missing required fields.
    """
    json_str = extract_json_str(raw_text)

    try:
        data = json.loads(json_str)
    except json.JSONDecodeError as e:
        raise ValueError(
            f"Failed to decode JSON from model output: {e}. Raw: {raw_text[:200]}"
        ) from e

    if not isinstance(data, dict):
        raise TypeError("Model output JSON is not an object/dictionary.")

    return BotResponse.model_validate(data)


def get_safe_fallback_response(
    reason: str = "llm_error",
    current_lead: LeadFields | None = None,
) -> BotResponse:
    """Produce a safe default fallback response that triggers human handoff.

    Args:
        reason: Handoff reason description.
        current_lead: Any lead information already collected.

    Returns:
        Safe BotResponse with handoff=True and polite apologetic message.
    """
    return BotResponse(
        reply=SAFE_FALLBACK_REPLY,
        intent="handoff",
        lead_fields=current_lead or LeadFields(),
        handoff=True,
        handoff_reason=reason,
    )
