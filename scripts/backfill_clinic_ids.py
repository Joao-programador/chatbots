r"""Safely backfill nullable clinic_id columns on legacy conversations and leads.

Usage:
    .\venv\Scripts\python scripts/backfill_clinic_ids.py --dry-run
    .\venv\Scripts\python scripts/backfill_clinic_ids.py --apply
"""

import argparse
import sys
from collections import defaultdict
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from sqlalchemy.orm import Session  # noqa: E402

from app.db.database import SessionLocal, init_db  # noqa: E402
from app.db.models import ClinicModel, ConversationModel, LeadModel  # noqa: E402


def backfill_clinic_ids(db: Session, apply_changes: bool = False) -> dict[str, int]:
    """Populate missing clinic_id values from session prefixes and unambiguous clinic names."""
    clinics = db.query(ClinicModel).all()
    slug_to_id = {c.slug: c.id for c in clinics}
    name_to_ids: dict[str, list[int]] = defaultdict(list)
    for c in clinics:
        name_to_ids[c.name].append(c.id)

    unique_name_to_id = {name: ids[0] for name, ids in name_to_ids.items() if len(ids) == 1}

    conv_updated = 0
    conv_unmatched = 0
    lead_updated = 0
    lead_unmatched = 0

    for conv in db.query(ConversationModel).filter(ConversationModel.clinic_id.is_(None)).all():
        resolved_id: int | None = None
        sid = conv.session_id or ""
        if ":" in sid:
            prefix = sid.split(":", 1)[0]
            if prefix.startswith("web_"):
                prefix = prefix[4:]
            resolved_id = slug_to_id.get(prefix)
        if resolved_id is None:
            resolved_id = unique_name_to_id.get(conv.clinic_name)

        if resolved_id is not None:
            conv_updated += 1
            if apply_changes:
                conv.clinic_id = resolved_id
        else:
            conv_unmatched += 1

    if apply_changes:
        db.flush()

    for lead in db.query(LeadModel).filter(LeadModel.clinic_id.is_(None)).all():
        resolved_id = lead.conversation.clinic_id if lead.conversation else None
        if resolved_id is None:
            resolved_id = unique_name_to_id.get(lead.clinic_name)

        if resolved_id is not None:
            lead_updated += 1
            if apply_changes:
                lead.clinic_id = resolved_id
        else:
            lead_unmatched += 1

    if apply_changes:
        db.commit()
    else:
        db.rollback()

    return {
        "conversations_updated": conv_updated,
        "conversations_unmatched": conv_unmatched,
        "leads_updated": lead_updated,
        "leads_unmatched": lead_unmatched,
    }


def main() -> None:
    """CLI entrypoint defaulting to --dry-run unless --apply is explicitly supplied."""
    parser = argparse.ArgumentParser(description="Backfill clinic_id for legacy conversations and leads.")
    parser.add_argument("--apply", action="store_true", help="Commit resolved clinic_id updates to the database.")
    args = parser.parse_args()

    init_db()
    db = SessionLocal()
    try:
        stats = backfill_clinic_ids(db, apply_changes=args.apply)
        mode = "APPLY" if args.apply else "DRY-RUN"
        print(f"[{mode}] Summary:", stats)
    finally:
        db.close()


if __name__ == "__main__":
    main()
