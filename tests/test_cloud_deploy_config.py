"""Phase 7: Automated tests verifying cloud deployment artifacts and PostgreSQL URL normalization."""

import json
from pathlib import Path

import yaml

from app.config import BASE_DIR
from app.db.database import normalize_database_url


def test_normalize_database_url_converts_postgres_scheme():
    """Verify that 'postgres://' from Railway/Render is normalized to 'postgresql+psycopg://'."""
    raw_cloud_url = "postgres://user:secret@db.railway.internal:5432/railway"
    normalized = normalize_database_url(raw_cloud_url)
    assert normalized == "postgresql+psycopg://user:secret@db.railway.internal:5432/railway"


def test_normalize_database_url_preserves_sqlite_and_postgresql():
    """Verify that sqlite:/// and explicit driver URLs remain unchanged."""
    sqlite_url = "sqlite:///./clinic_bot.db"
    pg_url = "postgresql+psycopg2://user:secret@localhost:5432/clinic"
    assert normalize_database_url(sqlite_url) == sqlite_url
    assert normalize_database_url(pg_url) == pg_url


def test_procfile_exists_and_valid():
    """Verify Procfile exists and starts uvicorn on 0.0.0.0."""
    procfile_path = BASE_DIR / "Procfile"
    assert procfile_path.exists()
    content = procfile_path.read_text(encoding="utf-8")
    assert "uvicorn app.main:app" in content
    assert "--host 0.0.0.0" in content


def test_railway_json_exists_and_valid():
    """Verify railway.json is valid JSON and points healthcheck to /health."""
    railway_path = BASE_DIR / "railway.json"
    assert railway_path.exists()
    data = json.loads(railway_path.read_text(encoding="utf-8"))
    assert data["deploy"]["healthcheckPath"] == "/health"
    assert "uvicorn app.main:app" in data["deploy"]["startCommand"]


def test_render_yaml_blueprint_exists_and_valid():
    """Verify render.yaml is valid YAML, preserves external DATABASE_URL, and uses psycopg."""
    render_path: Path = BASE_DIR / "render.yaml"
    assert render_path.exists()
    data = yaml.safe_load(render_path.read_text(encoding="utf-8"))
    assert "services" in data
    assert "databases" not in data
    web_service = data["services"][0]
    assert web_service["healthCheckPath"] == "/health"
    env_map = {item["key"]: item for item in web_service.get("envVars", [])}
    assert env_map["DATABASE_URL"] == {"key": "DATABASE_URL", "sync": False}
    assert "psycopg2-binary" in (BASE_DIR / "requirements.txt").read_text(encoding="utf-8")
