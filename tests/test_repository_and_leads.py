"""Automated tests for repository, lead qualification, and LGPD retention."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.bot.clinic_config import load_clinic_config
from app.bot.schemas import LeadFields
from app.db.database import Base
from app.db.models import ConversationModel
from app.db.repository import ChatbotRepository
from app.services.lead_service import LeadService, mask_name, mask_phone


@pytest.fixture
def repo():
    """Create an isolated in-memory database with a repository instance."""
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = TestingSession()
    repository = ChatbotRepository(session)
    try:
        yield repository, session
    finally:
        session.close()


def test_get_or_create_conversation_and_idempotency(repo):
    """Verify conversation creation and message idempotency."""
    repository, _ = repo

    conv = repository.get_or_create_conversation("user_101", "Clínica Teste", "5511999991111")
    assert conv.session_id == "user_101"
    assert conv.lead is not None

    # First message with external ID
    m1 = repository.add_message(conv.id, "user", "Oi", external_message_id="msg_abc_01")
    assert m1.id is not None

    # Duplicate message with same external ID should not duplicate
    m2 = repository.add_message(conv.id, "user", "Oi repetido", external_message_id="msg_abc_01")
    assert m2.id == m1.id
    assert len(conv.messages) == 1


def test_get_recent_messages_order_and_limit(repo):
    """Verify that recent messages are returned in ascending chronological order up to limit."""
    repository, _ = repo
    conv = repository.get_or_create_conversation("user_order", "Clínica Teste")

    for i in range(5):
        repository.add_message(conv.id, "user", f"Mensagem {i}")

    recent = repository.get_recent_messages(conv.id, limit=3)
    assert len(recent) == 3
    assert recent[0].content == "Mensagem 2"
    assert recent[1].content == "Mensagem 3"
    assert recent[2].content == "Mensagem 4"


def test_lead_qualification_lifecycle(repo):
    """Verify lead service lifecycle: completes and notifies when all 3 fields are present."""
    repository, _ = repo
    clinic_config = load_clinic_config()
    lead_service = LeadService()

    conv = repository.get_or_create_conversation("user_lead", clinic_config.clinic.name)

    # 1. Partial: Only name
    lead_model, newly = lead_service.process_qualification_turn(
        repository, conv.id, clinic_config, LeadFields(name="Carlos Lima")
    )
    assert newly is False
    assert lead_model.is_complete is False
    assert lead_model.team_notified is False

    # 2. Partial: Added service, but phone not confirmed
    lead_model, newly = lead_service.process_qualification_turn(
        repository, conv.id, clinic_config, LeadFields(desired_service="Limpeza Dental")
    )
    assert newly is False
    assert lead_model.is_complete is False

    # 3. Final: Phone confirmed -> Becomes complete and notifies
    lead_model, newly = lead_service.process_qualification_turn(
        repository, conv.id, clinic_config, LeadFields(phone="5511988887777", phone_confirmed=True)
    )
    assert newly is True
    assert lead_model.is_complete is True
    assert lead_model.team_notified is True

    # 4. Subsequent turn does not re-notify
    lead_model, newly = lead_service.process_qualification_turn(
        repository, conv.id, clinic_config, LeadFields(name="Carlos Lima da Silva")
    )
    assert newly is False


def test_lgpd_masking_helpers():
    """Verify LGPD masking utilities."""
    assert mask_phone("5511999998888") == "5511*****8888"
    assert mask_name("Ana Paula Souza") == "Ana P. ***"
    assert mask_name("Joao") == "J***"


def test_lgpd_retention_purge(repo):
    """Verify that old conversations and related data are purged based on retention days."""
    repository, session = repo

    old_conv = repository.get_or_create_conversation("old_session", "Clínica Teste")
    old_date = datetime.now(timezone.utc) - timedelta(days=35)

    # Backdate conversation
    old_conv.created_at = old_date
    session.commit()

    # Add active conversation
    repository.get_or_create_conversation("active_session", "Clínica Teste")

    assert session.query(ConversationModel).count() == 2

    # Purge older than 30 days
    purged = repository.delete_data_older_than(days=30)
    assert purged == 1
    assert session.query(ConversationModel).count() == 1
    assert session.query(ConversationModel).first().session_id == "active_session"
