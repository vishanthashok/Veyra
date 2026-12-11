"""Load the synthetic Mesquite Crossing dataset through the real API.

Usage (from backend/):
    uv run python -m app.demo_seed            # seed and run an audit
    uv run python -m app.demo_seed --release  # deploy hook: sync the demo password, seed once
    uv run python -m app.demo_seed --reports  # also write the Excel reports to demo/output/

ALL DATA IS SYNTHETIC.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from sqlalchemy import select

from .auth import hash_password
from .db import SessionLocal
from .models import Organization, Property, User

REPO = Path(__file__).resolve().parents[2]
DATA = REPO / "demo" / "data"
DEMO_EMAIL = "demo@veyra.local"
DEMO_PREPARER_EMAIL = "preparer@veyra.local"
DEMO_REVIEWER_EMAIL = "reviewer@veyra.local"
DEMO_PASSWORD = os.environ.get("VEYRA_DEMO_PASSWORD", "veyra-demo-2026")
PROPERTY_NAME = "Mesquite Crossing (Synthetic)"


def ensure_demo_user(
    email=DEMO_EMAIL,
    password=DEMO_PASSWORD,
    org_name="Demo Org (Synthetic)",
    role="owner",
    org_id=None,
    name="Demo Reviewer",
):
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == email))
        if user is None:
            if org_id is None:
                org = Organization(name=org_name)
                db.add(org)
                db.flush()
                org_id = org.id
            user = User(
                organization_id=org_id,
                email=email,
                name=name,
                password_hash=hash_password(password),
                role=role,
            )
            db.add(user)
            db.commit()
        return user.id, user.organization_id


def ensure_org_preparer(owner_email: str, password: str) -> str:
    """Ensure a second user (preparer) exists in owner_email's org so four-eyes approval holds."""
    with SessionLocal() as db:
        owner = db.scalar(select(User).where(User.email == owner_email))
        if owner is None:
            raise RuntimeError(f"Owner {owner_email} not found")
        prep_email = (
            DEMO_PREPARER_EMAIL if owner_email == DEMO_EMAIL else f"preparer+{owner.organization_id.hex[:8]}@test.local"
        )
        prep = db.scalar(select(User).where(User.email == prep_email))
        if prep is None:
            prep = User(
                organization_id=owner.organization_id,
                email=prep_email,
                name="Demo Preparer",
                password_hash=hash_password(password),
                role="preparer",
            )
            db.add(prep)
            db.commit()
        return prep_email


def ensure_org_reviewer(owner_email: str, password: str) -> str:
    """Ensure a reviewer user exists in owner_email's org (works even when admin MFA is enforced)."""
    with SessionLocal() as db:
        owner = db.scalar(select(User).where(User.email == owner_email))
        if owner is None:
            raise RuntimeError(f"Owner {owner_email} not found")
        rev_email = (
            DEMO_REVIEWER_EMAIL if owner_email == DEMO_EMAIL else f"reviewer+{owner.organization_id.hex[:8]}@test.local"
        )
        rev = db.scalar(select(User).where(User.email == rev_email))
        if rev is None:
            rev = User(
                organization_id=owner.organization_id,
                email=rev_email,
                name="Demo Reviewer",
                password_hash=hash_password(password),
                role="reviewer",
            )
            db.add(rev)
            db.commit()
        return rev_email


def sync_demo_password(email=DEMO_EMAIL, password=DEMO_PASSWORD) -> None:
    """Make the stored demo password match VEYRA_DEMO_PASSWORD, so changing the config var works."""
    with SessionLocal() as db:
        for target_email in (email, DEMO_PREPARER_EMAIL, DEMO_REVIEWER_EMAIL):
            user = db.scalar(select(User).where(User.email == target_email))
            if user is not None:
                user.password_hash = hash_password(password)
        db.commit()


def demo_property_exists(email=DEMO_EMAIL) -> bool:
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == email))
        if user is None:
            return False
        return (
            db.scalar(
                select(Property.id).where(
                    Property.organization_id == user.organization_id, Property.name == PROPERTY_NAME
                )
            )
            is not None
        )


def _ok(resp, code=(200, 201)):
    if resp.status_code not in ((code,) if isinstance(code, int) else code):
        raise RuntimeError(f"{resp.request.method} {resp.request.url} -> {resp.status_code}: {resp.text}")
    return resp.json() if resp.content else None


def _upload(client, pid, kind, path: Path):
    ctype = "text/csv" if path.suffix == ".csv" else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    with open(path, "rb") as f:
        prev = _ok(
            client.post(f"/api/v1/properties/{pid}/imports", data={"kind": kind}, files={"file": (path.name, f, ctype)})
        )
    return _ok(client.post(f"/api/v1/imports/{prev['batch']['id']}/commit", json={"column_map": prev["suggested_map"]}))


