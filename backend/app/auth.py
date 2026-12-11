"""Identity, RBAC, sessions, password policy, TOTP MFA, password reset, and API key auth."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import Depends, HTTPException, Request, status
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import settings
from .db import get_session
from .models import ApiKey, User, UserSession

COOKIE = "veyra_session"
OIDC_STATE_COOKIE = "veyra_oidc_state"

ROLES = ("owner", "admin", "preparer", "reviewer", "viewer")
ALL_ROLES = frozenset(ROLES)
MFA_REQUIRED_ROLES = frozenset({"owner", "admin"})
PREPARER_ROLES = frozenset({"preparer", "admin", "owner"})
REVIEWER_ROLES = frozenset({"reviewer", "admin", "owner"})
AUDIT_RUNNER_ROLES = frozenset({"preparer", "reviewer", "admin", "owner"})
ADMIN_ROLES = frozenset({"admin", "owner"})

API_KEY_PREFIX = "veyra_"
API_KEY_SCOPES = frozenset({"read", "write", "imports", "workflows", "reviews"})
API_KEY_ALLOWED_ROLES = frozenset({"viewer", "preparer", "reviewer"})

_MFA_EXEMPT_PREFIXES = (
    "/api/v1/auth/me",
    "/api/v1/auth/logout",
    "/api/v1/auth/mfa/",
    "/api/v1/auth/sessions",
    "/api/v1/auth/password/change",
)

_COMMON_PASSWORDS = frozenset(
    {
        "password1234",
        "password12345",
        "123456789012",
        "qwerty123456",
        "letmein12345",
        "welcome12345",
        "admin1234567",
        "veyra-demo-2026",
    }
)

_hasher = PasswordHasher()


def _signer(salt: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.secret_key, salt=salt)


def hash_password(pw: str) -> str:
    return _hasher.hash(pw)


def verify_password(hash_: str, pw: str) -> bool:
    try:
        return _hasher.verify(hash_, pw)
    except VerifyMismatchError:
        return False


def hash_secret(raw: str) -> str:
    """SHA-256 hex digest for high-entropy tokens (API keys, invite tokens, reset tokens)."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def validate_password_policy(password: str, email: str = "") -> list[str]:
    """Return a list of password policy violations, or [] if acceptable."""
    errors: list[str] = []
    if len(password) < 12:
        errors.append("Password must be at least 12 characters long.")
    if len(password) > 128:
        errors.append("Password must be at most 128 characters long.")
    classes = sum(
        [
            any(c.islower() for c in password),
            any(c.isupper() for c in password),
            any(c.isdigit() for c in password),
            any(not c.isalnum() for c in password),
        ]
    )
    if classes < 3:
        errors.append("Password must include at least three of: lowercase, uppercase, digits, and symbols.")
    lower = password.lower()
    if lower in _COMMON_PASSWORDS:
        errors.append("Password is too common. Choose a stronger password.")
    if email and "@" in email:
        local = email.split("@", 1)[0].strip().lower()
        if len(local) >= 4 and local in lower:
            errors.append("Password must not contain your email address.")
    return errors


# --- TOTP & Recovery Codes (RFC 6238) ----------------------------------------


def generate_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def totp_uri(secret: str, email: str, issuer: str = "Veyra") -> str:
    label = quote(f"{issuer}:{email}")
    return f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer)}&algorithm=SHA1&digits=6&period=30"


def _totp_at_step(secret: str, step: int, digits: int = 6) -> str:
    padded = secret.upper() + "=" * ((8 - len(secret) % 8) % 8)
    key = base64.b32decode(padded, casefold=True)
    msg = struct.pack(">Q", step)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(code_int % (10**digits)).zfill(digits)


