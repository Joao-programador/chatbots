"""Cookie-backed authentication, scrypt password hashing, CSRF, and tenant dependencies."""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Generator

from fastapi import Depends, HTTPException, Request, Response
from sqlalchemy.orm import Session, joinedload

from app.config import settings
from app.db.database import SessionLocal
from app.db.models import ClinicModel, UserModel, UserSessionModel, utc_now
from app.db.repository import TenantScope

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME_PROD = "__Host-clinic_session"
SESSION_COOKIE_NAME_DEV = "clinic_session"
IDLE_SESSION_TTL = timedelta(hours=8)
ABSOLUTE_SESSION_TTL = timedelta(days=7)
SLIDING_TOUCH_INTERVAL = timedelta(minutes=5)
MIN_PASSWORD_LENGTH = 10

SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
SCRYPT_MAXMEM = 64 * 1024 * 1024

_session_factory_getter: Callable[[], Callable[[], Session]] | None = None


def register_session_factory_getter(getter: Callable[[], Callable[[], Session]]) -> None:
    """Register dynamic SessionLocal lookup so tests overriding main.SessionLocal work seamlessly."""
    global _session_factory_getter
    _session_factory_getter = getter


def get_request_db() -> Generator[Session, None, None]:
    """Provide one SQLAlchemy session shared across auth dependencies and the route handler."""
    factory = _session_factory_getter() if _session_factory_getter else SessionLocal
    db = factory()
    try:
        yield db
    finally:
        db.close()


def _ensure_utc(dt: datetime | None) -> datetime | None:
    """Normalize SQLite naive datetimes to timezone-aware UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_session_cookie_name() -> str:
    """Return __Host- prefixed cookie name in production and standard name in local dev/tests."""
    return SESSION_COOKIE_NAME_PROD if settings.environment == "production" else SESSION_COOKIE_NAME_DEV


def hash_password(password: str, *, n: int = SCRYPT_N, r: int = SCRYPT_R, p: int = SCRYPT_P) -> str:
    """Hash a password with Python stdlib hashlib.scrypt and a random 16-byte salt."""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        maxmem=SCRYPT_MAXMEM,
        dklen=SCRYPT_DKLEN,
    )
    return f"scrypt${n}${r}${p}${salt.hex()}${digest.hex()}"


_DUMMY_PASSWORD_HASH = hash_password("dummy-anti-timing-secret-value-2026")


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify password against a scrypt$<n>$<r>$<p>$<salt>$<hash> string in constant time."""
    if not password or not stored_hash:
        return False
    parts = stored_hash.strip().split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n = int(parts[1])
        r = int(parts[2])
        p = int(parts[3])
        salt = bytes.fromhex(parts[4])
        expected = bytes.fromhex(parts[5])
    except ValueError:
        return False

    if n <= 1 or r <= 0 or p <= 0 or len(salt) < 8 or len(expected) < 16:
        return False

    try:
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            maxmem=SCRYPT_MAXMEM,
            dklen=len(expected),
        )
    except ValueError:
        return False
    return hmac.compare_digest(derived, expected)


def verify_user_credentials(password: str, user: UserModel | None) -> bool:
    """Verify password and active state without timing side-channels for missing users."""
    target_hash = user.password_hash if user is not None else _DUMMY_PASSWORD_HASH
    password_ok = verify_password(password, target_hash)
    if user is None or not user.is_active:
        return False
    return password_ok


class LoginAttemptLimiter:
    """Bounded, thread-safe sliding-window tracker blocking repeated failed logins."""

    def __init__(self, max_attempts: int = 5, window_seconds: int = 900, max_keys: int = 5_000) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.max_keys = max(max_keys, 1)
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_seconds
        stale = [k for k, ts in self._failures.items() if not ts or ts[-1] <= cutoff]
        for k in stale:
            self._failures.pop(k, None)
        while len(self._failures) >= self.max_keys:
            self._failures.pop(next(iter(self._failures)), None)

    def is_blocked(self, key: str, max_attempts: int | None = None) -> tuple[bool, int]:
        """Return (blocked, retry_after_seconds) for an IP/username bucket."""
        if not key:
            return False, 0
        limit = max_attempts or self.max_attempts
        now = time.time()
        cutoff = now - self.window_seconds
        with self._lock:
            recent = [ts for ts in self._failures.get(key, []) if ts > cutoff]
            if recent:
                self._failures[key] = recent
            else:
                self._failures.pop(key, None)

            if len(recent) >= limit:
                retry_after = max(int(recent[0] + self.window_seconds - now) + 1, 1)
                return True, retry_after
            return False, 0

    def record_failure(self, key: str) -> None:
        """Record a failed login attempt for key."""
        if not key:
            return
        now = time.time()
        cutoff = now - self.window_seconds
        with self._lock:
            if key not in self._failures and len(self._failures) >= self.max_keys:
                self._prune(now)
            recent = [ts for ts in self._failures.get(key, []) if ts > cutoff]
            recent.append(now)
            self._failures[key] = recent

    def clear(self, key: str | None = None) -> None:
        """Clear failed login attempts for key or all keys."""
        with self._lock:
            if key:
                self._failures.pop(key, None)
            else:
                self._failures.clear()


