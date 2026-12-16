"""Database connection and session factory using SQLAlchemy (SQLite in dev, PostgreSQL in cloud prod)."""

from typing import Generator

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session, declarative_base, sessionmaker

from app.config import settings


def normalize_database_url(url: str) -> str:
    """Normalize DATABASE_URL for SQLAlchemy 2.0+ compatibility on Railway/Render.

    Cloud providers often emit 'postgres://user:pass@host/db', which SQLAlchemy 2.0+
    requires to be 'postgresql+psycopg://user:pass@host/db'.
    """
    cleaned = url.strip()
    if cleaned.startswith("postgres://"):
        cleaned = cleaned.replace("postgres://", "postgresql+psycopg://", 1)
    elif cleaned.startswith("postgresql://") and not cleaned.startswith("postgresql+"):
        cleaned = cleaned.replace("postgresql://", "postgresql+psycopg://", 1)

    if settings.environment == "production" and cleaned.startswith("postgresql+psycopg://") and "sslmode=" not in cleaned:
        sep = "&" if "?" in cleaned else "?"
        cleaned = f"{cleaned}{sep}sslmode=require"
    return cleaned


normalized_db_url = normalize_database_url(settings.database_url)

# Determine connect_args based on database type (SQLite needs check_same_thread=False)
connect_args = {}
if normalized_db_url.startswith("sqlite"):
    connect_args = {"check_same_thread": False}

