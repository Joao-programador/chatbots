"""Phase 12: Automated tests for Knowledge Hub, XSS-safe Markdown renderer, secret redaction, and Phases 1-18 timeline."""

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.bot.orchestrator import ConversationOrchestrator
from app.config import settings
from app.db.models import Base
from app.llm.base import MockLLMProvider
from app.services.guide_service import (
    GUIDE_DOC_SPECS,
    build_live_rules_snapshot,
    build_roadmap_timeline,
    list_guide_documents,
    load_guide_document,
    render_markdown_safe,
)


def _isolated_client(monkeypatch):
    """Create an isolated TestClient with in-memory SQLite and MockLLMProvider."""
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
    monkeypatch.setitem(main_module._clinic_orchestrators, "clinica_exemplo", orch)

    return TestClient(main_module.app)


def test_render_markdown_safe_blocks_xss_and_unsafe_links():
    """Verify Markdown renderer formats headings/tables/checklists while escaping raw HTML and JS links."""
    raw_md = (
        "# Título Seguro\n\n"
        "Texto com **negrito**, *itálico* e `codigo_inline`.\n\n"
        "<script>alert('xss')</script>\n"
        "<img src=x onerror=alert(1)>\n"
        "[Link malicioso](javascript:alert(1))\n"
        "[Link seguro](https://example.com/docs)\n\n"
        "- [x] Item concluído\n"
        "- [ ] Item pendente\n\n"
        "| Coluna A | Coluna B |\n"
        "| :--- | :--- |\n"
        "| Valor 1 | Valor 2 |\n"
    )
    rendered = render_markdown_safe(raw_md)

    assert "<h1>Título Seguro</h1>" in rendered
    assert "<strong>negrito</strong>" in rendered
    assert "<em>itálico</em>" in rendered
    assert "<code>codigo_inline</code>" in rendered
    assert "<script>" not in rendered
    assert "&lt;script&gt;" in rendered
    assert "<img" not in rendered
    assert "&lt;img" in rendered
    assert "javascript:" not in rendered
    assert 'href="https://example.com/docs"' in rendered
    assert "guide-check-done" in rendered
    assert "guide-check-pending" in rendered
    assert "<table>" in rendered
    assert "<td>Valor 1</td>" in rendered


def test_guide_doc_whitelist_and_no_path_traversal(monkeypatch):
    """Ensure only whitelisted docs load and path traversal or .env keys are strictly rejected with 404."""
    monkeypatch.setattr(settings, "environment", "development")
    docs = list_guide_documents()
    keys = [d["key"] for d in docs]
    expected_public_keys = [spec["key"] for spec in GUIDE_DOC_SPECS if not spec.get("local_only")]
    for pub_key in expected_public_keys:
        assert pub_key in keys
    assert all(".env" != d["relative_path"] for d in docs)

    for key in keys:
        loaded = load_guide_document(key)
        assert loaded["exists"] is True
        assert loaded["rendered_html"]

    client = _isolated_client(monkeypatch)
    resp_traversal = client.get("/dashboard/guide/doc/..%2F.env")
    assert resp_traversal.status_code == 404

    resp_unknown = client.get("/dashboard/guide/doc/secret_env")
    assert resp_unknown.status_code == 404


def test_local_only_security_docs_hidden_in_production(monkeypatch):
    """Local-only security audit docs are readable in development when present, and return 404 in production."""
    local_keys = [str(spec["key"]) for spec in GUIDE_DOC_SPECS if spec.get("local_only")]
    assert set(local_keys) == {"security_audit", "security_fixes", "auth_tenancy"}

    client = _isolated_client(monkeypatch)

    monkeypatch.setattr(settings, "environment", "development")
    dev_keys = [d["key"] for d in list_guide_documents()]
    if "security_audit" in dev_keys:
        resp_dev = client.get("/dashboard/guide/doc/security_audit")
        assert resp_dev.status_code == 200
        assert "Somente local" in resp_dev.text

    monkeypatch.setattr(settings, "environment", "production")
    prod_keys = [d["key"] for d in list_guide_documents()]
    for lk in local_keys:
        assert lk not in prod_keys
        resp_prod = client.get(f"/dashboard/guide/doc/{lk}")
        assert resp_prod.status_code == 404


