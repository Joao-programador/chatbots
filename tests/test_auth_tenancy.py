"""Tests verifying authentication, CSRF, RBAC, multi-tenancy isolation, and migrations (MIG-01..MIG-07)."""

import hashlib
import hmac
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.auth import (
    ensure_bootstrap_admin,
    get_session_cookie_name,
    hash_password,
    login_attempt_limiter,
    verify_password,
)
from app.bot.clinic_config import ClinicConfig, ClinicInfo, ServiceItem, load_clinic_config
from app.bot.orchestrator import ConversationOrchestrator
from app.bot.schemas import LeadFields
from app.config import settings
from app.db.database import init_db
from app.db.models import Base, ConversationModel, LeadModel, UserModel, UserSessionModel
from app.db.repository import ChatbotRepository
from app.llm.base import MockLLMProvider
from app.whatsapp.debouncer import MessageDebouncer
from app.whatsapp.evolution import MockWhatsAppGateway
from scripts.backfill_clinic_ids import backfill_clinic_ids


def _make_isolated_env(monkeypatch):
    """Configure an isolated in-memory SQLite database wired to FastAPI and seeded clinics."""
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
    monkeypatch.setattr(main_module, "_clinic_orchestrators", {"clinica_exemplo": orch})
    return TestingSession, orch, engine


def _seed_two_clinics(db):
    repo = ChatbotRepository(db)
    repo.sync_yaml_clinics_to_db("clinica_exemplo", default_phone_number_id="111000")
    clinic_a = repo.get_clinic_by_slug("clinica_exemplo")
    clinic_b = repo.create_clinic(
        slug="clinica_b",
        config=ClinicConfig(
            clinic=ClinicInfo(
                name="Clínica B Estética",
                address="Av. Brasil, 200",
                phone="5511911112222",
                notification_phone="5511911113333",
                business_hours="Seg a Sex 08h-18h",
                tone_of_voice="Cordial",
                cancellation_policy="24h",
                payment_methods=["Pix"],
            ),
            services=[ServiceItem(name="Botox", description="Harmonização", price=None)],
            prohibited_topics=["Diagnósticos"],
        ),
        meta_phone_number_id="222000",
        is_active=True,
        is_default=False,
    )
    return clinic_a, clinic_b


