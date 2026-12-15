"""Automated tests for lead CSV export service and web endpoints."""

import csv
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


def test_endpoint_export_csv_download(auth_client):
    """Verify that GET /leads/export.csv returns a 200 CSV attachment when authenticated."""
    response = auth_client.get("/leads/export.csv")
    assert response.status_code == 200
    assert "text/csv" in response.headers["content-type"]
    assert 'attachment; filename="leads_clinica.csv"' in response.headers["content-disposition"]
    assert response.content.startswith(b"\xef\xbb\xbf")


def test_endpoint_leads_partial(auth_client):
    """Verify that GET /leads returns the HTML table fragment when authenticated."""
    response = auth_client.get("/leads")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]


def test_export_leads_to_csv_neutralizes_formulas():
    """Verify that export_leads_to_csv neutralizes spreadsheet formula injection prefixes."""
    now = datetime.now(timezone.utc)
    leads = [
        LeadModel(
            id=1,
            clinic_name="=CMD|' /C calc'!A0",
            name="+5511999990000",
            phone="-1+1",
            phone_confirmed=False,
            desired_service="@SUM(1+1)*cmd|' /C calc'!A0",
            is_complete=False,
            team_notified=False,
            created_at=now,
        ),
        LeadModel(
            id=2,
            clinic_name=" =SUM(1,2)",
            name=" =SUM(1,2)",
            phone=" =SUM(1,2)",
            phone_confirmed=False,
            desired_service=" =SUM(1,2)",
            is_complete=False,
            team_notified=False,
            created_at=now,
        ),
    ]

    csv_text = export_leads_to_csv(leads)
    rows = list(csv.reader(csv_text.splitlines()))

    assert len(rows) == 3
    for row in rows[1:]:
        for idx in (1, 2, 3, 5):
            assert row[idx].startswith("'")
    assert rows[1][1] == "'=CMD|' /C calc'!A0"
    assert rows[1][2] == "'+5511999990000"
    assert rows[1][3] == "'-1+1"
    assert rows[1][5] == "'@SUM(1+1)*cmd|' /C calc'!A0"
    assert rows[2][1] == "' =SUM(1,2)"
    assert rows[2][2] == "' =SUM(1,2)"
    assert rows[2][3] == "' =SUM(1,2)"
    assert rows[2][5] == "' =SUM(1,2)"
