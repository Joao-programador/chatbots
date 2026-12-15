r"""CLI utility to create dashboard users or generate scrypt password hashes.

Usage:
    .\venv\Scripts\python scripts/create_user.py --username admin --role agency_admin --print-hash-only
    .\venv\Scripts\python scripts/create_user.py --username admin --role agency_admin
    .\venv\Scripts\python scripts/create_user.py --username sorriso_ops --role clinic_operator --clinic-slug clinica_exemplo
"""

import argparse
import getpass
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from app.auth import MIN_PASSWORD_LENGTH, hash_password  # noqa: E402
from app.db.database import SessionLocal, init_db  # noqa: E402
from app.db.models import ClinicModel, UserModel  # noqa: E402


def create_dashboard_user(
    *,
    username: str,
    password: str,
    role: str,
    clinic_slug: str | None = None,
) -> UserModel:
    """Create a dashboard user in the configured database with strict role/clinic integrity."""
    clean_user = username.strip()
    if not clean_user:
        raise ValueError("Username não pode ser vazio.")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Senha deve ter no mínimo {MIN_PASSWORD_LENGTH} caracteres.")
    if role not in {"agency_admin", "clinic_operator"}:
        raise ValueError("Role inválido. Use 'agency_admin' ou 'clinic_operator'.")

    init_db()
    db = SessionLocal()
    try:
        if db.query(UserModel).filter(UserModel.username == clean_user).first() is not None:
            raise ValueError(f"Usuário '{clean_user}' já existe.")

        clinic_id: int | None = None
        if role == "clinic_operator":
            if not clinic_slug:
                raise ValueError("--clinic-slug é obrigatório para role 'clinic_operator'.")
            clinic = db.query(ClinicModel).filter(ClinicModel.slug == clinic_slug.strip()).first()
            if clinic is None:
                raise ValueError(f"Clínica '{clinic_slug}' não encontrada no banco.")
            clinic_id = clinic.id
        elif clinic_slug:
            raise ValueError("agency_admin não deve ser vinculado a --clinic-slug.")

        user = UserModel(
            username=clean_user,
            password_hash=hash_password(password),
            role=role,
            clinic_id=clinic_id,
            is_active=True,
            session_version=1,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return user
    finally:
        db.close()


def main() -> None:
    """Interactive/CLI entrypoint for creating dashboard credentials."""
    parser = argparse.ArgumentParser(description="Create dashboard users or scrypt password hashes.")
    parser.add_argument("--username", required=False, default="admin", help="Username for DB user creation.")
    parser.add_argument("--password", required=False, default=None, help="Password (prompts securely if omitted).")
    parser.add_argument(
        "--role",
        choices=["agency_admin", "clinic_operator"],
        default="agency_admin",
        help="User permission role.",
    )
    parser.add_argument("--clinic-slug", default=None, help="Clinic slug required for clinic_operator.")
    parser.add_argument(
        "--print-hash-only",
        action="store_true",
        help="Print scrypt hash for ADMIN_PASSWORD_HASH without writing to database.",
    )
    args = parser.parse_args()

    password = args.password
    if not password:
        password = getpass.getpass("Senha (mínimo 10 caracteres): ")
        confirm = getpass.getpass("Confirme a senha: ")
        if password != confirm:
            print("Erro: as senhas não coincidem.", file=sys.stderr)
            sys.exit(1)

    if len(password) < MIN_PASSWORD_LENGTH:
        print(f"Erro: senha deve ter no mínimo {MIN_PASSWORD_LENGTH} caracteres.", file=sys.stderr)
        sys.exit(1)

    if args.print_hash_only:
        print(hash_password(password))
        return

    user = create_dashboard_user(
        username=args.username,
        password=password,
        role=args.role,
        clinic_slug=args.clinic_slug,
    )
    print(f"Usuário criado com sucesso: id={user.id}, username={user.username}, role={user.role}, clinic_id={user.clinic_id}")


if __name__ == "__main__":
    main()
