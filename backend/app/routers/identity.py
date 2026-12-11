"""Stage 1 Identity & Access router: MFA, password reset, sessions, OIDC, user management, API keys."""

from __future__ import annotations

import hmac
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from .. import models as M
from ..auth import (
    COOKIE,
    MFA_REQUIRED_ROLES,
    OIDC_STATE_COOKIE,
    Actor,
    consume_recovery_code,
    create_user_session,
    current_actor,
    generate_api_key,
    generate_recovery_codes,
    generate_totp_secret,
    hash_password,
    hash_secret,
    load_mfa_challenge_token,
    load_oidc_state_token,
    load_password_reset_token,
    make_mfa_challenge_token,
    make_oidc_state_token,
    make_password_reset_token,
    require_admin,
    totp_uri,
    validate_password_policy,
    verify_password,
    verify_totp,
)
from ..config import settings
from ..core import ratelimit as rl
from ..db import get_session
from ..schemas import (
    ApiKeyCreatedOut,
    ApiKeyCreateIn,
    ApiKeyOut,
    InvitationAcceptIn,
    InvitationCreatedOut,
    InvitationCreateIn,
    InvitationOut,
    MeOut,
    MfaChallengeIn,
    MfaDisableIn,
    MfaSetupOut,
    MfaVerifyIn,
    MfaVerifyOut,
    PasswordChangeIn,
    PasswordResetConfirmIn,
    PasswordResetRequestIn,
    SessionOut,
    UserOut,
    UserRoleUpdateIn,
)
from ..scoping import get_owned, log, scoped
from ..services import email as email_svc
from ..services import oidc as oidc_svc

router = APIRouter()


def _me_out(user: M.User) -> MeOut:
    return MeOut(
        user_id=user.id,
        org_id=user.organization_id,
        email=user.email,
        name=user.name,
        role=user.role,
        mfa_enabled=user.mfa_enabled,
        mfa_required=user.role in MFA_REQUIRED_ROLES,
    )


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        COOKIE,
        token,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        max_age=settings.session_max_age_seconds,
    )


def _require_human(actor: Actor) -> uuid.UUID:
    if actor.user_id is None or actor.api_key_id is not None:
        raise HTTPException(403, "This endpoint requires a human user session.")
    return actor.user_id


def _enforce_password_policy(password: str, email: str = "") -> None:
    issues = validate_password_policy(password, email=email)
    if issues:
        raise HTTPException(422, " ".join(issues))


