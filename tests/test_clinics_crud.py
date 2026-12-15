"""Phase 11: Automated tests for DB-persisted clinics CRUD via UI and multi-tenant Meta routing."""

import hashlib
import hmac
import json

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.bot.clinic_config import ClinicConfig, ClinicInfo, ServiceItem
from app.bot.orchestrator import ConversationOrchestrator
from app.config import settings
from app.db.database import init_db
from app.db.models import Base, ConversationModel
from app.db.repository import ChatbotRepository
from app.llm.base import MockLLMProvider
from app.whatsapp.debouncer import MessageDebouncer
from app.whatsapp.meta import MetaCloudGateway
from tests.conftest import login_as_test_user


def _setup_isolated_app(monkeypatch):
    """Create isolated in-memory SQLite DB wired into FastAPI app + orchestrator + admin session."""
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
        llm_provider=MockLLMProvider(),
        session_factory=TestingSession,
    )
    monkeypatch.setattr(main_module, "web_orchestrator", orch)
    monkeypatch.setattr(main_module, "_clinic_orchestrators", {"clinica_exemplo": orch})

    client = TestClient(main_module.app)
    db = TestingSession()
    try:
        login_as_test_user(client, db)
    finally:
        db.close()

    return client, TestingSession, orch


def test_sync_yaml_clinics_to_db_idempotent_and_preserves_ui_edits(monkeypatch):
    """YAML seed must run only for missing slugs and never overwrite edits saved in DB."""
    _, TestingSession, _ = _setup_isolated_app(monkeypatch)
    db = TestingSession()
    try:
        repo = ChatbotRepository(db)
        inserted_first = repo.sync_yaml_clinics_to_db("clinica_exemplo", default_phone_number_id="111000")
        assert inserted_first >= 1

        clinic = repo.get_clinic_by_slug("clinica_exemplo")
        assert clinic is not None
        assert clinic.is_default is True
        assert clinic.meta_phone_number_id == "111000"

        # Edit clinic in DB (simulating UI edit)
        updated_cfg = ClinicConfig(
            clinic=ClinicInfo(
                name="Sorriso Editada via UI",
                address=clinic.address,
                phone=clinic.phone,
                notification_phone=clinic.notification_phone,
                business_hours=clinic.business_hours,
                tone_of_voice=clinic.tone_of_voice,
                cancellation_policy=clinic.cancellation_policy,
                payment_methods=["Pix"],
            ),
            services=[ServiceItem(name="Avaliação VIP", description="Avaliação completa", price=None)],
            prohibited_topics=["Diagnósticos"],
        )
        repo.update_clinic("clinica_exemplo", updated_cfg, meta_phone_number_id="111000")

        # Re-sync must not overwrite DB changes
        inserted_second = repo.sync_yaml_clinics_to_db("clinica_exemplo", default_phone_number_id="111000")
        assert inserted_second == 0
        persisted = repo.get_clinic_by_slug("clinica_exemplo")
        assert persisted.name == "Sorriso Editada via UI"
        assert persisted.services[0]["name"] == "Avaliação VIP"
    finally:
        db.close()


