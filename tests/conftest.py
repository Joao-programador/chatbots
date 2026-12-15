"""Shared pytest fixtures isolating tests from developer .env and providing explicit session auth helpers."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.auth import (
    create_user_session,
    get_session_cookie_name,
    hash_password,
    login_attempt_limiter,
)
from app.bot.clinic_config import load_clinic_config
from app.bot.orchestrator import ConversationOrchestrator
from app.config import settings
from app.db.models import Base, UserModel
from app.llm.base import MockLLMProvider

_PRECOMPUTED_TEST_PASSWORD_HASH = hash_password("SenhaForte@2026!")


@pytest.fixture(autouse=True)
def _isolate_local_waba_env(monkeypatch):
    """Ensure local .env settings and login rate limiters do not bleed across tests."""
    monkeypatch.setattr(settings, "meta_waba_id", "")
    login_attempt_limiter.clear()


def login_as_test_user(
    client: TestClient,
    db: Session,
    *,
    username: str = "admin_test",
    role: str = "agency_admin",
    clinic_id: int | None = None,
) -> tuple[UserModel, str]:
    """Create/reuse a test user in db, open a session cookie on client, and configure CSRF header."""
    user = db.query(UserModel).filter(UserModel.username == username).first()
    if user is None:
        user = UserModel(
            username=username,
            password_hash=_PRECOMPUTED_TEST_PASSWORD_HASH,
            role=role,
            clinic_id=clinic_id,
            is_active=True,
            session_version=1,
        )
        db.add(user)
        db.commit()
        db.refresh(user)

    raw_token, user_session = create_user_session(db, user)
    client.cookies.set(get_session_cookie_name(), raw_token)
    client.headers["X-CSRF-Token"] = user_session.csrf_token
    return user, user_session.csrf_token


def build_isolated_auth_app(monkeypatch, *, role: str = "agency_admin", clinic_id: int | None = None):
    """Build isolated SQLite DB + FastAPI TestClient authenticated as an agency_admin (or clinic_operator)."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    monkeypatch.setattr(main_module, "SessionLocal", TestingSession)
    monkeypatch.setattr(main_module, "engine", engine)

    orch = ConversationOrchestrator(
        clinic_config=load_clinic_config(),
        llm_provider=MockLLMProvider(),
        session_factory=TestingSession,
    )
    monkeypatch.setattr(main_module, "web_orchestrator", orch)
    monkeypatch.setitem(main_module._clinic_orchestrators, settings.active_client, orch)

    client = TestClient(main_module.app)
    db = TestingSession()
    try:
        login_as_test_user(client, db, role=role, clinic_id=clinic_id)
    finally:
        db.close()

    return client, TestingSession, orch


@pytest.fixture
def auth_client(monkeypatch):
    """Provide an isolated authenticated agency_admin TestClient with valid session + CSRF."""
    client, _, _ = build_isolated_auth_app(monkeypatch)
    return client