def test_live_rules_snapshot_never_leaks_secrets(monkeypatch):
    """Verify neither build_live_rules_snapshot nor GET /dashboard/guide exposes secret env values."""
    secret_gemini = "AIzaSy_SUPER_SECRET_GEMINI_999"
    secret_meta = "EAA_SUPER_SECRET_META_TOKEN_999"
    secret_db_pass = "SUPER_SECRET_DB_PASS_999"
    secret_webhook = "SUPER_SECRET_WEBHOOK_999"
    secret_verify = "SUPER_SECRET_VERIFY_999"
    secret_app = "SUPER_SECRET_APP_999"

    monkeypatch.setattr(settings, "gemini_api_key", secret_gemini)
    monkeypatch.setattr(settings, "meta_access_token", secret_meta)
    monkeypatch.setattr(settings, "database_url", f"postgresql://postgres:{secret_db_pass}@db.example.com:5432/postgres")
    monkeypatch.setattr(settings, "webhook_secret", secret_webhook)
    monkeypatch.setattr(settings, "meta_verify_token", secret_verify)
    monkeypatch.setattr(settings, "meta_app_secret", secret_app)

    snapshot = build_live_rules_snapshot()
    serialized = str(snapshot)
    for secret in (secret_gemini, secret_meta, secret_db_pass, secret_webhook, secret_verify, secret_app):
        assert secret not in serialized

    client = _isolated_client(monkeypatch)
    resp = client.get("/dashboard/guide")
    assert resp.status_code == 200
    for secret in (secret_gemini, secret_meta, secret_db_pass, secret_webhook, secret_verify, secret_app):
        assert secret not in resp.text


def test_roadmap_timeline_covers_phases_1_to_18():
    """Timeline must cover Phases 1 through 18 in sequence with complete metadata for upcoming scale steps."""
    timeline = build_roadmap_timeline()
    phases = [p for era in timeline["eras"] for p in era["phases"]]
    assert [p["number"] for p in phases] == list(range(1, 19))

    for p in phases:
        if p["number"] <= 11:
            assert p["status"] == "done"
        elif p["number"] == 12:
            assert p["status"] == "current"
        else:
            assert p["status"] == "upcoming"
            assert p["deliverables"]
            assert p["when_to_build"]
            assert p["risk_if_skipped"]
            assert "/gsd-python-workflow" in p["gsd_prompt"]


def test_dashboard_guide_endpoints_and_home_tab(monkeypatch):
    """Home page exposes the 4th tab and /dashboard/guide* endpoints render docs, live rules, and timeline."""
    client = _isolated_client(monkeypatch)

    home_resp = client.get("/")
    assert home_resp.status_code == 200
    assert 'id="tab-btn-guia"' in home_resp.text
    assert 'id="panel-guia"' in home_resp.text
    assert "Guia &amp; Roadmap" in home_resp.text

    guide_resp = client.get("/dashboard/guide")
    assert guide_resp.status_code == 200
    assert "Central de Conhecimento, Regras" in guide_resp.text
    assert "amoxicilina" in guide_resp.text
    assert "Fase 13" in guide_resp.text
    assert "Fase 18" in guide_resp.text
    assert "Playbook de Onboarding" in guide_resp.text

    doc_state = client.get("/dashboard/guide/doc/state")
    assert doc_state.status_code == 200
    assert "Estado Atual do Projeto" in doc_state.text

    doc_onboarding = client.get("/dashboard/guide/doc/onboarding")
    assert doc_onboarding.status_code == 200
    assert "Onboarding" in doc_onboarding.text
