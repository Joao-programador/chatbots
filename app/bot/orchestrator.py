"""Conversation orchestrator managing persistent database state, history, guardrails, handoff, audio, and leads."""

import logging
import re
import threading
from typing import Callable

from sqlalchemy.orm import Session

from app.bot.clinic_config import ClinicConfig, load_clinic_config
from app.bot.guardrails import check_input_guardrails, enforce_price_guardrail
from app.bot.handoff import detect_handoff_trigger, is_reactivation_command
from app.bot.parser import get_safe_fallback_response, parse_bot_response
from app.bot.prompt_builder import build_system_prompt
from app.bot.rate_limiter import InMemoryRateLimiter
from app.bot.schemas import BotResponse, LeadFields
from app.db.database import SessionLocal
from app.db.models import ConversationModel
from app.db.repository import ChatbotRepository
from app.llm.base import LLMMessage, LLMProvider, LLMProviderError
from app.llm.factory import get_llm_provider
from app.services.lead_service import LeadService, PendingNotification, mask_phone

logger = logging.getLogger(__name__)

MAX_HISTORY_MESSAGES = 10
MAX_AUDIO_BYTES = 5 * 1024 * 1024
MAX_UNRECOGNIZED_KEYS = 10_000
OPT_OUT_KEYWORDS = {"parar", "sair", "cancelar", "optout", "opt-out", "pare", "não quero mais"}

_EXACT_OPT_OUT_COMMANDS = frozenset(
    {"parar", "sair", "cancelar", "optout", "opt-out", "pare", "stop", "nao quero mais", "não quero mais"}
)
_EXPLICIT_OPT_OUT_PHRASE_RE = re.compile(
    r"\b(?:"
    r"(?:quero|desejo|gostaria de|pode|preciso)\s+(?:parar|encerrar|cancelar)\s+(?:o\s+)?atendimento"
    r"|parar\s+(?:de\s+)?(?:receber\s+mensagens|responder|falar\s+com\s+(?:o\s+)?rob[oô]|atendimento)"
    r"|cancelar\s+(?:o\s+)?atendimento"
    r"|encerrar\s+(?:o\s+)?atendimento"
    r"|n[aã]o\s+quero\s+mais\s+(?:falar|atendimento|receber\s+mensagens|contato)"
    r"|opt[\s-]?out"
    r")\b",
    re.IGNORECASE,
)


def _is_explicit_opt_out(text: str) -> bool:
    """Return True only when user explicitly commands or requests terminating bot contact."""
    cleaned = re.sub(r"[.!?,;:\s]+$", "", text.strip().lower()).strip()
    if not cleaned:
        return False
    if cleaned in _EXACT_OPT_OUT_COMMANDS:
        return True
    return bool(_EXPLICIT_OPT_OUT_PHRASE_RE.search(cleaned))


