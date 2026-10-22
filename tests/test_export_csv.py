"""Automated tests for lead CSV export service and web endpoints."""

from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.db.database import init_db
from app.db.models import LeadModel
from app.main import app
from app.services.export_service import export_leads_to_csv, export_leads_to_file

init_db()
client = TestClient(app)


def test_export_leads_to_csv_string():
    """Verify that export_leads_to_csv generates well-formatted CSV with headers and rows."""
    lead1 = LeadModel(
        id=1,
        clinic_name="Clínica Sorriso & Estética",
        name="Beatriz Almeida",
        phone="5511988881234",
        phone_confirmed=True,
        desired_service="Limpeza Dental",
        is_complete=True,
        team_notified=True,
        created_at=datetime.now(timezone.utc),
    )
    lead2 = LeadModel(
        id=2,
        clinic_name="Clínica Sorriso & Estética",
        name="Lucas Lima",
        phone=None,
        phone_confirmed=False,
        desired_service=None,
        is_complete=False,
        team_notified=False,
        created_at=datetime.now(timezone.utc),
    )

    csv_text = export_leads_to_csv([lead1, lead2])

    assert "Nome do Paciente" in csv_text
    assert "Telefone Confirmado" in csv_text
    assert "Beatriz Almeida" in csv_text
    assert "Limpeza Dental" in csv_text
    assert "Qualificado / Completo" in csv_text
    assert "Lucas Lima" in csv_text
    assert "Em qualificação" in csv_text


def test_export_leads_to_file_with_bom(tmp_path):
    """Verify that export_leads_to_file writes a file starting with UTF-8 BOM."""
    lead = LeadModel(
        id=10,
        clinic_name="Clínica Teste",
        name="Acentuação João e Ação",
        phone="5511999990000",
        phone_confirmed=True,
        desired_service="Avaliação",
        is_complete=True,
        team_notified=True,
        created_at=datetime.now(timezone.utc),
    )
    target_file = tmp_path / "test_leads.csv"
    export_leads_to_file([lead], target_file)

    assert target_file.exists()
    content_bytes = target_file.read_bytes()
    # Check UTF-8 BOM prefix (\xef\xbb\xbf)
    assert content_bytes.startswith(b"\xef\xbb\xbf")
    assert "Acentuação João e Ação" in target_file.read_text(encoding="utf-8-sig")


def test_endpoint_export_csv_download():
    """Verify that GET /leads/export.csv returns a 200 CSV attachment."""
    response = client.get("/leads/export.csv")
    assert response.status_code == 200
    assert "text/csv" in response.headers["content-type"]
    assert 'attachment; filename="leads_clinica.csv"' in response.headers["content-disposition"]
    assert response.content.startswith(b"\xef\xbb\xbf")


def test_endpoint_leads_partial():
    """Verify that GET /leads returns the HTML table fragment."""
    response = client.get("/leads")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