def test_create_edit_toggle_and_simulate_db_clinic_via_ui(monkeypatch):
    """Full UI lifecycle: create clinic with fixed & eval services, validate errors, edit, toggle, simulate."""
    client, TestingSession, _ = _setup_isolated_app(monkeypatch)

    # 1. Validation error (422) if fixed price is blank
    bad_resp = client.post(
        "/dashboard/clinics",
        data={
            "name": "Clínica Bela Face",
            "slug": "",
            "address": "Rua das Flores, 50",
            "phone": "5511988880000",
            "notification_phone": "5511988881111",
            "business_hours": "Seg a Sex 09h-18h",
            "tone_of_voice": "Cordial",
            "cancellation_policy": "24h antes",
            "additional_details": "Estacionamento gratuito no subsolo.",
            "payment_methods_text": "Pix\nCartão",
            "prohibited_topics_text": "Receita médica",
            "meta_phone_number_id": "222333444",
            "is_active": "true",
            "service_name": ["Peeling Facial"],
            "service_description": ["Renovação da pele"],
            "service_price_mode": ["fixed"],
            "service_price": [""],
        },
    )
    assert bad_resp.status_code == 422
    assert "Informe o valor em R$" in bad_resp.text

    # 2. Valid create with 1 fixed service (BR comma) and 1 evaluation service
    ok_resp = client.post(
        "/dashboard/clinics",
        data={
            "name": "Clínica Bela Face",
            "slug": "",
            "address": "Rua das Flores, 50",
            "phone": "5511988880000",
            "notification_phone": "5511988881111",
            "business_hours": "Seg a Sex 09h-18h",
            "tone_of_voice": "Cordial",
            "cancellation_policy": "24h antes",
            "additional_details": "Estacionamento gratuito no subsolo.",
            "payment_methods_text": "Pix\nCartão",
            "prohibited_topics_text": "Receita médica",
            "meta_phone_number_id": "222333444",
            "is_active": "true",
            "service_name": ["Peeling Facial", "Bioestimulador"],
            "service_description": ["Renovação da pele", "Estímulo de colágeno"],
            "service_price_mode": ["fixed", "eval"],
            "service_price": ["250,00", ""],
        },
    )
    assert ok_resp.status_code == 200
    assert "clinicsUpdated" in ok_resp.headers.get("HX-Trigger", "")
    assert "Clínica Bela Face" in ok_resp.text
    assert "clinica_bela_face" in ok_resp.text

    # Verify DB persisted both services and additional_details accurately
    db = TestingSession()
    try:
        saved = ChatbotRepository(db).get_clinic_by_slug("clinica_bela_face")
        assert saved is not None
        assert saved.meta_phone_number_id == "222333444"
        assert saved.additional_details == "Estacionamento gratuito no subsolo."
        assert saved.services[0]["price"] == 250.0
        assert saved.services[1]["price"] is None
    finally:
        db.close()

    assert "Estacionamento gratuito no subsolo." in ok_resp.text

    # 3. Dropdown options updated & UI form/modals present
    opts_resp = client.get("/dashboard/clinic-options?target=sim")
    assert opts_resp.status_code == 200
    assert "clinica_bela_face" in opts_resp.text

    new_form_resp = client.get("/dashboard/clinics/new")
    assert new_form_resp.status_code == 200
    assert "Importar JSON" in new_form_resp.text

    home_resp = client.get("/")
    assert home_resp.status_code == 200
    assert "services-json-dialog" in home_resp.text
    assert "parseServicesJsonInput" in home_resp.text

    # 4. Simulator works for DB-only clinic without any YAML file on disk
    chat_resp = client.post(
        "/chat",
        data={
            "message": "Oi!",
            "session_id": "web_clinica_bela_face",
            "clinic_slug": "clinica_bela_face",
        },
    )
    assert chat_resp.status_code == 200

    # 5. Toggle inactive and set default
    toggle_resp = client.post("/dashboard/clinics/clinica_bela_face/toggle-active")
    assert toggle_resp.status_code == 200
    assert "desativada" in toggle_resp.text

    default_resp = client.post("/dashboard/clinics/clinica_bela_face/set-default")
    assert default_resp.status_code == 200
    assert "definida como clínica padrão" in default_resp.text