class ConversationOrchestrator:
    """Orchestrates conversations, LLM calls, retries, guardrails, handoff triggers, and DB persistence."""

    def __init__(
        self,
        clinic_config: ClinicConfig | None = None,
        llm_provider: LLMProvider | None = None,
        session_factory: Callable[[], Session] | None = None,
        lead_service: LeadService | None = None,
        rate_limiter: InMemoryRateLimiter | None = None,
    ):
        self.clinic_config = clinic_config or load_clinic_config()
        self.llm_provider = llm_provider or get_llm_provider()
        self.session_factory = session_factory or SessionLocal
        self.lead_service = lead_service or LeadService()
        self.rate_limiter = rate_limiter or InMemoryRateLimiter(max_requests=20, window_seconds=60)
        self.consecutive_unrecognized: dict[str, int] = {}
        self._unrecognized_lock = threading.Lock()

    def reset_session(
        self,
        session_id: str,
        db: Session | None = None,
        clear_context: bool = True,
        allow_opt_out_reset: bool = False,
    ) -> None:
        """Reset conversation status back to 'bot' and optionally cut off prior LLM message context."""
        close_db = False
        if db is None:
            db = self.session_factory()
            close_db = True

        try:
            conv = db.query(ConversationModel).filter(ConversationModel.session_id == session_id).first()
            if conv:
                if clear_context:
                    ChatbotRepository(db).reset_conversation_context(
                        conv.id,
                        allow_opt_out_reset=allow_opt_out_reset,
                    )
                else:
                    ChatbotRepository(db).reactivate_conversation(conv.id)
            with self._unrecognized_lock:
                self.consecutive_unrecognized.pop(session_id, None)
        finally:
            if close_db:
                db.close()

    def process_audio_message(
        self,
        audio_bytes: bytes,
        mime_type: str = "audio/ogg",
        session_id: str = "default",
        user_phone: str | None = None,
        external_message_id: str | None = None,
        db: Session | None = None,
        clinic_config: ClinicConfig | None = None,
        clinic_id: int | None = None,
        pending_notifications: list[PendingNotification] | None = None,
    ) -> BotResponse:
        """Transcribe an incoming WhatsApp audio message and process it, or politely ask for text on failure."""
        active_config = clinic_config or self.clinic_config
        close_db = False
        if db is None:
            db = self.session_factory()
            close_db = True

        repo = ChatbotRepository(db)
        conv = None
        current_lead = LeadFields(phone=user_phone)

        try:
            conv = repo.get_or_create_conversation(
                session_id=session_id,
                clinic_name=active_config.clinic.name,
                user_phone=user_phone,
                clinic_id=clinic_id,
            )
            current_lead = LeadFields(
                name=conv.lead.name if conv.lead else None,
                phone=conv.lead.phone if conv.lead else user_phone,
                phone_confirmed=conv.lead.phone_confirmed if conv.lead else False,
                desired_service=conv.lead.desired_service if conv.lead else None,
            )

            # Pre-check 0: Idempotency before burning Gemini transcription quota
            if external_message_id and repo.has_message_with_external_id(external_message_id):
                logger.info(
                    "Ignorando áudio duplicado (external_message_id=%s já processado).",
                    external_message_id,
                )
                return BotResponse(
                    reply="",
                    intent="other",
                    lead_fields=current_lead,
                    handoff=conv.status == "human",
                    handoff_reason=conv.handoff_reason,
                )

            # Pre-check 1: Do not transcribe audio if conversation is paused or opted out
            if conv.status == "opted_out":
                return BotResponse(
                    reply="Seu atendimento está pausado devido ao pedido de encerramento. Se desejar reiniciar, basta digitar 'reiniciar'.",
                    intent="opt_out",
                    lead_fields=current_lead,
                    handoff=False,
                )

            if conv.status == "human":
                repo.add_message(
                    conversation_id=conv.id,
                    role="user",
                    content="[Áudio recebido durante atendimento humano]",
                    external_message_id=external_message_id,
                )
                return BotResponse(
                    reply="Este atendimento já foi transferido para um atendente da nossa equipe humana. Aguarde um instante que entraremos em contato!",
                    intent="handoff",
                    lead_fields=current_lead,
                    handoff=True,
                    handoff_reason=conv.handoff_reason or "already_handed_off",
                )

            # Pre-check 2: Rate limit BEFORE calling Gemini audio transcription
            identifier = user_phone or session_id
            if self.rate_limiter and identifier:
                allowed, retry_after = self.rate_limiter.is_allowed(identifier)
                if not allowed:
                    warning_msg = self.rate_limiter.get_rate_limit_message(retry_after)
                    repo.add_message(
                        conversation_id=conv.id,
                        role="user",
                        content="[Áudio ignorado por limite de frequência]",
                        external_message_id=external_message_id,
                    )
                    repo.add_message(conversation_id=conv.id, role="model", content=warning_msg)
                    return BotResponse(
                        reply=warning_msg,
                        intent="other",
                        lead_fields=current_lead,
                        handoff=False,
                        handoff_reason=None,
                    )

            # Pre-check 3: Reject empty or oversized audio payloads before calling Gemini
            if not audio_bytes:
                raise ValueError("Empty audio_bytes received for transcription.")
            if len(audio_bytes) > MAX_AUDIO_BYTES:
                raise ValueError(f"Audio payload exceeds {MAX_AUDIO_BYTES} bytes limit.")

            transcribed_text = self.llm_provider.transcribe_audio(audio_bytes=audio_bytes, mime_type=mime_type)
            if not transcribed_text or not transcribed_text.strip():
                raise ValueError("Empty audio transcription.")
            return self.process_message(
                user_text=transcribed_text,
                session_id=session_id,
                user_phone=user_phone,
                external_message_id=external_message_id,
                db=db,
                is_audio_transcript=True,
                clinic_config=active_config,
                clinic_id=clinic_id,
                _skip_rate_limit=True,
                pending_notifications=pending_notifications,
            )
        except Exception as err:
            logger.warning("Falha ao transcrever áudio para contato %s: %s", mask_phone(user_phone or session_id), err)
            if conv is None:
                conv = repo.get_or_create_conversation(
                    session_id=session_id,
                    clinic_name=active_config.clinic.name,
                    user_phone=user_phone,
                    clinic_id=clinic_id,
                )
            if external_message_id and repo.has_message_with_external_id(external_message_id):
                return BotResponse(
                    reply="",
                    intent="other",
                    lead_fields=current_lead,
                    handoff=conv.status == "human",
                    handoff_reason=conv.handoff_reason,
                )
            fallback_reply = (
                "Recebi o seu áudio, mas não consegui ouvi-lo com clareza no momento. 🎧 "
                "Você poderia, por gentileza, escrever sua dúvida por texto? Assim consigo te responder rapidinho!"
            )
            repo.add_message(
                conversation_id=conv.id,
                role="user",
                content="[Áudio inaudível / não transcrito]",
                external_message_id=external_message_id,
            )
            repo.add_message(
                conversation_id=conv.id,
                role="model",
                content=fallback_reply,
            )
            return BotResponse(
                reply=fallback_reply,
                intent="other",
                lead_fields=current_lead,
                handoff=False,
                handoff_reason=None,
            )
        finally:
            if close_db:
                db.close()

    def process_message(
        self,
        user_text: str,
        session_id: str = "default",
        user_phone: str | None = None,
        external_message_id: str | None = None,
        from_me: bool = False,
        db: Session | None = None,
        is_audio_transcript: bool = False,
        clinic_config: ClinicConfig | None = None,
        clinic_id: int | None = None,
        _skip_rate_limit: bool = False,
        pending_notifications: list[PendingNotification] | None = None,
    ) -> BotResponse:
        """Process incoming message (from patient or clinic staff) through the pipeline.

        Args:
            user_text: Raw message text.
            session_id: Unique identifier for conversation.
            user_phone: Phone number of the patient.
            external_message_id: WhatsApp message ID for idempotency.
            from_me: True if message was sent by clinic staff from the clinic's WhatsApp.
            db: Optional active database session.
            is_audio_transcript: True when text originated from audio transcription.
            clinic_config: Optional per-call ClinicConfig override to avoid mutating shared singletons.
            clinic_id: Optional relational ClinicModel ID for explicit multi-tenant dual-write.

        Returns:
            Structured BotResponse with reply and metadata.
        """
        active_config = clinic_config or self.clinic_config
        close_db = False
        if db is None:
            db = self.session_factory()
            close_db = True

        try:
            repo = ChatbotRepository(db)
            conv = repo.get_or_create_conversation(
                session_id=session_id,
                clinic_name=active_config.clinic.name,
                user_phone=user_phone,
                clinic_id=clinic_id,
            )

            cleaned_text = user_text.strip()
            current_lead = LeadFields(
                name=conv.lead.name if conv.lead else None,
                phone=conv.lead.phone if conv.lead else user_phone,
                phone_confirmed=conv.lead.phone_confirmed if conv.lead else False,
                desired_service=conv.lead.desired_service if conv.lead else None,
            )

            # 0. Idempotency check: ignore duplicate webhook deliveries with same external_message_id
            if external_message_id and repo.has_message_with_external_id(external_message_id):
                logger.info(
                    "Ignorando mensagem duplicada (external_message_id=%s já processado).",
                    external_message_id,
                )
                return BotResponse(
                    reply="",
                    intent="other",
                    lead_fields=current_lead,
                    handoff=conv.status == "human",
                    handoff_reason=conv.handoff_reason,
                )

            # 1. Check for staff reactivation command (#reativar, /reativar, etc.) — ONLY from_me staff and not audio
            if from_me and not is_audio_transcript and is_reactivation_command(cleaned_text):
                self.reset_session(session_id, db=db, clear_context=False)
                repo.add_message(
                    conversation_id=conv.id,
                    role="model",
                    content=cleaned_text,
                    external_message_id=external_message_id,
                )
                return BotResponse(
                    reply="🤖 Atendimento automático reativado! O assistente virtual voltou a responder este contato.",
                    intent="greeting",
                    lead_fields=current_lead,
                    handoff=False,
                    handoff_reason=None,
                )

            # 2. Check for human staff intervention (fromMe=True on WhatsApp)
            if from_me:
                repo.update_conversation_status(
                    conv.id,
                    status="human",
                    handoff_reason="human_intervention_from_me",
                )
                repo.add_message(
                    conversation_id=conv.id,
                    role="model",
                    content=cleaned_text,
                    external_message_id=external_message_id,
                )
                return BotResponse(
                    reply="",
                    intent="handoff",
                    lead_fields=current_lead,
                    handoff=True,
                    handoff_reason="human_intervention_from_me",
                )

            # 3. Rate limit check BEFORE control commands, opt-out, or LLM calls
            identifier = user_phone or session_id
            if not _skip_rate_limit and self.rate_limiter and identifier:
                allowed, retry_after = self.rate_limiter.is_allowed(identifier)
                if not allowed:
                    warning_msg = self.rate_limiter.get_rate_limit_message(retry_after)
                    repo.add_message(conv.id, role="user", content=cleaned_text, external_message_id=external_message_id)
                    repo.add_message(conv.id, role="model", content=warning_msg)
                    return BotResponse(
                        reply=warning_msg,
                        intent="other",
                        lead_fields=current_lead,
                        handoff=False,
                        handoff_reason=None,
                    )

            # 4. Check for simulator/patient reset command (blocked for audio transcripts and active human handoffs)
            if not is_audio_transcript and cleaned_text.lower() in {"reiniciar", "reset", "inicio", "início"}:
                if conv.status == "human":
                    repo.add_message(
                        conversation_id=conv.id,
                        role="user",
                        content=cleaned_text,
                        external_message_id=external_message_id,
                    )
                    return BotResponse(
                        reply="Este atendimento já foi transferido para um atendente da nossa equipe humana. Aguarde um instante que entraremos em contato!",
                        intent="handoff",
                        lead_fields=current_lead,
                        handoff=True,
                        handoff_reason=conv.handoff_reason or "already_handed_off",
                    )
                if external_message_id:
                    repo.add_message(
                        conversation_id=conv.id,
                        role="user",
                        content=cleaned_text,
                        external_message_id=external_message_id,
                    )
                self.reset_session(session_id, db=db, clear_context=True, allow_opt_out_reset=True)
                return BotResponse(
                    reply=f"Atendimento reiniciado! Olá, seja bem-vindo(a) à {active_config.clinic.name}. Como posso ajudar?",
                    intent="greeting",
                    lead_fields=LeadFields(phone=conv.user_phone),
                    handoff=False,
                )

            # 5. Check if contact previously opted out
            if conv.status == "opted_out":
                if external_message_id:
                    repo.add_message(
                        conversation_id=conv.id,
                        role="user",
                        content=cleaned_text,
                        external_message_id=external_message_id,
                    )
                return BotResponse(
                    reply="Seu atendimento está pausado devido ao pedido de encerramento. Se desejar reiniciar, basta digitar 'reiniciar'.",
                    intent="opt_out",
                    lead_fields=current_lead,
                    handoff=False,
                )

            # 6. Check if conversation is already paused for a human agent
            if conv.status == "human":
                repo.add_message(
                    conversation_id=conv.id,
                    role="user",
                    content=cleaned_text,
                    external_message_id=external_message_id,
                )
                return BotResponse(
                    reply="Este atendimento já foi transferido para um atendente da nossa equipe humana. Aguarde um instante que entraremos em contato!",
                    intent="handoff",
                    lead_fields=current_lead,
                    handoff=True,
                    handoff_reason=conv.handoff_reason or "already_handed_off",
                )

            # 7. Check deterministic handoff triggers (pain/urgency, complaint, human request, discount) BEFORE opt-out
            trigger = detect_handoff_trigger(cleaned_text)
            if trigger.triggered and trigger.reply and trigger.reason:
                repo.add_message(
                    conversation_id=conv.id,
                    role="user",
                    content=cleaned_text,
                    external_message_id=external_message_id,
                )
                repo.add_message(
                    conversation_id=conv.id,
                    role="model",
                    content=trigger.reply,
                )
                repo.update_conversation_status(
                    conv.id,
                    status="human",
                    handoff_reason=trigger.reason,
                )
                self.lead_service.notification_service.notify_handoff(
                    clinic_config=active_config,
                    user_phone=current_lead.phone,
                    reason=trigger.reason,
                    last_message=cleaned_text,
                    patient_name=current_lead.name,
                    clinic_id=conv.clinic_id or clinic_id,
                    conversation_id=conv.id,
                    lead_id=conv.lead.id if conv.lead else None,
                    pending_notifications=pending_notifications,
                )
                return BotResponse(
                    reply=trigger.reply,
                    intent="handoff",
                    lead_fields=current_lead,
                    handoff=True,
                    handoff_reason=trigger.reason,
                )

            # 8. Check for explicit opt-out commands/phrases
            if _is_explicit_opt_out(cleaned_text):
                repo.update_conversation_status(conv.id, status="opted_out")
                repo.add_message(conv.id, role="user", content=cleaned_text, external_message_id=external_message_id)
                reply_text = "Atendimento encerrado a seu pedido. Se precisar de nós no futuro, basta mandar uma nova mensagem! Tenha um ótimo dia."
                repo.add_message(conv.id, role="model", content=reply_text)
                return BotResponse(
                    reply=reply_text,
                    intent="opt_out",
                    lead_fields=current_lead,
                    handoff=False,
                )

            # 9. Check deterministic input guardrails (Prompt Injection & Medical Advice / Prescription traps)
            guardrail_check = check_input_guardrails(cleaned_text, active_config)
            if guardrail_check.blocked and guardrail_check.safe_reply:
                repo.add_message(
                    conversation_id=conv.id,
                    role="user",
                    content=cleaned_text,
                    external_message_id=external_message_id,
                )
                repo.add_message(
                    conversation_id=conv.id,
                    role="model",
                    content=guardrail_check.safe_reply,
                )
                return BotResponse(
                    reply=guardrail_check.safe_reply,
                    intent="faq",
                    lead_fields=current_lead,
                    handoff=False,
                    handoff_reason=None,
                )

            # 9. Persist user message to database
            repo.add_message(
                conversation_id=conv.id,
                role="user",
                content=cleaned_text,
                external_message_id=external_message_id,
            )

            # Load recent messages from DB after the latest context reset marker
            reset_after_id = getattr(conv, "context_reset_msg_id", 0) or 0
            recent_db_messages = repo.get_recent_messages(
                conv.id,
                limit=MAX_HISTORY_MESSAGES,
                after_message_id=reset_after_id,
            )
            is_first_message = len(recent_db_messages) <= 1

            # 10. Build system prompt
            system_prompt = build_system_prompt(
                clinic_config=active_config,
                current_lead=current_lead,
                is_first_message=is_first_message,
                user_phone=conv.user_phone,
            )

            # Convert database messages to LLMMessage
            llm_messages = [LLMMessage(role=m.role, content=m.content) for m in recent_db_messages]

            # 11. Call LLM with retry
            bot_response = self._call_llm_with_retry(
                system_instruction=system_prompt,
                messages=llm_messages,
                current_lead=current_lead,
            )

            # 12. Enforce post-LLM price guardrail (block any invented R$ values not in YAML)
            bot_response.reply = enforce_price_guardrail(bot_response.reply, active_config)

            # 13. Persist assistant reply to database
            repo.add_message(
                conversation_id=conv.id,
                role="model",
                content=bot_response.reply,
            )

            # 14. Update lead qualification in database and check completion
            updated_lead, _ = self.lead_service.process_qualification_turn(
                repository=repo,
                conversation_id=conv.id,
                clinic_config=active_config,
                lead_fields=bot_response.lead_fields,
                clinic_id=conv.clinic_id or clinic_id,
                pending_notifications=pending_notifications,
            )

            # 15. Handle LLM-triggered handoff state
            if bot_response.handoff:
                reason = bot_response.handoff_reason or "llm_handoff"
                repo.update_conversation_status(
                    conv.id,
                    status="human",
                    handoff_reason=reason,
                )
                self.lead_service.notification_service.notify_handoff(
                    clinic_config=active_config,
                    user_phone=bot_response.lead_fields.phone or current_lead.phone,
                    reason=reason,
                    last_message=cleaned_text,
                    patient_name=bot_response.lead_fields.name or current_lead.name,
                    clinic_id=conv.clinic_id or clinic_id,
                    conversation_id=conv.id,
                    lead_id=updated_lead.id if updated_lead else (conv.lead.id if conv.lead else None),
                    pending_notifications=pending_notifications,
                )

            # 16. Handle opt-out in LLM response
            if bot_response.intent == "opt_out":
                repo.update_conversation_status(conv.id, status="opted_out")

            # 17. Handle 2 consecutive unrecognized turns (thread-safe counter)
            handoff_twice = False
            with self._unrecognized_lock:
                count = self.consecutive_unrecognized.get(session_id, 0)
                if bot_response.intent == "other" and not bot_response.handoff:
                    count += 1
                    if (
                        session_id not in self.consecutive_unrecognized
                        and len(self.consecutive_unrecognized) >= MAX_UNRECOGNIZED_KEYS
                    ):
                        self.consecutive_unrecognized.pop(next(iter(self.consecutive_unrecognized)), None)
                    self.consecutive_unrecognized[session_id] = count
                    if count >= 2:
                        handoff_twice = True
                else:
                    self.consecutive_unrecognized.pop(session_id, None)

            if handoff_twice:
                bot_response.handoff = True
                bot_response.handoff_reason = "not_understood_twice"
                bot_response.reply = (
                    "Não consegui compreender perfeitamente a sua solicitação. "
                    "Para te dar o melhor atendimento, estou transferindo seu contato "
                    "para um de nossos atendentes humanos continuar por aqui!"
                )
                repo.update_conversation_status(
                    conv.id,
                    status="human",
                    handoff_reason="not_understood_twice",
                )
                self.lead_service.notification_service.notify_handoff(
                    clinic_config=active_config,
                    user_phone=current_lead.phone,
                    reason="not_understood_twice",
                    last_message=cleaned_text,
                    patient_name=current_lead.name,
                    clinic_id=conv.clinic_id or clinic_id,
                    conversation_id=conv.id,
                    lead_id=updated_lead.id if updated_lead else (conv.lead.id if conv.lead else None),
                    pending_notifications=pending_notifications,
                )

            return bot_response

        finally:
            if close_db:
                db.close()

    def _call_llm_with_retry(
        self,
        system_instruction: str,
        messages: list[LLMMessage],
        current_lead: LeadFields,
    ) -> BotResponse:
        """Call LLM with 1 retry ONLY on JSON/schema parsing failures, falling back safely."""
        try:
            raw_output = self.llm_provider.generate_response(
                system_instruction=system_instruction,
                messages=messages,
                response_schema=BotResponse,
            )
            return parse_bot_response(raw_output)
        except LLMProviderError as provider_error:
            logger.error(
                "Provedor LLM indisponível após retries e fallback: %s. Acionando resposta segura.",
                provider_error,
            )
            return get_safe_fallback_response(reason="llm_unavailable", current_lead=current_lead)
        except Exception as first_error:
            logger.warning(
                "Primeira tentativa de geração/parse falhou: %s. Tentando novamente...",
                first_error,
            )

        # Retry once only for non-provider failures (e.g. malformed JSON from model output)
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
        except LLMProviderError as provider_error:
            logger.error(
                "Provedor LLM indisponível na segunda tentativa: %s. Acionando resposta segura.",
                provider_error,
            )
            return get_safe_fallback_response(reason="llm_unavailable", current_lead=current_lead)
        except Exception as second_error:
            logger.error(
                "Segunda tentativa falhou: %s. Acionando resposta segura e transbordo.",
                second_error,
            )
            return get_safe_fallback_response(reason="llm_json_error", current_lead=current_lead)
