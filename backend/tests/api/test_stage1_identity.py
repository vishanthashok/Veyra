"""Stage 1 identity & access tests:
- User management: invites, role changes, deactivation, reactivation, audit log, org isolation
- Password policy, password reset (signed/hashed single-use 30m token), persistent lockout + unlock
- MFA with TOTP and single-use recovery codes, replay prevention, admin/owner enforcement
- Optional Google OIDC sign-in linked by verified email (password login keeps working)
- Sessions: list active, revoke one, revoke all (session_version)
- API keys: hashed at rest, scoped, revocable, shown once, org isolated
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import models as M
from app.auth import totp_code as generate_totp
from app.config import settings
from app.db import SessionLocal
from app.main import app
from app.services import email as email_svc
from app.services import oidc as oidc_svc


@pytest.fixture
def sent_emails():
    inbox: list[email_svc.OutboundEmail] = []
    email_svc.set_sink(inbox.append)
    try:
        yield inbox
    finally:
        email_svc.set_sink(None)


def _extract_token(body_text: str) -> str:
    for line in body_text.splitlines():
        if "token=" in line:
            return line.split("token=", 1)[1].strip()
    raise AssertionError(f"No token found in email body: {body_text}")


# ----------------------------------------------------------------------------
# User management: invite, accept, role change, deactivate, audit log
# ----------------------------------------------------------------------------


def test_user_invitation_lifecycle_and_audit_log(client, sent_emails):
    email = f"invited-{uuid.uuid4().hex[:8]}@test.local"
    r = client.post("/api/v1/users/invitations", json={"email": email, "role": "preparer"})
    assert r.status_code == 201
    inv = r.json()
    assert inv["email"] == email
    assert inv["role"] == "preparer"
    assert len(sent_emails) == 1
    token = _extract_token(sent_emails[0].body)

    # Token is hashed at rest; plaintext is not stored in the DB.
    with SessionLocal() as db:
        row = db.get(M.UserInvitation, uuid.UUID(inv["id"]))
        assert row is not None
        assert row.token_hash != token
        assert len(row.token_hash) == 64

    # Re-inviting the same email supersedes the previous pending invite.
    r_reinvite = client.post("/api/v1/users/invitations", json={"email": email, "role": "preparer"})
    assert r_reinvite.status_code == 201
    token_new = _extract_token(sent_emails[-1].body)
    with TestClient(app) as anon:
        # Superseded token cannot be accepted.
        assert (
            anon.post(
                "/api/v1/auth/invitations/accept",
                json={"token": token, "name": "Old Token", "password": "StrongPassword123"},
            ).status_code
            == 400
        )
        # Weak password rejected on accept.
        bad = anon.post(
            "/api/v1/auth/invitations/accept",
            json={"token": token_new, "name": "New Preparer", "password": "short"},
        )
        assert bad.status_code == 422

        ok = anon.post(
            "/api/v1/auth/invitations/accept",
            json={"token": token_new, "name": "New Preparer", "password": "StrongPassword123"},
        )
        assert ok.status_code == 201
        me = ok.json()
        assert me["email"] == email
        assert me["role"] == "preparer"

        # Single-use: accepting again fails.
        again = anon.post(
            "/api/v1/auth/invitations/accept",
            json={"token": token_new, "name": "New Preparer", "password": "StrongPassword123"},
        )
        assert again.status_code == 400

        # New user can sign in with their password.
        login = anon.post("/api/v1/auth/login", json={"email": email, "password": "StrongPassword123"})
        assert login.status_code == 200 and login.json()["role"] == "preparer"

    # Revoking a pending invite prevents acceptance.
    email2 = f"revoked-{uuid.uuid4().hex[:8]}@test.local"
    inv2 = client.post("/api/v1/users/invitations", json={"email": email2, "role": "reviewer"}).json()
    token2 = _extract_token(sent_emails[-1].body)
    assert client.delete(f"/api/v1/users/invitations/{inv2['id']}").status_code == 204
    with TestClient(app) as anon:
        assert (
            anon.post(
                "/api/v1/auth/invitations/accept",
                json={"token": token2, "name": "Revoked", "password": "StrongPassword123"},
            ).status_code
            == 400
        )

    # Audit log contains user_invite, user_invite_accept, and user_invite_revoke.
    with SessionLocal() as db:
        actions = set(db.scalars(select(M.AuditLog.action).where(M.AuditLog.organization_id == client.org_id)).all())
    assert {"user_invite", "user_invite_accept", "user_invite_revoke"} <= actions


def test_role_change_and_deactivation_rules(client, user_factory):
    admin_em, admin_pw = user_factory(role="admin", org_id=client.org_id, name="Admin")
    prep_em, prep_pw = user_factory(role="preparer", org_id=client.org_id, name="Prep")

    with TestClient(app) as c_admin, TestClient(app) as c_prep:
        assert c_admin.post("/api/v1/auth/login", json={"email": admin_em, "password": admin_pw}).status_code == 200
        prep_me = c_prep.post("/api/v1/auth/login", json={"email": prep_em, "password": prep_pw}).json()
        owner_me = client.get("/api/v1/auth/me").json()

        # Admin cannot promote someone to owner or change an owner's role.
        assert c_admin.patch(f"/api/v1/users/{prep_me['user_id']}/role", json={"role": "owner"}).status_code == 403
        assert c_admin.patch(f"/api/v1/users/{owner_me['user_id']}/role", json={"role": "admin"}).status_code == 403

        # Cannot demote or deactivate the last active owner.
        assert client.patch(f"/api/v1/users/{owner_me['user_id']}/role", json={"role": "admin"}).status_code == 409
        assert client.post(f"/api/v1/users/{owner_me['user_id']}/deactivate").status_code == 409

        # Owner changes preparer -> reviewer.
        r = client.patch(f"/api/v1/users/{prep_me['user_id']}/role", json={"role": "reviewer"})
        assert r.status_code == 200 and r.json()["role"] == "reviewer"

        # Deactivating revokes all active sessions immediately and blocks sign-in.
        assert client.post(f"/api/v1/users/{prep_me['user_id']}/deactivate").status_code == 200
        assert c_prep.get("/api/v1/auth/me").status_code == 401
        assert c_prep.post("/api/v1/auth/login", json={"email": prep_em, "password": prep_pw}).status_code == 401

        # Reactivating restores sign-in.
        assert client.post(f"/api/v1/users/{prep_me['user_id']}/reactivate").status_code == 200
        assert c_prep.post("/api/v1/auth/login", json={"email": prep_em, "password": prep_pw}).status_code == 200


# ----------------------------------------------------------------------------
# Password policy, password reset (30m single-use), persistent lockout
# ----------------------------------------------------------------------------


def test_password_reset_flow_and_expiry(client, user_factory, sent_emails):
    em, pw = user_factory(role="reviewer", org_id=client.org_id, name="Reset User")
    with TestClient(app) as c:
        assert c.post("/api/v1/auth/login", json={"email": em, "password": pw}).status_code == 200

        # Non-existent email still returns 200 (no account enumeration).
        assert c.post("/api/v1/auth/password-reset/request", json={"email": "nobody@test.local"}).status_code == 200
        assert len(sent_emails) == 0

        assert c.post("/api/v1/auth/password-reset/request", json={"email": em}).status_code == 200
        assert len(sent_emails) == 1
        token = _extract_token(sent_emails[0].body)

        # Weak new password rejected.
        assert (
            c.post("/api/v1/auth/password-reset/confirm", json={"token": token, "new_password": "weak"}).status_code
            == 422
        )

        # Valid reset succeeds and revokes existing sessions.
        ok = c.post(
            "/api/v1/auth/password-reset/confirm",
            json={"token": token, "new_password": "BrandNewPassword2026"},
        )
        assert ok.status_code == 204
        assert c.get("/api/v1/auth/me").status_code == 401

        # Token is single-use.
        assert (
            c.post(
                "/api/v1/auth/password-reset/confirm",
                json={"token": token, "new_password": "AnotherPassword2026"},
            ).status_code
            == 400
        )

        # New password works, old password fails.
        assert c.post("/api/v1/auth/login", json={"email": em, "password": pw}).status_code == 401
        assert c.post("/api/v1/auth/login", json={"email": em, "password": "BrandNewPassword2026"}).status_code == 200

        # Expired token (> 30 minutes) is rejected.
        assert c.post("/api/v1/auth/password-reset/request", json={"email": em}).status_code == 200
        expired_token = _extract_token(sent_emails[-1].body)
        with SessionLocal() as db:
            row = db.scalars(select(M.PasswordResetToken).order_by(M.PasswordResetToken.created_at.desc())).first()
            row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
            db.commit()
        assert (
            c.post(
                "/api/v1/auth/password-reset/confirm",
                json={"token": expired_token, "new_password": "ExpiredTryPassword2026"},
            ).status_code
            == 400
        )


def test_persistent_account_lockout_and_admin_unlock(client, user_factory):
    em, pw = user_factory(role="preparer", org_id=client.org_id, name="Locked User")
    with TestClient(app) as c:
        # Trigger lockout via repeated wrong passwords.
        for _ in range(settings.account_lockout_attempts):
            r = c.post("/api/v1/auth/login", json={"email": em, "password": "WrongPassword999"})
            assert r.status_code == 401

        # Even with the correct password, the DB-locked account is blocked with 429.
        locked = c.post("/api/v1/auth/login", json={"email": em, "password": pw})
        assert locked.status_code == 429
        assert "Retry-After" in locked.headers

        # Once lockout expires, a single typo must not immediately re-lock the account.
        with SessionLocal() as db:
            row = db.scalar(select(M.User).where(M.User.email == em))
            assert row is not None
            row.locked_until = datetime.now(UTC) - timedelta(seconds=1)
            db.commit()
        from app.core import ratelimit as rl

        rl.failed_logins_by_email.reset(em)
        rl.failed_logins_by_ip.reset("testclient")
        assert c.post("/api/v1/auth/login", json={"email": em, "password": "WrongPassword999"}).status_code == 401
        assert c.post("/api/v1/auth/login", json={"email": em, "password": pw}).status_code == 200

        # Lock again and verify owner unlock clears it.
        for _ in range(settings.account_lockout_attempts):
            assert c.post("/api/v1/auth/login", json={"email": em, "password": "WrongPassword999"}).status_code == 401
        assert c.post("/api/v1/auth/login", json={"email": em, "password": pw}).status_code == 429

        # Find user ID and unlock via org owner.
        users = client.get("/api/v1/users").json()
        uid = next(u["id"] for u in users if u["email"] == em)
        assert client.post(f"/api/v1/users/{uid}/unlock").status_code == 200

        # Now login succeeds.
        assert c.post("/api/v1/auth/login", json={"email": em, "password": pw}).status_code == 200


# ----------------------------------------------------------------------------
# MFA with TOTP, recovery codes, replay protection, and admin enforcement
# ----------------------------------------------------------------------------


def test_mfa_totp_enrollment_challenge_recovery_and_enforcement(client, user_factory, monkeypatch):
    # 1. Owner enrolls in MFA. A second pre-enrollment password-only session must be revoked on verify.
    with TestClient(app) as c_old_pw_session:
        assert (
            c_old_pw_session.post(
                "/api/v1/auth/login", json={"email": client.creds[0], "password": client.creds[1]}
            ).status_code
            == 200
        )
        setup = client.post("/api/v1/auth/mfa/setup").json()
        secret = setup["secret"]
        assert setup["otpauth_uri"].startswith("otpauth://totp/")

        # Invalid code fails verification.
        assert client.post("/api/v1/auth/mfa/verify", json={"code": "000000"}).status_code == 400

        now = int(time.time())
        code = generate_totp(secret, now)
        verified = client.post("/api/v1/auth/mfa/verify", json={"code": code})
        assert verified.status_code == 200
        recovery_codes = verified.json()["recovery_codes"]
        assert len(recovery_codes) == 10

        # Pre-enrollment password-only session is revoked immediately.
        assert c_old_pw_session.get("/api/v1/auth/me").status_code == 401

    # Already-enrolled MFA cannot be silently overwritten via /auth/mfa/setup.
    assert client.post("/api/v1/auth/mfa/setup").status_code == 409

    # Owner cannot disable MFA (required for owner/admin).
    assert (
        client.post(
            "/api/v1/auth/mfa/disable",
            json={"password": client.creds[1], "code": generate_totp(secret, now + 30)},
        ).status_code
        == 403
    )

    # Login now requires MFA challenge.
    email, pw = client.creds
    with TestClient(app) as c2:
        step1 = c2.post("/api/v1/auth/login", json={"email": email, "password": pw})
        assert step1.status_code == 401
        assert step1.headers.get("X-MFA-Required") == "true"
        mfa_token = step1.json()["error"]["details"]["mfa_token"]

        # Replaying the exact same TOTP code used during verify is rejected.
        replay = c2.post("/api/v1/auth/mfa/challenge", json={"mfa_token": mfa_token, "totp_code": code})
        assert replay.status_code == 401

        # Recovery code works once, then cannot be reused.
        ok = c2.post("/api/v1/auth/mfa/challenge", json={"mfa_token": mfa_token, "recovery_code": recovery_codes[0]})
        assert ok.status_code == 200 and ok.json()["mfa_enabled"] is True

        # Using the same recovery code again fails.
        step1b = c2.post("/api/v1/auth/login", json={"email": email, "password": pw})
        mfa_token2 = step1b.json()["error"]["details"]["mfa_token"]
        reused = c2.post(
            "/api/v1/auth/mfa/challenge",
            json={"mfa_token": mfa_token2, "recovery_code": recovery_codes[0]},
        )
        assert reused.status_code == 401

    # 2. Enforce MFA for admin/owner when enforce_mfa_for_admins=True.
    admin_em, admin_pw = user_factory(role="admin", org_id=client.org_id, name="Unenrolled Admin")
    monkeypatch.setattr(settings, "enforce_mfa_for_admins", True)
    with TestClient(app) as c_admin:
        assert c_admin.post("/api/v1/auth/login", json={"email": admin_em, "password": admin_pw}).status_code == 200
        # Blocked from business routes until MFA is enabled.
        assert c_admin.get("/api/v1/properties").status_code == 403
        # Allowed on /auth/me and MFA enrollment routes.
        assert c_admin.get("/api/v1/auth/me").status_code == 200
        s2 = c_admin.post("/api/v1/auth/mfa/setup").json()
        assert c_admin.post("/api/v1/auth/mfa/verify", json={"code": generate_totp(s2["secret"])}).status_code == 200
        # Now business routes succeed.
        assert c_admin.get("/api/v1/properties").status_code == 200

    # 3. Non-admin (preparer) can enroll and later disable MFA.
    prep_em, prep_pw = user_factory(role="preparer", org_id=client.org_id, name="MFA Prep")
    with TestClient(app) as c_prep:
        assert c_prep.post("/api/v1/auth/login", json={"email": prep_em, "password": prep_pw}).status_code == 200
        # Preparer is NOT blocked by admin MFA enforcement.
        assert c_prep.get("/api/v1/properties").status_code == 200
        s3 = c_prep.post("/api/v1/auth/mfa/setup").json()
        prep_verify = c_prep.post("/api/v1/auth/mfa/verify", json={"code": generate_totp(s3["secret"])})
        assert prep_verify.status_code == 200
        prep_codes = prep_verify.json()["recovery_codes"]
        # Disable with recovery code.
        assert (
            c_prep.post("/api/v1/auth/mfa/disable", json={"password": prep_pw, "code": prep_codes[0]}).status_code
            == 204
        )


# ----------------------------------------------------------------------------
# Google OIDC sign-in linked by verified email
# ----------------------------------------------------------------------------


def test_google_oidc_links_by_verified_email_and_keeps_password_login(client, monkeypatch):
    # Unconfigured by default.
    assert client.get("/api/v1/auth/providers").json()["google"] is False
    assert client.get("/api/v1/auth/oidc/google/start").status_code == 404

    # Configure OIDC settings and mock the Google token exchange.
    monkeypatch.setattr(settings, "google_client_id", "test-client-id")
    monkeypatch.setattr(settings, "google_client_secret", "test-client-secret")
    monkeypatch.setattr(settings, "google_redirect_uri", "http://localhost:8000/api/v1/auth/oidc/google/callback")
    assert client.get("/api/v1/auth/providers").json()["google"] is True

    email, pw = client.creds

    # Verified email links to existing user and logs in.
    monkeypatch.setattr(
        oidc_svc,
        "exchange_and_verify_google_code",
        lambda code, expected_nonce: oidc_svc.GoogleIdentity(
            sub="google-sub-12345", email=email, email_verified=True, name="Owner"
        ),
    )
    with TestClient(app) as anon:
        start = anon.get("/api/v1/auth/oidc/google/start").json()
        assert "accounts.google.com" in start["auth_url"]
        cb = anon.get("/api/v1/auth/oidc/google/callback", params={"code": "ok-code", "state": start["state"]})
        assert cb.status_code == 200
        assert cb.json()["email"] == email
        assert anon.get("/api/v1/auth/me").status_code == 200

    # Password login still works after linking Google!
    with TestClient(app) as pw_client:
        assert pw_client.post("/api/v1/auth/login", json={"email": email, "password": pw}).status_code == 200

    # Unverified email is rejected.
    monkeypatch.setattr(
        oidc_svc,
        "exchange_and_verify_google_code",
        lambda code, expected_nonce: oidc_svc.GoogleIdentity(
            sub="google-sub-12345", email=email, email_verified=False, name="Owner"
        ),
    )
    with TestClient(app) as anon:
        start2 = anon.get("/api/v1/auth/oidc/google/start").json()
        assert (
            anon.get("/api/v1/auth/oidc/google/callback", params={"code": "x", "state": start2["state"]}).status_code
            == 403
        )

    # Unknown email is rejected (no auto-provisioning).
    monkeypatch.setattr(
        oidc_svc,
        "exchange_and_verify_google_code",
        lambda code, expected_nonce: oidc_svc.GoogleIdentity(
            sub="google-sub-999", email="stranger@test.local", email_verified=True, name="Stranger"
        ),
    )
    with TestClient(app) as anon:
        start3 = anon.get("/api/v1/auth/oidc/google/start").json()
        assert (
            anon.get("/api/v1/auth/oidc/google/callback", params={"code": "x", "state": start3["state"]}).status_code
            == 403
        )


# ----------------------------------------------------------------------------
# Sessions: list, revoke one, revoke all (session_version)
# ----------------------------------------------------------------------------


def test_session_list_revoke_one_and_revoke_all(client):
    email, pw = client.creds
    with TestClient(app) as c2, TestClient(app) as c3:
        assert c2.post("/api/v1/auth/login", json={"email": email, "password": pw}).status_code == 200
        assert c3.post("/api/v1/auth/login", json={"email": email, "password": pw}).status_code == 200

        sessions = client.get("/api/v1/auth/sessions").json()
        assert len(sessions) == 3
        current = [s for s in sessions if s["is_current"]]
        others = [s for s in sessions if not s["is_current"]]
        assert len(current) == 1 and len(others) == 2

        # Revoke one other session: only that session stops working.
        c2_id = next(s["id"] for s in c2.get("/api/v1/auth/sessions").json() if s["is_current"])
        assert client.delete(f"/api/v1/auth/sessions/{c2_id}").status_code == 204
        assert c2.get("/api/v1/auth/me").status_code == 401
        assert c3.get("/api/v1/auth/me").status_code == 200
        assert client.get("/api/v1/auth/me").status_code == 200

        # Revoke all bumps session_version and invalidates every session.
        assert client.post("/api/v1/auth/sessions/revoke-all").status_code == 204
        assert client.get("/api/v1/auth/me").status_code == 401
        assert c3.get("/api/v1/auth/me").status_code == 401


# ----------------------------------------------------------------------------
# Organization-scoped API keys: hashed, scoped, revocable, shown once
# ----------------------------------------------------------------------------


def test_api_keys_hashed_scoped_revocable_and_org_isolated(client, user_factory):
    # Create a read-only preparer key.
    created = client.post(
        "/api/v1/api-keys",
        json={"name": "ETL Reader", "role": "preparer", "scopes": ["read"], "expires_in_days": 30},
    )
    assert created.status_code == 201
    data = created.json()
    raw_key = data["key"]
    assert raw_key.startswith("veyra_")
    assert data["key_prefix"] == raw_key[:14]

    # Secret is hashed at rest and never returned again on list.
    with SessionLocal() as db:
        row = db.get(M.ApiKey, uuid.UUID(data["id"]))
        assert row is not None and row.key_hash != raw_key and len(row.key_hash) == 64
    listed = client.get("/api/v1/api-keys").json()
    assert all("key" not in item for item in listed)

    # Create a property in Org A and another in Org B.
    prop_a = client.post(
        "/api/v1/properties",
        json={"name": "Org A Prop", "property_type": "retail", "total_rsf": "10000"},
    ).json()
    other_em, other_pw = user_factory(role="owner", name="Org B Owner")
    with TestClient(app) as c_b:
        assert c_b.post("/api/v1/auth/login", json={"email": other_em, "password": other_pw}).status_code == 200
        prop_b = c_b.post(
            "/api/v1/properties",
            json={"name": "Org B Prop", "property_type": "retail", "total_rsf": "10000"},
        ).json()

    with TestClient(app) as api_client:
        # Works via X-API-Key and Authorization: Bearer.
        r_read = api_client.get("/api/v1/properties", headers={"X-API-Key": raw_key})
        assert r_read.status_code == 200
        assert [p["id"] for p in r_read.json()] == [prop_a["id"]]

        r_bearer = api_client.get("/api/v1/properties", headers={"Authorization": f"Bearer {raw_key}"})
        assert r_bearer.status_code == 200

        # Org isolation: cannot read Org B's property.
        assert api_client.get(f"/api/v1/properties/{prop_b['id']}", headers={"X-API-Key": raw_key}).status_code == 404

        # Scope enforcement: key has only ["read"], so POST /properties (needs "write") is 403.
        assert (
            api_client.post(
                "/api/v1/properties",
                json={"name": "Blocked", "property_type": "retail", "total_rsf": "1000"},
                headers={"X-API-Key": raw_key},
            ).status_code
            == 403
        )

        # Admin routes never accept API keys.
        assert api_client.get("/api/v1/api-keys", headers={"X-API-Key": raw_key}).status_code == 403

        # Revoking immediately invalidates the key.
        assert client.delete(f"/api/v1/api-keys/{data['id']}").status_code == 204
        assert api_client.get("/api/v1/properties", headers={"X-API-Key": raw_key}).status_code == 401