def totp_code(secret: str, for_time: int | None = None, period: int = 30, digits: int = 6) -> str:
    ts = int(time.time()) if for_time is None else int(for_time)
    return _totp_at_step(secret, ts // period, digits=digits)


def verify_totp(
    secret: str,
    code: str,
    *,
    last_used_step: int | None = None,
    window: int = 1,
    period: int = 30,
    for_time: int | None = None,
) -> int | None:
    """Verify a 6-digit TOTP code with ±window step skew and replay protection.

    Returns the matched time-step integer on success, or None on failure/replay.
    """
    cleaned = code.strip().replace(" ", "")
    if not cleaned.isdigit() or len(cleaned) != 6:
        return None
    ts = int(time.time()) if for_time is None else int(for_time)
    current_step = ts // period
    for delta in range(-window, window + 1):
        step = current_step + delta
        if step < 0:
            continue
        if last_used_step is not None and step <= last_used_step:
            continue
        expected = _totp_at_step(secret, step)
        if hmac.compare_digest(expected, cleaned):
            return step
    return None


def generate_recovery_codes(count: int = 10) -> tuple[list[str], list[str]]:
    """Return (plaintext_codes, salted_sha256_hashes). Plaintext codes are shown once."""
    plain: list[str] = []
    hashed: list[str] = []
    for _ in range(count):
        raw = secrets.token_hex(4).upper()
        code = f"{raw[:4]}-{raw[4:]}"
        salt = secrets.token_hex(8)
        digest = hashlib.sha256(f"{salt}:{code}".encode()).hexdigest()
        plain.append(code)
        hashed.append(f"{salt}${digest}")
    return plain, hashed


def consume_recovery_code(stored_hashes: list[str], code: str) -> tuple[bool, list[str]]:
    """Verify and consume a single-use recovery code. Returns (matched, remaining_hashes)."""
    normalized = code.strip().upper()
    if not normalized:
        return False, list(stored_hashes)
    remaining: list[str] = []
    matched = False
    for entry in stored_hashes:
        if not matched and "$" in entry:
            salt, expected = entry.split("$", 1)
            candidate = hashlib.sha256(f"{salt}:{normalized}".encode()).hexdigest()
            if hmac.compare_digest(expected, candidate):
                matched = True
                continue
        remaining.append(entry)
    return matched, remaining


# --- Signed Tokens -----------------------------------------------------------


def make_session_token(user: User, session_id: uuid.UUID | None = None) -> str:
    """Token carries session_version (F-07) and optional tracked session_id."""
    payload: dict[str, object] = {"uid": str(user.id), "sv": user.session_version}
    if session_id is not None:
        payload["sid"] = str(session_id)
    return _signer("veyra-session").dumps(payload)


def make_mfa_challenge_token(user: User) -> str:
    return _signer("veyra-mfa-challenge").dumps({"uid": str(user.id), "sv": user.session_version})


def load_mfa_challenge_token(token: str, max_age: int = 300) -> tuple[uuid.UUID, int]:
    try:
        data = _signer("veyra-mfa-challenge").loads(token, max_age=max_age)
        return uuid.UUID(data["uid"]), int(data["sv"])
    except (BadSignature, SignatureExpired, ValueError, KeyError, TypeError):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "MFA challenge expired. Sign in again.") from None


def make_password_reset_token(user_id: uuid.UUID, jti: str) -> str:
    return _signer("veyra-password-reset").dumps({"uid": str(user_id), "jti": jti})


def load_password_reset_token(token: str) -> tuple[uuid.UUID, str]:
    max_age = settings.password_reset_ttl_minutes * 60
    try:
        data = _signer("veyra-password-reset").loads(token, max_age=max_age)
        return uuid.UUID(data["uid"]), str(data["jti"])
    except (BadSignature, SignatureExpired, ValueError, KeyError, TypeError):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid or expired password reset token.") from None


def make_oidc_state_token(state: str, nonce: str) -> str:
    return _signer("veyra-oidc-state").dumps({"state": state, "nonce": nonce})


def load_oidc_state_token(token: str, max_age: int = 600) -> tuple[str, str]:
    try:
        data = _signer("veyra-oidc-state").loads(token, max_age=max_age)
        return str(data["state"]), str(data["nonce"])
    except (BadSignature, SignatureExpired, ValueError, KeyError, TypeError):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "OIDC sign-in session expired. Try again.") from None


def generate_api_key() -> tuple[str, str, str]:
    """Return (raw_key, key_prefix, key_hash)."""
    raw = API_KEY_PREFIX + secrets.token_urlsafe(32)
    return raw, raw[:14], hash_secret(raw)


def create_user_session(db: Session, user: User, request: Request) -> tuple[UserSession, str]:
    """Create a tracked UserSession row and signed cookie token."""
    now = datetime.now(UTC)
    ip = (request.client.host if request.client else "")[:64]
    ua = (request.headers.get("user-agent") or "")[:500]
    sess = UserSession(
        organization_id=user.organization_id,
        user_id=user.id,
        ip_address=ip,
        user_agent=ua,
        last_seen_at=now,
        expires_at=now + timedelta(seconds=settings.session_max_age_seconds),
    )
    db.add(sess)
    db.flush()
    return sess, make_session_token(user, sess.id)


# --- Actor & Request Authentication ------------------------------------------


@dataclass(frozen=True)
class Actor:
    user_id: uuid.UUID | None
    org_id: uuid.UUID
    email: str
    name: str
    role: str = "owner"
    session_id: uuid.UUID | None = None
    mfa_enabled: bool = False
    api_key_id: uuid.UUID | None = None
    api_key_scopes: frozenset[str] = frozenset()


def _extract_api_key(request: Request) -> str | None:
    x_key = request.headers.get("X-API-Key")
    if x_key:
        return x_key.strip()
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        candidate = auth[7:].strip()
        if candidate.startswith(API_KEY_PREFIX):
            return candidate
    return None


