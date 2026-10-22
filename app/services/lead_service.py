"""Service for lead qualification, LGPD privacy masking, and clinic notifications."""

import logging

from app.bot.clinic_config import ClinicConfig
from app.bot.schemas import LeadFields
from app.db.models import LeadModel
from app.db.repository import ChatbotRepository

logger = logging.getLogger(__name__)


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
    """Handles alert dispatching to the clinic team when leads are qualified or handed off."""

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
        return (
            f"🚨 *ATENÇÃO: TRANSBORDO HUMANO SOLICITADO*\n\n"
            f"🏥 *Clínica:* {clinic_name}\n"
            f"👤 *Paciente:* {patient_name or 'Não identificado'}\n"
            f"📱 *Telefone:* {user_phone or 'Não informado'}\n"
            f"⚠️ *Motivo:* {reason}\n"
            f'💬 *Última mensagem:* "{last_message}"\n\n'
            f"👉 *O robô foi pausado para este contato.* Assuma a conversa no WhatsApp!"
        )

    def notify_team(self, clinic_config: ClinicConfig, lead: LeadModel) -> bool:
        """Dispatch notification to clinic staff (logs safely and prepares for WhatsApp gateway)."""
        target_phone = clinic_config.clinic.notification_phone
        message_text = self.format_team_notification(clinic_config.clinic.name, lead)

        # Log with LGPD masked data
        logger.info(
            "Notificando equipe (%s): %s | Paciente: %s | Tel: %s",
            mask_phone(target_phone),
            message_text.splitlines()[0],
            mask_name(lead.name),
            mask_phone(lead.phone),
        )

        # In Phase 3, record notification dispatch (Phase 6 will connect to EvolutionGateway)
        lead.team_notified = True
        return True

    def notify_handoff(
        self,
        clinic_config: ClinicConfig,
        user_phone: str | None,
        reason: str,
        last_message: str,
        patient_name: str | None = None,
    ) -> bool:
        """Dispatch urgent handoff alert to clinic staff with LGPD-masked logs."""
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
        return True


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
    ) -> tuple[LeadModel, bool]:
        """Update lead state, verify completion, and notify team if newly qualified.

        Returns:
            Tuple of (LeadModel, newly_completed_bool).
        """
        lead_model = repository.upsert_lead(
            conversation_id=conversation_id,
            clinic_name=clinic_config.clinic.name,
            lead_data=lead_fields,
        )

        newly_completed = False

        # If qualification criteria met and not previously completed
        if not lead_model.is_complete and self.is_lead_complete(lead_model):
            lead_model.is_complete = True
            newly_completed = True
            self.notification_service.notify_team(clinic_config, lead_model)
            repository.db.commit()
            repository.db.refresh(lead_model)
            logger.info(
                "Lead 100%% qualificado e salvo com sucesso! ID: %d | Clínica: %s",
                lead_model.id,
                clinic_config.clinic.name,
            )

        return lead_model, newly_completed
