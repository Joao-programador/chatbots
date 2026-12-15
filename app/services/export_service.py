"""Service for exporting patient leads to CSV spreadsheets compatible with Excel."""

import csv
import io
from pathlib import Path

from app.db.models import LeadModel

DANGEROUS_CSV_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _sanitize_csv_cell(value: object) -> str:
    """Neutralize spreadsheet formula triggers by prefixing a single quote."""
    if value is None:
        return ""
    text = str(value)
    if text.startswith(DANGEROUS_CSV_PREFIXES) or text.lstrip().startswith(DANGEROUS_CSV_PREFIXES):
        return f"'{text}"
    return text


def export_leads_to_csv(leads: list[LeadModel]) -> str:
    """Generate CSV string from a list of LeadModel objects.

    Uses comma delimiter and standard headers.
    """
    output = io.StringIO()
    writer = csv.writer(output, delimiter=",", quoting=csv.QUOTE_MINIMAL)

    # Headers
    writer.writerow(
        [
            "ID",
            "Clínica",
            "Nome do Paciente",
            "Telefone",
            "Telefone Confirmado",
            "Serviço Desejado",
            "Status do Lead",
            "Equipe Notificada",
            "Data de Criação",
        ]
    )

    for lead in leads:
        writer.writerow(
            [
                lead.id,
                _sanitize_csv_cell(lead.clinic_name),
                _sanitize_csv_cell(lead.name or "Pendente"),
                _sanitize_csv_cell(lead.phone or "Pendente"),
                "Sim" if lead.phone_confirmed else "Não",
                _sanitize_csv_cell(lead.desired_service or "A definir"),
                "Qualificado / Completo" if lead.is_complete else "Em qualificação",
                "Sim" if lead.team_notified else "Não",
                lead.created_at.strftime("%d/%m/%Y %H:%M") if lead.created_at else "-",
            ]
        )

    return output.getvalue()


def export_leads_to_file(leads: list[LeadModel], filepath: Path) -> Path:
    """Write leads to a CSV file using utf-8-sig encoding for Excel compatibility."""
    csv_content = export_leads_to_csv(leads)
    filepath.parent.mkdir(parents=True, exist_ok=True)
    with open(filepath, "w", encoding="utf-8-sig", newline="") as f:
        f.write(csv_content)
    return filepath
