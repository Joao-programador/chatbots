"""Phase 7: Automated tests verifying cloud deployment artifacts and PostgreSQL URL normalization."""

import json
from pathlib import Path

import yaml

from app.config import BASE_DIR, settings
from app.db.database import normalize_database_url


def test_normalize_database_url_converts_postgres_scheme(monkeypatch):
    """Verify that 'postgres://' from Railway/Render is normalized to 'postgresql+psycopg://'."""
    monkeypatch.setattr(settings, "environment", "development")
    raw_cloud_url = "postgres://user:secret@db.railway.internal:5432/railway"
    normalized = normalize_database_url(raw_cloud_url)
    assert normalized == "postgresql+psycopg://user:secret@db.railway.internal:5432/railway"


def test_normalize_database_url_enforces_ssl_in_production(monkeypatch):
    """Production Postgres URLs without sslmode must append sslmode=require."""
    monkeypatch.setattr(settings, "environment", "production")
    normalized = normalize_database_url("postgres://user:secret@db.supabase.co:5432/postgres")
    assert normalized == "postgresql+psycopg://user:secret@db.supabase.co:5432/postgres?sslmode=require"


def test_normalize_database_url_preserves_sqlite_and_postgresql(monkeypatch):
    """Verify that sqlite:/// and explicit driver URLs remain unchanged in non-production."""
    monkeypatch.setattr(settings, "environment", "development")
    sqlite_url = "sqlite:///./clinic_bot.db"
    pg_url = "postgresql+psycopg2://user:secret@localhost:5432/clinic"
    assert normalize_database_url(sqlite_url) == sqlite_url
    assert normalize_database_url(pg_url) == pg_url


def test_procfile_exists_and_valid():
    """Verify Procfile exists and starts uvicorn on 0.0.0.0 with hardening flags."""
    procfile_path = BASE_DIR / "Procfile"
    assert procfile_path.exists()
    content = procfile_path.read_text(encoding="utf-8")
    assert "uvicorn app.main:app" in content
    assert "--host 0.0.0.0" in content
    assert "--proxy-headers" in content
    assert "--limit-concurrency" in content


def test_railway_json_exists_and_valid():
    """Verify railway.json is valid JSON and points healthcheck to /health with hardening flags."""
    railway_path = BASE_DIR / "railway.json"
    assert railway_path.exists()
    data = json.loads(railway_path.read_text(encoding="utf-8"))
    assert data["deploy"]["healthcheckPath"] == "/health"
    assert "uvicorn app.main:app" in data["deploy"]["startCommand"]
    assert "--proxy-headers" in data["deploy"]["startCommand"]


def test_render_yaml_blueprint_exists_and_valid():
    """Verify render.yaml is valid YAML, pins production deps cleanly, and enforces hardening flags."""
    render_path: Path = BASE_DIR / "render.yaml"
    assert render_path.exists()
    data = yaml.safe_load(render_path.read_text(encoding="utf-8"))
    assert "services" in data
    assert "databases" not in data
    web_service = data["services"][0]
    assert web_service["healthCheckPath"] == "/health"
    assert "--proxy-headers" in web_service["startCommand"]
    assert "--limit-concurrency" in web_service["startCommand"]
    env_map = {item["key"]: item for item in web_service.get("envVars", [])}
    assert env_map["DATABASE_URL"] == {"key": "DATABASE_URL", "sync": False}

    reqs = (BASE_DIR / "requirements.txt").read_text(encoding="utf-8")
    assert "psycopg[binary]==" in reqs
    assert "psycopg2-binary" not in reqs
    assert "pytest" not in reqs
    assert "ruff" not in reqs
    assert (BASE_DIR / "requirements-dev.txt").exists()