login_attempt_limiter = LoginAttemptLimiter()

_EPHEMERAL_SIGNING_KEY = secrets.token_bytes(32)


def _get_signing_key() -> bytes:
    """Return configured SESSION_SECRET_KEY bytes or process ephemeral secret in local/test runs."""
    configured = (settings.session_secret_key or "").strip()
    return configured.encode("utf-8") if configured else _EPHEMERAL_SIGNING_KEY


def get_login_csrf_cookie_name() -> str:
    """Return cookie name for pre-login CSRF double-submit token."""
    return "__Host-login_csrf" if settings.environment == "production" else "login_csrf"


def create_login_csrf_token() -> str:
    """Generate a nonce.sig pre-login CSRF token bound with SESSION_SECRET_KEY."""
    nonce = secrets.token_urlsafe(24)
    sig = hmac.new(_get_signing_key(), nonce.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{nonce}.{sig}"


def verify_login_csrf(request: Request, submitted_token: str) -> bool:
    """Verify pre-login CSRF double-submit cookie and HMAC signature in constant time."""
    cookie_token = (request.cookies.get(get_login_csrf_cookie_name()) or "").strip()
    form_token = (submitted_token or "").strip()
    if not cookie_token or not form_token or not hmac.compare_digest(cookie_token, form_token):
        return False
    if "." not in form_token:
        return False
    nonce, provided_sig = form_token.split(".", 1)
    expected_sig = hmac.new(_get_signing_key(), nonce.encode("utf-8"), hashlib.sha256).hexdigest()
    return bool(nonce) and hmac.compare_digest(expected_sig, provided_sig)


def _hash_session_token(raw_token: str) -> str:
    """Hash opaque session cookie with SHA-256 before DB storage/lookup."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def create_user_session(db: Session, user: UserModel) -> tuple[str, UserSessionModel]:
    """Create a persistent DB session with CSRF token and idle/absolute TTL."""
    now = utc_now()
    raw_token = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(32)
    session_obj = UserSessionModel(
        user_id=user.id,
        token_hash=_hash_session_token(raw_token),
        csrf_token=csrf_token,
        session_version=user.session_version,
        expires_at=now + IDLE_SESSION_TTL,
        absolute_expires_at=now + ABSOLUTE_SESSION_TTL,
        last_seen_at=now,
    )
    db.add(session_obj)
    db.commit()
    db.refresh(session_obj)
    return raw_token, session_obj


def set_session_cookie(response: Response, raw_token: str) -> None:
    """Attach HTTP-only session cookie with Secure flag in production."""
    is_prod = settings.environment == "production"
    response.set_cookie(
        key=get_session_cookie_name(),
        value=raw_token,
        max_age=int(ABSOLUTE_SESSION_TTL.total_seconds()),
        httponly=True,
        secure=is_prod,
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    """Expire and remove session cookie from client browser."""
    is_prod = settings.environment == "production"
    response.delete_cookie(
        key=get_session_cookie_name(),
        httponly=True,
        secure=is_prod,
        samesite="lax",
        path="/",
    )


def get_active_session(request: Request, db: Session) -> UserSessionModel | None:
    """Look up, validate, and slide active DB session from the request cookie."""
    raw_token = request.cookies.get(get_session_cookie_name())
    if not raw_token:
        return None
    token_hash = _hash_session_token(raw_token)
    session_obj = (
        db.query(UserSessionModel)
        .options(joinedload(UserSessionModel.user))
        .filter(UserSessionModel.token_hash == token_hash)
        .first()
    )
    if session_obj is None or session_obj.revoked_at is not None:
        return None

    user = session_obj.user
    if user is None or not user.is_active:
        return None
    if session_obj.session_version != user.session_version:
        return None

    now = utc_now()
    expires_at = _ensure_utc(session_obj.expires_at)
    abs_expires_at = _ensure_utc(session_obj.absolute_expires_at)
    if not expires_at or not abs_expires_at or now >= expires_at or now >= abs_expires_at:
        return None

    last_seen = _ensure_utc(session_obj.last_seen_at) or now
    if (now - last_seen) >= SLIDING_TOUCH_INTERVAL:
        new_idle = now + IDLE_SESSION_TTL
        session_obj.expires_at = new_idle if new_idle < abs_expires_at else abs_expires_at
        session_obj.last_seen_at = now
        db.commit()

    return session_obj


def revoke_request_session(request: Request, db: Session) -> None:
    """Revoke the active DB session identified by request cookie if present."""
    raw_token = request.cookies.get(get_session_cookie_name())
    if not raw_token:
        return
    token_hash = _hash_session_token(raw_token)
    session_obj = db.query(UserSessionModel).filter(UserSessionModel.token_hash == token_hash).first()
    if session_obj and session_obj.revoked_at is None:
        session_obj.revoked_at = utc_now()
        db.commit()


def revoke_all_user_sessions(db: Session, user: UserModel) -> None:
    """Invalidate every active session belonging to user immediately."""
    now = utc_now()
    user.session_version = (user.session_version or 1) + 1
    db.query(UserSessionModel).filter(
        UserSessionModel.user_id == user.id,
        UserSessionModel.revoked_at.is_(None),
    ).update({UserSessionModel.revoked_at: now}, synchronize_session=False)
    db.commit()


def ensure_bootstrap_admin(db: Session) -> UserModel | None:
    """Seed initial agency_admin user from ADMIN_USERNAME and ADMIN_PASSWORD_HASH without defaults."""
    username = (settings.admin_username or "").strip()
    pwd_hash = (settings.admin_password_hash or "").strip()
    if not username or not pwd_hash:
        return None
    if not pwd_hash.startswith("scrypt$"):
        logger.warning("ADMIN_PASSWORD_HASH inválido (esperado formato scrypt$...); ignorando bootstrap.")
        return None

    existing = db.query(UserModel).filter(UserModel.username == username).first()
    if existing is not None:
        return existing

    admin_user = UserModel(
        username=username,
        password_hash=pwd_hash,
        role="agency_admin",
        clinic_id=None,
        is_active=True,
        session_version=1,
    )
    db.add(admin_user)
    db.commit()
    db.refresh(admin_user)
    logger.info("Usuário administrador inicial '%s' provisionado.", username)
    return admin_user


def build_tenant_scope(user: UserModel, db: Session) -> TenantScope:
    """Build TenantScope binding dashboard queries to the authenticated user's role and clinic."""
    if user.role == "agency_admin":
        return TenantScope(role="agency_admin", user_id=user.id)

    clinic = None
    if user.clinic_id is not None:
        clinic = db.query(ClinicModel).filter(ClinicModel.id == user.clinic_id).first()

    return TenantScope(
        role="clinic_operator",
        clinic_id=user.clinic_id if clinic else None,
        clinic_slug=clinic.slug if clinic else None,
        clinic_name=clinic.name if clinic else None,
        user_id=user.id,
    )


@dataclass(frozen=True)
class AuthContext:
    """Authenticated request context shared between auth guards and FastAPI route handlers."""

    user: UserModel
    session: UserSessionModel
    scope: TenantScope
    csrf_token: str

    @property
    def is_agency_admin(self) -> bool:
        """Return True when authenticated user holds the agency_admin role."""
        return self.user.role == "agency_admin"


class UnauthenticatedError(Exception):
    """Raised when an unauthenticated request hits a protected dashboard/API route."""

    def __init__(self, *, is_htmx: bool = False, prefer_redirect: bool = False) -> None:
        self.is_htmx = is_htmx
        self.prefer_redirect = prefer_redirect
        super().__init__("Authentication required.")


def _wants_browser_redirect(request: Request) -> bool:
    """Determine if a GET request represents a full HTML page navigation rather than XHR/API."""
    if request.headers.get("HX-Request") == "true":
        return False
    return request.method == "GET" and request.url.path == "/"


def get_optional_auth(
    request: Request,
    db: Session = Depends(get_request_db),
) -> AuthContext | None:
    """Return AuthContext if a valid authenticated session cookie is present, else None."""
    session_obj = get_active_session(request, db)
    if session_obj is None:
        return None
    scope = build_tenant_scope(session_obj.user, db)
    return AuthContext(
        user=session_obj.user,
        session=session_obj,
        scope=scope,
        csrf_token=session_obj.csrf_token,
    )


def require_user(
    request: Request,
    auth: AuthContext | None = Depends(get_optional_auth),
) -> AuthContext:
    """Enforce valid user session or trigger 303 redirect / 401 HX-Redirect."""
    if auth is None:
        raise UnauthenticatedError(
            is_htmx=request.headers.get("HX-Request") == "true",
            prefer_redirect=_wants_browser_redirect(request),
        )
    return auth


def require_admin(auth: AuthContext = Depends(require_user)) -> AuthContext:
    """Restrict access exclusively to agency_admin accounts."""
    if not auth.is_agency_admin:
        raise HTTPException(
            status_code=403,
            detail="Acesso restrito a administradores da agência.",
        )
    return auth


async def require_csrf(
    request: Request,
    auth: AuthContext = Depends(require_user),
) -> AuthContext:
    """Validate X-CSRF-Token header or _csrf_token form field against active session CSRF token."""
    provided = (request.headers.get("X-CSRF-Token") or "").strip()
    if not provided:
        content_type = (request.headers.get("content-type") or "").lower()
        if "form" in content_type or "multipart" in content_type:
            form = await request.form()
            raw_field = form.get("_csrf_token")
            provided = raw_field.strip() if isinstance(raw_field, str) else ""

    expected = auth.csrf_token or ""
    if not provided or not expected or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=403, detail="CSRF token inválido ou ausente.")
    return auth