def seed(client, data_dir: Path = DATA, email=DEMO_EMAIL, password=DEMO_PASSWORD) -> dict:
    sys.path.insert(0, str(REPO / "demo"))
    import generate

    prep_email = ensure_org_preparer(email, password)
    _ok(client.post("/api/v1/auth/login", json={"email": prep_email, "password": password}))
    prop = _ok(
        client.post(
            "/api/v1/properties",
            json={
                "name": PROPERTY_NAME,
                "property_type": "retail",
                "address": "100 Synthetic Rd, San Antonio, TX (fictional)",
                "total_rsf": "60000",
                "fiscal_year_end_month": 12,
                "reconciliation_status": "data_collection",
            },
        )
    )
    pid = prop["id"]
    period = _ok(
        client.post(
            f"/api/v1/properties/{pid}/periods",
            json={
                "label": "FY2026 YTD Sep",
                "fiscal_year_start": "2026-01-01",
                "fiscal_year_end": "2026-12-31",
                "through_date": "2026-09-30",
            },
        )
    )
    for code, name, pool, ctrl, var in generate.CATEGORIES:
        _ok(
            client.post(
                f"/api/v1/properties/{pid}/categories",
                json={"code": code, "name": name, "pool": pool, "controllable": ctrl, "variable": var},
            )
        )
    for name, suite, area, start, end in generate.TENANTS:
        _ok(
            client.post(
                f"/api/v1/properties/{pid}/tenants",
                json={
                    "name": name,
                    "suite": suite,
                    "rentable_area": area or None,
                    "lease_start": start,
                    "lease_end": end,
                },
            )
        )

    gl = _upload(client, pid, "gl", data_dir / "mesquite_crossing_gl_2026_synthetic.xlsx")
    bills = _upload(client, pid, "billings", data_dir / "mesquite_crossing_billings_2026_synthetic.csv")
    rules = _upload(client, pid, "lease_rules", data_dir / "mesquite_crossing_lease_rules_synthetic.csv")

    # Switch to the reviewer account to review mappings, approve rules (four-eyes), and run audit.
    rev_email = ensure_org_reviewer(email, password)
    _ok(client.post("/api/v1/auth/login", json={"email": rev_email, "password": password}))
    for acct, _name, cat, status, why in generate.MAPPINGS:
        _ok(
            client.put(
                f"/api/v1/properties/{pid}/mappings/{acct}",
                json={
                    "category_code": cat,
                    "status": status,
                    "explanation": why,
                    "source_ref": "Synthetic chart of accounts review",
                },
            )
        )
    for r in _ok(client.get(f"/api/v1/properties/{pid}/lease-rules")):
        _ok(
            client.post(
                f"/api/v1/lease-rules/{r['id']}/approve",
                json={"note": "Synthetic demo approval. Terms checked against synthetic abstract."},
            )
        )

    run = _ok(client.post(f"/api/v1/properties/{pid}/audit-runs", json={"period_id": period["id"]}))
    # Restore owner session for callers (e.g. tests and --reports).
    _ok(client.post("/api/v1/auth/login", json={"email": email, "password": password}))
    return {
        "property_id": pid,
        "period_id": period["id"],
        "run": run,
        "imports": {"gl": gl, "billings": bills, "lease_rules": rules},
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reports", action="store_true")
    ap.add_argument(
        "--release",
        action="store_true",
        help="Deploy hook. Does nothing unless VEYRA_DEMO_PASSWORD is set; then syncs the demo "
        "password and seeds the demo property only if it is missing.",
    )
    args = ap.parse_args()
    if args.release:
        if not os.environ.get("VEYRA_DEMO_PASSWORD"):
            print("VEYRA_DEMO_PASSWORD not set; skipping demo account.")
            return
        ensure_demo_user()
        ensure_org_preparer(DEMO_EMAIL, DEMO_PASSWORD)
        sync_demo_password()
        if demo_property_exists():
            print(f"Demo account ready: {DEMO_EMAIL}. Demo property already present.")
            return
    else:
        ensure_demo_user()
        ensure_org_preparer(DEMO_EMAIL, DEMO_PASSWORD)

    # Imported after the account exists, so a missing optional package cannot block sign-in.
    from fastapi.testclient import TestClient

    from .main import app

    # https so the client returns Secure session cookies when VEYRA_COOKIE_SECURE is on.
    with TestClient(app, base_url="https://testserver") as client:
        out = seed(client)
        s = out["run"]["summary"]
        print(f"Seeded {PROPERTY_NAME}. Audit run {out['run']['id']}")
        print(
            f"  calculated: {s['tenants_calculated']}  unresolved: {s['tenants_unresolved']}  "
            f"exceptions: {s['exception_counts']}"
        )
        if args.reports:
            dest = REPO / "demo" / "output"
            dest.mkdir(exist_ok=True)
            for kind in ["classification", "allocation", "missing-information", "exceptions", "readiness", "package"]:
                r = client.get(f"/api/v1/audit-runs/{out['run']['id']}/reports/{kind}.xlsx")
                (dest / f"mesquite_crossing_{kind}_PROVISIONAL.xlsx").write_bytes(r.content)
            print(f"  reports written to {dest}")
        print(
            f"Sign in as {DEMO_EMAIL} with VEYRA_DEMO_PASSWORD"
            if args.release
            else f"Sign in as {DEMO_EMAIL} / {DEMO_PASSWORD}"
        )


if __name__ == "__main__":
    main()