def _authenticate_api_key(raw_key: str, db: Session) -> Actor:
    if not raw_key.startswith(API_KEY_PREFIX) or len(raw_key) < 20:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid API key.")
    prefix = raw_key[:14]
    candidate_hash = hash_secret(raw_key)
    keys = db.scalars(select(ApiKey).where(ApiKey.key_prefix == prefix)).all()
    matched: ApiKey | None = None
    for k in keys:
        if hmac.compare_digest(k.key_hash, candidate_hash):
            matched = k
            break
    if matched is None or matched.revoked_at is not None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or revoked API key.")
    now = datetime.now(UTC)
    if matched.expires_at is not None and matched.expires_at <= now:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "API key has expired.")
    if matched.last_used_at is None or (now - matched.last_used_at) > timedelta(minutes=5):
        matched.last_used_at = now
        db.commit()
    return Actor(
        user_id=None,
        org_id=matched.organization_id,
        email=f"apikey:{matched.key_prefix}@veyra.internal",
        name=f"API Key: {matched.name}",
        role=matched.role,
        session_id=None,
        mfa_enabled=True,
        api_key_id=matched.id,
        api_key_scopes=frozenset(matched.scopes or ()),
    )


def current_actor(request: Request, db: Session = Depends(get_session)) -> Actor:
    raw_key = _extract_api_key(request)
    if raw_key is not None:
        return _authenticate_api_key(raw_key, db)

    token = request.cookies.get(COOKIE)
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not signed in")
    try:
        data = _signer("veyra-session").loads(token, max_age=settings.session_max_age_seconds)
        uid = uuid.UUID(data["uid"])
        sv = int(data["sv"])
        sid = uuid.UUID(data["sid"]) if data.get("sid") else None
    except (BadSignature, SignatureExpired, ValueError, KeyError, TypeError):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session expired. Sign in again.") from None
    user = db.get(User, uid)
    if user is None or not user.is_active or user.session_version != sv:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session expired. Sign in again.")
    if sid is not None:
        sess = db.get(UserSession, sid)
        now = datetime.now(UTC)
        if sess is None or sess.user_id != user.id or sess.revoked_at is not None or sess.expires_at <= now:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session revoked or expired. Sign in again.")

    if (
        settings.mfa_enforced_for_admins
        and user.role in MFA_REQUIRED_ROLES
        and not user.mfa_enabled
        and not any(request.url.path.startswith(p) for p in _MFA_EXEMPT_PREFIXES)
    ):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "MFA enrollment is required for owner and admin roles before accessing this resource.",
        )

    return Actor(
        user_id=user.id,
        org_id=user.organization_id,
        email=user.email,
        name=user.name,
        role=user.role,
        session_id=sid,
        mfa_enabled=user.mfa_enabled,
    )


# --- RBAC & Four-Eyes Dependencies -------------------------------------------


def require_roles(
    allowed: frozenset[str],
    *,
    scope: str | None = None,
    allow_api_key: bool = True,
) -> Callable[[Actor], Actor]:
    """FastAPI dependency enforcing organization role and optional API key scope."""

    def _dep(actor: Actor = Depends(current_actor)) -> Actor:
        if actor.api_key_id is not None:
            if not allow_api_key:
                raise HTTPException(status.HTTP_403_FORBIDDEN, "API keys cannot perform this administrative action.")
            if scope is not None and scope not in actor.api_key_scopes:
                raise HTTPException(status.HTTP_403_FORBIDDEN, f"API key lacks required scope: {scope}.")
        if actor.role not in allowed:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                f"Insufficient permissions: role '{actor.role}' cannot perform this action.",
            )
        return actor

    return _dep


require_read = require_roles(ALL_ROLES, scope="read")
require_preparer = require_roles(PREPARER_ROLES, scope="write")
require_importer = require_roles(PREPARER_ROLES, scope="imports")
require_workflow_editor = require_roles(PREPARER_ROLES, scope="workflows")
require_reviewer = require_roles(REVIEWER_ROLES, scope="reviews")
require_audit_runner = require_roles(AUDIT_RUNNER_ROLES, scope="write")
require_admin = require_roles(ADMIN_ROLES, allow_api_key=False)


def enforce_four_eyes(preparer_id: uuid.UUID | None, actor: Actor, item_label: str) -> None:
    """Prevent the same person (or an API key) from bypassing independent human review."""
    if actor.api_key_id is not None or actor.user_id is None:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            f"Separation of duties: an independent human reviewer session is required to approve this {item_label}.",
        )
    if preparer_id is not None and preparer_id == actor.user_id:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            f"Separation of duties: the user who prepared this {item_label} cannot also approve it.",
        )
