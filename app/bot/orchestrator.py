"""Conversation orchestrator managing state, multi-turn history, opt-out, and handoff."""

import logging
from dataclasses import dataclass, field

from app.bot.clinic_config import ClinicConfig, load_clinic_config
from app.bot.parser import get_safe_fallback_response, parse_bot_response
from app.bot.prompt_builder import build_system_prompt
from app.bot.schemas import BotResponse, LeadFields
from app.llm.base import LLMMessage, LLMProvider
from app.llm.factory import get_llm_provider

logger = logging.getLogger(__name__)

MAX_HISTORY_MESSAGES = 10
OPT_OUT_KEYWORDS = {
    "parar",
    "sair",
    "cancelar",
    "optout",
    "opt-out",
    "pare",
    "não quero mais",
}


@dataclass
class ConversationSession:
    """Stores the in-memory state of a conversation with a patient."""

    session_id: str
    phone: str | None = None
    history: list[LLMMessage] = field(default_factory=list)
    lead: LeadFields = field(default_factory=LeadFields)
    is_first_message: bool = True
    is_opted_out: bool = False
    is_handed_off: bool = False
    handoff_reason: str | None = None
    unrecognized_count: int = 0


class ConversationOrchestrator:
    """Orchestrates conversations, LLM calls, retries, and business rules."""

    def __init__(
        self,
        clinic_config: ClinicConfig | None = None,
        llm_provider: LLMProvider | None = None,
    ):
        self.clinic_config = clinic_config or load_clinic_config()
        self.llm_provider = llm_provider or get_llm_provider()
        self.sessions: dict[str, ConversationSession] = {}

    def get_or_create_session(
        self, session_id: str, phone: str | None = None
    ) -> ConversationSession:
        """Retrieve existing session or initialize a new one."""
        if session_id not in self.sessions:
            session = ConversationSession(session_id=session_id, phone=phone)
            if phone:
                session.lead.phone = phone
            self.sessions[session_id] = session
        return self.sessions[session_id]

    def reset_session(self, session_id: str) -> None:
        """Reset the conversation session to a fresh state."""
        if session_id in self.sessions:
            del self.sessions[session_id]

    def process_message(
        self,
        user_text: str,
        session_id: str = "default",
        user_phone: str | None = None,
    ) -> BotResponse:
        """Process incoming user message through the bot pipeline.

        Args:
            user_text: Raw message text from the user.
            session_id: Unique session or contact identifier.
            user_phone: Patient's phone number.

        Returns:
            Structured BotResponse with reply and metadata.
        """
        session = self.get_or_create_session(session_id, phone=user_phone)
        cleaned_text = user_text.strip()

        # 1. Check for reset command first
        if cleaned_text.lower() in {"reiniciar", "reset", "inicio", "início"}:
            self.reset_session(session_id)
            session = self.get_or_create_session(session_id, phone=user_phone)
            return BotResponse(
                reply=f"Atendimento reiniciado! Olá, seja bem-vindo(a) à {self.clinic_config.clinic.name}. Como posso ajudar?",
                intent="greeting",
                lead_fields=session.lead,
                handoff=False,
            )

        # 2. Check for opt-out keywords
        words = set(cleaned_text.lower().split())
        is_optout = bool(words & OPT_OUT_KEYWORDS) or any(
            phrase in cleaned_text.lower() for phrase in ["parar", "cancelar atendimento", "sair"]
        )
        if is_optout:
            session.is_opted_out = True
            return BotResponse(
                reply="Atendimento encerrado a seu pedido. Se precisar de nós no futuro, basta mandar uma nova mensagem! Tenha um ótimo dia.",
                intent="opt_out",
                lead_fields=session.lead,
                handoff=False,
            )

        # 3. Check if contact previously opted out
        if session.is_opted_out:
            return BotResponse(
                reply="Seu atendimento está pausado devido ao pedido de encerramento. Se desejar reiniciar, basta digitar 'reiniciar'.",
                intent="opt_out",
                lead_fields=session.lead,
                handoff=False,
            )

        # 4. Check if conversation was already handed off to a human
        if session.is_handed_off:
            return BotResponse(
                reply="Este atendimento já foi transferido para um atendente da nossa equipe humana. Aguarde um instante que entraremos em contato!",
                intent="handoff",
                lead_fields=session.lead,
                handoff=True,
                handoff_reason=session.handoff_reason or "already_handed_off",
            )

        # 5. Build system prompt and prepare history
        system_prompt = build_system_prompt(
            clinic_config=self.clinic_config,
            current_lead=session.lead,
            is_first_message=session.is_first_message,
            user_phone=session.phone,
        )

        # Append current user message to session history
        session.history.append(LLMMessage(role="user", content=cleaned_text))
        context_messages = session.history[-MAX_HISTORY_MESSAGES:]

        # 6. Call LLM with retry for invalid JSON
        bot_response = self._call_llm_with_retry(
            system_instruction=system_prompt,
            messages=context_messages,
            session=session,
        )

        # 7. Update session state
        session.is_first_message = False

        # Merge extracted lead fields
        self._update_lead_fields(session.lead, bot_response.lead_fields)

        # Handle handoff
        if bot_response.handoff:
            session.is_handed_off = True
            session.handoff_reason = bot_response.handoff_reason

        # Handle opt-out
        if bot_response.intent == "opt_out":
            session.is_opted_out = True

        # Handle 2 consecutive unrecognized turns
        if bot_response.intent == "other":
            session.unrecognized_count += 1
            if session.unrecognized_count >= 2:
                bot_response.handoff = True
                bot_response.handoff_reason = "not_understood_twice"
                bot_response.reply = (
                    "Não consegui compreender perfeitamente a sua solicitação. "
                    "Para te dar o melhor atendimento, estou transferindo seu contato "
                    "para um de nossos atendentes humanos continuar por aqui!"
                )
                session.is_handed_off = True
                session.handoff_reason = bot_response.handoff_reason
        else:
            session.unrecognized_count = 0

        # Append assistant reply to history
        session.history.append(LLMMessage(role="model", content=bot_response.reply))

        return bot_response

    def _call_llm_with_retry(
        self,
        system_instruction: str,
        messages: list[LLMMessage],
        session: ConversationSession,
    ) -> BotResponse:
        """Call LLM with 1 retry on invalid JSON, falling back to safe response."""
        try:
            raw_output = self.llm_provider.generate_response(
                system_instruction=system_instruction,
                messages=messages,
                response_schema=BotResponse,
            )
            return parse_bot_response(raw_output)
        except Exception as first_error:
            logger.warning(
                "Primeira tentativa de geração/parse falhou: %s. Tentando novamente...",
                first_error,
            )

        # Retry once
        try:
            retry_messages = list(messages) + [
                LLMMessage(
                    role="user",
                    content="Lembre-se: sua resposta DEVE ser estritamente um JSON válido conforme o esquema.",
                )
            ]
            raw_output = self.llm_provider.generate_response(
                system_instruction=system_instruction,
                messages=retry_messages,
                response_schema=BotResponse,
            )
            return parse_bot_response(raw_output)
        except Exception as second_error:
            logger.error(
                "Segunda tentativa falhou: %s. Acionando resposta segura e transbordo.",
                second_error,
            )
            return get_safe_fallback_response(reason="llm_json_error", current_lead=session.lead)

    def _update_lead_fields(self, current_lead: LeadFields, new_fields: LeadFields) -> None:
        """Merge newly collected lead fields into existing lead."""
        if new_fields.name and not current_lead.name:
            current_lead.name = new_fields.name
        if new_fields.phone and not current_lead.phone:
            current_lead.phone = new_fields.phone
        if new_fields.phone_confirmed:
            current_lead.phone_confirmed = True
        if new_fields.desired_service:
            current_lead.desired_service = new_fields.desired_service
