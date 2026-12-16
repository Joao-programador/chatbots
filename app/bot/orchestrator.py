"""Conversation orchestrator managing persistent database state, history, guardrails, handoff, audio, and leads."""

import logging
import re
import threading
import unicodedata
from typing import Callable

from sqlalchemy.orm import Session

from app.bot.clinic_config import ClinicConfig, load_clinic_config
from app.bot.guardrails import check_input_guardrails, enforce_price_guardrail
from app.bot.handoff import detect_handoff_trigger, is_reactivation_command
from app.bot.parser import get_safe_fallback_response, parse_bot_response
from app.bot.prompt_builder import build_system_prompt
from app.bot.rate_limiter import InMemoryRateLimiter
from app.bot.schemas import BotResponse, LeadFields
from app.calendar.base import CalendarProvider, SlotOption
from app.calendar.factory import get_calendar_provider
from app.db.database import SessionLocal
from app.db.models import AppointmentModel, ConversationModel, ensure_utc, utc_now
from app.db.repository import ChatbotRepository, is_sandbox_session
from app.llm.base import LLMMessage, LLMProvider, LLMProviderError
from app.llm.factory import get_llm_provider
from app.services.lead_service import LeadService, PendingNotification, mask_phone
from app.services.scheduling_service import SchedulingService, format_appointment_datetime_pt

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


def _strip_accents_lower(text: str) -> str:
    """Normalize Portuguese accents and casing for deterministic matching."""
    norm = unicodedata.normalize("NFKD", (text or "").strip())
    return "".join(ch for ch in norm if not unicodedata.combining(ch)).lower()


def _is_explicit_opt_out(text: str) -> bool:
    """Return True only when user explicitly commands or requests terminating bot contact."""
    cleaned = re.sub(r"[.!?,;:\s]+$", "", text.strip().lower()).strip()
    if not cleaned:
        return False
    if cleaned in _EXACT_OPT_OUT_COMMANDS:
        return True
    return bool(_EXPLICIT_OPT_OUT_PHRASE_RE.search(cleaned))


_REMINDER_CONFIRM_TOKENS = frozenset(
    {"1", "sim", "confirmo", "confirmar", "confirmado", "confirmar presenca", "vou sim", "estarei la", "ok"}
)
_REMINDER_RESCHEDULE_TOKENS = frozenset(
    {"2", "remarcar", "reagendar", "quero remarcar", "preciso remarcar", "remarcar / cancelar", "remarcar/cancelar"}
)
_REMINDER_CANCEL_TOKENS = frozenset(
    {"cancelar", "cancelar consulta", "cancelar agendamento", "desmarcar", "nao vou poder ir", "nao poderei ir"}
)
_EXPLICIT_APPT_CONFIRM_PHRASES = frozenset(
    {"confirmar consulta", "confirmar agendamento", "confirmar presenca", "confirmo minha consulta"}
)
_EXPLICIT_APPT_CANCEL_PHRASES = frozenset(
    {
        "cancelar consulta",
        "cancelar agendamento",
        "cancelar minha consulta",
        "desmarcar consulta",
        "desmarcar agendamento",
        "desmarcar minha consulta",
    }
)


def _infer_requested_service(
    clinic_config: ClinicConfig,
    current_lead: LeadFields,
    user_text: str,
) -> str | None:
    """Infer the service name from the lead state or current patient message for slot duration matching."""
    if current_lead.desired_service and current_lead.desired_service.strip():
        return current_lead.desired_service.strip()
    normalized_text = _strip_accents_lower(user_text)
    if not normalized_text:
        return None
    for svc in clinic_config.services:
        svc_norm = _strip_accents_lower(svc.name)
        if svc_norm and svc_norm in normalized_text:
            return svc.name
        # Match significant root tokens (e.g. "botox", "limpeza", "clareamento")
        tokens = [t for t in re.split(r"[^a-z0-9]+", svc_norm) if len(t) >= 5]
        if any(tok in normalized_text for tok in tokens):
            return svc.name
    return None