def _sign_meta(raw_body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


def _login_post(client: TestClient, username: str, password: str, *, follow_redirects: bool = True):
    """Fetch /login pre-login CSRF token and submit credentials via POST /login."""
    import re

    login_page = client.get("/login")
    match = re.search(r'name="_csrf_token"\s+value="([^"]+)"', login_page.text)
    csrf_val = match.group(1) if match else ""
    return client.post(
        "/login",
        data={"username": username, "password": password, "_csrf_token": csrf_val},
        follow_redirects=follow_redirects,
    )


def test_mig01_user_role_check_constraint_and_legacy_column_migration():
    """MIG-01: Legacy DB receives nullable clinic_id columns and UserModel enforces role/clinic scope."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE clinics (id INTEGER PRIMARY KEY, slug VARCHAR(80), name VARCHAR(150))"))
        conn.execute(
            text("CREATE TABLE conversations (id INTEGER PRIMARY KEY, session_id VARCHAR(100), clinic_name VARCHAR(150))")
        )
        conn.execute(
            text("CREATE TABLE leads (id INTEGER PRIMARY KEY, conversation_id INTEGER, clinic_name VARCHAR(150))")
        )

    init_db(engine_override=engine)
    inspector = inspect(engine)
    assert "users" in inspector.get_table_names()
    assert "user_sessions" in inspector.get_table_names()
    assert "clinic_id" in {c["name"] for c in inspector.get_columns("conversations")}
    assert "clinic_id" in {c["name"] for c in inspector.get_columns("leads")}

    Session = sessionmaker(bind=engine)
    db = Session()
    try:
        bad_operator = UserModel(
            username="op_sem_clinica",
            password_hash=hash_password("SenhaForte@2026!"),
            role="clinic_operator",
            clinic_id=None,
        )
        db.add(bad_operator)
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
    finally:
        db.close()


def test_mig02_dual_write_and_backfill_dry_run_vs_apply(monkeypatch):
    """MIG-02: Repository dual-writes clinic_id and backfill script safely fixes legacy NULL rows."""
    TestingSession, _, _ = _make_isolated_env(monkeypatch)
    db = TestingSession()
    try:
        clinic_a, clinic_b = _seed_two_clinics(db)
        repo = ChatbotRepository(db)

        # Dual-write on new conversation + lead
        conv_new = repo.get_or_create_conversation("clinica_b:551199990001", clinic_b.name, "551199990001", clinic_id=clinic_b.id)
        lead_new = repo.upsert_lead(
            conv_new.id,
            clinic_b.name,
            LeadFields(name="Paciente Dual", phone="551199990001", desired_service="Botox"),
        )
        assert conv_new.clinic_id == clinic_b.id
        assert lead_new.clinic_id == clinic_b.id

        # Simulate legacy NULL clinic_id rows
        legacy_conv = ConversationModel(
            session_id="clinica_exemplo:551188880001",
            clinic_id=None,
            clinic_name=clinic_a.name,
            user_phone="551188880001",
            status="bot",
        )
        db.add(legacy_conv)
        db.commit()
        db.refresh(legacy_conv)
        legacy_lead = LeadModel(
            conversation_id=legacy_conv.id,
            clinic_id=None,
            clinic_name=clinic_a.name,
            name="Legado",
        )
        db.add(legacy_lead)
        db.commit()

        dry_stats = backfill_clinic_ids(db, apply_changes=False)
        assert dry_stats["conversations_updated"] == 1
        assert dry_stats["leads_updated"] == 1
        db.refresh(legacy_conv)
        assert legacy_conv.clinic_id is None

        apply_stats = backfill_clinic_ids(db, apply_changes=True)
        assert apply_stats["conversations_updated"] == 1
        assert apply_stats["leads_updated"] == 1
        db.refresh(legacy_conv)
        db.refresh(legacy_lead)
        assert legacy_conv.clinic_id == clinic_a.id
        assert legacy_lead.clinic_id == clinic_a.id
    finally:
        db.close()


def test_mig03_scrypt_login_rate_limit_and_logout_revocation(monkeypatch):
    """MIG-03: scrypt password verification, login rate limiting (429), DB sessions, and logout."""
    TestingSession, _, _ = _make_isolated_env(monkeypatch)
    password = "SuperPassword@2026!"
    hashed = hash_password(password)
    assert hashed.startswith("scrypt$")
    assert verify_password(password, hashed) is True
    assert verify_password("wrong", hashed) is False

    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "admin_username", "bootstrap_admin")
    monkeypatch.setattr(settings, "admin_password_hash", hashed)

    db = TestingSession()
    try:
        user = ensure_bootstrap_admin(db)
        assert user is not None and user.role == "agency_admin"
    finally:
        db.close()

    client = TestClient(main_module.app)
    login_attempt_limiter.clear()

    # Missing pre-login CSRF token must be rejected 403
    no_csrf = client.post("/login", data={"username": "bootstrap_admin", "password": password})
    assert no_csrf.status_code == 403

    # 5 failed logins trigger rate limit on the 6th
    for _ in range(5):
        bad = _login_post(client, "bootstrap_admin", "wrong")
        assert bad.status_code == 401
    blocked = _login_post(client, "bootstrap_admin", password)
    assert blocked.status_code == 429

    # Clear limiter and login legitimately
    login_attempt_limiter.clear()
    ok = _login_post(client, "bootstrap_admin", password, follow_redirects=False)
    assert ok.status_code == 303
    cookie_name = get_session_cookie_name()
    assert cookie_name in client.cookies

    home = client.get("/")
    assert home.status_code == 200
    assert "bootstrap_admin" in home.text

    # Logout via CSRF token extracted from DB session revokes session
    db = TestingSession()
    try:
        sess = db.query(UserSessionModel).first()
        csrf_val = sess.csrf_token
    finally:
        db.close()

    logout = client.post("/logout", data={"_csrf_token": csrf_val}, follow_redirects=False)
    assert logout.status_code == 303

    after_logout = client.get("/", follow_redirects=False)
    assert after_logout.status_code == 303
    assert after_logout.headers["location"] == "/login"


def test_mig04_htmx_redirect_and_prod_docs_disabled(monkeypatch):
    """MIG-04: HTMX receives 401 + HX-Redirect, browser gets 303, and /docs is 404 in production."""
    _make_isolated_env(monkeypatch)
    monkeypatch.setattr(settings, "environment", "production")
    client = TestClient(main_module.app)

    browser_resp = client.get("/", follow_redirects=False)
    assert browser_resp.status_code == 303
    assert browser_resp.headers["location"] == "/login"

    htmx_resp = client.get("/dashboard/conversations", headers={"HX-Request": "true"}, follow_redirects=False)
    assert htmx_resp.status_code == 401
    assert htmx_resp.headers.get("HX-Redirect") == "/login"

    for doc_path in ("/docs", "/redoc", "/openapi.json"):
        doc_resp = client.get(doc_path)
        assert doc_resp.status_code == 404


def test_mig05_csrf_enforced_and_opted_out_preserved_on_reset(monkeypatch):
    """MIG-05: Missing X-CSRF-Token returns 403 and reset_conversation_context preserves opted_out."""
    TestingSession, _, _ = _make_isolated_env(monkeypatch)
    client = TestClient(main_module.app)

    db = TestingSession()
    try:
        clinic_a, _ = _seed_two_clinics(db)
        user = UserModel(
            username="csrf_admin",
            password_hash=hash_password("SenhaForte@2026!"),
            role="agency_admin",
            clinic_id=None,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        conv = ChatbotRepository(db).get_or_create_conversation("5511900001111", clinic_a.name, "5511900001111", clinic_a.id)
        ChatbotRepository(db).update_conversation_status(conv.id, status="opted_out")
        conv_id = conv.id
    finally:
        db.close()

    _login_post(client, "csrf_admin", "SenhaForte@2026!")

    # POST without CSRF token must fail 403
    no_csrf = client.post("/chat", data={"message": "Oi!", "session_id": "web_s1"})
    assert no_csrf.status_code == 403

    # Extract CSRF token and verify reset-context preserves opted_out
    db = TestingSession()
    try:
        csrf_val = db.query(UserSessionModel).first().csrf_token
    finally:
        db.close()

    reset_resp = client.post(
        f"/dashboard/conversations/{conv_id}/reset-context",
        headers={"X-CSRF-Token": csrf_val},
    )
    assert reset_resp.status_code == 200

    db = TestingSession()
    try:
        conv_after = db.query(ConversationModel).filter_by(id=conv_id).first()
        assert conv_after.status == "opted_out"
    finally:
        db.close()


def test_mig06_clinic_operator_tenant_isolation_and_user_admin(monkeypatch):
    """MIG-06: clinic_operator cannot read, export, simulate, or mutate another clinic or admin resources."""
    TestingSession, _, _ = _make_isolated_env(monkeypatch)
    db = TestingSession()
    try:
        clinic_a, clinic_b = _seed_two_clinics(db)
        repo = ChatbotRepository(db)

        conv_a = repo.get_or_create_conversation("clinica_exemplo:5511911110001", clinic_a.name, "5511911110001", clinic_a.id)
        repo.add_message(conv_a.id, "user", "Mensagem Secreta Clínica A")
        repo.upsert_lead(conv_a.id, clinic_a.name, LeadFields(name="Paciente Sigiloso A", phone="5511911110001", desired_service="Limpeza"))

        conv_b = repo.get_or_create_conversation("clinica_b:5511922220002", clinic_b.name, "5511922220002", clinic_b.id)
        repo.add_message(conv_b.id, "user", "Mensagem Clínica B")
        repo.upsert_lead(conv_b.id, clinic_b.name, LeadFields(name="Paciente B", phone="5511922220002", desired_service="Botox"))

        admin = UserModel(username="agencia", password_hash=hash_password("SenhaForte@2026!"), role="agency_admin", clinic_id=None)
        db.add(admin)
        db.commit()
        conv_a_id, conv_b_id, clinic_b_id = conv_a.id, conv_b.id, clinic_b.id
        clinic_a_name = clinic_a.name
    finally:
        db.close()

    # Agency admin creates operator via POST /admin/users
    admin_client = TestClient(main_module.app)
    _login_post(admin_client, "agencia", "SenhaForte@2026!")
    db = TestingSession()
    try:
        admin_csrf = db.query(UserSessionModel).first().csrf_token
    finally:
        db.close()

    create_op = admin_client.post(
        "/admin/users",
        data={
            "username": "op_b",
            "password": "OperadorForte@2026!",
            "role": "clinic_operator",
            "clinic_id": str(clinic_b_id),
        },
        headers={"X-CSRF-Token": admin_csrf},
    )
    assert create_op.status_code == 200
    assert "op_b" in create_op.text

    # Login as Clinic B operator
    op_client = TestClient(main_module.app)
    _login_post(op_client, "op_b", "OperadorForte@2026!")
    db = TestingSession()
    try:
        op_user = db.query(UserModel).filter_by(username="op_b").first()
        op_csrf = (
            db.query(UserSessionModel)
            .filter(UserSessionModel.user_id == op_user.id)
            .first()
            .csrf_token
        )
    finally:
        db.close()

    # Even tampering ?clinic=Clínica A returns ONLY Clinic B leads/conversations/metrics
    leads_resp = op_client.get(f"/leads?clinic={clinic_a_name}")
    assert leads_resp.status_code == 200
    assert "Paciente B" in leads_resp.text
    assert "Paciente Sigiloso A" not in leads_resp.text

    csv_resp = op_client.get(f"/leads/export.csv?clinic={clinic_a_name}")
    assert csv_resp.status_code == 200
    assert "Paciente B" in csv_resp.text
    assert "Paciente Sigiloso A" not in csv_resp.text

    # Cross-tenant detail and mutation return 404
    assert op_client.get(f"/dashboard/conversations/{conv_a_id}").status_code == 404
    assert op_client.post(f"/dashboard/conversations/{conv_a_id}/reactivate", headers={"X-CSRF-Token": op_csrf}).status_code == 404
    assert op_client.get(f"/dashboard/conversations/{conv_b_id}").status_code == 200

    # Admin-only endpoints, Guide Hub, global meta diagnostics, and cross-clinic simulator return 403
    assert op_client.get("/dashboard/clinics").status_code == 403
    assert op_client.get("/admin/users").status_code == 403
    assert op_client.get("/dashboard/guide").status_code == 403
    assert op_client.get("/dashboard/guide/doc/state").status_code == 403
    assert op_client.post("/admin/init-evolution-schema", headers={"X-CSRF-Token": op_csrf}).status_code == 403
    assert op_client.get("/dashboard/clinic-info?clinic_slug=clinica_exemplo").status_code == 403
    assert op_client.post("/chat", data={"message": "Oi", "clinic_slug": "clinica_exemplo"}, headers={"X-CSRF-Token": op_csrf}).status_code == 403

    # Operator overview redacts global Meta events
    main_module._record_meta_event("meta_status", id="wamid.secret.fail", status="failed", errors=[{"code": 131030}])
    op_home = op_client.get("/")
    assert op_home.status_code == 200
    assert "Guia &amp; Roadmap" not in op_home.text
    assert "131030" not in op_home.text


def test_mig07_chat_sandbox_isolation_and_legacy_default_bridge(monkeypatch):
    """MIG-07: Authenticated /chat forces web_<slug>:u<id> prefix and Meta routing bridges legacy default sessions."""
    TestingSession, _, _ = _make_isolated_env(monkeypatch)
    secret = "meta_mig07_secret"
    monkeypatch.setattr(settings, "meta_app_secret", secret)
    monkeypatch.setattr(main_module, "whatsapp_gateway", MockWhatsAppGateway())
    monkeypatch.setattr(main_module, "debouncer", MessageDebouncer(delay_seconds=0))

    db = TestingSession()
    try:
        clinic_a, _ = _seed_two_clinics(db)
        repo = ChatbotRepository(db)
        # Pre-existing legacy active default chat without prefix
        legacy_conv = repo.get_or_create_conversation("5511977770001", clinic_a.name, "5511977770001", clinic_a.id)
        repo.add_message(legacy_conv.id, "user", "Histórico legado WhatsApp")

        admin = UserModel(username="sim_admin", password_hash=hash_password("SenhaForte@2026!"), role="agency_admin", clinic_id=None)
        db.add(admin)
        db.commit()
    finally:
        db.close()

    client = TestClient(main_module.app)
    _login_post(client, "sim_admin", "SenhaForte@2026!")
    db = TestingSession()
    try:
        csrf_val = db.query(UserSessionModel).first().csrf_token
    finally:
        db.close()

    # Authenticated user attempts to hijack legacy session_id via /chat -> forced into web_clinica_exemplo:u1:...
    chat_resp = client.post(
        "/chat",
        data={"message": "Teste forjado", "session_id": "5511977770001", "clinic_slug": "clinica_exemplo"},
        headers={"X-CSRF-Token": csrf_val},
    )
    assert chat_resp.status_code == 200

    db = TestingSession()
    try:
        legacy_after = db.query(ConversationModel).filter_by(session_id="5511977770001").first()
        assert len(legacy_after.messages) == 1
        sandbox = db.query(ConversationModel).filter(ConversationModel.session_id.like("web_clinica_exemplo:u%:5511977770001")).first()
        assert sandbox is not None
    finally:
        db.close()

    # Legacy WhatsApp user continues on legacy session via compatibility bridge; brand-new default phone gets prefixed
    legacy_payload = json.dumps(
        {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "changes": [
                        {
                            "field": "messages",
                            "value": {
                                "metadata": {"phone_number_id": "111000"},
                                "messages": [{"from": "5511977770001", "id": "wamid.leg.1", "type": "text", "text": {"body": "Oi de novo"}}],
                            },
                        }
                    ]
                }
            ],
        }
    ).encode("utf-8")
    new_payload = json.dumps(
        {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "changes": [
                        {
                            "field": "messages",
                            "value": {
                                "metadata": {"phone_number_id": "111000"},
                                "messages": [{"from": "5511966660002", "id": "wamid.new.1", "type": "text", "text": {"body": "Oi novo"}}],
                            },
                        }
                    ]
                }
            ],
        }
    ).encode("utf-8")

    assert client.post("/webhook/meta", content=legacy_payload, headers={"Content-Type": "application/json", "X-Hub-Signature-256": _sign_meta(legacy_payload, secret)}).status_code == 200
    assert client.post("/webhook/meta", content=new_payload, headers={"Content-Type": "application/json", "X-Hub-Signature-256": _sign_meta(new_payload, secret)}).status_code == 200

    db = TestingSession()
    try:
        assert db.query(ConversationModel).filter_by(session_id="5511977770001").first() is not None
        assert db.query(ConversationModel).filter_by(session_id="clinica_exemplo:5511966660002").first() is not None

        # Switching clinica_b to is_default must NEVER hijack clinica_exemplo's legacy 5511977770001 session
        ChatbotRepository(db).set_default_clinic("clinica_b")
    finally:
        db.close()

    b_payload = json.dumps(
        {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "changes": [
                        {
                            "field": "messages",
                            "value": {
                                "metadata": {"phone_number_id": "222000"},
                                "messages": [{"from": "5511977770001", "id": "wamid.b.hijack", "type": "text", "text": {"body": "Oi Clínica B"}}],
                            },
                        }
                    ]
                }
            ],
        }
    ).encode("utf-8")
    assert client.post("/webhook/meta", content=b_payload, headers={"Content-Type": "application/json", "X-Hub-Signature-256": _sign_meta(b_payload, secret)}).status_code == 200

    db = TestingSession()
    try:
        legacy_a = db.query(ConversationModel).filter_by(session_id="5511977770001").first()
        isolated_b = db.query(ConversationModel).filter_by(session_id="clinica_b:5511977770001").first()
        assert isolated_b is not None
        assert legacy_a.clinic_id != isolated_b.clinic_id
    finally:
        db.close()


def test_sec14_lgpd_cleanup_requires_admin_or_token(monkeypatch):
    """SEC-14: /admin/lgpd-cleanup denies unauthenticated/operator access and runs for agency_admin or token."""
    TestingSession, _, _ = _make_isolated_env(monkeypatch)
    monkeypatch.setattr(settings, "admin_debug_token", "lgpd_cron_secret_123")

    db = TestingSession()
    try:
        clinic_a, _ = _seed_two_clinics(db)
        op_user = UserModel(
            username="op_lgpd",
            password_hash=hash_password("OperadorForte@2026!"),
            role="clinic_operator",
            clinic_id=clinic_a.id,
        )
        db.add(op_user)
        db.commit()
    finally:
        db.close()

    client = TestClient(main_module.app)
    assert client.post("/admin/lgpd-cleanup").status_code == 401
    assert client.post("/admin/lgpd-cleanup", headers={"X-Admin-Token": "wrong"}).status_code == 401

    _login_post(client, "op_lgpd", "OperadorForte@2026!")
    assert client.post("/admin/lgpd-cleanup").status_code == 403

    token_resp = client.post("/admin/lgpd-cleanup?days=90", headers={"X-Admin-Token": "lgpd_cron_secret_123"})
    assert token_resp.status_code == 200
    assert token_resp.json()["retention_days"] == 90
