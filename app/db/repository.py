"""Repository layer encapsulating database access, idempotency, and LGPD retention."""

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.bot.schemas import LeadFields
from app.db.models import ConversationModel, LeadModel, MessageModel

logger = logging.getLogger(__name__)


class ChatbotRepository:
    """Central repository for managing conversations, messages, and leads in the database."""

    def __init__(self, db: Session):
        self.db = db

    def get_or_create_conversation(
        self,
        session_id: str,
        clinic_name: str,
        user_phone: str | None = None,
    ) -> ConversationModel:
        """Find an existing conversation by session_id or create a new one."""
        conv = self.db.query(ConversationModel).filter(ConversationModel.session_id == session_id).first()

        if not conv:
            conv = ConversationModel(
                session_id=session_id,
                clinic_name=clinic_name,
                user_phone=user_phone,
                status="bot",
            )
            self.db.add(conv)
            self.db.commit()
            self.db.refresh(conv)

            # Create associated empty lead
            lead = LeadModel(
                conversation_id=conv.id,
                clinic_name=clinic_name,
                phone=user_phone,
                phone_confirmed=False,
                is_complete=False,
                team_notified=False,
            )
            self.db.add(lead)
            self.db.commit()
            self.db.refresh(conv)

        return conv

    def has_message_with_external_id(self, external_message_id: str) -> bool:
        """Return True if a message with the given external_message_id was already processed."""
        return (
            self.db.query(MessageModel).filter(MessageModel.external_message_id == external_message_id).first()
            is not None
        )

    def add_message(
        self,
        conversation_id: int,
        role: str,
        content: str,
        external_message_id: str | None = None,
    ) -> MessageModel | None:
        """Add a message to the conversation with idempotency on external_message_id."""
        if external_message_id:
            existing = (
                self.db.query(MessageModel).filter(MessageModel.external_message_id == external_message_id).first()
            )
            if existing:
                logger.info(
                    "Mensagem com external_message_id=%s já processada (idempotência).",
                    external_message_id,
                )
                return existing

        msg = MessageModel(
            conversation_id=conversation_id,
            role=role,
            content=content,
            external_message_id=external_message_id,
        )
        self.db.add(msg)
        self.db.commit()
        self.db.refresh(msg)
        return msg

    def get_recent_messages(self, conversation_id: int, limit: int = 10) -> list[MessageModel]:
        """Fetch the most recent N messages in ascending chronological order."""
        messages = (
            self.db.query(MessageModel)
            .filter(MessageModel.conversation_id == conversation_id)
            .order_by(MessageModel.created_at.desc())
            .limit(limit)
            .all()
        )
        return list(reversed(messages))

    def update_conversation_status(
        self,
        conversation_id: int,
        status: str,
        handoff_reason: str | None = None,
    ) -> None:
        """Update conversation status ('bot', 'human', 'opted_out') and handoff reason."""
        conv = self.db.query(ConversationModel).filter(ConversationModel.id == conversation_id).first()
        if conv:
            conv.status = status
            if handoff_reason:
                conv.handoff_reason = handoff_reason
            elif status == "bot":
                conv.handoff_reason = None
            self.db.commit()

    def upsert_lead(
        self,
        conversation_id: int,
        clinic_name: str,
        lead_data: LeadFields,
    ) -> LeadModel:
        """Update lead fields from progressive qualification turn."""
        lead = self.db.query(LeadModel).filter(LeadModel.conversation_id == conversation_id).first()

        if not lead:
            lead = LeadModel(
                conversation_id=conversation_id,
                clinic_name=clinic_name,
            )
            self.db.add(lead)

        if lead_data.name:
            lead.name = lead_data.name
        if lead_data.phone:
            lead.phone = lead_data.phone
        if lead_data.phone_confirmed:
            lead.phone_confirmed = True
        if lead_data.desired_service:
            lead.desired_service = lead_data.desired_service

        self.db.commit()
        self.db.refresh(lead)
        return lead

    def list_leads(self, clinic_name: str | None = None, only_completed: bool = False) -> list[LeadModel]:
        """List leads with optional filtering by clinic and completion status."""
        query = self.db.query(LeadModel).order_by(LeadModel.created_at.desc())
        if clinic_name:
            query = query.filter(LeadModel.clinic_name == clinic_name)
        if only_completed:
            query = query.filter(LeadModel.is_complete.is_(True))
        return query.all()

    def delete_data_older_than(self, days: int) -> int:
        """LGPD routine: purge conversations and associated messages/leads older than N days."""
        cutoff_date = datetime.now(timezone.utc) - timedelta(days=days)
        old_conversations = self.db.query(ConversationModel).filter(ConversationModel.created_at < cutoff_date).all()

        count = len(old_conversations)
        for conv in old_conversations:
            self.db.delete(conv)

        self.db.commit()
        logger.info(
            "Rotina LGPD: %d conversas antigas e seus dados associados foram excluídos.",
            count,
        )
        return count

    def get_agency_metrics(self, clinic_name: str | None = None) -> dict:
        """Calculate aggregate performance and conversion metrics for agency monitoring."""
        conv_query = self.db.query(ConversationModel)
        lead_query = self.db.query(LeadModel)

        if clinic_name:
            conv_query = conv_query.filter(ConversationModel.clinic_name == clinic_name)
            lead_query = lead_query.filter(LeadModel.clinic_name == clinic_name)

        total_conversations = conv_query.count()
        total_messages = (
            self.db.query(MessageModel).count()
            if not clinic_name
            else (
                self.db.query(MessageModel)
                .join(ConversationModel, MessageModel.conversation_id == ConversationModel.id)
                .filter(ConversationModel.clinic_name == clinic_name)
                .count()
            )
        )

        all_leads = lead_query.all()
        total_leads = len(all_leads)
        completed_leads = sum(1 for lead in all_leads if lead.is_complete)

        conversion_rate = (
            round((completed_leads / total_conversations) * 100, 1)
            if total_conversations > 0
            else 0.0
        )

        status_counts: dict[str, int] = {}
        handoffs_by_reason: dict[str, int] = {}
        for conv in conv_query.all():
            status_counts[conv.status] = status_counts.get(conv.status, 0) + 1
            if conv.handoff_reason:
                handoffs_by_reason[conv.handoff_reason] = handoffs_by_reason.get(conv.handoff_reason, 0) + 1

        top_services: dict[str, int] = {}
        for lead in all_leads:
            if lead.desired_service:
                svc = lead.desired_service.strip().title()
                top_services[svc] = top_services.get(svc, 0) + 1

        return {
            "clinic_name": clinic_name or "Todas as Clínicas",
            "total_conversations": total_conversations,
            "total_messages": total_messages,
            "total_leads": total_leads,
            "completed_leads": completed_leads,
            "conversion_rate_percent": conversion_rate,
            "status_distribution": status_counts,
            "handoff_count": sum(handoffs_by_reason.values()),
            "handoffs_by_reason": handoffs_by_reason,
            "top_services": top_services,
        }

