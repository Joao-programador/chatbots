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
    serialize_schedule_grid,
    serialize_services,
)
from app.bot.schemas import LeadFields
from app.db.models import (
    AppointmentModel,
    AppointmentReminderModel,
    ClinicModel,
    ConversationModel,
    LeadModel,
    MessageModel,
    NotificationLogModel,
    utc_now,
)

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

    def _scope_tenant_model(self, query, model_cls):
        """Restrict queries for any clinic-bound model to the authorized tenant when scoped as clinic_operator."""
        if self.scope is None or self.scope.is_admin:
            return query
        if self.scope.clinic_id is None:
            return query.filter(false())
        return query.filter(
            or_(
                model_cls.clinic_id == self.scope.clinic_id,
                and_(
                    model_cls.clinic_id.is_(None),
                    model_cls.clinic_name == (self.scope.clinic_name or ""),
                ),
            )
        )

    def _scope_conv_query(self, query):
        """Restrict conversation queries to the authorized tenant when scoped as clinic_operator."""
        return self._scope_tenant_model(query, ConversationModel)

    def _scope_lead_query(self, query):
        """Restrict lead queries to the authorized tenant when scoped as clinic_operator."""
        return self._scope_tenant_model(query, LeadModel)

    def _scope_notification_query(self, query):
        """Restrict notification log queries to the authorized tenant when scoped as clinic_operator."""
        return self._scope_tenant_model(query, NotificationLogModel)

    def _scope_appointment_query(self, query):
        """Restrict appointment queries to the authorized tenant when scoped as clinic_operator."""
        return self._scope_tenant_model(query, AppointmentModel)

    def _scope_reminder_query(self, query):
        """Restrict appointment reminder queries to the authorized tenant when scoped as clinic_operator."""
        return self._scope_tenant_model(query, AppointmentReminderModel)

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
            "notifications": self.list_notifications_for_conversation(conversation_id),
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

    @staticmethod
    def _apply_clinic_config_fields(record: ClinicModel, cfg: ClinicConfig) -> None:
        """Apply validated ClinicConfig properties onto a ClinicModel ORM instance."""
        c = cfg.clinic
        record.name = c.name.strip()
        record.address = c.address.strip()
        record.phone = c.phone.strip()
        record.notification_phone = c.notification_phone.strip()
        record.business_hours = c.business_hours.strip()
        record.tone_of_voice = c.tone_of_voice.strip()
        record.cancellation_policy = c.cancellation_policy.strip()
        record.additional_details = (c.additional_details or "").strip()
        record.payment_methods = list(c.payment_methods)
        record.services = serialize_services(cfg.services)
        record.prohibited_topics = list(cfg.prohibited_topics)
        record.notify_on_handoff = bool(c.notify_on_handoff)
        record.notify_on_qualified_lead = bool(c.notify_on_qualified_lead)
        record.notify_on_booking_request = bool(c.notify_on_booking_request)
        record.allow_simulator_notifications = bool(c.allow_simulator_notifications)
        record.notification_use_template_always = bool(c.notification_use_template_always)
        record.handoff_template_name = (c.handoff_template_name or "").strip()
        record.lead_template_name = (c.lead_template_name or "").strip()
        record.booking_confirmation_template_name = (c.booking_confirmation_template_name or "").strip()
        record.reminder_template_name = (c.reminder_template_name or "").strip()
        record.template_language = (c.template_language or "pt_BR").strip() or "pt_BR"
        record.timezone = (c.timezone or "America/Sao_Paulo").strip() or "America/Sao_Paulo"
        record.calendar_provider = c.calendar_provider
        record.google_calendar_id = (c.google_calendar_id or "").strip() or None
        record.default_slot_duration_minutes = int(c.default_slot_duration_minutes)
        record.min_booking_notice_minutes = int(c.min_booking_notice_minutes)
        record.booking_horizon_days = int(c.booking_horizon_days)
        record.schedule_grid = serialize_schedule_grid(c.schedule_grid)
        record.reminders_enabled = bool(c.reminders_enabled)
        record.reminder_scope = c.reminder_scope
        record.reminder_24h_enabled = bool(c.reminder_24h_enabled)
        record.reminder_24h_hours_before = int(c.reminder_24h_hours_before)
        record.reminder_2h_enabled = bool(c.reminder_2h_enabled)
        record.reminder_2h_hours_before = int(c.reminder_2h_hours_before)
        record.reminder_use_template_always = bool(c.reminder_use_template_always)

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
                meta_phone_number_id=assign_phone,
                is_active=True,
                is_default=assign_default,
            )
            self._apply_clinic_config_fields(record, cfg)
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
            meta_phone_number_id=cleaned_phone_id,
            is_active=is_active,
            is_default=is_default or (not has_any),
        )
        self._apply_clinic_config_fields(record, config)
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

        self._apply_clinic_config_fields(record, config)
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
            appt_match = AppointmentModel.clinic_id == record.id
            rem_match = AppointmentReminderModel.clinic_id == record.id
            if not other_same_name:
                conv_match = or_(
                    conv_match,
                    and_(ConversationModel.clinic_id.is_(None), ConversationModel.clinic_name == old_name),
                )
                lead_match = or_(
                    lead_match,
                    and_(LeadModel.clinic_id.is_(None), LeadModel.clinic_name == old_name),
                )
                appt_match = or_(
                    appt_match,
                    and_(AppointmentModel.clinic_id.is_(None), AppointmentModel.clinic_name == old_name),
                )
                rem_match = or_(
                    rem_match,
                    and_(AppointmentReminderModel.clinic_id.is_(None), AppointmentReminderModel.clinic_name == old_name),
                )
            self.db.query(ConversationModel).filter(conv_match).update(
                {ConversationModel.clinic_name: new_name, ConversationModel.clinic_id: record.id},
                synchronize_session=False,
            )
            self.db.query(LeadModel).filter(lead_match).update(
                {LeadModel.clinic_name: new_name, LeadModel.clinic_id: record.id},
                synchronize_session=False,
            )
            self.db.query(AppointmentModel).filter(appt_match).update(
                {AppointmentModel.clinic_name: new_name, AppointmentModel.clinic_id: record.id},
                synchronize_session=False,
            )
            self.db.query(AppointmentReminderModel).filter(rem_match).update(
                {AppointmentReminderModel.clinic_name: new_name, AppointmentReminderModel.clinic_id: record.id},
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

    def create_notification_log(
        self,
        *,
        clinic_name: str,
        event_type: str,
        recipient_phone: str,
        delivery_mode: str,
        status: str = "pending",
        clinic_id: int | None = None,
        conversation_id: int | None = None,
        lead_id: int | None = None,
        trigger_source: str = "whatsapp",
        template_name: str | None = None,
        template_language: str | None = None,
        template_parameters: list[str] | None = None,
        meta_message_id: str | None = None,
        meta_phone_number_id: str | None = None,
        error_code: int | None = None,
        error_message: str | None = None,
        fallback_from_log_id: int | None = None,
    ) -> NotificationLogModel:
        """Persist an active WhatsApp notification dispatch attempt in the database."""
        resolved_clinic_id = self._resolve_clinic_id(clinic_name, clinic_id)
        log_row = NotificationLogModel(
            clinic_id=resolved_clinic_id,
            clinic_name=clinic_name,
            conversation_id=conversation_id,
            lead_id=lead_id,
            event_type=event_type,
            trigger_source=trigger_source,
            recipient_phone=recipient_phone,
            delivery_mode=delivery_mode,
            template_name=template_name,
            template_language=template_language,
            template_parameters=list(template_parameters or []),
            status=status,
            meta_message_id=meta_message_id,
            meta_phone_number_id=meta_phone_number_id,
            error_code=error_code,
            error_message=error_message,
            fallback_from_log_id=fallback_from_log_id,
        )
        self.db.add(log_row)
        self.db.commit()
        self.db.refresh(log_row)
        return log_row

    def get_notification_by_meta_message_id(self, meta_message_id: str) -> NotificationLogModel | None:
        """Find a notification log record by its Meta Graph API message ID."""
        cleaned = (meta_message_id or "").strip()
        if not cleaned:
            return None
        return self.db.query(NotificationLogModel).filter(NotificationLogModel.meta_message_id == cleaned).first()

    def has_template_retry_for_log(self, original_log_id: int) -> bool:
        """Return True when a fallback template retry was already recorded for an original log."""
        return (
            self.db.query(NotificationLogModel.id)
            .filter(NotificationLogModel.fallback_from_log_id == original_log_id)
            .first()
            is not None
        )

    def update_notification_log_status(
        self,
        log_id: int,
        *,
        status: str,
        error_code: int | None = None,
        error_message: str | None = None,
    ) -> NotificationLogModel | None:
        """Update delivery status and optional error info for an existing notification log."""
        log_row = self.db.query(NotificationLogModel).filter(NotificationLogModel.id == log_id).first()
        if log_row is None:
            return None
        log_row.status = status
        if error_code is not None:
            log_row.error_code = error_code
        if error_message is not None:
            log_row.error_message = error_message
        log_row.updated_at = utc_now()
        self.db.commit()
        self.db.refresh(log_row)
        return log_row

    def list_notification_logs(
        self,
        *,
        clinic_name: str | None = None,
        exclude_sandbox: bool = False,
        limit: int = 20,
    ) -> list[NotificationLogModel]:
        """List recent reception notification logs within current tenant scope."""
        query = self._scope_notification_query(self.db.query(NotificationLogModel))
        if clinic_name:
            query = query.filter(NotificationLogModel.clinic_name == clinic_name)
        if exclude_sandbox:
            query = query.filter(NotificationLogModel.trigger_source != "simulator")
        return query.order_by(NotificationLogModel.created_at.desc(), NotificationLogModel.id.desc()).limit(limit).all()

    def list_notifications_for_conversation(self, conversation_id: int) -> list[NotificationLogModel]:
        """List reception notification attempts associated with a conversation within tenant scope."""
        query = self._scope_notification_query(self.db.query(NotificationLogModel)).filter(
            NotificationLogModel.conversation_id == conversation_id
        )
        return query.order_by(NotificationLogModel.created_at.desc(), NotificationLogModel.id.desc()).all()

    def get_latest_lead_notification_status_map(self, lead_ids: list[int]) -> dict[int, NotificationLogModel]:
        """Map each lead_id to its latest notification log within tenant scope."""
        if not lead_ids:
            return {}
        rows = (
            self._scope_notification_query(self.db.query(NotificationLogModel))
            .filter(NotificationLogModel.lead_id.in_(lead_ids))
            .order_by(NotificationLogModel.created_at.desc(), NotificationLogModel.id.desc())
            .all()
        )
        latest: dict[int, NotificationLogModel] = {}
        for row in rows:
            if row.lead_id is not None and row.lead_id not in latest:
                latest[row.lead_id] = row
        return latest

    def delete_data_older_than(self, days: int) -> int:
        """LGPD routine: purge conversations, notification logs, and associated leads older than N days."""
        cutoff_date = datetime.now(timezone.utc) - timedelta(days=days)
        old_conversations = self.db.query(ConversationModel).filter(ConversationModel.created_at < cutoff_date).all()

        count = len(old_conversations)
        for conv in old_conversations:
            self.db.delete(conv)

        old_notifications = self.db.query(NotificationLogModel).filter(NotificationLogModel.created_at < cutoff_date).all()
        for notif in old_notifications:
            self.db.delete(notif)

        old_appointments = self.db.query(AppointmentModel).filter(AppointmentModel.created_at < cutoff_date).all()
        for appt in old_appointments:
            self.db.delete(appt)

        self.db.commit()
        logger.info(
            "Rotina LGPD: %d conversas, %d logs de notificação e %d agendamentos antigos foram excluídos.",
            count,
            len(old_notifications),
            len(old_appointments),
        )
        return count

    # =========================================================================
    # APPOINTMENTS & REMINDERS (PHASE 15)
    # =========================================================================

    def create_appointment(
        self,
        *,
        clinic_name: str,
        patient_phone: str,
        service_name: str,
        starts_at: datetime,
        ends_at: datetime,
        duration_minutes: int = 60,
        clinic_id: int | None = None,
        conversation_id: int | None = None,
        lead_id: int | None = None,
        patient_name: str | None = None,
        status: str = "pending_confirmation",
        source: str = "bot",
        is_sandbox: bool = False,
        calendar_provider: str = "internal",
        external_calendar_id: str | None = None,
        external_event_id: str | None = None,
        professional_name: str | None = None,
        rescheduled_from_id: int | None = None,
        notes: str | None = None,
    ) -> AppointmentModel:
        """Persist a new appointment or pre-booking with dual-written clinic_id."""
        resolved_clinic_id = self._resolve_clinic_id(clinic_name, clinic_id)
        appt = AppointmentModel(
            clinic_id=resolved_clinic_id,
            clinic_name=clinic_name,
            conversation_id=conversation_id,
            lead_id=lead_id,
            patient_name=patient_name,
            patient_phone=patient_phone,
            service_name=service_name,
            duration_minutes=duration_minutes,
            starts_at=starts_at,
            ends_at=ends_at,
            status=status,
            source=source,
            is_sandbox=bool(is_sandbox),
            calendar_provider=calendar_provider,
            external_calendar_id=external_calendar_id,
            external_event_id=external_event_id,
            professional_name=professional_name,
            rescheduled_from_id=rescheduled_from_id,
            notes=notes,
        )
        self.db.add(appt)
        self.db.commit()
        self.db.refresh(appt)
        return appt

    def get_appointment(self, appointment_id: int) -> AppointmentModel | None:
        """Fetch an appointment with its reminders within the active tenant scope."""
        query = (
            self._scope_appointment_query(self.db.query(AppointmentModel))
            .options(selectinload(AppointmentModel.reminders))
            .filter(AppointmentModel.id == appointment_id)
        )
        return query.first()

    def get_appointment_by_external_event(
        self,
        *,
        clinic_id: int | None,
        clinic_name: str,
        external_event_id: str,
    ) -> AppointmentModel | None:
        """Find a synced calendar appointment by external_event_id scoped to a clinic."""
        cleaned = (external_event_id or "").strip()
        if not cleaned:
            return None
        query = self.db.query(AppointmentModel).filter(AppointmentModel.external_event_id == cleaned)
        if clinic_id is not None:
            query = query.filter(AppointmentModel.clinic_id == clinic_id)
        else:
            query = query.filter(AppointmentModel.clinic_name == clinic_name)
        return query.first()

    def list_appointments(
        self,
        *,
        clinic_name: str | None = None,
        status: str | None = None,
        include_sandbox: bool = False,
        only_sandbox: bool | None = None,
        limit: int = 100,
    ) -> list[AppointmentModel]:
        """List appointments within tenant scope prioritizing pending confirmation first."""
        query = self._scope_appointment_query(self.db.query(AppointmentModel)).options(
            selectinload(AppointmentModel.reminders)
        )
        if clinic_name:
            query = query.filter(AppointmentModel.clinic_name == clinic_name)
        if status and status != "all":
            query = query.filter(AppointmentModel.status == status)
        if only_sandbox is True:
            query = query.filter(AppointmentModel.is_sandbox.is_(True))
        elif only_sandbox is False or not include_sandbox:
            query = query.filter(AppointmentModel.is_sandbox.is_(False))
        return (
            query.order_by(
                case((AppointmentModel.status == "pending_confirmation", 0), else_=1),
                AppointmentModel.starts_at.asc(),
                AppointmentModel.id.desc(),
            )
            .limit(limit)
            .all()
        )

    def count_pending_appointments(
        self,
        *,
        clinic_name: str | None = None,
        include_sandbox: bool = False,
    ) -> int:
        """Count appointments awaiting reception confirmation within tenant scope."""
        query = self._scope_appointment_query(self.db.query(AppointmentModel)).filter(
            AppointmentModel.status == "pending_confirmation"
        )
        if clinic_name:
            query = query.filter(AppointmentModel.clinic_name == clinic_name)
        if not include_sandbox:
            query = query.filter(AppointmentModel.is_sandbox.is_(False))
        return query.count()

    def list_active_appointments_for_patient(
        self,
        *,
        clinic_id: int | None,
        clinic_name: str,
        patient_phone: str | None = None,
        conversation_id: int | None = None,
        is_sandbox: bool | None = None,
    ) -> list[AppointmentModel]:
        """Return active future/recent appointments for a patient to match reminder replies or rescheduling."""
        active_statuses = ("pending_confirmation", "confirmed", "confirmed_by_patient", "reschedule_requested")
        query = self.db.query(AppointmentModel).options(selectinload(AppointmentModel.reminders)).filter(
            AppointmentModel.status.in_(active_statuses)
        )
        if clinic_id is not None:
            query = query.filter(AppointmentModel.clinic_id == clinic_id)
        else:
            query = query.filter(AppointmentModel.clinic_name == clinic_name)
        if is_sandbox is not None:
            query = query.filter(AppointmentModel.is_sandbox.is_(bool(is_sandbox)))

        match_clauses = []
        if conversation_id is not None:
            match_clauses.append(AppointmentModel.conversation_id == conversation_id)
        if patient_phone:
            match_clauses.append(AppointmentModel.patient_phone == patient_phone)
        if not match_clauses:
            return []
        query = query.filter(or_(*match_clauses))
        return query.order_by(AppointmentModel.starts_at.asc(), AppointmentModel.id.desc()).all()

    def list_internal_busy_intervals(
        self,
        *,
        clinic_id: int | None,
        clinic_name: str,
        start_utc: datetime,
        end_utc: datetime,
        is_sandbox: bool = False,
        exclude_appointment_id: int | None = None,
    ) -> list[AppointmentModel]:
        """Return overlapping active internal or test-calendar appointments occupying slots."""
        occupying_statuses = ("pending_confirmation", "confirmed", "confirmed_by_patient")
        query = self.db.query(AppointmentModel).filter(
            AppointmentModel.status.in_(occupying_statuses),
            AppointmentModel.is_sandbox.is_(bool(is_sandbox)),
            AppointmentModel.starts_at < end_utc,
            AppointmentModel.ends_at > start_utc,
        )
        if clinic_id is not None:
            query = query.filter(AppointmentModel.clinic_id == clinic_id)
        else:
            query = query.filter(AppointmentModel.clinic_name == clinic_name)
        if exclude_appointment_id is not None:
            query = query.filter(AppointmentModel.id != exclude_appointment_id)
        return query.order_by(AppointmentModel.starts_at.asc()).all()

    def update_appointment(self, appointment_id: int, **fields) -> AppointmentModel | None:
        """Update fields on an appointment within current tenant scope."""
        appt = self.get_appointment(appointment_id)
        if appt is None:
            return None
        for key, value in fields.items():
            setattr(appt, key, value)
        appt.updated_at = utc_now()
        self.db.commit()
        self.db.refresh(appt)
        return appt

    def clear_sandbox_appointments(self, clinic_id: int | None = None) -> int:
        """Delete test-calendar appointments (is_sandbox=True) within current tenant scope."""
        query = self._scope_appointment_query(self.db.query(AppointmentModel)).filter(
            AppointmentModel.is_sandbox.is_(True)
        )
        if clinic_id is not None:
            query = query.filter(AppointmentModel.clinic_id == clinic_id)
        rows = query.all()
        deleted = len(rows)
        for row in rows:
            self.db.delete(row)
        self.db.commit()
        return deleted

    def create_or_get_reminder(
        self,
        *,
        appointment_id: int,
        clinic_id: int | None,
        clinic_name: str,
        reminder_type: str,
        scheduled_for: datetime,
        status: str = "pending",
        delivery_mode: str = "template",
        template_name: str | None = None,
    ) -> AppointmentReminderModel:
        """Idempotently create or fetch a scheduled reminder slot for (appointment_id, reminder_type)."""
        existing = (
            self.db.query(AppointmentReminderModel)
            .filter(
                AppointmentReminderModel.appointment_id == appointment_id,
                AppointmentReminderModel.reminder_type == reminder_type,
            )
            .first()
        )
        if existing is not None:
            return existing
        resolved_clinic_id = self._resolve_clinic_id(clinic_name, clinic_id)
        row = AppointmentReminderModel(
            appointment_id=appointment_id,
            clinic_id=resolved_clinic_id,
            clinic_name=clinic_name,
            reminder_type=reminder_type,
            scheduled_for=scheduled_for,
            status=status,
            delivery_mode=delivery_mode,
            template_name=template_name,
        )
        self.db.add(row)
        self.db.commit()
        self.db.refresh(row)
        return row

    def skip_pending_reminders_for_appointment(self, appointment_id: int, *, reason: str = "cancelled") -> int:
        """Mark pending reminders as skipped when an appointment is cancelled or rejected."""
        rows = (
            self.db.query(AppointmentReminderModel)
            .filter(
                AppointmentReminderModel.appointment_id == appointment_id,
                AppointmentReminderModel.status == "pending",
            )
            .all()
        )
        for row in rows:
            row.status = "skipped"
            row.error_message = reason
            row.updated_at = utc_now()
        if rows:
            self.db.commit()
        return len(rows)

    def list_due_reminders(self, now_utc: datetime | None = None, limit: int = 100) -> list[AppointmentReminderModel]:
        """Fetch pending reminders whose scheduled_for timestamp has arrived."""
        cutoff = now_utc or utc_now()
        return (
            self.db.query(AppointmentReminderModel)
            .options(joinedload(AppointmentReminderModel.appointment))
            .filter(
                AppointmentReminderModel.status == "pending",
                AppointmentReminderModel.scheduled_for <= cutoff,
            )
            .order_by(AppointmentReminderModel.scheduled_for.asc(), AppointmentReminderModel.id.asc())
            .limit(limit)
            .all()
        )

    def get_reminder_by_meta_message_id(self, meta_message_id: str) -> AppointmentReminderModel | None:
        """Lookup an appointment reminder by its Meta Cloud API message ID."""
        cleaned = (meta_message_id or "").strip()
        if not cleaned:
            return None
        return (
            self.db.query(AppointmentReminderModel)
            .filter(AppointmentReminderModel.meta_message_id == cleaned)
            .first()
        )

    def update_reminder_status(self, reminder_id: int, **fields) -> AppointmentReminderModel | None:
        """Update delivery status or patient response fields on an appointment reminder."""
        row = self.db.query(AppointmentReminderModel).filter(AppointmentReminderModel.id == reminder_id).first()
        if row is None:
            return None
        for key, value in fields.items():
            setattr(row, key, value)
        row.updated_at = utc_now()
        self.db.commit()
        self.db.refresh(row)
        return row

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

