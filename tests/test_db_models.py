"""Automated tests for database models and relationships."""

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker

from app.db.database import init_db
from app.db.models import ConversationModel, LeadModel, MessageModel


@pytest.fixture
def memory_db():
    """Create an isolated in-memory SQLite database for testing."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
    )
    init_db(engine_override=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = TestingSessionLocal()
    try:
        yield session, engine
    finally:
        session.close()


def test_init_db_creates_all_tables(memory_db):
    """Verify that all three core tables are properly created in the database."""
    _, engine = memory_db
    inspector = inspect(engine)
    tables = inspector.get_table_names()

    assert "conversations" in tables
    assert "messages" in tables
    assert "leads" in tables


def test_conversation_and_messages_relationship(memory_db):
    """Verify that messages are linked to conversations and deleted on cascade."""
    session, _ = memory_db

    # Create conversation
    conv = ConversationModel(
        session_id="session_test_123",
        clinic_name="Clínica Sorriso & Estética",
        user_phone="5511999990000",
    )
    session.add(conv)
    session.commit()
    session.refresh(conv)

    # Add messages
    m1 = MessageModel(conversation_id=conv.id, role="user", content="Olá!")
    m2 = MessageModel(conversation_id=conv.id, role="model", content="Como posso ajudar?")
    session.add_all([m1, m2])
    session.commit()

    # Query back
    fetched_conv = session.query(ConversationModel).filter_by(session_id="session_test_123").first()
    assert len(fetched_conv.messages) == 2
    assert fetched_conv.messages[0].content == "Olá!"
    assert fetched_conv.messages[1].content == "Como posso ajudar?"

    # Test cascade delete
    session.delete(fetched_conv)
    session.commit()

    assert session.query(MessageModel).count() == 0


def test_lead_lifecycle(memory_db):
    """Verify creating, updating, and completing a lead associated with a conversation."""
    session, _ = memory_db

    conv = ConversationModel(
        session_id="session_lead_abc",
        clinic_name="Clínica Sorriso & Estética",
        user_phone="5511988887777",
    )
    session.add(conv)
    session.commit()
    session.refresh(conv)

    # Create in-progress lead
    lead = LeadModel(
        conversation_id=conv.id,
        clinic_name=conv.clinic_name,
        name="Juliana Silva",
        phone=conv.user_phone,
        phone_confirmed=False,
        desired_service="Clareamento Dental a Laser",
        is_complete=False,
    )
    session.add(lead)
    session.commit()
    session.refresh(conv)

    assert conv.lead is not None
    assert conv.lead.is_complete is False

    # Mark as completed
    conv.lead.phone_confirmed = True
    conv.lead.is_complete = True
    session.commit()

    # Verify updated state
    fetched_lead = session.query(LeadModel).filter_by(conversation_id=conv.id).first()
    assert fetched_lead.is_complete is True
    assert fetched_lead.phone_confirmed is True
    assert fetched_lead.name == "Juliana Silva"
