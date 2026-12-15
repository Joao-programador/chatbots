"""CLI script to export all leads from the database to a CSV file."""

import sys
from pathlib import Path

# Ensure UTF-8 output on Windows terminal
if sys.stdout.encoding != "utf-8":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

# Add project root to sys.path
BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from app.db.database import SessionLocal, init_db
from app.db.repository import ChatbotRepository
from app.services.export_service import export_leads_to_file


def main():
    """Export leads from database to leads_exportados.csv."""
    print("=" * 60)
    print(" 📥 EXPORTADOR DE LEADS DA CLÍNICA (CSV)")
    print("=" * 60)

    init_db()
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
        leads = repo.list_leads()

        if not leads:
            print("ℹ️ Nenhum lead encontrado no banco de dados até o momento.")
            return

        completed_count = sum(1 for lead in leads if lead.is_complete)
        exports_dir = BASE_DIR / "exports"
        exports_dir.mkdir(parents=True, exist_ok=True)
        output_file = exports_dir / "leads_exportados.csv"

        export_leads_to_file(leads, output_file)

        print("✅ Exportação concluída com sucesso!")
        print(f"📊 Total de Leads no banco: {len(leads)}")
        print(f"🎯 Leads 100% Qualificados: {completed_count}")
        print(f"📁 Arquivo gerado: {output_file.name}")
        print(f"📍 Caminho completo: {output_file}")
        print("-" * 60)
        print("💡 Dica: Você pode abrir este arquivo diretamente no Microsoft Excel!")
    finally:
        db.close()


if __name__ == "__main__":
    main()
