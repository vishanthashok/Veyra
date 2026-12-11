"""Optional Google OIDC sign-in helper.

Links to existing Veyra users by verified email and google_sub. Password login remains enabled.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

from ..config import settings

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105
GOOGLE_TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"  # noqa: S105
GOOGLE_ISSUERS = frozenset({"https://accounts.google.com", "accounts.google.com"})


@dataclass(frozen=True)
class GoogleIdentity:
    sub: str
    email: str
    email_verified: bool
    name: str
    nonce: str | None = None


class OIDCError(Exception):
    pass


def build_google_auth_url(state: str, nonce: str) -> str:
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": settings.google_redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "prompt": "select_account",
    }
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


def exchange_and_verify_google_code(code: str, expected_nonce: str) -> GoogleIdentity:
    """Exchange an authorization code with Google and verify the resulting ID token claims."""
    try:
        with httpx.Client(timeout=10.0) as client:
            token_resp = client.post(
                GOOGLE_TOKEN_URL,
                data={
                    "code": code,
                    "client_id": settings.google_client_id,
                    "client_secret": settings.google_client_secret,
                    "redirect_uri": settings.google_redirect_uri,
                    "grant_type": "authorization_code",
                },
            )
            if token_resp.status_code != 200:
                raise OIDCError("Google token exchange failed.")
            id_token = token_resp.json().get("id_token")
            if not id_token:
                raise OIDCError("Google response did not include an ID token.")

            info_resp = client.get(GOOGLE_TOKENINFO_URL, params={"id_token": id_token})
            if info_resp.status_code != 200:
                raise OIDCError("Could not verify Google ID token.")
            claims = info_resp.json()
    except OIDCError:
        raise
    except Exception as exc:
        raise OIDCError("Google OIDC verification failed.") from exc

    return verify_google_claims(claims, expected_nonce=expected_nonce)


def verify_google_claims(claims: dict, expected_nonce: str) -> GoogleIdentity:
    """Validate required OIDC ID token claims."""
    if claims.get("aud") != settings.google_client_id:
        raise OIDCError("Google token audience mismatch.")
    if claims.get("iss") not in GOOGLE_ISSUERS:
        raise OIDCError("Google token issuer mismatch.")
    if expected_nonce and claims.get("nonce") != expected_nonce:
        raise OIDCError("Google token nonce mismatch.")
    email_verified = claims.get("email_verified") in (True, "true", "True")
    sub = str(claims.get("sub") or "").strip()
    email = str(claims.get("email") or "").strip().lower()
    if not sub or not email:
        raise OIDCError("Google token is missing subject or email.")
    return GoogleIdentity(
        sub=sub,
        email=email,
        email_verified=email_verified,
        name=str(claims.get("name") or email),
        nonce=claims.get("nonce"),
    )
