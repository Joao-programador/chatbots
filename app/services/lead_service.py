"""Service for lead qualification, LGPD privacy masking, and active clinic notifications."""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.bot.clinic_config import ClinicConfig
from app.bot.schemas import LeadFields
from app.config import settings
from app.db.models import LeadModel
from app.db.repository import ChatbotRepository
from app.whatsapp.base import SendMessageResult, WhatsAppGateway, sanitize_template_parameter

logger = logging.getLogger(__name__)

HANDOFF_REASON_LABELS: dict[str, str] = {
    "health_urgency": "Urgência ou dor relatada",
    "complaint": "Reclamação ou insatisfação",
    "human_requested": "Solicitação de atendente humano",
    "price_negotiation": "Negociação de valor ou desconto",
    "human_intervention_from_me": "Intervenção manual da recepção (fromMe)",
    "not_understood_twice": "2 turnos consecutivos sem compreensão",
    "llm_unavailable": "Indisponibilidade momentânea da IA",
    "llm_json_error": "Erro estrutural na resposta da IA",
    "already_handed_off": "Conversa já aguardando atendimento humano",
    "appointment_reschedule": "Solicitação de remarcação de consulta",
    "appointment_cancelled": "Cancelamento de consulta pelo paciente",
}

_STATUS_PRIORITY = {
    "pending": 0,
    "sent": 1,
    "delivered": 2,
    "read": 3,
    "failed": 4,
    "retried_template": 5,
    "skipped": 5,
}


@dataclass
class PendingNotification:
    """Deferred active WhatsApp alert prepared synchronously and dispatched asynchronously via gateway."""

    event_type: str  # "handoff" | "qualified_lead" | "booking_request"
    clinic_config: ClinicConfig
    clinic_id: int | None
    conversation_id: int | None
    lead_id: int | None
    text_message: str
    template_name: str
    template_language: str
    template_params: list[str]


@dataclass
class PatientDispatchResult:
    """Outcome of sending a patient-facing WhatsApp message (confirmation or reminder) with 131047 fallback."""

    success: bool
    delivery_mode: str = "text"  # "text" | "template" | "template_fallback"
    message_id: str | None = None
    error_code: int | None = None
    error_message: str | None = None


@dataclass
class NotificationDispatchSummary:
    """Aggregated non-secret outcome of active reception notification dispatches."""

    attempted: int = 0
    sent: int = 0
    template_fallbacks: int = 0
    failed: int = 0
    skipped_disabled: int = 0
    blocked_simulator_flag: bool = False
    logs: list[dict] = field(default_factory=list)


def mask_phone(phone: str | None) -> str:
    """Mask phone number for safe logging in compliance with LGPD (e.g. 5511*****8888)."""
    if not phone or len(phone) < 8:
        return "***"
    return f"{phone[:4]}*****{phone[-4:]}"


def mask_name(name: str | None) -> str:
    """Mask patient name for safe logging in compliance with LGPD (e.g. Maria S. ***)."""
    if not name:
        return "***"
    parts = name.strip().split()
    if len(parts) == 1:
        return f"{parts[0][0]}***"
    return f"{parts[0]} {parts[1][0]}. ***"


