"""Repository layer encapsulating database access, idempotency, and LGPD retention."""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import and_, case, false, func, not_, or_
from sqlalchemy.orm import Session, joinedload, selectinload

from app.bot.clinic_config import (
    VALID_SLUG_RE,
    ClinicConfig,
    list_available_clinics,
    load_clinic_by_slug,
    serialize_services,
)
from app.bot.schemas import LeadFields
from app.db.models import ClinicModel, ConversationModel, LeadModel, MessageModel, utc_now

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TenantScope:
    """Authorization scope binding dashboard queries to an authenticated role and optional clinic."""

    role: str = "agency_admin"
    clinic_id: int | None = None
    clinic_slug: str | None = None
    clinic_name: str | None = None
    user_id: int | None = None

    @property
    def is_admin(self) -> bool:
        """Return True when the authenticated session belongs to an agency administrator."""
        return self.role == "agency_admin"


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

    def __init__(self, db: Session, scope: TenantScope | None = None):
        self.db = db
        self.scope = scope

    def _scope_conv_query(self, query):
        """Restrict conversation queries to the authorized tenant when scoped as clinic_operator."""
        if self.scope is None or self.scope.is_admin:
            return query
        if self.scope.clinic_id is None:
            return query.filter(false())
        return query.filter(
            or_(
                ConversationModel.clinic_id == self.scope.clinic_id,
                and_(
                    ConversationModel.clinic_id.is_(None),
                    ConversationModel.clinic_name == (self.scope.clinic_name or ""),
                ),
            )
        )

    def _scope_lead_query(self, query):
        """Restrict lead queries to the authorized tenant when scoped as clinic_operator."""
        if self.scope is None or self.scope.is_admin:
            return query
        if self.scope.clinic_id is None:
            return query.filter(false())
        return query.filter(
            or_(
                LeadModel.clinic_id == self.scope.clinic_id,
                and_(
                    LeadModel.clinic_id.is_(None),
                    LeadModel.clinic_name == (self.scope.clinic_name or ""),
                ),
            )
        )

    def _resolve_clinic_id(self, clinic_name: str, explicit_clinic_id: int | None = None) -> int | None:
        """Resolve relational clinic_id without risking ambiguity across duplicate clinic names."""
        if explicit_clinic_id is not None:
            return explicit_clinic_id
        matches = self.db.query(ClinicModel.id).filter(ClinicModel.name == clinic_name).limit(2).all()
        if len(matches) == 1:
            return matches[0][0]
        return None

    def get_conversation_by_session(self, session_id: str) -> ConversationModel | None:
        """Fetch an existing conversation by session_id within current tenant scope."""
        query = self.db.query(ConversationModel).filter(ConversationModel.session_id == session_id)
        return self._scope_conv_query(query).first()

    def get_or_create_conversation(
        self,
        session_id: str,
        clinic_name: str,
        user_phone: str | None = None,
        clinic_id: int | None = None,
    ) -> ConversationModel:
        """Find an existing conversation by session_id or create a new one with dual-written clinic_id."""
        resolved_clinic_id = self._resolve_clinic_id(clinic_name, clinic_id)
        conv = self.db.query(ConversationModel).filter(ConversationModel.session_id == session_id).first()

        if conv:
            if conv.clinic_id is None and resolved_clinic_id is not None:
                conv.clinic_id = resolved_clinic_id
                if conv.lead and conv.lead.clinic_id is None:
                    conv.lead.clinic_id = resolved_clinic_id
                self.db.commit()
                self.db.refresh(conv)
            return conv

        conv = ConversationModel(
            session_id=session_id,
            clinic_id=resolved_clinic_id,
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
            clinic_id=resolved_clinic_id,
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

    def get_recent_messages(
        self,
        conversation_id: int,
        limit: int = 10,
        after_message_id: int = 0,
    ) -> list[MessageModel]:
        """Fetch the most recent N messages after reset cutoff in chronological order."""
        query = self.db.query(MessageModel).filter(MessageModel.conversation_id == conversation_id)
        if after_message_id and after_message_id > 0:
            query = query.filter(MessageModel.id > after_message_id)
        messages = (
            query.order_by(MessageModel.created_at.desc(), MessageModel.id.desc())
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
        clinic_id: int | None = None,
    ) -> LeadModel:
        """Update lead fields from progressive qualification turn with dual-written clinic_id."""
        lead = self.db.query(LeadModel).filter(LeadModel.conversation_id == conversation_id).first()
        conv = self.db.query(ConversationModel).filter(ConversationModel.id == conversation_id).first()
        resolved_clinic_id = self._resolve_clinic_id(
            clinic_name,
            clinic_id if clinic_id is not None else (conv.clinic_id if conv else None),
        )

        if not lead:
            lead = LeadModel(
                conversation_id=conversation_id,
                clinic_id=resolved_clinic_id,
                clinic_name=clinic_name,
            )
            self.db.add(lead)
        elif lead.clinic_id is None and resolved_clinic_id is not None:
            lead.clinic_id = resolved_clinic_id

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
        """List leads within current tenant scope and optional clinic/completion/sandbox filters."""
        query = (
            self.db.query(LeadModel)
            .join(ConversationModel, LeadModel.conversation_id == ConversationModel.id)
            .options(joinedload(LeadModel.conversation))
            .order_by(LeadModel.created_at.desc())
        )
        query = self._scope_lead_query(query)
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
        """List conversations within current tenant scope prioritizing pending handoffs."""
        query = (
            self.db.query(ConversationModel)
            .options(joinedload(ConversationModel.lead), selectinload(ConversationModel.messages))
            .order_by(
                case((ConversationModel.status == "human", 0), else_=1),
                ConversationModel.updated_at.desc(),
            )
        )
        query = self._scope_conv_query(query)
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
        """Return full conversation metadata, chronological messages, and associated lead within tenant scope."""
        query = (
            self.db.query(ConversationModel)
            .options(joinedload(ConversationModel.lead), selectinload(ConversationModel.messages))
            .filter(ConversationModel.id == conversation_id)
        )
        conv = self._scope_conv_query(query).first()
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
        """Return a paused/handed-off conversation back to 'bot' status within tenant scope."""
        query = self.db.query(ConversationModel).filter(ConversationModel.id == conversation_id)
        conv = self._scope_conv_query(query).first()
        if not conv:
            return None
        conv.status = "bot"
        conv.handoff_reason = None
        conv.updated_at = utc_now()
        self.db.commit()
        self.db.refresh(conv)
        return conv

    def reset_conversation_context(
        self,
        conversation_id: int,
        allow_opt_out_reset: bool = False,
    ) -> ConversationModel | None:
        """Cut off prior LLM memory while retaining audit history and preserving opted_out unless allowed."""
        query = self.db.query(ConversationModel).filter(ConversationModel.id == conversation_id)
        conv = self._scope_conv_query(query).first()
        if not conv:
            return None
        latest_msg_id = (
            self.db.query(func.max(MessageModel.id))
            .filter(MessageModel.conversation_id == conversation_id)
            .scalar()
        ) or 0
        if conv.status != "opted_out" or allow_opt_out_reset:
            conv.status = "bot"
            conv.handoff_reason = None
        conv.context_reset_msg_id = latest_msg_id
        conv.updated_at = utc_now()
        self.db.commit()
        self.db.refresh(conv)
        return conv

    def list_clinic_names(self) -> list[str]:
        """Return distinct clinic names visible to the current tenant scope."""
        if self.scope is not None and not self.scope.is_admin:
            return [self.scope.clinic_name] if self.scope.clinic_name else []
        conv_rows = self.db.query(ConversationModel.clinic_name).distinct().all()
        clinic_rows = self.db.query(ClinicModel.name).distinct().all()
        return sorted({row[0] for row in [*conv_rows, *clinic_rows] if row[0]})

    # =========================================================================
    # MULTI-CLINIC PERSISTENT CRUD & YAML SEED
    # =========================================================================

    def sync_yaml_clinics_to_db(
        self,
        active_slug: str,
        default_phone_number_id: str | None = None,
        clients_dir: Path | None = None,
    ) -> int:
        """Seed missing clients/*.yaml configs into the clinics table without overwriting DB edits."""
        yaml_entries = list_available_clinics(clients_dir=clients_dir)
        inserted = 0
        has_default = self.db.query(ClinicModel).filter(ClinicModel.is_default.is_(True)).first() is not None
        cleaned_default_phone = (default_phone_number_id or "").strip() or None

        for entry in yaml_entries:
            slug = entry["slug"]
            existing = self.get_clinic_by_slug(slug)
            if existing is not None:
                continue

            cfg = load_clinic_by_slug(slug, clients_dir=clients_dir)
            assign_default = (slug == active_slug) and not has_default
            assign_phone = None
            if slug == active_slug and cleaned_default_phone:
                phone_in_use = self.get_clinic_by_phone_number_id(cleaned_default_phone, include_inactive=True)
                if phone_in_use is None:
                    assign_phone = cleaned_default_phone

            record = ClinicModel(
                slug=slug,
                name=cfg.clinic.name,
                address=cfg.clinic.address,
                phone=cfg.clinic.phone,
                notification_phone=cfg.clinic.notification_phone,
                business_hours=cfg.clinic.business_hours,
                tone_of_voice=cfg.clinic.tone_of_voice,
                cancellation_policy=cfg.clinic.cancellation_policy,
                additional_details=(cfg.clinic.additional_details or "").strip(),
                payment_methods=list(cfg.clinic.payment_methods),
                services=serialize_services(cfg.services),
                prohibited_topics=list(cfg.prohibited_topics),
                meta_phone_number_id=assign_phone,
                is_active=True,
                is_default=assign_default,
            )
            self.db.add(record)
            if assign_default:
                has_default = True
            inserted += 1

        if inserted:
            self.db.commit()

        # Ensure at least one clinic is marked as default if table is non-empty
        if not has_default:
            first_clinic = self.db.query(ClinicModel).order_by(ClinicModel.id.asc()).first()
            if first_clinic:
                first_clinic.is_default = True
                self.db.commit()

        return inserted

    def list_clinics(self, only_active: bool = False) -> list[ClinicModel]:
        """List persisted clinics visible to the current tenant scope."""
        query = self.db.query(ClinicModel).order_by(
            ClinicModel.is_default.desc(),
            ClinicModel.is_active.desc(),
            ClinicModel.name.asc(),
        )
        if self.scope is not None and not self.scope.is_admin:
            if self.scope.clinic_id is None:
                return []
            query = query.filter(ClinicModel.id == self.scope.clinic_id)
        if only_active:
            query = query.filter(ClinicModel.is_active.is_(True))
        return query.all()

    def get_clinic_by_slug(self, slug: str) -> ClinicModel | None:
        """Fetch a persisted clinic by its unique slug."""
        cleaned = (slug or "").strip()
        if not cleaned:
            return None
        return self.db.query(ClinicModel).filter(ClinicModel.slug == cleaned).first()

    def get_clinic_by_phone_number_id(
        self,
        phone_number_id: str,
        include_inactive: bool = False,
    ) -> ClinicModel | None:
        """Fetch a persisted clinic bound to a Meta Cloud API Phone Number ID."""
        cleaned = (phone_number_id or "").strip()
        if not cleaned:
            return None
        query = self.db.query(ClinicModel).filter(ClinicModel.meta_phone_number_id == cleaned)
        if not include_inactive:
            query = query.filter(ClinicModel.is_active.is_(True))
        return query.first()

    def get_default_clinic(self) -> ClinicModel | None:
        """Return the active default clinic or fallback to the first active/existing clinic."""
        default = (
            self.db.query(ClinicModel)
            .filter(ClinicModel.is_default.is_(True), ClinicModel.is_active.is_(True))
            .first()
        )
        if default:
            return default
        active = self.db.query(ClinicModel).filter(ClinicModel.is_active.is_(True)).order_by(ClinicModel.id.asc()).first()
        if active:
            return active
        return self.db.query(ClinicModel).order_by(ClinicModel.id.asc()).first()

    def _validate_clinic_uniqueness(
        self,
        slug: str,
        meta_phone_number_id: str | None,
        exclude_clinic_id: int | None = None,
    ) -> str | None:
        """Validate slug format/uniqueness and optional Meta Phone Number ID uniqueness."""
        if not VALID_SLUG_RE.match(slug):
            raise ValueError("O identificador (slug) deve conter apenas letras sem acento, números, '_' ou '-'.")

        slug_query = self.db.query(ClinicModel).filter(ClinicModel.slug == slug)
        if exclude_clinic_id is not None:
            slug_query = slug_query.filter(ClinicModel.id != exclude_clinic_id)
        if slug_query.first():
            raise ValueError(f"Já existe uma clínica cadastrada com o identificador '{slug}'.")

        cleaned_phone_id = (meta_phone_number_id or "").strip() or None
        if cleaned_phone_id:
            phone_query = self.db.query(ClinicModel).filter(ClinicModel.meta_phone_number_id == cleaned_phone_id)
            if exclude_clinic_id is not None:
                phone_query = phone_query.filter(ClinicModel.id != exclude_clinic_id)
            conflict = phone_query.first()
            if conflict:
                raise ValueError(
                    f"O Phone Number ID '{cleaned_phone_id}' já está vinculado à clínica '{conflict.name}'."
                )
        return cleaned_phone_id

    def create_clinic(
        self,
        slug: str,
        config: ClinicConfig,
        meta_phone_number_id: str | None = None,
        is_active: bool = True,
        is_default: bool = False,
    ) -> ClinicModel:
        """Persist a new clinic configuration in the database."""
        cleaned_slug = (slug or "").strip()
        cleaned_phone_id = self._validate_clinic_uniqueness(cleaned_slug, meta_phone_number_id)

        if is_default:
            self.db.query(ClinicModel).update({ClinicModel.is_default: False})
            is_active = True

        has_any = self.db.query(ClinicModel).first() is not None
        record = ClinicModel(
            slug=cleaned_slug,
            name=config.clinic.name.strip(),
            address=config.clinic.address.strip(),
            phone=config.clinic.phone.strip(),
            notification_phone=config.clinic.notification_phone.strip(),
            business_hours=config.clinic.business_hours.strip(),
            tone_of_voice=config.clinic.tone_of_voice.strip(),
            cancellation_policy=config.clinic.cancellation_policy.strip(),
            additional_details=(config.clinic.additional_details or "").strip(),
            payment_methods=list(config.clinic.payment_methods),
            services=serialize_services(config.services),
            prohibited_topics=list(config.prohibited_topics),
            meta_phone_number_id=cleaned_phone_id,
            is_active=is_active,
            is_default=is_default or (not has_any),
        )
        self.db.add(record)
        self.db.commit()
        self.db.refresh(record)
        return record

    def update_clinic(
        self,
        slug: str,
        config: ClinicConfig,
        meta_phone_number_id: str | None = None,
        is_active: bool | None = None,
        is_default: bool | None = None,
    ) -> ClinicModel:
        """Update an existing clinic configuration in the database."""
        record = self.get_clinic_by_slug(slug)
        if not record:
            raise FileNotFoundError(f"Clínica '{slug}' não encontrada no banco de dados.")

        cleaned_phone_id = self._validate_clinic_uniqueness(
            record.slug,
            meta_phone_number_id,
            exclude_clinic_id=record.id,
        )

        old_name = record.name
        new_name = config.clinic.name.strip()

        if is_default:
            self.db.query(ClinicModel).filter(ClinicModel.id != record.id).update({ClinicModel.is_default: False})
            record.is_default = True
            record.is_active = True
        elif is_active is not None:
            if not is_active and record.is_default:
                other_active = (
                    self.db.query(ClinicModel)
                    .filter(ClinicModel.id != record.id, ClinicModel.is_active.is_(True))
                    .first()
                )
                if not other_active:
                    raise ValueError("Não é possível desativar a única clínica ativa.")
                other_active.is_default = True
                record.is_default = False
            record.is_active = is_active

        record.name = new_name
        record.address = config.clinic.address.strip()
        record.phone = config.clinic.phone.strip()
        record.notification_phone = config.clinic.notification_phone.strip()
        record.business_hours = config.clinic.business_hours.strip()
        record.tone_of_voice = config.clinic.tone_of_voice.strip()
        record.cancellation_policy = config.clinic.cancellation_policy.strip()
        record.additional_details = (config.clinic.additional_details or "").strip()
        record.payment_methods = list(config.clinic.payment_methods)
        record.services = serialize_services(config.services)
        record.prohibited_topics = list(config.prohibited_topics)
        record.meta_phone_number_id = cleaned_phone_id
        record.updated_at = utc_now()

        if old_name != new_name:
            other_same_name = (
                self.db.query(ClinicModel)
                .filter(ClinicModel.id != record.id, ClinicModel.name == old_name)
                .first()
            )
            conv_match = ConversationModel.clinic_id == record.id
            lead_match = LeadModel.clinic_id == record.id
            if not other_same_name:
                conv_match = or_(
                    conv_match,
                    and_(ConversationModel.clinic_id.is_(None), ConversationModel.clinic_name == old_name),
                )
                lead_match = or_(
                    lead_match,
                    and_(LeadModel.clinic_id.is_(None), LeadModel.clinic_name == old_name),
                )
            self.db.query(ConversationModel).filter(conv_match).update(
                {ConversationModel.clinic_name: new_name, ConversationModel.clinic_id: record.id},
                synchronize_session=False,
            )
            self.db.query(LeadModel).filter(lead_match).update(
                {LeadModel.clinic_name: new_name, LeadModel.clinic_id: record.id},
                synchronize_session=False,
            )

        self.db.commit()
        self.db.refresh(record)
        return record

    def toggle_clinic_active(self, slug: str) -> ClinicModel:
        """Toggle active/inactive state of a persisted clinic."""
        record = self.get_clinic_by_slug(slug)
        if not record:
            raise FileNotFoundError(f"Clínica '{slug}' não encontrada no banco de dados.")

        new_state = not record.is_active
        if not new_state and record.is_default:
            other_active = (
                self.db.query(ClinicModel)
                .filter(ClinicModel.id != record.id, ClinicModel.is_active.is_(True))
                .first()
            )
            if not other_active:
                raise ValueError("Cadastre ou ative outra clínica antes de desativar a clínica padrão.")
            other_active.is_default = True
            record.is_default = False

        record.is_active = new_state
        record.updated_at = utc_now()
        self.db.commit()
        self.db.refresh(record)
        return record

    def set_default_clinic(self, slug: str) -> ClinicModel:
        """Promote a persisted clinic to active default."""
        record = self.get_clinic_by_slug(slug)
        if not record:
            raise FileNotFoundError(f"Clínica '{slug}' não encontrada no banco de dados.")

        self.db.query(ClinicModel).filter(ClinicModel.id != record.id).update({ClinicModel.is_default: False})
        record.is_default = True
        record.is_active = True
        record.updated_at = utc_now()
        self.db.commit()
        self.db.refresh(record)
        return record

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
        conv_query = self._scope_conv_query(self.db.query(ConversationModel))
        lead_query = self._scope_lead_query(
            self.db.query(LeadModel).join(ConversationModel, LeadModel.conversation_id == ConversationModel.id)
        )
        msg_query = self._scope_conv_query(
            self.db.query(MessageModel).join(ConversationModel, MessageModel.conversation_id == ConversationModel.id)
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