def _revoke_all_user_sessions(db: Session, user: M.User) -> None:
    now = datetime.now(UTC)
    db.execute(
        update(M.UserSession)
        .where(M.UserSession.user_id == user.id, M.UserSession.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    user.session_version += 1


def _verify_user_mfa_factor(user: M.User, totp_code: str | None, recovery_code: str | None) -> str:
    """Verify either TOTP or single-use recovery code. Returns 'totp' or 'recovery'."""
    if totp_code:
        if not user.mfa_secret:
            raise HTTPException(401, "Invalid MFA code.")
        step = verify_totp(user.mfa_secret, totp_code, last_used_step=user.mfa_last_used_step)
        if step is None:
            raise HTTPException(401, "Invalid or already-used MFA code.")
        user.mfa_last_used_step = step
        return "totp"
    if recovery_code:
        matched, remaining = consume_recovery_code(list(user.mfa_recovery_codes or []), recovery_code)
        if not matched:
            raise HTTPException(401, "Invalid recovery code.")
        user.mfa_recovery_codes = remaining
        return "recovery"
    raise HTTPException(422, "Provide either a totp_code or a recovery_code.")


# --- Auth Providers ----------------------------------------------------------


@router.get("/auth/providers")
def auth_providers() -> dict[str, bool]:
    return {"password": True, "google": settings.google_oidc_enabled}


# --- MFA (TOTP + Recovery Codes) ---------------------------------------------


@router.post("/auth/mfa/challenge", response_model=MeOut)
def mfa_challenge(body: MfaChallengeIn, request: Request, response: Response, db: Session = Depends(get_session)):
    ip = request.client.host if request.client else "unknown"
    if (ip_wait := rl.failed_logins_by_ip.blocked(ip)) > 0:
        raise HTTPException(
            429, "Too many failed sign-in attempts. Try again later.", headers={"Retry-After": str(ip_wait)}
        )
    uid, sv = load_mfa_challenge_token(body.mfa_token)
    user = db.scalar(select(M.User).where(M.User.id == uid).with_for_update())
    if user is None or not user.is_active or user.session_version != sv or not user.mfa_enabled:
        raise HTTPException(401, "MFA challenge expired. Sign in again.")
    now = datetime.now(UTC)
    if (email_wait := rl.failed_logins_by_email.blocked(user.email)) > 0:
        raise HTTPException(
            429,
            "Too many failed sign-in attempts. Try again later.",
            headers={"Retry-After": str(email_wait)},
        )
    if user.locked_until is not None:
        if user.locked_until > now:
            lock_wait = max(1, int((user.locked_until - now).total_seconds()))
            raise HTTPException(
                429,
                "Account is temporarily locked due to too many failed sign-in attempts. Try again later.",
                headers={"Retry-After": str(lock_wait)},
            )
        user.failed_login_attempts = 0
        user.locked_until = None
    try:
        method = _verify_user_mfa_factor(user, body.totp_code, body.recovery_code)
    except HTTPException:
        rl.failed_logins_by_email.hit(user.email)
        rl.failed_logins_by_ip.hit(ip)
        user.failed_login_attempts = (user.failed_login_attempts or 0) + 1
        if user.failed_login_attempts >= settings.account_lockout_attempts:
            user.locked_until = now + timedelta(minutes=settings.account_lockout_minutes)
            lock_actor = Actor(user.id, user.organization_id, user.email, user.name, user.role)
            log(db, lock_actor, "account_locked", user, after={"attempts": user.failed_login_attempts, "source": "mfa"})
        db.commit()
        raise
    rl.failed_logins_by_email.reset(user.email)
    user.last_login_at = now
    user.failed_login_attempts = 0
    user.locked_until = None
    _, token = create_user_session(db, user, request)
    actor = Actor(user.id, user.organization_id, user.email, user.name, user.role, mfa_enabled=True)
    log(db, actor, "mfa_challenge_pass", user, after={"method": method})
    db.commit()
    _set_session_cookie(response, token)
    return _me_out(user)


@router.post("/auth/mfa/setup", response_model=MfaSetupOut)
def mfa_setup(actor: Actor = Depends(current_actor), db: Session = Depends(get_session)):
    uid = _require_human(actor)
    user = db.get(M.User, uid)
    assert user is not None
    if user.mfa_enabled:
        raise HTTPException(409, "MFA is already enabled on this account.")
    secret = generate_totp_secret()
    user.mfa_secret_pending = secret
    db.commit()
    return MfaSetupOut(secret=secret, otpauth_uri=totp_uri(secret, user.email))


@router.post("/auth/mfa/verify", response_model=MfaVerifyOut)
def mfa_verify(
    body: MfaVerifyIn,
    request: Request,
    response: Response,
    actor: Actor = Depends(current_actor),
    db: Session = Depends(get_session),
):
    uid = _require_human(actor)
    user = db.scalar(select(M.User).where(M.User.id == uid).with_for_update())
    assert user is not None
    if user.mfa_enabled:
        raise HTTPException(409, "MFA is already enabled on this account.")
    if not user.mfa_secret_pending:
        raise HTTPException(400, "No pending MFA setup. Call /auth/mfa/setup first.")
    step = verify_totp(user.mfa_secret_pending, body.code)
    if step is None:
        raise HTTPException(400, "Invalid verification code.")
    plain_codes, hashed_codes = generate_recovery_codes(10)
    user.mfa_secret = user.mfa_secret_pending
    user.mfa_secret_pending = None
    user.mfa_enabled = True
    user.mfa_recovery_codes = hashed_codes
    user.mfa_last_used_step = step
    # Revoke all pre-enrollment password-only sessions and issue a fresh MFA-verified session.
    _revoke_all_user_sessions(db, user)
    _, token = create_user_session(db, user, request)
    log(db, actor, "mfa_enable", user, after={"mfa_enabled": True})
    db.commit()
    _set_session_cookie(response, token)
    return MfaVerifyOut(mfa_enabled=True, recovery_codes=plain_codes)


@router.post("/auth/mfa/disable", status_code=204)
def mfa_disable(body: MfaDisableIn, actor: Actor = Depends(current_actor), db: Session = Depends(get_session)):
    uid = _require_human(actor)
    user = db.get(M.User, uid)
    assert user is not None
    if user.role in MFA_REQUIRED_ROLES:
        raise HTTPException(403, "MFA is required for owner and admin roles and cannot be disabled.")
    if not user.mfa_enabled:
        raise HTTPException(409, "MFA is not enabled on this account.")
    if not verify_password(user.password_hash, body.password):
        raise HTTPException(401, "Invalid password.")
    is_totp = body.code.strip().isdigit() and len(body.code.strip()) == 6
    _verify_user_mfa_factor(
        user,
        totp_code=body.code if is_totp else None,
        recovery_code=None if is_totp else body.code,
    )
    user.mfa_enabled = False
    user.mfa_secret = None
    user.mfa_secret_pending = None
    user.mfa_recovery_codes = []
    user.mfa_last_used_step = None
    log(db, actor, "mfa_disable", user, after={"mfa_enabled": False})
    db.commit()


@router.post("/auth/mfa/recovery-codes/regenerate", response_model=MfaVerifyOut)
def mfa_regenerate_codes(body: MfaVerifyIn, actor: Actor = Depends(current_actor), db: Session = Depends(get_session)):
    uid = _require_human(actor)
    user = db.get(M.User, uid)
    assert user is not None
    if not user.mfa_enabled or not user.mfa_secret:
        raise HTTPException(400, "MFA is not enabled on this account.")
    step = verify_totp(user.mfa_secret, body.code, last_used_step=user.mfa_last_used_step)
    if step is None:
        raise HTTPException(401, "Invalid or already-used MFA code.")
    plain_codes, hashed_codes = generate_recovery_codes(10)
    user.mfa_recovery_codes = hashed_codes
    user.mfa_last_used_step = step
    log(db, actor, "mfa_recovery_regenerate", user)
    db.commit()
    return MfaVerifyOut(mfa_enabled=True, recovery_codes=plain_codes)


# --- Password Change & Reset -------------------------------------------------


@router.post("/auth/password/change", status_code=204)
def change_password(
    body: PasswordChangeIn,
    request: Request,
    response: Response,
    actor: Actor = Depends(current_actor),
    db: Session = Depends(get_session),
):
    uid = _require_human(actor)
    user = db.get(M.User, uid)
    assert user is not None
    if not verify_password(user.password_hash, body.current_password):
        raise HTTPException(401, "Current password is incorrect.")
    _enforce_password_policy(body.new_password, email=user.email)
    user.password_hash = hash_password(body.new_password)
    _revoke_all_user_sessions(db, user)
    _, token = create_user_session(db, user, request)
    log(db, actor, "password_change", user)
    db.commit()
    _set_session_cookie(response, token)


@router.post("/auth/password-reset/request")
def request_password_reset(
    body: PasswordResetRequestIn,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_session),
) -> dict[str, str]:
    """Always returns 200 with a generic message to avoid user enumeration."""
    email = body.email.lower().strip()
    user = db.scalar(select(M.User).where(M.User.email == email))
    if user is not None and user.is_active:
        jti = secrets.token_urlsafe(24)
        signed = make_password_reset_token(user.id, jti)
        now = datetime.now(UTC)
        row = M.PasswordResetToken(
            organization_id=user.organization_id,
            user_id=user.id,
            token_hash=hash_secret(jti),
            expires_at=now + timedelta(minutes=settings.password_reset_ttl_minutes),
        )
        db.add(row)
        actor = Actor(user.id, user.organization_id, user.email, user.name, user.role)
        log(db, actor, "password_reset_request", user)
        db.commit()
        reset_url = f"{settings.app_base_url.rstrip('/')}/reset-password?token={signed}"
        background_tasks.add_task(
            email_svc.send_email,
            to=user.email,
            subject="Reset your Veyra password",
            body=f"Use this single-use link within {settings.password_reset_ttl_minutes} minutes: {reset_url}",
            kind="password_reset",
        )
    return {"message": "If an account with that email exists, a password reset link has been sent."}


@router.post("/auth/password-reset/confirm", status_code=204)
def confirm_password_reset(body: PasswordResetConfirmIn, db: Session = Depends(get_session)):
    uid, jti = load_password_reset_token(body.token)
    now = datetime.now(UTC)
    row = db.scalar(
        select(M.PasswordResetToken)
        .where(
            M.PasswordResetToken.user_id == uid,
            M.PasswordResetToken.token_hash == hash_secret(jti),
        )
        .with_for_update()
    )
    if row is None or row.used_at is not None or row.expires_at <= now:
        raise HTTPException(400, "Invalid or expired password reset token.")
    user = db.get(M.User, uid)
    if user is None or not user.is_active:
        raise HTTPException(400, "Invalid or expired password reset token.")
    _enforce_password_policy(body.new_password, email=user.email)
    user.password_hash = hash_password(body.new_password)
    user.failed_login_attempts = 0
    user.locked_until = None
    row.used_at = now
    _revoke_all_user_sessions(db, user)
    rl.failed_logins_by_email.reset(user.email)
    actor = Actor(user.id, user.organization_id, user.email, user.name, user.role)
    log(db, actor, "password_reset_complete", user)
    db.commit()


# --- Sessions ----------------------------------------------------------------


@router.get("/auth/sessions", response_model=list[SessionOut])
def list_sessions(actor: Actor = Depends(current_actor), db: Session = Depends(get_session)):
    uid = _require_human(actor)
    now = datetime.now(UTC)
    rows = db.scalars(
        scoped(M.UserSession, actor)
        .where(
            M.UserSession.user_id == uid,
            M.UserSession.revoked_at.is_(None),
            M.UserSession.expires_at > now,
        )
        .order_by(M.UserSession.created_at.desc())
    ).all()
    return [
        SessionOut(
            id=s.id,
            ip_address=s.ip_address,
            user_agent=s.user_agent,
            created_at=s.created_at,
            last_seen_at=s.last_seen_at,
            expires_at=s.expires_at,
            is_current=(actor.session_id == s.id),
        )
        for s in rows
    ]


@router.delete("/auth/sessions/{sid}", status_code=204)
def revoke_session(sid: uuid.UUID, actor: Actor = Depends(current_actor), db: Session = Depends(get_session)):
    uid = _require_human(actor)
    sess = get_owned(db, M.UserSession, sid, actor)
    if sess.user_id != uid:
        raise HTTPException(404, "UserSession not found")
    if sess.revoked_at is None:
        sess.revoked_at = datetime.now(UTC)
        log(db, actor, "session_revoke", sess)
        db.commit()


@router.post("/auth/sessions/revoke-all", status_code=204)
@router.delete("/auth/sessions", status_code=204)
def revoke_all_sessions(response: Response, actor: Actor = Depends(current_actor), db: Session = Depends(get_session)):
    uid = _require_human(actor)
    user = db.get(M.User, uid)
    assert user is not None
    _revoke_all_user_sessions(db, user)
    log(db, actor, "session_revoke_all", user)
    db.commit()
    response.delete_cookie(COOKIE)


# --- Google OIDC (Optional) --------------------------------------------------


@router.get("/auth/oidc/google/start")
def google_oidc_start(response: Response) -> dict[str, str]:
    if not settings.google_oidc_enabled:
        raise HTTPException(404, "Google sign-in is not enabled.")
    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    response.set_cookie(
        OIDC_STATE_COOKIE,
        make_oidc_state_token(state, nonce),
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        max_age=600,
    )
    return {"auth_url": oidc_svc.build_google_auth_url(state, nonce), "state": state}


@router.get("/auth/oidc/google/callback")
def google_oidc_callback(
    request: Request,
    response: Response,
    code: str = Query(..., min_length=1),
    state: str = Query(..., min_length=1),
    db: Session = Depends(get_session),
):
    if not settings.google_oidc_enabled:
        raise HTTPException(404, "Google sign-in is not enabled.")
    cookie_val = request.cookies.get(OIDC_STATE_COOKIE)
    if not cookie_val:
        raise HTTPException(400, "Missing OIDC state cookie.")
    expected_state, expected_nonce = load_oidc_state_token(cookie_val)
    response.delete_cookie(OIDC_STATE_COOKIE)
    if not hmac.compare_digest(expected_state, state):
        raise HTTPException(400, "OIDC state mismatch.")

    try:
        ident = oidc_svc.exchange_and_verify_google_code(code, expected_nonce)
    except oidc_svc.OIDCError as exc:
        raise HTTPException(401, str(exc)) from exc

    if not ident.email_verified:
        raise HTTPException(403, "Google account email is not verified.")

    user = db.scalar(select(M.User).where(M.User.email == ident.email))
    if user is None or not user.is_active:
        raise HTTPException(403, "No active Veyra account matches this verified email. Ask an admin for an invite.")

    now = datetime.now(UTC)
    if user.locked_until is not None and user.locked_until > now:
        wait = max(1, int((user.locked_until - now).total_seconds()))
        raise HTTPException(429, "Account is temporarily locked. Try again later.", headers={"Retry-After": str(wait)})

    if user.google_sub and user.google_sub != ident.sub:
        raise HTTPException(403, "This Veyra account is already linked to a different Google identity.")
    if not user.google_sub:
        user.google_sub = ident.sub

    if user.mfa_enabled:
        db.commit()
        return {"mfa_required": True, "mfa_token": make_mfa_challenge_token(user)}

    user.last_login_at = now
    user.failed_login_attempts = 0
    user.locked_until = None
    _, token = create_user_session(db, user, request)
    actor = Actor(user.id, user.organization_id, user.email, user.name, user.role, mfa_enabled=user.mfa_enabled)
    log(db, actor, "oidc_login", user, after={"provider": "google"})
    db.commit()
    _set_session_cookie(response, token)
    return _me_out(user)


# --- User Management & Invitations -------------------------------------------


def _active_owner_count(db: Session, org_id: uuid.UUID) -> int:
    return (
        db.scalar(
            select(func.count())
            .select_from(M.User)
            .where(M.User.organization_id == org_id, M.User.role == "owner", M.User.is_active.is_(True))
        )
        or 0
    )


@router.post("/users/invitations", response_model=InvitationCreatedOut, status_code=201)
def create_invitation(
    body: InvitationCreateIn,
    background_tasks: BackgroundTasks,
    actor: Actor = Depends(require_admin),
    db: Session = Depends(get_session),
):
    email = body.email.lower().strip()
    if "@" not in email or "." not in email.split("@", 1)[-1]:
        raise HTTPException(422, "Enter a valid email address.")
    if body.role == "owner" and actor.role != "owner":
        raise HTTPException(403, "Only an organization owner can invite another owner.")
    existing_in_org = db.scalar(select(M.User).where(M.User.email == email, M.User.organization_id == actor.org_id))
    if existing_in_org is not None:
        raise HTTPException(409, "A user with this email already exists in this organization.")
    # Do not disclose whether this email belongs to a different organization.
    exists_elsewhere = (
        db.scalar(select(M.User.id).where(M.User.email == email, M.User.organization_id != actor.org_id)) is not None
    )

    raw_token = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    db.execute(
        update(M.UserInvitation)
        .where(
            M.UserInvitation.organization_id == actor.org_id,
            M.UserInvitation.email == email,
            M.UserInvitation.accepted_at.is_(None),
            M.UserInvitation.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )
    inv = M.UserInvitation(
        organization_id=actor.org_id,
        email=email,
        role=body.role,
        token_hash=hash_secret(raw_token),
        invited_by=actor.user_id,
        expires_at=now + timedelta(days=settings.invitation_ttl_days),
    )
    db.add(inv)
    db.flush()
    log(db, actor, "user_invite", inv, after={"email": email, "role": body.role})
    db.commit()

    invite_url = f"{settings.app_base_url.rstrip('/')}/accept-invite?token={raw_token}"
    if not exists_elsewhere:
        background_tasks.add_task(
            email_svc.send_email,
            to=email,
            subject="You have been invited to Veyra",
            body=f"Accept your invitation (role: {body.role}): {invite_url}",
            kind="user_invite",
        )
    return InvitationCreatedOut(
        id=inv.id,
        email=inv.email,
        role=inv.role,
        expires_at=inv.expires_at,
        accepted_at=inv.accepted_at,
        revoked_at=inv.revoked_at,
        created_at=inv.created_at,
        invite_token=raw_token,
    )


@router.get("/users/invitations", response_model=list[InvitationOut])
def list_invitations(actor: Actor = Depends(require_admin), db: Session = Depends(get_session)):
    rows = db.scalars(scoped(M.UserInvitation, actor).order_by(M.UserInvitation.created_at.desc())).all()
    return [
        InvitationOut(
            id=i.id,
            email=i.email,
            role=i.role,
            expires_at=i.expires_at,
            accepted_at=i.accepted_at,
            revoked_at=i.revoked_at,
            created_at=i.created_at,
        )
        for i in rows
    ]


@router.delete("/users/invitations/{iid}", status_code=204)
def revoke_invitation(iid: uuid.UUID, actor: Actor = Depends(require_admin), db: Session = Depends(get_session)):
    inv = get_owned(db, M.UserInvitation, iid, actor)
    if inv.accepted_at is not None:
        raise HTTPException(409, "Invitation was already accepted.")
    if inv.revoked_at is None:
        inv.revoked_at = datetime.now(UTC)
        log(db, actor, "user_invite_revoke", inv, after={"email": inv.email})
        db.commit()


@router.post("/auth/invitations/accept", response_model=MeOut, status_code=201)
def accept_invitation(
    body: InvitationAcceptIn, request: Request, response: Response, db: Session = Depends(get_session)
):
    now = datetime.now(UTC)
    inv = db.scalar(select(M.UserInvitation).where(M.UserInvitation.token_hash == hash_secret(body.token)))
    if inv is None or inv.revoked_at is not None or inv.accepted_at is not None or inv.expires_at <= now:
        raise HTTPException(400, "Invalid or expired invitation token.")
    if db.scalar(select(M.User).where(M.User.email == inv.email)) is not None:
        raise HTTPException(409, "A user with this email already exists.")
    _enforce_password_policy(body.password, email=inv.email)

    user = M.User(
        organization_id=inv.organization_id,
        email=inv.email,
        name=body.name.strip(),
        password_hash=hash_password(body.password),
        role=inv.role,
        is_active=True,
        last_login_at=now,
    )
    db.add(user)
    db.flush()
    inv.accepted_at = now
    _, token = create_user_session(db, user, request)
    actor = Actor(user.id, user.organization_id, user.email, user.name, user.role)
    log(db, actor, "user_invite_accept", user, after={"email": user.email, "role": user.role, "invite_id": str(inv.id)})
    db.commit()
    _set_session_cookie(response, token)
    return _me_out(user)


@router.patch("/users/{uid}/role", response_model=UserOut)
def change_user_role(
    uid: uuid.UUID,
    body: UserRoleUpdateIn,
    actor: Actor = Depends(require_admin),
    db: Session = Depends(get_session),
):
    # Lock the organization row to serialize concurrent owner demotions/deactivations.
    db.scalar(select(M.Organization).where(M.Organization.id == actor.org_id).with_for_update())
    target = get_owned(db, M.User, uid, actor)
    if actor.role != "owner" and (target.role == "owner" or body.role == "owner"):
        raise HTTPException(403, "Only an organization owner can assign or modify the owner role.")
    if target.role == "owner" and body.role != "owner" and _active_owner_count(db, actor.org_id) <= 1:
        raise HTTPException(409, "Cannot demote the last active owner in the organization.")
    before = {"role": target.role}
    target.role = body.role
    log(db, actor, "user_role_change", target, before=before, after={"role": target.role})
    db.commit()
    return UserOut(
        id=target.id,
        name=target.name,
        email=target.email,
        role=target.role,
        is_active=target.is_active,
        mfa_enabled=target.mfa_enabled,
        last_login_at=target.last_login_at,
    )


@router.post("/users/{uid}/deactivate", response_model=UserOut)
def deactivate_user(uid: uuid.UUID, actor: Actor = Depends(require_admin), db: Session = Depends(get_session)):
    # Lock the organization row to serialize concurrent owner demotions/deactivations.
    db.scalar(select(M.Organization).where(M.Organization.id == actor.org_id).with_for_update())
    target = get_owned(db, M.User, uid, actor)
    if target.id == actor.user_id:
        raise HTTPException(409, "You cannot deactivate your own account.")
    if actor.role != "owner" and target.role == "owner":
        raise HTTPException(403, "Only an organization owner can deactivate another owner.")
    if target.role == "owner" and target.is_active and _active_owner_count(db, actor.org_id) <= 1:
        raise HTTPException(409, "Cannot deactivate the last active owner in the organization.")
    before = {"is_active": target.is_active}
    target.is_active = False
    _revoke_all_user_sessions(db, target)
    log(db, actor, "user_deactivate", target, before=before, after={"is_active": False})
    db.commit()
    return UserOut(
        id=target.id,
        name=target.name,
        email=target.email,
        role=target.role,
        is_active=target.is_active,
        mfa_enabled=target.mfa_enabled,
        last_login_at=target.last_login_at,
    )


@router.post("/users/{uid}/reactivate", response_model=UserOut)
def reactivate_user(uid: uuid.UUID, actor: Actor = Depends(require_admin), db: Session = Depends(get_session)):
    target = get_owned(db, M.User, uid, actor)
    if actor.role != "owner" and target.role == "owner":
        raise HTTPException(403, "Only an organization owner can reactivate an owner.")
    before = {"is_active": target.is_active}
    target.is_active = True
    log(db, actor, "user_reactivate", target, before=before, after={"is_active": True})
    db.commit()
    return UserOut(
        id=target.id,
        name=target.name,
        email=target.email,
        role=target.role,
        is_active=target.is_active,
        mfa_enabled=target.mfa_enabled,
        last_login_at=target.last_login_at,
    )


@router.post("/users/{uid}/unlock", response_model=UserOut)
def unlock_user(uid: uuid.UUID, actor: Actor = Depends(require_admin), db: Session = Depends(get_session)):
    target = get_owned(db, M.User, uid, actor)
    target.failed_login_attempts = 0
    target.locked_until = None
    rl.failed_logins_by_email.reset(target.email)
    log(db, actor, "user_unlock", target)
    db.commit()
    return UserOut(
        id=target.id,
        name=target.name,
        email=target.email,
        role=target.role,
        is_active=target.is_active,
        mfa_enabled=target.mfa_enabled,
        last_login_at=target.last_login_at,
    )


# --- API Keys ----------------------------------------------------------------


def _api_key_out(k: M.ApiKey) -> ApiKeyOut:
    return ApiKeyOut(
        id=k.id,
        name=k.name,
        key_prefix=k.key_prefix,
        role=k.role,
        scopes=list(k.scopes or []),
        expires_at=k.expires_at,
        last_used_at=k.last_used_at,
        revoked_at=k.revoked_at,
        created_at=k.created_at,
    )


@router.post("/api-keys", response_model=ApiKeyCreatedOut, status_code=201)
def create_api_key(body: ApiKeyCreateIn, actor: Actor = Depends(require_admin), db: Session = Depends(get_session)):
    raw, prefix, digest = generate_api_key()
    expires_at = datetime.now(UTC) + timedelta(days=body.expires_in_days) if body.expires_in_days is not None else None
    scopes = sorted(set(body.scopes))
    row = M.ApiKey(
        organization_id=actor.org_id,
        name=body.name.strip(),
        key_prefix=prefix,
        key_hash=digest,
        role=body.role,
        scopes=scopes,
        created_by=actor.user_id,
        expires_at=expires_at,
    )
    db.add(row)
    db.flush()
    log(
        db,
        actor,
        "api_key_create",
        row,
        after={"name": row.name, "key_prefix": prefix, "role": row.role, "scopes": scopes},
    )
    db.commit()
    return ApiKeyCreatedOut(**_api_key_out(row).model_dump(), key=raw)


@router.get("/api-keys", response_model=list[ApiKeyOut])
def list_api_keys(actor: Actor = Depends(require_admin), db: Session = Depends(get_session)):
    rows = db.scalars(scoped(M.ApiKey, actor).order_by(M.ApiKey.created_at.desc())).all()
    return [_api_key_out(k) for k in rows]


@router.delete("/api-keys/{kid}", status_code=204)
@router.post("/api-keys/{kid}/revoke", status_code=204)
def revoke_api_key(kid: uuid.UUID, actor: Actor = Depends(require_admin), db: Session = Depends(get_session)):
    row = get_owned(db, M.ApiKey, kid, actor)
    if row.revoked_at is None:
        row.revoked_at = datetime.now(UTC)
        row.revoked_by = actor.user_id
        log(db, actor, "api_key_revoke", row, after={"key_prefix": row.key_prefix})
        db.commit()