engine = create_engine(
    normalized_db_url,
    connect_args=connect_args,
    pool_pre_ping=True,
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def _ensure_schema_migrations(target_engine) -> None:
    """Safely apply additive column migrations for existing SQLite/PostgreSQL tables."""
    inspector = inspect(target_engine)
    tables = set(inspector.get_table_names())
    if "clinics" in tables:
        clinic_cols = {col["name"] for col in inspector.get_columns("clinics")}
        clinic_migrations = [
            ("additional_details", "ALTER TABLE clinics ADD COLUMN additional_details TEXT NOT NULL DEFAULT ''"),
            ("notify_on_handoff", "ALTER TABLE clinics ADD COLUMN notify_on_handoff BOOLEAN NOT NULL DEFAULT TRUE"),
            (
                "notify_on_qualified_lead",
                "ALTER TABLE clinics ADD COLUMN notify_on_qualified_lead BOOLEAN NOT NULL DEFAULT TRUE",
            ),
            (
                "allow_simulator_notifications",
                "ALTER TABLE clinics ADD COLUMN allow_simulator_notifications BOOLEAN NOT NULL DEFAULT FALSE",
            ),
            (
                "notification_use_template_always",
                "ALTER TABLE clinics ADD COLUMN notification_use_template_always BOOLEAN NOT NULL DEFAULT FALSE",
            ),
            (
                "handoff_template_name",
                "ALTER TABLE clinics ADD COLUMN handoff_template_name VARCHAR(120) NOT NULL DEFAULT ''",
            ),
            ("lead_template_name", "ALTER TABLE clinics ADD COLUMN lead_template_name VARCHAR(120) NOT NULL DEFAULT ''"),
            ("template_language", "ALTER TABLE clinics ADD COLUMN template_language VARCHAR(20) NOT NULL DEFAULT 'pt_BR'"),
            (
                "notify_on_booking_request",
                "ALTER TABLE clinics ADD COLUMN notify_on_booking_request BOOLEAN NOT NULL DEFAULT TRUE",
            ),
            (
                "booking_confirmation_template_name",
                "ALTER TABLE clinics ADD COLUMN booking_confirmation_template_name VARCHAR(120) NOT NULL DEFAULT ''",
            ),
            (
                "reminder_template_name",
                "ALTER TABLE clinics ADD COLUMN reminder_template_name VARCHAR(120) NOT NULL DEFAULT ''",
            ),
            ("timezone", "ALTER TABLE clinics ADD COLUMN timezone VARCHAR(60) NOT NULL DEFAULT 'America/Sao_Paulo'"),
            ("calendar_provider", "ALTER TABLE clinics ADD COLUMN calendar_provider VARCHAR(30) NOT NULL DEFAULT 'internal'"),
            ("google_calendar_id", "ALTER TABLE clinics ADD COLUMN google_calendar_id VARCHAR(255)"),
            (
                "default_slot_duration_minutes",
                "ALTER TABLE clinics ADD COLUMN default_slot_duration_minutes INTEGER NOT NULL DEFAULT 60",
            ),
            (
                "min_booking_notice_minutes",
                "ALTER TABLE clinics ADD COLUMN min_booking_notice_minutes INTEGER NOT NULL DEFAULT 120",
            ),
            (
                "booking_horizon_days",
                "ALTER TABLE clinics ADD COLUMN booking_horizon_days INTEGER NOT NULL DEFAULT 14",
            ),
            ("schedule_grid", "ALTER TABLE clinics ADD COLUMN schedule_grid JSON NOT NULL DEFAULT '{}'"),
            ("reminders_enabled", "ALTER TABLE clinics ADD COLUMN reminders_enabled BOOLEAN NOT NULL DEFAULT TRUE"),
            (
                "reminder_scope",
                "ALTER TABLE clinics ADD COLUMN reminder_scope VARCHAR(30) NOT NULL DEFAULT 'all_calendar_events'",
            ),
            ("reminder_24h_enabled", "ALTER TABLE clinics ADD COLUMN reminder_24h_enabled BOOLEAN NOT NULL DEFAULT TRUE"),
            (
                "reminder_24h_hours_before",
                "ALTER TABLE clinics ADD COLUMN reminder_24h_hours_before INTEGER NOT NULL DEFAULT 24",
            ),
            ("reminder_2h_enabled", "ALTER TABLE clinics ADD COLUMN reminder_2h_enabled BOOLEAN NOT NULL DEFAULT TRUE"),
            (
                "reminder_2h_hours_before",
                "ALTER TABLE clinics ADD COLUMN reminder_2h_hours_before INTEGER NOT NULL DEFAULT 2",
            ),
            (
                "reminder_use_template_always",
                "ALTER TABLE clinics ADD COLUMN reminder_use_template_always BOOLEAN NOT NULL DEFAULT TRUE",
            ),
        ]
        for col_name, ddl in clinic_migrations:
            if col_name not in clinic_cols:
                with target_engine.begin() as conn:
                    conn.execute(text(ddl))

        if target_engine.dialect.name == "postgresql" and "notification_phone" in clinic_cols:
            notif_col = next((c for c in inspector.get_columns("clinics") if c["name"] == "notification_phone"), None)
            if notif_col is not None and getattr(notif_col.get("type"), "length", None) is not None:
                with target_engine.begin() as conn:
                    conn.execute(text("ALTER TABLE clinics ALTER COLUMN notification_phone TYPE TEXT"))

    if "conversations" in tables:
        conv_cols = {col["name"] for col in inspector.get_columns("conversations")}
        if "context_reset_msg_id" not in conv_cols:
            with target_engine.begin() as conn:
                conn.execute(
                    text("ALTER TABLE conversations ADD COLUMN context_reset_msg_id INTEGER NOT NULL DEFAULT 0")
                )
        if "clinic_id" not in conv_cols:
            with target_engine.begin() as conn:
                conn.execute(
                    text("ALTER TABLE conversations ADD COLUMN clinic_id INTEGER REFERENCES clinics(id)")
                )
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_conversations_clinic_id ON conversations (clinic_id)"))

    if "leads" in tables:
        lead_cols = {col["name"] for col in inspector.get_columns("leads")}
        if "clinic_id" not in lead_cols:
            with target_engine.begin() as conn:
                conn.execute(text("ALTER TABLE leads ADD COLUMN clinic_id INTEGER REFERENCES clinics(id)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_leads_clinic_id ON leads (clinic_id)"))


def init_db(engine_override=None) -> None:
    """Create all database tables and apply safe additive migrations."""
    target_engine = engine_override or engine
    Base.metadata.create_all(bind=target_engine)
    _ensure_schema_migrations(target_engine)


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency to provide a transactional database session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