class NotificationService:
    """Handles alert formatting and active Meta Cloud API dispatching to clinic reception staff."""

    @staticmethod
    def resolve_template_config(clinic_config: ClinicConfig, event_type: str) -> tuple[str, str]:
        """Resolve per-clinic Meta template name and language with global settings fallback."""
        clinic = clinic_config.clinic
        if event_type == "handoff":
            name = (clinic.handoff_template_name or "").strip() or settings.meta_handoff_template_name
        elif event_type == "booking_confirmed":
            name = (
                (getattr(clinic, "booking_confirmation_template_name", "") or "").strip()
                or settings.meta_booking_confirmation_template_name
            )
        elif event_type in {"reminder_24h", "reminder_2h"}:
            name = (getattr(clinic, "reminder_template_name", "") or "").strip() or settings.meta_reminder_template_name
        else:
            name = (clinic.lead_template_name or "").strip() or settings.meta_lead_template_name
        lang = (clinic.template_language or "").strip() or settings.meta_template_language or "pt_BR"
        return name, lang

    @staticmethod
    def build_team_template_params(clinic_name: str, lead: LeadModel) -> list[str]:
        """Build ordered positional Meta template parameters for alerta_novo_lead_clinica."""
        return [
            sanitize_template_parameter(clinic_name, fallback="Clínica"),
            sanitize_template_parameter(lead.name, fallback="Não informado"),
            sanitize_template_parameter(lead.phone, fallback="Não informado"),
            sanitize_template_parameter(lead.desired_service, fallback="A definir"),
        ]

    @staticmethod
    def build_handoff_template_params(
        clinic_name: str,
        user_phone: str | None,
        reason: str,
        last_message: str,
        patient_name: str | None = None,
    ) -> list[str]:
        """Build ordered positional Meta template parameters for alerta_transbordo_clinica."""
        reason_label = HANDOFF_REASON_LABELS.get(reason, reason)
        return [
            sanitize_template_parameter(clinic_name, fallback="Clínica"),
            sanitize_template_parameter(patient_name, fallback="Não identificado"),
            sanitize_template_parameter(user_phone, fallback="Não informado"),
            sanitize_template_parameter(reason_label, fallback="Atendimento humano"),
            sanitize_template_parameter(last_message, fallback="Mensagem recebida", max_length=200),
        ]

    @staticmethod
    def format_team_notification(clinic_name: str, lead: LeadModel) -> str:
        """Format the notification message sent to the clinic team WhatsApp."""
        return (
            f"🔔 *NOVO LEAD QUALIFICADO!*\n\n"
            f"🏥 *Clínica:* {clinic_name}\n"
            f"👤 *Paciente:* {lead.name or 'Não informado'}\n"
            f"📱 *Telefone:* {lead.phone or 'Não informado'} (Confirmado)\n"
            f"🩺 *Serviço de Interesse:* {lead.desired_service or 'A definir'}\n"
            f"📅 *Recebido em:* {lead.created_at.strftime('%d/%m/%Y às %H:%M')}\n\n"
            f"👉 *Ação recomendada:* Entrar em contato para agendar a consulta!"
        )

    @staticmethod
    def format_handoff_notification(
        clinic_name: str,
        user_phone: str | None,
        reason: str,
        last_message: str,
        patient_name: str | None = None,
    ) -> str:
        """Format the alert sent to clinic staff when a conversation requires human handoff."""
        reason_label = HANDOFF_REASON_LABELS.get(reason, reason)
        return (
            f"🚨 *ATENÇÃO: TRANSBORDO HUMANO SOLICITADO*\n\n"
            f"🏥 *Clínica:* {clinic_name}\n"
            f"👤 *Paciente:* {patient_name or 'Não identificado'}\n"
            f"📱 *Telefone:* {user_phone or 'Não informado'}\n"
            f"⚠️ *Motivo:* {reason_label}\n"
            f'💬 *Última mensagem:* "{last_message}"\n\n'
            f"👉 *O robô foi pausado para este contato.* Assuma a conversa no WhatsApp!"
        )

    @staticmethod
    def format_booking_request_notification(
        *,
        clinic_name: str,
        patient_name: str | None,
        user_phone: str | None,
        service_name: str,
        slot_label: str,
        is_reschedule: bool = False,
        is_cancel: bool = False,
    ) -> str:
        """Format the alert sent to clinic reception when a patient requests, reschedules, or cancels a booking."""
        if is_cancel:
            header = "❌ *CANCELAMENTO DE CONSULTA PELO PACIENTE*"
            action_line = "👉 *Ação recomendada:* Liberar o horário e acompanhar na aba *Agendamentos*."
        elif is_reschedule:
            header = "🔄 *PEDIDO DE REMARCAÇÃO DE CONSULTA*"
            action_line = "👉 *Ação recomendada:* Acesse a aba *Agendamentos* no painel para confirmar o novo horário."
        else:
            header = "📅 *NOVO PRÉ-AGENDAMENTO SOLICITADO!*"
            action_line = "👉 *Ação recomendada:* Acesse a aba *Agendamentos* e clique em *Confirmar* para avisar o paciente."

        return (
            f"{header}\n\n"
            f"🏥 *Clínica:* {clinic_name}\n"
            f"👤 *Paciente:* {patient_name or 'Não informado'}\n"
            f"📱 *Telefone:* {user_phone or 'Não informado'}\n"
            f"🩺 *Serviço:* {service_name or 'A definir'}\n"
            f"🕒 *Horário:* {slot_label}\n\n"
            f"{action_line}"
        )

    @staticmethod
    def build_booking_template_params(
        *,
        clinic_name: str,
        patient_name: str | None,
        user_phone: str | None,
        service_name: str,
        slot_label: str,
    ) -> list[str]:
        """Build 4 positional parameters compatible with alerta_novo_lead_clinica when 131047 triggers."""
        return [
            sanitize_template_parameter(clinic_name, fallback="Clínica"),
            sanitize_template_parameter(patient_name, fallback="Não informado"),
            sanitize_template_parameter(user_phone, fallback="Não informado"),
            sanitize_template_parameter(f"{service_name} — {slot_label}", fallback="Agendamento"),
        ]

    def notify_booking_request(
        self,
        clinic_config: ClinicConfig,
        *,
        patient_name: str | None,
        user_phone: str | None,
        service_name: str,
        slot_label: str,
        is_reschedule: bool = False,
        is_cancel: bool = False,
        clinic_id: int | None = None,
        conversation_id: int | None = None,
        lead_id: int | None = None,
        pending_notifications: list[PendingNotification] | None = None,
    ) -> bool:
        """Log LGPD-safe booking alert and enqueue active WhatsApp dispatch to reception."""
        target_phone = clinic_config.clinic.notification_phone
        alert_text = self.format_booking_request_notification(
            clinic_name=clinic_config.clinic.name,
            patient_name=patient_name,
            user_phone=user_phone,
            service_name=service_name,
            slot_label=slot_label,
            is_reschedule=is_reschedule,
            is_cancel=is_cancel,
        )
        logger.info(
            "Alerta agendamento -> Equipe (%s): %s | Paciente: %s | Tel: %s",
            mask_phone(target_phone),
            alert_text.splitlines()[0],
            mask_name(patient_name),
            mask_phone(user_phone),
        )
        if pending_notifications is not None:
            tpl_name, tpl_lang = self.resolve_template_config(clinic_config, "booking_request")
            pending_notifications.append(
                PendingNotification(
                    event_type="booking_request",
                    clinic_config=clinic_config,
                    clinic_id=clinic_id,
                    conversation_id=conversation_id,
                    lead_id=lead_id,
                    text_message=alert_text,
                    template_name=tpl_name,
                    template_language=tpl_lang,
                    template_params=self.build_booking_template_params(
                        clinic_name=clinic_config.clinic.name,
                        patient_name=patient_name,
                        user_phone=user_phone,
                        service_name=service_name,
                        slot_label=slot_label,
                    ),
                )
            )
        return True

    def notify_team(
        self,
        clinic_config: ClinicConfig,
        lead: LeadModel,
        *,
        clinic_id: int | None = None,
        conversation_id: int | None = None,
        pending_notifications: list[PendingNotification] | None = None,
    ) -> bool:
        """Log LGPD-safe qualified lead alert and enqueue active WhatsApp dispatch when requested."""
        target_phone = clinic_config.clinic.notification_phone
        message_text = self.format_team_notification(clinic_config.clinic.name, lead)

        logger.info(
            "Notificando equipe (%s): %s | Paciente: %s | Tel: %s",
            mask_phone(target_phone),
            message_text.splitlines()[0],
            mask_name(lead.name),
            mask_phone(lead.phone),
        )

        lead.team_notified = True
        if pending_notifications is not None:
            tpl_name, tpl_lang = self.resolve_template_config(clinic_config, "qualified_lead")
            pending_notifications.append(
                PendingNotification(
                    event_type="qualified_lead",
                    clinic_config=clinic_config,
                    clinic_id=clinic_id or getattr(lead, "clinic_id", None),
                    conversation_id=conversation_id or getattr(lead, "conversation_id", None),
                    lead_id=getattr(lead, "id", None),
                    text_message=message_text,
                    template_name=tpl_name,
                    template_language=tpl_lang,
                    template_params=self.build_team_template_params(clinic_config.clinic.name, lead),
                )
            )
        return True

    def notify_handoff(
        self,
        clinic_config: ClinicConfig,
        user_phone: str | None,
        reason: str,
        last_message: str,
        patient_name: str | None = None,
        *,
        clinic_id: int | None = None,
        conversation_id: int | None = None,
        lead_id: int | None = None,
        pending_notifications: list[PendingNotification] | None = None,
    ) -> bool:
        """Log LGPD-safe urgent handoff alert and enqueue active WhatsApp dispatch when requested."""
        target_phone = clinic_config.clinic.notification_phone
        alert_text = self.format_handoff_notification(
            clinic_name=clinic_config.clinic.name,
            user_phone=user_phone,
            reason=reason,
            last_message=last_message,
            patient_name=patient_name,
        )

        logger.warning(
            "Transbordo humano acionado -> Equipe (%s): %s | Motivo: %s | Paciente: %s | Tel: %s",
            mask_phone(target_phone),
            alert_text.splitlines()[0],
            reason,
            mask_name(patient_name),
            mask_phone(user_phone),
        )
        if pending_notifications is not None:
            tpl_name, tpl_lang = self.resolve_template_config(clinic_config, "handoff")
            pending_notifications.append(
                PendingNotification(
                    event_type="handoff",
                    clinic_config=clinic_config,
                    clinic_id=clinic_id,
                    conversation_id=conversation_id,
                    lead_id=lead_id,
                    text_message=alert_text,
                    template_name=tpl_name,
                    template_language=tpl_lang,
                    template_params=self.build_handoff_template_params(
                        clinic_name=clinic_config.clinic.name,
                        user_phone=user_phone,
                        reason=reason,
                        last_message=last_message,
                        patient_name=patient_name,
                    ),
                )
            )
        return True

    async def _send_template_and_log(
        self,
        *,
        repo: ChatbotRepository,
        gateway: WhatsAppGateway,
        recipient_phone: str,
        clinic_name: str,
        clinic_id: int | None,
        conversation_id: int | None,
        lead_id: int | None,
        event_type: str,
        trigger_source: str,
        template_name: str,
        template_language: str,
        template_params: list[str],
        meta_phone_number_id: str | None,
        fallback_from_log_id: int | None = None,
    ) -> tuple[SendMessageResult, object]:
        """Execute send_template_message safely and persist its NotificationLogModel record."""
        try:
            res = await gateway.send_template_message(
                to_phone=recipient_phone,
                template_name=template_name,
                language_code=template_language,
                body_params=template_params,
            )
        except Exception as err:
            res = SendMessageResult(success=False, error=str(err))

        log_row = repo.create_notification_log(
            clinic_name=clinic_name,
            clinic_id=clinic_id,
            conversation_id=conversation_id,
            lead_id=lead_id,
            event_type=event_type,
            trigger_source=trigger_source,
            recipient_phone=recipient_phone,
            delivery_mode="template",
            template_name=template_name,
            template_language=template_language,
            template_parameters=template_params,
            status="sent" if res.success else "failed",
            meta_message_id=res.message_id,
            meta_phone_number_id=meta_phone_number_id,
            error_code=res.error_code,
            error_message=res.error,
            fallback_from_log_id=fallback_from_log_id,
        )
        return res, log_row

    async def dispatch_pending_notifications(
        self,
        notifications: list[PendingNotification],
        *,
        gateway: WhatsAppGateway,
        db: Session,
        meta_phone_number_id: str | None = None,
        trigger_source: str = "whatsapp",
        event_recorder: Callable[..., None] | None = None,
    ) -> NotificationDispatchSummary:
        """Dispatch queued reception alerts via WhatsApp gateway with 131047 template fallback and DB audit."""
        summary = NotificationDispatchSummary()
        if not notifications:
            return summary

        repo = ChatbotRepository(db)
        for item in notifications:
            clinic = item.clinic_config.clinic
            if item.event_type == "handoff":
                is_enabled = clinic.notify_on_handoff
            elif item.event_type == "booking_request":
                is_enabled = bool(getattr(clinic, "notify_on_booking_request", True))
            else:
                is_enabled = clinic.notify_on_qualified_lead
            if not is_enabled:
                summary.skipped_disabled += 1
                continue

            recipients = clinic.notification_phones
            if not recipients:
                logger.warning(
                    "Nenhum telefone de recepção válido configurado para clínica '%s'.",
                    clinic.name,
                )
                continue

            for recipient_phone in recipients:
                summary.attempted += 1
                try:
                    if clinic.notification_use_template_always:
                        tpl_res, _ = await self._send_template_and_log(
                            repo=repo,
                            gateway=gateway,
                            recipient_phone=recipient_phone,
                            clinic_name=clinic.name,
                            clinic_id=item.clinic_id,
                            conversation_id=item.conversation_id,
                            lead_id=item.lead_id,
                            event_type=item.event_type,
                            trigger_source=trigger_source,
                            template_name=item.template_name,
                            template_language=item.template_language,
                            template_params=item.template_params,
                            meta_phone_number_id=meta_phone_number_id,
                        )
                        if tpl_res.success:
                            summary.sent += 1
                        else:
                            summary.failed += 1
                        summary.logs.append(
                            {
                                "to_phone": mask_phone(recipient_phone),
                                "mode": "template",
                                "success": tpl_res.success,
                                "error_code": tpl_res.error_code,
                            }
                        )
                        if event_recorder:
                            event_recorder(
                                "reception_notification",
                                event_type=item.event_type,
                                delivery_mode="template",
                                to_phone=recipient_phone,
                                success=tpl_res.success,
                                message_id=tpl_res.message_id,
                                error_code=tpl_res.error_code,
                                error=tpl_res.error,
                            )
                        continue

                    try:
                        text_res = await gateway.send_text_message(to_phone=recipient_phone, text=item.text_message)
                    except Exception as err:
                        text_res = SendMessageResult(success=False, error=str(err))

                    is_131047 = (not text_res.success) and (text_res.error_code == 131047)
                    initial_status = "sent" if text_res.success else ("retried_template" if is_131047 else "failed")

                    text_log = repo.create_notification_log(
                        clinic_name=clinic.name,
                        clinic_id=item.clinic_id,
                        conversation_id=item.conversation_id,
                        lead_id=item.lead_id,
                        event_type=item.event_type,
                        trigger_source=trigger_source,
                        recipient_phone=recipient_phone,
                        delivery_mode="text",
                        template_name=item.template_name,
                        template_language=item.template_language,
                        template_parameters=item.template_params,
                        status=initial_status,
                        meta_message_id=text_res.message_id,
                        meta_phone_number_id=meta_phone_number_id,
                        error_code=text_res.error_code,
                        error_message=text_res.error,
                    )

                    if text_res.success:
                        summary.sent += 1
                        summary.logs.append(
                            {"to_phone": mask_phone(recipient_phone), "mode": "text", "success": True, "error_code": None}
                        )
                        if event_recorder:
                            event_recorder(
                                "reception_notification",
                                event_type=item.event_type,
                                delivery_mode="text",
                                to_phone=recipient_phone,
                                success=True,
                                message_id=text_res.message_id,
                            )
                    elif is_131047:
                        logger.info(
                            "Erro Meta 131047 (janela 24h) para recepção %s; reenviando via template '%s'.",
                            mask_phone(recipient_phone),
                            item.template_name,
                        )
                        tpl_res, _ = await self._send_template_and_log(
                            repo=repo,
                            gateway=gateway,
                            recipient_phone=recipient_phone,
                            clinic_name=clinic.name,
                            clinic_id=item.clinic_id,
                            conversation_id=item.conversation_id,
                            lead_id=item.lead_id,
                            event_type=item.event_type,
                            trigger_source=trigger_source,
                            template_name=item.template_name,
                            template_language=item.template_language,
                            template_params=item.template_params,
                            meta_phone_number_id=meta_phone_number_id,
                            fallback_from_log_id=text_log.id,
                        )
                        summary.template_fallbacks += 1
                        if tpl_res.success:
                            summary.sent += 1
                        else:
                            summary.failed += 1
                        summary.logs.append(
                            {
                                "to_phone": mask_phone(recipient_phone),
                                "mode": "template_fallback",
                                "success": tpl_res.success,
                                "error_code": tpl_res.error_code,
                            }
                        )
                        if event_recorder:
                            event_recorder(
                                "reception_notification_131047_fallback",
                                event_type=item.event_type,
                                delivery_mode="template",
                                to_phone=recipient_phone,
                                success=tpl_res.success,
                                message_id=tpl_res.message_id,
                                error_code=tpl_res.error_code,
                                error=tpl_res.error,
                            )
                    else:
                        summary.failed += 1
                        summary.logs.append(
                            {
                                "to_phone": mask_phone(recipient_phone),
                                "mode": "text",
                                "success": False,
                                "error_code": text_res.error_code,
                            }
                        )
                        if event_recorder:
                            event_recorder(
                                "reception_notification",
                                event_type=item.event_type,
                                delivery_mode="text",
                                to_phone=recipient_phone,
                                success=False,
                                error_code=text_res.error_code,
                                error=text_res.error,
                            )
                except Exception as err:
                    summary.failed += 1
                    logger.exception(
                        "Erro inesperado ao notificar recepção %s (fail-safe ativo): %s",
                        mask_phone(recipient_phone),
                        err,
                    )

        return summary

    async def dispatch_patient_message(
        self,
        *,
        repo: ChatbotRepository,
        gateway: WhatsAppGateway,
        clinic_config: ClinicConfig,
        clinic_id: int | None,
        conversation_id: int | None,
        lead_id: int | None,
        patient_phone: str,
        event_type: str,
        text_message: str,
        template_name: str,
        template_language: str,
        template_params: list[str],
        force_template: bool = False,
        meta_phone_number_id: str | None = None,
        trigger_source: str = "whatsapp",
    ) -> PatientDispatchResult:
        """Send a patient-facing confirmation or reminder via WhatsApp with 131047 template fallback and DB audit."""
        clinic_name = clinic_config.clinic.name
        if force_template:
            tpl_res, _ = await self._send_template_and_log(
                repo=repo,
                gateway=gateway,
                recipient_phone=patient_phone,
                clinic_name=clinic_name,
                clinic_id=clinic_id,
                conversation_id=conversation_id,
                lead_id=lead_id,
                event_type=event_type,
                trigger_source=trigger_source,
                template_name=template_name,
                template_language=template_language,
                template_params=template_params,
                meta_phone_number_id=meta_phone_number_id,
            )
            return PatientDispatchResult(
                success=tpl_res.success,
                delivery_mode="template",
                message_id=tpl_res.message_id,
                error_code=tpl_res.error_code,
                error_message=tpl_res.error,
            )

        try:
            text_res = await gateway.send_text_message(to_phone=patient_phone, text=text_message)
        except Exception as err:
            text_res = SendMessageResult(success=False, error=str(err))

        is_131047 = (not text_res.success) and (text_res.error_code == 131047)
        initial_status = "sent" if text_res.success else ("retried_template" if is_131047 else "failed")

        text_log = repo.create_notification_log(
            clinic_name=clinic_name,
            clinic_id=clinic_id,
            conversation_id=conversation_id,
            lead_id=lead_id,
            event_type=event_type,
            trigger_source=trigger_source,
            recipient_phone=patient_phone,
            delivery_mode="text",
            template_name=template_name,
            template_language=template_language,
            template_parameters=template_params,
            status=initial_status,
            meta_message_id=text_res.message_id,
            meta_phone_number_id=meta_phone_number_id,
            error_code=text_res.error_code,
            error_message=text_res.error,
        )

        if text_res.success:
            return PatientDispatchResult(
                success=True,
                delivery_mode="text",
                message_id=text_res.message_id,
            )

        if is_131047:
            tpl_res, _ = await self._send_template_and_log(
                repo=repo,
                gateway=gateway,
                recipient_phone=patient_phone,
                clinic_name=clinic_name,
                clinic_id=clinic_id,
                conversation_id=conversation_id,
                lead_id=lead_id,
                event_type=event_type,
                trigger_source=trigger_source,
                template_name=template_name,
                template_language=template_language,
                template_params=template_params,
                meta_phone_number_id=meta_phone_number_id,
                fallback_from_log_id=text_log.id,
            )
            return PatientDispatchResult(
                success=tpl_res.success,
                delivery_mode="template_fallback",
                message_id=tpl_res.message_id,
                error_code=tpl_res.error_code,
                error_message=tpl_res.error,
            )

        return PatientDispatchResult(
            success=False,
            delivery_mode="text",
            message_id=text_res.message_id,
            error_code=text_res.error_code,
            error_message=text_res.error,
        )

    async def process_meta_status_callbacks(
        self,
        statuses: list[dict],
        *,
        db: Session,
        gateway_resolver: Callable[[str | None], WhatsAppGateway],
        event_recorder: Callable[..., None] | None = None,
    ) -> int:
        """Update NotificationLogModel and AppointmentReminderModel statuses from Meta webhook callbacks."""
        if not statuses:
            return 0

        repo = ChatbotRepository(db)
        processed = 0
        for st in statuses:
            msg_id = (st.get("id") or "").strip()
            if not msg_id:
                continue
            log_row = repo.get_notification_by_meta_message_id(msg_id)
            reminder_row = repo.get_reminder_by_meta_message_id(msg_id)
            if log_row is None and reminder_row is None:
                continue

            processed += 1
            raw_status = (st.get("status") or "").strip().lower()
            errors = st.get("errors") or []
            first_err = errors[0] if isinstance(errors, list) and errors and isinstance(errors[0], dict) else {}
            raw_code = first_err.get("code")
            err_code = int(raw_code) if raw_code is not None and str(raw_code).lstrip("-").isdigit() else None
            err_msg = first_err.get("message") or first_err.get("title") or (str(errors) if errors else None)

            if log_row is not None:
                if raw_status == "failed" or errors:
                    if err_code == 131047 and log_row.delivery_mode == "text":
                        if repo.has_template_retry_for_log(log_row.id):
                            continue
                        repo.update_notification_log_status(
                            log_row.id,
                            status="retried_template",
                            error_code=131047,
                            error_message=err_msg or "Meta async 131047 (24h window expired)",
                        )
                        gw = gateway_resolver(log_row.meta_phone_number_id)
                        if log_row.event_type == "handoff":
                            default_tpl = settings.meta_handoff_template_name
                        elif log_row.event_type == "booking_confirmed":
                            default_tpl = settings.meta_booking_confirmation_template_name
                        elif log_row.event_type in {"reminder_24h", "reminder_2h"}:
                            default_tpl = settings.meta_reminder_template_name
                        else:
                            default_tpl = settings.meta_lead_template_name
                        tpl_res, _ = await self._send_template_and_log(
                            repo=repo,
                            gateway=gw,
                            recipient_phone=log_row.recipient_phone,
                            clinic_name=log_row.clinic_name,
                            clinic_id=log_row.clinic_id,
                            conversation_id=log_row.conversation_id,
                            lead_id=log_row.lead_id,
                            event_type=log_row.event_type,
                            trigger_source=log_row.trigger_source,
                            template_name=(log_row.template_name or "").strip() or default_tpl,
                            template_language=(log_row.template_language or "").strip() or settings.meta_template_language,
                            template_params=list(log_row.template_parameters or []),
                            meta_phone_number_id=log_row.meta_phone_number_id,
                            fallback_from_log_id=log_row.id,
                        )
                        if reminder_row is not None:
                            repo.update_reminder_status(
                                reminder_row.id,
                                status="sent" if tpl_res.success else "failed",
                                delivery_mode="template",
                                meta_message_id=tpl_res.message_id or reminder_row.meta_message_id,
                                error_code=tpl_res.error_code,
                                error_message=tpl_res.error,
                            )
                        if event_recorder:
                            event_recorder(
                                "reception_notification_async_131047_fallback",
                                event_type=log_row.event_type,
                                delivery_mode="template",
                                to_phone=log_row.recipient_phone,
                                success=tpl_res.success,
                                message_id=tpl_res.message_id,
                                error_code=tpl_res.error_code,
                                error=tpl_res.error,
                            )
                    else:
                        repo.update_notification_log_status(
                            log_row.id,
                            status="failed",
                            error_code=err_code,
                            error_message=err_msg,
                        )
                elif raw_status in {"sent", "delivered", "read"}:
                    if _STATUS_PRIORITY.get(raw_status, 0) > _STATUS_PRIORITY.get(log_row.status, 0):
                        repo.update_notification_log_status(log_row.id, status=raw_status)

            if reminder_row is not None:
                if raw_status == "failed" or errors:
                    if not (err_code == 131047 and log_row is not None and log_row.delivery_mode == "text"):
                        repo.update_reminder_status(
                            reminder_row.id,
                            status="failed",
                            error_code=err_code,
                            error_message=err_msg,
                        )
                elif raw_status in {"sent", "delivered", "read"}:
                    if _STATUS_PRIORITY.get(raw_status, 0) > _STATUS_PRIORITY.get(reminder_row.status, 0):
                        repo.update_reminder_status(reminder_row.id, status=raw_status)

        return processed


