"""SQLAlchemy ORM models for conversations, messages, and qualified leads."""

from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from app.db.database import Base


def utc_now() -> datetime:
    """Helper to return current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def ensure_utc(dt: datetime | None) -> datetime | None:
    """Normalize SQLite naive datetimes or aware datetimes to UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class ConversationModel(Base):
    """Represents an ongoing or completed patient conversation thread."""

    __tablename__ = "conversations"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    session_id = Column(String(160), unique=True, index=True, nullable=False)
    clinic_id = Column(Integer, ForeignKey("clinics.id", ondelete="RESTRICT"), index=True, nullable=True)
    clinic_name = Column(String(150), index=True, nullable=False)
    user_phone = Column(String(50), index=True, nullable=True)
    status = Column(String(30), default="bot", nullable=False)  # "bot", "human", "opted_out"
    handoff_reason = Column(String(100), nullable=True)
    context_reset_msg_id = Column(Integer, default=0, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)

    # Relationships
    messages = relationship(
        "MessageModel",
        back_populates="conversation",
        cascade="all, delete-orphan",
        order_by="MessageModel.created_at",
    )
    lead = relationship(
        "LeadModel",
        back_populates="conversation",
        uselist=False,
        cascade="all, delete-orphan",
    )


class MessageModel(Base):
    """Represents an individual message exchanged in a conversation."""

    __tablename__ = "messages"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    conversation_id = Column(Integer, ForeignKey("conversations.id", ondelete="CASCADE"), index=True, nullable=False)
    role = Column(String(20), nullable=False)  # "user" or "model"
    content = Column(Text, nullable=False)
    external_message_id = Column(String(150), unique=True, index=True, nullable=True)  # WhatsApp ID for idempotency
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)

    # Relationships
    conversation = relationship("ConversationModel", back_populates="messages")


class LeadModel(Base):
    """Represents a qualified patient lead collected by the bot."""

    __tablename__ = "leads"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    conversation_id = Column(
        Integer, ForeignKey("conversations.id", ondelete="CASCADE"), unique=True, index=True, nullable=False
    )
    clinic_id = Column(Integer, ForeignKey("clinics.id", ondelete="RESTRICT"), index=True, nullable=True)
    clinic_name = Column(String(150), index=True, nullable=False)
    name = Column(String(150), nullable=True)
    phone = Column(String(50), index=True, nullable=True)
    phone_confirmed = Column(Boolean, default=False, nullable=False)
    desired_service = Column(String(200), nullable=True)
    is_complete = Column(Boolean, default=False, index=True, nullable=False)
    team_notified = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)

    # Relationships
    conversation = relationship("ConversationModel", back_populates="lead")


class ClinicModel(Base):
    """Persistent clinic configuration managed via the web dashboard and routed by Meta phone_number_id."""

    __tablename__ = "clinics"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    slug = Column(String(80), unique=True, index=True, nullable=False)
    name = Column(String(150), nullable=False)
    address = Column(String(300), nullable=False)
    phone = Column(String(50), nullable=False)
    notification_phone = Column(Text, nullable=False)
    business_hours = Column(String(250), nullable=False)
    tone_of_voice = Column(String(300), nullable=False)
    cancellation_policy = Column(String(300), nullable=False)
    additional_details = Column(Text, nullable=False, default="")
    payment_methods = Column(JSON, nullable=False, default=list)
    services = Column(JSON, nullable=False, default=list)
    prohibited_topics = Column(JSON, nullable=False, default=list)
    meta_phone_number_id = Column(String(100), unique=True, index=True, nullable=True)
    notify_on_handoff = Column(Boolean, default=True, nullable=False)
    notify_on_qualified_lead = Column(Boolean, default=True, nullable=False)
    notify_on_booking_request = Column(Boolean, default=True, nullable=False)
    allow_simulator_notifications = Column(Boolean, default=False, nullable=False)
    notification_use_template_always = Column(Boolean, default=False, nullable=False)
    handoff_template_name = Column(String(120), default="", nullable=False)
    lead_template_name = Column(String(120), default="", nullable=False)
    booking_confirmation_template_name = Column(String(120), default="", nullable=False)
    reminder_template_name = Column(String(120), default="", nullable=False)
    template_language = Column(String(20), default="pt_BR", nullable=False)
    timezone = Column(String(60), default="America/Sao_Paulo", nullable=False)
    calendar_provider = Column(String(30), default="internal", nullable=False)
    google_calendar_id = Column(String(255), nullable=True)
    default_slot_duration_minutes = Column(Integer, default=60, nullable=False)
    min_booking_notice_minutes = Column(Integer, default=120, nullable=False)
    booking_horizon_days = Column(Integer, default=14, nullable=False)
    schedule_grid = Column(JSON, nullable=False, default=dict)
    reminders_enabled = Column(Boolean, default=True, nullable=False)
    reminder_scope = Column(String(30), default="all_calendar_events", nullable=False)
    reminder_24h_enabled = Column(Boolean, default=True, nullable=False)
    reminder_24h_hours_before = Column(Integer, default=24, nullable=False)
    reminder_2h_enabled = Column(Boolean, default=True, nullable=False)
    reminder_2h_hours_before = Column(Integer, default=2, nullable=False)
    reminder_use_template_always = Column(Boolean, default=True, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    is_default = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)


