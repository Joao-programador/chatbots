"""SQLAlchemy ORM models for conversations, messages, and qualified leads."""

from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, Column, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import relationship

from app.db.database import Base


def utc_now() -> datetime:
    """Helper to return current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


class ConversationModel(Base):
    """Represents an ongoing or completed patient conversation thread."""

    __tablename__ = "conversations"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    session_id = Column(String(100), unique=True, index=True, nullable=False)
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
    notification_phone = Column(String(50), nullable=False)
    business_hours = Column(String(250), nullable=False)
    tone_of_voice = Column(String(300), nullable=False)
    cancellation_policy = Column(String(300), nullable=False)
    additional_details = Column(Text, nullable=False, default="")
    payment_methods = Column(JSON, nullable=False, default=list)
    services = Column(JSON, nullable=False, default=list)
    prohibited_topics = Column(JSON, nullable=False, default=list)
    meta_phone_number_id = Column(String(100), unique=True, index=True, nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    is_default = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)