class ConversationOrchestrator:
    """Orchestrates conversations, LLM calls, retries, guardrails, handoff triggers, and DB persistence."""

    def __init__(
        self,
        clinic_config: ClinicConfig | None = None,
        llm_provider: LLMProvider | None = None,
        session_factory: Callable[[], Session] | None = None,
        lead_service: LeadService | None = None,
        rate_limiter: InMemoryRateLimiter | None = None,
        scheduling_service: SchedulingService | None = None,
        calendar_provider: CalendarProvider | None = None,
    ):
        self.clinic_config = clinic_config or load_clinic_config()
        self.llm_provider = llm_provider or get_llm_provider()
        self.session_factory = session_factory or SessionLocal
        self.lead_service = lead_service or LeadService()
        self.rate_limiter = rate_limiter or InMemoryRateLimiter(max_requests=20, window_seconds=60)
        self.scheduling_service = scheduling_service or SchedulingService(self.lead_service.notification_service)
        self.calendar_provider = calendar_provider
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
        booking_events: list[dict] | None = None,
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
                booking_events=booking_events,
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
        booking_events: list[dict] | None = None,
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

            # 7.5. Deterministic reminder / appointment reply check BEFORE generic opt-out
            is_sandbox = is_sandbox_session(session_id)
            active_appts = repo.list_active_appointments_for_patient(
                clinic_id=conv.clinic_id or clinic_id,
                clinic_name=active_config.clinic.name,
                patient_phone=current_lead.phone or conv.user_phone,
                conversation_id=conv.id,
                is_sandbox=is_sandbox,
            )
            reminder_bot_resp = self._handle_deterministic_appointment_reply(
                db=db,
                repo=repo,
                conv=conv,
                active_config=active_config,
                clinic_id=conv.clinic_id or clinic_id,
                cleaned_text=cleaned_text,
                external_message_id=external_message_id,
                current_lead=current_lead,
                active_appts=active_appts,
                is_sandbox=is_sandbox,
                pending_notifications=pending_notifications,
                booking_events=booking_events,
            )
            if reminder_bot_resp is not None:
                return reminder_bot_resp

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

            # 10. Query real available calendar slots (sandbox uses isolated test calendar)
            inferred_service = _infer_requested_service(active_config, current_lead, cleaned_text)
            available_slots = self.scheduling_service.get_available_slots(
                db=db,
                clinic_config=active_config,
                clinic_id=conv.clinic_id or clinic_id,
                service_name=inferred_service,
                is_sandbox=is_sandbox,
                max_slots=6,
                calendar_provider=self.calendar_provider,
            )
            active_appts_context = [
                {
                    "id": appt.id,
                    "service_name": appt.service_name,
                    "label": format_appointment_datetime_pt(
                        ensure_utc(appt.starts_at) or appt.starts_at,
                        active_config.clinic.timezone,
                    )[2],
                    "status": appt.status,
                }
                for appt in active_appts
            ]

            # 11. Build system prompt with real calendar slots
            system_prompt = build_system_prompt(
                clinic_config=active_config,
                current_lead=current_lead,
                is_first_message=is_first_message,
                user_phone=conv.user_phone,
                available_slots=available_slots,
                active_appointments=active_appts_context,
            )

            # Convert database messages to LLMMessage
            llm_messages = [LLMMessage(role=m.role, content=m.content) for m in recent_db_messages]

            # 12. Call LLM with retry
            bot_response = self._call_llm_with_retry(
                system_instruction=system_prompt,
                messages=llm_messages,
                current_lead=current_lead,
            )

            # 13. Enforce post-LLM price guardrail (block any invented R$ values not in YAML)
            bot_response.reply = enforce_price_guardrail(bot_response.reply, active_config)

            # 13.5. Enforce anti-hallucination slot check & persist pre-booking when patient picks a verified slot
            self._apply_booking_request(
                db=db,
                repo=repo,
                conv=conv,
                active_config=active_config,
                clinic_id=conv.clinic_id or clinic_id,
                current_lead=current_lead,
                bot_response=bot_response,
                available_slots=available_slots,
                active_appts=active_appts,
                inferred_service=inferred_service,
                is_sandbox=is_sandbox,
                pending_notifications=pending_notifications,
                booking_events=booking_events,
            )

            # 14. Persist assistant reply to database
            repo.add_message(
                conversation_id=conv.id,
                role="model",
                content=bot_response.reply,
            )

            # 15. Update lead qualification in database and check completion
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

    def _handle_deterministic_appointment_reply(
        self,
        *,
        db: Session,
        repo: ChatbotRepository,
        conv: ConversationModel,
        active_config: ClinicConfig,
        clinic_id: int | None,
        cleaned_text: str,
        external_message_id: str | None,
        current_lead: LeadFields,
        active_appts: list[AppointmentModel],
        is_sandbox: bool,
        pending_notifications: list[PendingNotification] | None,
        booking_events: list[dict] | None,
    ) -> BotResponse | None:
        """Handle patient replies to 24h/2h reminders (confirm, reschedule, cancel) deterministically."""
        if not active_appts:
            return None

        normalized = re.sub(r"[.!?,;:\s]+$", "", _strip_accents_lower(cleaned_text)).strip()
        if not normalized:
            return None

        pending_reminder_pair = None
        for appt in active_appts:
            for rem in sorted(appt.reminders, key=lambda r: r.id, reverse=True):
                if rem.status in {"sent", "delivered", "read", "retried_template"} and rem.responded_at is None:
                    pending_reminder_pair = (appt, rem)
                    break
            if pending_reminder_pair is not None:
                break

        action: str | None = None
        target_appt: AppointmentModel | None = pending_reminder_pair[0] if pending_reminder_pair else None
        target_rem = pending_reminder_pair[1] if pending_reminder_pair else None

        if pending_reminder_pair is not None:
            if normalized in _REMINDER_CONFIRM_TOKENS:
                action = "confirm"
            elif normalized in _REMINDER_RESCHEDULE_TOKENS:
                action = "reschedule"
            elif normalized in _REMINDER_CANCEL_TOKENS:
                action = "cancel"
        else:
            if normalized in _EXPLICIT_APPT_CONFIRM_PHRASES:
                action = "confirm"
                target_appt = active_appts[0]
            elif normalized in _EXPLICIT_APPT_CANCEL_PHRASES:
                action = "cancel"
                target_appt = active_appts[0]

        if action is None or target_appt is None:
            return None

        date_str, time_str, slot_label = format_appointment_datetime_pt(
            ensure_utc(target_appt.starts_at) or target_appt.starts_at,
            active_config.clinic.timezone,
        )

        if action == "confirm":
            repo.update_appointment(target_appt.id, status="confirmed_by_patient")
            if target_rem is not None:
                repo.update_reminder_status(target_rem.id, patient_response="confirmed", responded_at=utc_now())
            if target_appt.external_event_id and not target_appt.is_sandbox:
                try:
                    provider = self.calendar_provider or get_calendar_provider(
                        active_config,
                        db=db,
                        clinic_id=clinic_id,
                        clinic_name=active_config.clinic.name,
                        is_sandbox=False,
                    )
                    provider.update_event_status_marker(target_appt.external_event_id, "[Confirmado]")
                except Exception as err:
                    logger.warning("Não foi possível atualizar marcador no calendário #%d: %s", target_appt.id, err)

            reply = (
                f"Presença confirmada com sucesso! ✅ Esperamos por você para *{target_appt.service_name}* "
                f"em *{date_str} às {time_str}* na *{active_config.clinic.name}*.\n"
                f"📍 Endereço: {active_config.clinic.address}"
            )
            if booking_events is not None:
                booking_events.append({"action": "confirmed_by_patient", "appointment_id": target_appt.id, "label": slot_label})
        elif action == "reschedule":
            repo.update_appointment(target_appt.id, status="reschedule_requested")
            if target_rem is not None:
                repo.update_reminder_status(target_rem.id, patient_response="reschedule", responded_at=utc_now())
            if target_appt.external_event_id and not target_appt.is_sandbox:
                try:
                    provider = self.calendar_provider or get_calendar_provider(
                        active_config,
                        db=db,
                        clinic_id=clinic_id,
                        clinic_name=active_config.clinic.name,
                        is_sandbox=False,
                    )
                    provider.update_event_status_marker(target_appt.external_event_id, "[Remarcação]")
                except Exception as err:
                    logger.warning("Falha ao marcar evento #%d para remarcação: %s", target_appt.id, err)

            new_slots = self.scheduling_service.get_available_slots(
                db=db,
                clinic_config=active_config,
                clinic_id=clinic_id,
                service_name=target_appt.service_name,
                is_sandbox=is_sandbox,
                max_slots=4,
                calendar_provider=self.calendar_provider,
            )
            self.lead_service.notification_service.notify_booking_request(
                active_config,
                patient_name=target_appt.patient_name or current_lead.name,
                user_phone=target_appt.patient_phone or current_lead.phone,
                service_name=target_appt.service_name,
                slot_label=slot_label,
                is_reschedule=True,
                clinic_id=clinic_id,
                conversation_id=conv.id,
                lead_id=conv.lead.id if conv.lead else None,
                pending_notifications=pending_notifications,
            )
            if new_slots:
                options_text = "\n".join(f"• {s.label}" for s in new_slots[:4])
                reply = (
                    f"Sem problemas! Vamos remarcar sua consulta de *{target_appt.service_name}* "
                    f"(anteriormente em {slot_label}).\n\n"
                    f"Estes são os próximos horários livres na agenda:\n{options_text}\n\n"
                    "Qual deles fica melhor para você? Assim que escolher, envio para a recepção confirmar!"
                )
            else:
                reply = (
                    f"Registrei seu pedido de remarcação para *{target_appt.service_name}* e avisei nossa recepção. "
                    "No momento não encontrei horários livres na janela padrão, mas nossa equipe entrará em contato com você!"
                )
            if booking_events is not None:
                booking_events.append({"action": "reschedule_requested", "appointment_id": target_appt.id, "label": slot_label})
        else:
            repo.update_appointment(target_appt.id, status="cancelled_by_patient")
            if target_rem is not None:
                repo.update_reminder_status(target_rem.id, patient_response="cancelled", responded_at=utc_now())
            repo.skip_pending_reminders_for_appointment(target_appt.id, reason="cancelled_by_patient")
            if target_appt.external_event_id and not target_appt.is_sandbox:
                try:
                    provider = self.calendar_provider or get_calendar_provider(
                        active_config,
                        db=db,
                        clinic_id=clinic_id,
                        clinic_name=active_config.clinic.name,
                        is_sandbox=False,
                    )
                    provider.cancel_event(target_appt.external_event_id)
                except Exception as err:
                    logger.warning("Falha ao remover evento cancelado #%d: %s", target_appt.id, err)

            self.lead_service.notification_service.notify_booking_request(
                active_config,
                patient_name=target_appt.patient_name or current_lead.name,
                user_phone=target_appt.patient_phone or current_lead.phone,
                service_name=target_appt.service_name,
                slot_label=slot_label,
                is_cancel=True,
                clinic_id=clinic_id,
                conversation_id=conv.id,
                lead_id=conv.lead.id if conv.lead else None,
                pending_notifications=pending_notifications,
            )
            reply = (
                f"Seu agendamento de *{target_appt.service_name}* em *{date_str} às {time_str}* foi cancelado conforme solicitado. "
                f"Lembrando nossa política: {active_config.clinic.cancellation_policy}\n"
                "Se quiser escolher uma nova data no futuro, estou por aqui!"
            )
            if booking_events is not None:
                booking_events.append({"action": "cancelled_by_patient", "appointment_id": target_appt.id, "label": slot_label})

        repo.add_message(
            conversation_id=conv.id,
            role="user",
            content=cleaned_text,
            external_message_id=external_message_id,
        )
        repo.add_message(conversation_id=conv.id, role="model", content=reply)
        return BotResponse(
            reply=reply,
            intent="scheduling",
            lead_fields=current_lead,
            handoff=False,
            handoff_reason=None,
        )

    def _apply_booking_request(
        self,
        *,
        db: Session,
        repo: ChatbotRepository,
        conv: ConversationModel,
        active_config: ClinicConfig,
        clinic_id: int | None,
        current_lead: LeadFields,
        bot_response: BotResponse,
        available_slots: list[SlotOption],
        active_appts: list[AppointmentModel],
        inferred_service: str | None,
        is_sandbox: bool,
        pending_notifications: list[PendingNotification] | None,
        booking_events: list[dict] | None,
    ) -> None:
        """Validate LLM booking_request against real slots (anti-hallucination) and persist pre-bookings."""
        req = bot_response.booking_request
        if req.action in {"pre_book", "reschedule"}:
            if not req.selected_slot_iso:
                req.action = "none"
                return

            matched_slot = SchedulingService.validate_selected_slot(
                req.selected_slot_iso,
                available_slots,
                timezone_name=active_config.clinic.timezone,
            )
            if matched_slot is None:
                # Deterministic anti-hallucination guard: never allow unverified slots
                req.action = "none"
                req.selected_slot_iso = None
                if available_slots:
                    options_text = "\n".join(f"• {s.label}" for s in available_slots[:4])
                    bot_response.reply = (
                        "Esse horário exato não está disponível na nossa agenda atual. "
                        f"Confira os horários livres reais no momento:\n{options_text}\n\n"
                        "Qual dessas opções você prefere para eu enviar o pré-agendamento à recepção?"
                    )
                else:
                    bot_response.reply = (
                        "No momento não há horários livres na janela da agenda automática. "
                        "Posso transferir seu contato para a recepção verificar um encaixe para você?"
                    )
                return

            service_name = (
                (req.service_name or "").strip()
                or (bot_response.lead_fields.desired_service or "").strip()
                or (current_lead.desired_service or "").strip()
                or inferred_service
                or "Avaliação / Consulta"
            )
            if not bot_response.lead_fields.desired_service:
                bot_response.lead_fields.desired_service = service_name

            patient_name = bot_response.lead_fields.name or current_lead.name
            patient_phone = bot_response.lead_fields.phone or current_lead.phone or conv.user_phone or conv.session_id

            reschedule_source_id: int | None = None
            if req.action == "reschedule" and active_appts:
                prioritized = next(
                    (a for a in active_appts if a.status == "reschedule_requested"),
                    active_appts[0],
                )
                reschedule_source_id = prioritized.id

            appt, created = self.scheduling_service.create_pre_booking(
                repo=repo,
                clinic_config=active_config,
                clinic_id=clinic_id,
                conversation_id=conv.id,
                lead_id=conv.lead.id if conv.lead else None,
                patient_name=patient_name,
                patient_phone=patient_phone,
                service_name=service_name,
                slot=matched_slot,
                is_sandbox=is_sandbox,
                rescheduled_from_id=reschedule_source_id,
                notes=req.notes,
                pending_notifications=pending_notifications,
            )
            if created and booking_events is not None:
                booking_events.append(
                    {
                        "action": "reschedule_pre_book" if reschedule_source_id else "pre_book",
                        "appointment_id": appt.id,
                        "label": matched_slot.label,
                        "service_name": service_name,
                    }
                )
        elif req.action == "cancel" and active_appts:
            target = active_appts[0]
            _, _, slot_label = format_appointment_datetime_pt(
                ensure_utc(target.starts_at) or target.starts_at,
                active_config.clinic.timezone,
            )
            repo.update_appointment(target.id, status="cancelled_by_patient")
            repo.skip_pending_reminders_for_appointment(target.id, reason="cancelled_by_patient")
            if target.external_event_id and not target.is_sandbox:
                try:
                    provider = self.calendar_provider or get_calendar_provider(
                        active_config,
                        db=db,
                        clinic_id=clinic_id,
                        clinic_name=active_config.clinic.name,
                        is_sandbox=False,
                    )
                    provider.cancel_event(target.external_event_id)
                except Exception as err:
                    logger.warning("Falha ao remover evento cancelado #%d: %s", target.id, err)
            self.lead_service.notification_service.notify_booking_request(
                active_config,
                patient_name=target.patient_name or current_lead.name,
                user_phone=target.patient_phone or current_lead.phone,
                service_name=target.service_name,
                slot_label=slot_label,
                is_cancel=True,
                clinic_id=clinic_id,
                conversation_id=conv.id,
                lead_id=conv.lead.id if conv.lead else None,
                pending_notifications=pending_notifications,
            )
            if booking_events is not None:
                booking_events.append({"action": "cancelled_by_patient", "appointment_id": target.id, "label": slot_label})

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