class NotificationLogModel(Base):
    """Persistent audit log for active WhatsApp alerts sent to clinic reception staff."""

    __tablename__ = "notification_logs"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    clinic_id = Column(Integer, ForeignKey("clinics.id", ondelete="RESTRICT"), index=True, nullable=True)
    clinic_name = Column(String(150), index=True, nullable=False)
    conversation_id = Column(Integer, ForeignKey("conversations.id", ondelete="SET NULL"), index=True, nullable=True)
    lead_id = Column(Integer, ForeignKey("leads.id", ondelete="SET NULL"), index=True, nullable=True)
    event_type = Column(String(30), index=True, nullable=False)  # "handoff" | "qualified_lead"
    trigger_source = Column(String(30), index=True, nullable=False, default="whatsapp")  # "whatsapp" | "simulator"
    recipient_phone = Column(String(50), index=True, nullable=False)
    delivery_mode = Column(String(20), nullable=False)  # "text" | "template"
    template_name = Column(String(120), nullable=True)
    template_language = Column(String(20), nullable=True)
    template_parameters = Column(JSON, nullable=False, default=list)
    status = Column(String(30), index=True, nullable=False, default="pending")
    meta_message_id = Column(String(150), unique=True, index=True, nullable=True)
    meta_phone_number_id = Column(String(100), nullable=True)
    error_code = Column(Integer, nullable=True)
    error_message = Column(Text, nullable=True)
    fallback_from_log_id = Column(Integer, ForeignKey("notification_logs.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)


class UserModel(Base):
    """Dashboard user account supporting agency_admin and clinic-scoped clinic_operator roles."""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            "(role = 'agency_admin' AND clinic_id IS NULL) OR (role = 'clinic_operator' AND clinic_id IS NOT NULL)",
            name="ck_users_role_clinic_scope",
        ),
    )

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    username = Column(String(80), unique=True, index=True, nullable=False)
    password_hash = Column(String(255), nullable=False)
    role = Column(String(30), default="clinic_operator", nullable=False)
    clinic_id = Column(Integer, ForeignKey("clinics.id", ondelete="RESTRICT"), index=True, nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    session_version = Column(Integer, default=1, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)

    clinic = relationship("ClinicModel")
    sessions = relationship(
        "UserSessionModel",
        back_populates="user",
        cascade="all, delete-orphan",
    )


class UserSessionModel(Base):
    """Persistent server-side session supporting idle/absolute TTL, revocation, and CSRF tokens."""

    __tablename__ = "user_sessions"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    token_hash = Column(String(64), unique=True, index=True, nullable=False)
    csrf_token = Column(String(128), nullable=False)
    session_version = Column(Integer, default=1, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    absolute_expires_at = Column(DateTime(timezone=True), nullable=False)
    revoked_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    last_seen_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)

    user = relationship("UserModel", back_populates="sessions")


class AppointmentModel(Base):
    """Represents a pre-booking, confirmed appointment, or synced calendar event per clinic."""

    __tablename__ = "appointments"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    clinic_id = Column(Integer, ForeignKey("clinics.id", ondelete="RESTRICT"), index=True, nullable=True)
    clinic_name = Column(String(150), index=True, nullable=False)
    conversation_id = Column(Integer, ForeignKey("conversations.id", ondelete="SET NULL"), index=True, nullable=True)
    lead_id = Column(Integer, ForeignKey("leads.id", ondelete="SET NULL"), index=True, nullable=True)
    patient_name = Column(String(150), nullable=True)
    patient_phone = Column(String(50), index=True, nullable=False)
    service_name = Column(String(200), nullable=False)
    duration_minutes = Column(Integer, default=60, nullable=False)
    starts_at = Column(DateTime(timezone=True), index=True, nullable=False)
    ends_at = Column(DateTime(timezone=True), index=True, nullable=False)
    status = Column(String(40), index=True, default="pending_confirmation", nullable=False)
    source = Column(String(30), index=True, default="bot", nullable=False)  # bot | manual_calendar | simulator_test
    is_sandbox = Column(Boolean, index=True, default=False, nullable=False)
    calendar_provider = Column(String(30), default="internal", nullable=False)
    external_calendar_id = Column(String(255), nullable=True)
    external_event_id = Column(String(255), index=True, nullable=True)
    professional_name = Column(String(150), nullable=True)
    rescheduled_from_id = Column(Integer, ForeignKey("appointments.id", ondelete="SET NULL"), nullable=True)
    notes = Column(Text, nullable=True)
    confirmed_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    confirmed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)

    reminders = relationship(
        "AppointmentReminderModel",
        back_populates="appointment",
        cascade="all, delete-orphan",
        order_by="AppointmentReminderModel.scheduled_for",
    )


class AppointmentReminderModel(Base):
    """Tracks scheduled and dispatched 24h/2h WhatsApp reminders for an appointment."""

    __tablename__ = "appointment_reminders"
    __table_args__ = (
        UniqueConstraint("appointment_id", "reminder_type", name="uq_appointment_reminder_type"),
    )

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    appointment_id = Column(Integer, ForeignKey("appointments.id", ondelete="CASCADE"), index=True, nullable=False)
    clinic_id = Column(Integer, ForeignKey("clinics.id", ondelete="RESTRICT"), index=True, nullable=True)
    clinic_name = Column(String(150), index=True, nullable=False)
    reminder_type = Column(String(16), nullable=False)  # "24h" | "2h"
    scheduled_for = Column(DateTime(timezone=True), index=True, nullable=False)
    sent_at = Column(DateTime(timezone=True), nullable=True)
    status = Column(String(30), index=True, default="pending", nullable=False)
    delivery_mode = Column(String(20), default="template", nullable=False)
    template_name = Column(String(120), nullable=True)
    meta_message_id = Column(String(150), unique=True, index=True, nullable=True)
    error_code = Column(Integer, nullable=True)
    error_message = Column(Text, nullable=True)
    patient_response = Column(String(30), nullable=True)  # confirmed | reschedule | cancelled
    responded_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)

    appointment = relationship("AppointmentModel", back_populates="reminders")
