"""Phase 8: Automated tests for Rate Limiting (Anti-Spam) and Agency Metrics (/metrics)."""

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.bot.clinic_config import load_clinic_config
from app.bot.orchestrator import ConversationOrchestrator
from app.bot.rate_limiter import InMemoryRateLimiter
from app.bot.schemas import LeadFields
from app.db.database import Base
from app.db.repository import ChatbotRepository
from app.llm.base import MockLLMProvider
from app.main import app

client = TestClient(app)


# ============================================================================
# 1. RATE LIMITER UNIT & INTEGRATION TESTS
# ============================================================================


def test_rate_limiter_allows_within_limit():
    """Rate limiter should allow requests up to max_requests within the window."""
    limiter = InMemoryRateLimiter(max_requests=3, window_seconds=60)

    for _ in range(3):
        allowed, retry_after = limiter.is_allowed("5511999990001")
        assert allowed is True
        assert retry_after == 0


def test_rate_limiter_blocks_excess_and_returns_retry_seconds():
    """Rate limiter should block the 4th request when max_requests=3 and return retry seconds."""
    limiter = InMemoryRateLimiter(max_requests=3, window_seconds=60)

    for _ in range(3):
        limiter.is_allowed("5511999990002")

    allowed, retry_after = limiter.is_allowed("5511999990002")
    assert allowed is False
    assert retry_after >= 1

    msg = limiter.get_rate_limit_message(retry_after)
    assert "aguarde" in msg.lower()
    assert str(retry_after) in msg


def test_rate_limiter_isolates_different_phones_and_resets():
    """Blocking one phone must not affect another phone, and reset() must unblock immediately."""
    limiter = InMemoryRateLimiter(max_requests=2, window_seconds=60)

    limiter.is_allowed("5511999990003")
    limiter.is_allowed("5511999990003")
    blocked, _ = limiter.is_allowed("5511999990003")
    assert blocked is False

    # Another patient phone should still be allowed
    other_allowed, _ = limiter.is_allowed("5511999990004")
    assert other_allowed is True

    # Resetting blocked phone should allow again
    limiter.reset("5511999990003")
    unblocked, _ = limiter.is_allowed("5511999990003")
    assert unblocked is True


def test_orchestrator_enforces_rate_limiter_without_calling_llm():
    """Orchestrator should intercept spam bursts with a polite warning before calling the LLM."""
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    strict_limiter = InMemoryRateLimiter(max_requests=2, window_seconds=60)
    orch = ConversationOrchestrator(
        clinic_config=load_clinic_config(),
        llm_provider=MockLLMProvider(),
        session_factory=TestingSession,
        rate_limiter=strict_limiter,
    )

    res1 = orch.process_message("Oi", session_id="spam_user", user_phone="5511988881111")
    res2 = orch.process_message("Tudo bem?", session_id="spam_user", user_phone="5511988881111")
    res3 = orch.process_message("Me responde!", session_id="spam_user", user_phone="5511988881111")

    assert "aguarde" not in res1.reply.lower()
    assert "aguarde" not in res2.reply.lower()
    assert "aguarde" in res3.reply.lower()


# ============================================================================
# 2. AGENCY METRICS REPOSITORY & ENDPOINT TESTS
# ============================================================================


def test_repository_get_agency_metrics_aggregates_accurately():
    """Verify get_agency_metrics computes accurate conversion rate, handoffs, and top services."""
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    db = TestingSession()
    try:
        repo = ChatbotRepository(db)

        # Conversation 1: Qualified Lead for Botox
        conv1 = repo.get_or_create_conversation("s1", "Clínica Bela", "5511911111111")
        repo.add_message(conv1.id, "user", "Quero fazer Botox")
        repo.add_message(conv1.id, "model", "Claro! Qual seu nome?")
        lead1 = repo.upsert_lead(
            conv1.id,
            "Clínica Bela",
            LeadFields(name="Mariana", phone="5511911111111", phone_confirmed=True, desired_service="Botox"),
        )
        lead1.is_complete = True
        db.commit()

        # Conversation 2: Handoff due to urgency
        conv2 = repo.get_or_create_conversation("s2", "Clínica Bela", "5511922222222")
        repo.add_message(conv2.id, "user", "Estou com dor forte")
        repo.update_conversation_status(conv2.id, status="human", handoff_reason="health_urgency")

        metrics = repo.get_agency_metrics(clinic_name="Clínica Bela")

        assert metrics["clinic_name"] == "Clínica Bela"
        assert metrics["total_conversations"] == 2
        assert metrics["total_messages"] == 3
        assert metrics["total_leads"] == 2
        assert metrics["completed_leads"] == 1
        assert metrics["conversion_rate_percent"] == 50.0
        assert metrics["handoff_count"] == 1
        assert metrics["handoffs_by_reason"]["health_urgency"] == 1
        assert metrics["top_services"]["Botox"] == 1
    finally:
        db.close()


def test_metrics_http_endpoints_return_valid_json(auth_client):
    """GET /metrics and GET /api/metrics should return HTTP 200 with expected agency KPI keys."""
    for path in ("/metrics", "/api/metrics"):
        response = auth_client.get(path)
        assert response.status_code == 200
        data = response.json()
        assert "total_conversations" in data
        assert "total_messages" in data
        assert "completed_leads" in data
        assert "conversion_rate_percent" in data
        assert "handoffs_by_reason" in data
        assert "top_services" in data
