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
        return cleaned.replace("postgres://", "postgresql+psycopg://", 1)
    if cleaned.startswith("postgresql://") and not cleaned.startswith("postgresql+"):
        return cleaned.replace("postgresql://", "postgresql+psycopg://", 1)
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
        if "additional_details" not in clinic_cols:
            with target_engine.begin() as conn:
                conn.execute(text("ALTER TABLE clinics ADD COLUMN additional_details TEXT NOT NULL DEFAULT ''"))

    if "conversations" in tables:
        conv_cols = {col["name"] for col in inspector.get_columns("conversations")}
        if "context_reset_msg_id" not in conv_cols:
            with target_engine.begin() as conn:
                conn.execute(
                    text("ALTER TABLE conversations ADD COLUMN context_reset_msg_id INTEGER NOT NULL DEFAULT 0")
                )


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
