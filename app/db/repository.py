"""Repository layer encapsulating database access, idempotency, and LGPD retention."""

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, not_, or_
from sqlalchemy.orm import Session, joinedload, selectinload

from app.bot.schemas import LeadFields
from app.db.models import ConversationModel, LeadModel, MessageModel, utc_now

logger = logging.getLogger(__name__)


def is_sandbox_session(session_id: str | None) -> bool:
    """Identify local web simulator or automated test sessions by session_id prefix."""
    if not session_id:
        return False
    return session_id == "web_user" or session_id.startswith("web_") or session_id.startswith("test_")


def _non_sandbox_condition():
    """SQLAlchemy filter condition excluding simulator/test sessions."""
    return not_(
        or_(
            ConversationModel.session_id == "web_user",
            ConversationModel.session_id.startswith("web_"),
            ConversationModel.session_id.startswith("test_"),
        )
    )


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

    def list_leads(
        self,
        clinic_name: str | None = None,
        only_completed: bool = False,
        exclude_sandbox: bool = False,
    ) -> list[LeadModel]:
        """List leads with optional filtering by clinic, completion status, and sandbox exclusion."""
        query = (
            self.db.query(LeadModel)
            .join(ConversationModel, LeadModel.conversation_id == ConversationModel.id)
            .options(joinedload(LeadModel.conversation))
            .order_by(LeadModel.created_at.desc())
        )
        if clinic_name:
            query = query.filter(LeadModel.clinic_name == clinic_name)
        if only_completed:
            query = query.filter(LeadModel.is_complete.is_(True))
        if exclude_sandbox:
            query = query.filter(_non_sandbox_condition())
        return query.all()

    def list_conversations(
        self,
        clinic_name: str | None = None,
        status: str | None = None,
        exclude_sandbox: bool = False,
        limit: int = 50,
    ) -> list[dict]:
        """List conversations prioritizing pending human handoffs and recent updates."""
        query = (
            self.db.query(ConversationModel)
            .options(joinedload(ConversationModel.lead), selectinload(ConversationModel.messages))
            .order_by(
                case((ConversationModel.status == "human", 0), else_=1),
                ConversationModel.updated_at.desc(),
            )
        )
        if clinic_name:
            query = query.filter(ConversationModel.clinic_name == clinic_name)
        if status and status != "all":
            query = query.filter(ConversationModel.status == status)
        if exclude_sandbox:
            query = query.filter(_non_sandbox_condition())

        conversations = query.limit(limit).all()
        items: list[dict] = []
        for conv in conversations:
            last_msg = conv.messages[-1] if conv.messages else None
            lead = conv.lead
            items.append(
                {
                    "id": conv.id,
                    "session_id": conv.session_id,
                    "clinic_name": conv.clinic_name,
                    "user_phone": conv.user_phone or (lead.phone if lead else None),
                    "status": conv.status,
                    "handoff_reason": conv.handoff_reason,
                    "created_at": conv.created_at,
                    "updated_at": conv.updated_at,
                    "message_count": len(conv.messages),
                    "last_message_preview": (last_msg.content[:110] if last_msg else ""),
                    "last_message_role": (last_msg.role if last_msg else None),
                    "lead_name": lead.name if lead else None,
                    "lead_service": lead.desired_service if lead else None,
                    "lead_complete": bool(lead.is_complete) if lead else False,
                    "is_sandbox": is_sandbox_session(conv.session_id),
                }
            )
        return items

    def get_conversation_detail(self, conversation_id: int) -> dict | None:
        """Return full conversation metadata, chronological messages, and associated lead."""
        conv = (
            self.db.query(ConversationModel)
            .options(joinedload(ConversationModel.lead), selectinload(ConversationModel.messages))
            .filter(ConversationModel.id == conversation_id)
            .first()
        )
        if not conv:
            return None

        ordered_messages = sorted(
            conv.messages,
            key=lambda m: (m.created_at.replace(tzinfo=None) if m.created_at else datetime.min, m.id),
        )
        return {
            "conversation": conv,
            "messages": ordered_messages,
            "lead": conv.lead,
            "is_sandbox": is_sandbox_session(conv.session_id),
        }

    def reactivate_conversation(self, conversation_id: int) -> ConversationModel | None:
        """Return a paused/handed-off conversation back to 'bot' status."""
        conv = self.db.query(ConversationModel).filter(ConversationModel.id == conversation_id).first()
        if not conv:
            return None
        conv.status = "bot"
        conv.handoff_reason = None
        conv.updated_at = utc_now()
        self.db.commit()
        self.db.refresh(conv)
        return conv

    def list_clinic_names(self) -> list[str]:
        """Return distinct clinic names stored across conversations."""
        rows = self.db.query(ConversationModel.clinic_name).distinct().all()
        return sorted({row[0] for row in rows if row[0]})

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

    def get_agency_metrics(
        self,
        clinic_name: str | None = None,
        exclude_sandbox: bool = False,
    ) -> dict:
        """Calculate aggregate performance and conversion metrics for agency monitoring."""
        conv_query = self.db.query(ConversationModel)
        lead_query = self.db.query(LeadModel).join(
            ConversationModel, LeadModel.conversation_id == ConversationModel.id
        )
        msg_query = self.db.query(MessageModel).join(
            ConversationModel, MessageModel.conversation_id == ConversationModel.id
        )

        if clinic_name:
            conv_query = conv_query.filter(ConversationModel.clinic_name == clinic_name)
            lead_query = lead_query.filter(LeadModel.clinic_name == clinic_name)
            msg_query = msg_query.filter(ConversationModel.clinic_name == clinic_name)

        if exclude_sandbox:
            non_sandbox = _non_sandbox_condition()
            conv_query = conv_query.filter(non_sandbox)
            lead_query = lead_query.filter(non_sandbox)
            msg_query = msg_query.filter(non_sandbox)

        conversations = conv_query.all()
        total_conversations = len(conversations)
        total_messages = msg_query.count()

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
        for conv in conversations:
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
            "human_waiting_count": status_counts.get("human", 0),
            "bot_active_count": status_counts.get("bot", 0),
            "handoff_count": sum(handoffs_by_reason.values()),
            "handoffs_by_reason": handoffs_by_reason,
            "top_services": top_services,
        }