class LeadService:
    """Business logic for qualifying leads and managing completion lifecycle."""

    def __init__(self, notification_service: NotificationService | None = None):
        self.notification_service = notification_service or NotificationService()

    @staticmethod
    def is_lead_complete(lead: LeadFields | LeadModel) -> bool:
        """Check if all 3 mandatory qualification criteria are fulfilled."""
        has_name = bool(lead.name and lead.name.strip())
        has_confirmed_phone = bool(lead.phone_confirmed)
        has_service = bool(lead.desired_service and lead.desired_service.strip())
        return has_name and has_confirmed_phone and has_service

    def process_qualification_turn(
        self,
        repository: ChatbotRepository,
        conversation_id: int,
        clinic_config: ClinicConfig,
        lead_fields: LeadFields,
        clinic_id: int | None = None,
        pending_notifications: list[PendingNotification] | None = None,
    ) -> tuple[LeadModel, bool]:
        """Update lead state, verify completion, and notify team if newly qualified.

        Returns:
            Tuple of (LeadModel, newly_completed_bool).
        """
        lead_model = repository.upsert_lead(
            conversation_id=conversation_id,
            clinic_name=clinic_config.clinic.name,
            lead_data=lead_fields,
            clinic_id=clinic_id,
        )

        newly_completed = False

        # If qualification criteria met and not previously completed
        if not lead_model.is_complete and self.is_lead_complete(lead_model):
            lead_model.is_complete = True
            newly_completed = True
            self.notification_service.notify_team(
                clinic_config,
                lead_model,
                clinic_id=lead_model.clinic_id or clinic_id,
                conversation_id=conversation_id,
                pending_notifications=pending_notifications,
            )
            repository.db.commit()
            repository.db.refresh(lead_model)
            logger.info(
                "Lead 100%% qualificado e salvo com sucesso! ID: %d | Clínica: %s",
                lead_model.id,
                clinic_config.clinic.name,
            )

        return lead_model, newly_completed