def test_multi_tenant_meta_webhook_routing_and_outbound_phone_id(monkeypatch):
    """Inbound Meta webhooks route to different clinics by phone_number_id and reply using each clinic's ID."""
    client, TestingSession, _ = _setup_isolated_app(monkeypatch)
    app_secret = "meta_secret_crud_routing"
    monkeypatch.setattr(settings, "meta_app_secret", app_secret)
    monkeypatch.setattr(settings, "meta_waba_id", "")
    monkeypatch.setattr(main_module, "debouncer", MessageDebouncer(delay_seconds=0))

    # LLM replies echoing clinic name extracted from system_instruction
    class _ClinicAwareLLM(MockLLMProvider):
        def generate_response(self, system_instruction, messages, response_schema=None):
            first_line = system_instruction.splitlines()[0]
            return json.dumps(
                {
                    "reply": f"Resposta de: {first_line}",
                    "intent": "faq",
                    "lead_fields": {
                        "name": None,
                        "phone": None,
                        "phone_confirmed": False,
                        "desired_service": None,
                    },
                    "handoff": False,
                    "handoff_reason": None,
                }
            )

    orch = ConversationOrchestrator(llm_provider=_ClinicAwareLLM(), session_factory=TestingSession)
    monkeypatch.setattr(main_module, "web_orchestrator", orch)
    monkeypatch.setattr(main_module, "_clinic_orchestrators", {"clinica_exemplo": orch})

    sent_requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sent_requests.append((str(request.url), body["text"]["body"]))
        return httpx.Response(200, json={"messages": [{"id": f"wamid.out.{len(sent_requests)}"}]})

    meta_gw = MetaCloudGateway(
        access_token="perm_token_123",
        phone_number_id="111000",
        api_version="v21.0",
        transport=httpx.MockTransport(handler),
    )
    monkeypatch.setattr(main_module, "whatsapp_gateway", meta_gw)

    # Seed default clinic with 111000 and create second clinic with 222000
    db = TestingSession()
    try:
        repo = ChatbotRepository(db)
        repo.sync_yaml_clinics_to_db("clinica_exemplo", default_phone_number_id="111000")
        repo.create_clinic(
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
    finally:
        db.close()

    def _meta_payload(phone_number_id: str, msg_id: str) -> dict:
        return {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "changes": [
                        {
                            "field": "messages",
                            "value": {
                                "messaging_product": "whatsapp",
                                "metadata": {"phone_number_id": phone_number_id},
                                "messages": [
                                    {
                                        "from": "5511999990001",
                                        "id": msg_id,
                                        "type": "text",
                                        "text": {"body": "Olá, quero informações"},
                                    }
                                ],
                            },
                        }
                    ]
                }
            ],
        }

    body_1 = json.dumps(_meta_payload("111000", "wamid.in.1")).encode("utf-8")
    sig_1 = "sha256=" + hmac.new(app_secret.encode("utf-8"), body_1, hashlib.sha256).hexdigest()
    body_2 = json.dumps(_meta_payload("222000", "wamid.in.2")).encode("utf-8")
    sig_2 = "sha256=" + hmac.new(app_secret.encode("utf-8"), body_2, hashlib.sha256).hexdigest()

    r1 = client.post(
        "/webhook/meta",
        content=body_1,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": sig_1},
    )
    r2 = client.post(
        "/webhook/meta",
        content=body_2,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": sig_2},
    )

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert len(sent_requests) == 2

    assert sent_requests[0][0] == "https://graph.facebook.com/v21.0/111000/messages"
    assert "Clínica Sorriso & Estética" in sent_requests[0][1]

    assert sent_requests[1][0] == "https://graph.facebook.com/v21.0/222000/messages"
    assert "Clínica B Estética" in sent_requests[1][1]

    # Verify isolated conversations for the exact same patient phone
    db = TestingSession()
    try:
        convs = db.query(ConversationModel).order_by(ConversationModel.id.asc()).all()
        assert len(convs) == 2
        assert convs[0].clinic_name == "Clínica Sorriso & Estética"
        assert convs[0].session_id == "clinica_exemplo:5511999990001"
        assert convs[1].clinic_name == "Clínica B Estética"
        assert convs[1].session_id == "clinica_b:5511999990001"
    finally:
        db.close()


def test_init_db_adds_additional_details_to_legacy_clinics_table():
    """Existing clinics tables without additional_details are migrated non-destructively on init_db."""
    legacy_engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with legacy_engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE clinics (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    slug VARCHAR(80) NOT NULL UNIQUE,
                    name VARCHAR(150) NOT NULL,
                    address VARCHAR(300) NOT NULL,
                    phone VARCHAR(50) NOT NULL,
                    notification_phone VARCHAR(50) NOT NULL,
                    business_hours VARCHAR(250) NOT NULL,
                    tone_of_voice VARCHAR(300) NOT NULL,
                    cancellation_policy VARCHAR(300) NOT NULL,
                    payment_methods JSON NOT NULL,
                    services JSON NOT NULL,
                    prohibited_topics JSON NOT NULL,
                    meta_phone_number_id VARCHAR(100),
                    is_active BOOLEAN NOT NULL DEFAULT 1,
                    is_default BOOLEAN NOT NULL DEFAULT 0,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL
                )
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO clinics (
                    slug, name, address, phone, notification_phone,
                    business_hours, tone_of_voice, cancellation_policy,
                    payment_methods, services, prohibited_topics,
                    created_at, updated_at
                ) VALUES (
                    'legacy_clinic', 'Clínica Antiga', 'Rua A', '551100000', '551111111',
                    '08h-18h', 'Cordial', '24h', '[]', '[]', '[]',
                    CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                )
                """
            )
        )

        conn.execute(
            text(
                """
                CREATE TABLE conversations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id VARCHAR(100) NOT NULL UNIQUE,
                    clinic_name VARCHAR(150) NOT NULL,
                    user_phone VARCHAR(50),
                    status VARCHAR(30) NOT NULL DEFAULT 'bot',
                    handoff_reason VARCHAR(100),
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL
                )
                """
            )
        )

    init_db(engine_override=legacy_engine)

    cols = {c["name"] for c in inspect(legacy_engine).get_columns("clinics")}
    assert "additional_details" in cols
    conv_cols = {c["name"] for c in inspect(legacy_engine).get_columns("conversations")}
    assert "context_reset_msg_id" in conv_cols

    Session = sessionmaker(autocommit=False, autoflush=False, bind=legacy_engine)
    db = Session()
    try:
        record = ChatbotRepository(db).get_clinic_by_slug("legacy_clinic")
        assert record is not None
        assert record.name == "Clínica Antiga"
        assert record.additional_details == ""
    finally:
        db.close()
