"""Complete RBAC permission matrix and four-eyes separation-of-duties tests (Stage 1).

This test suite:
1. Introspects every mutating route (POST/PUT/PATCH/DELETE) registered on the FastAPI app and
   asserts it is accounted for in the matrix — no new mutating endpoint can slip past RBAC.
2. Exercises every role (owner, admin, preparer, reviewer, viewer) against every mutating endpoint.
3. Verifies four-eyes separation of duties on lease rule approval, audit exception acceptance,
   and workflow approval gates.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from app.main import app

ROLES = ("owner", "admin", "preparer", "reviewer", "viewer")

# Routes that are intentionally unauthenticated or self-service (covered in test_stage1_identity.py).
PUBLIC_OR_SELF_SERVICE_MUTATIONS = {
    ("POST", "/api/v1/auth/login"),
    ("POST", "/api/v1/auth/logout"),
    ("POST", "/api/v1/auth/mfa/challenge"),
    ("POST", "/api/v1/auth/mfa/setup"),
    ("POST", "/api/v1/auth/mfa/verify"),
    ("POST", "/api/v1/auth/mfa/disable"),
    ("POST", "/api/v1/auth/mfa/recovery-codes/regenerate"),
    ("POST", "/api/v1/auth/password/change"),
    ("POST", "/api/v1/auth/password-reset/request"),
    ("POST", "/api/v1/auth/password-reset/confirm"),
    ("POST", "/api/v1/auth/invitations/accept"),
    ("DELETE", "/api/v1/auth/sessions"),
    ("DELETE", "/api/v1/auth/sessions/{sid}"),
    ("POST", "/api/v1/auth/sessions/revoke-all"),
}

# Expected allowed roles for every business & admin mutating route.
EXPECTED_MATRIX: dict[tuple[str, str], set[str]] = {
    # Core property / period / tenant / category setup (preparer+)
    ("POST", "/api/v1/properties"): {"owner", "admin", "preparer"},
    ("PUT", "/api/v1/properties/{pid}"): {"owner", "admin", "preparer"},
    ("POST", "/api/v1/properties/{pid}/periods"): {"owner", "admin", "preparer"},
    ("POST", "/api/v1/properties/{pid}/tenants"): {"owner", "admin", "preparer"},
    ("PUT", "/api/v1/tenants/{tid}"): {"owner", "admin", "preparer"},
    ("DELETE", "/api/v1/tenants/{tid}"): {"owner", "admin", "preparer"},
    ("POST", "/api/v1/properties/{pid}/categories"): {"owner", "admin", "preparer"},
    # Imports (preparer+)
    ("POST", "/api/v1/properties/{pid}/imports"): {"owner", "admin", "preparer"},
    ("POST", "/api/v1/imports/{bid}/validate"): {"owner", "admin", "preparer"},
    ("POST", "/api/v1/imports/{bid}/commit"): {"owner", "admin", "preparer"},
    ("POST", "/api/v1/imports/{bid}/commit-async"): {"owner", "admin", "preparer"},
    # Expense mappings & GL exclusions (reviewer+)
    ("POST", "/api/v1/gl-transactions/{tid}/exclude"): {"owner", "admin", "reviewer"},
    ("POST", "/api/v1/gl-transactions/{tid}/include"): {"owner", "admin", "reviewer"},
    ("PUT", "/api/v1/properties/{pid}/mappings/{gl_account}"): {"owner", "admin", "reviewer"},
    ("POST", "/api/v1/properties/{pid}/mappings/bulk"): {"owner", "admin", "reviewer"},
    # Lease rules: draft/edit (preparer+), approve/unapprove (reviewer+)
    ("POST", "/api/v1/properties/{pid}/lease-rules"): {"owner", "admin", "preparer"},
    ("PUT", "/api/v1/lease-rules/{rid}"): {"owner", "admin", "preparer"},
    ("POST", "/api/v1/lease-rules/{rid}/approve"): {"owner", "admin", "reviewer"},
    ("POST", "/api/v1/lease-rules/{rid}/unapprove"): {"owner", "admin", "reviewer"},
    # Audits & exceptions
    ("POST", "/api/v1/properties/{pid}/audit-runs"): {"owner", "admin", "preparer", "reviewer"},
    ("POST", "/api/v1/audit-runs/{rid}/verify"): {"owner", "admin", "preparer", "reviewer"},
    ("POST", "/api/v1/audit-runs/{rid}/reports/{kind}/jobs"): {"owner", "admin", "preparer", "reviewer", "viewer"},
    ("PUT", "/api/v1/exceptions/{eid}/assignee"): {"owner", "admin", "preparer", "reviewer"},
    # PATCH /exceptions/{eid} with status=accepted is reviewer-only (tested explicitly below)
    ("PATCH", "/api/v1/exceptions/{eid}"): {"owner", "admin", "reviewer"},
    # Workflows: edit/run/cancel/retry (preparer+), approve gate (reviewer+)
    ("POST", "/api/v1/workflows"): {"owner", "admin", "preparer"},
    ("PUT", "/api/v1/workflows/{wid}"): {"owner", "admin", "preparer"},
    ("POST", "/api/v1/workflows/validate"): {"owner", "admin", "preparer"},
    ("POST", "/api/v1/workflow-files"): {"owner", "admin", "preparer"},
    ("POST", "/api/v1/workflows/{wid}/runs"): {"owner", "admin", "preparer"},
    ("POST", "/api/v1/workflow-runs/{rid}/cancel"): {"owner", "admin", "preparer"},
    ("POST", "/api/v1/workflow-runs/{rid}/retry"): {"owner", "admin", "preparer"},
    ("POST", "/api/v1/workflow-approvals/{aid}"): {"owner", "admin", "reviewer"},
    # Background jobs & retention (Stage 2)
    ("POST", "/api/v1/jobs/{jid}/retry"): {"owner", "admin", "preparer"},
    ("PATCH", "/api/v1/organization/retention"): {"owner", "admin"},
    ("POST", "/api/v1/organization/retention/purge"): {"owner", "admin"},
    # User management & API keys (owner/admin only)
    ("POST", "/api/v1/users/invitations"): {"owner", "admin"},
    ("DELETE", "/api/v1/users/invitations/{iid}"): {"owner", "admin"},
    ("PATCH", "/api/v1/users/{uid}/role"): {"owner", "admin"},
    ("POST", "/api/v1/users/{uid}/deactivate"): {"owner", "admin"},
    ("POST", "/api/v1/users/{uid}/reactivate"): {"owner", "admin"},
    ("POST", "/api/v1/users/{uid}/unlock"): {"owner", "admin"},
    ("POST", "/api/v1/api-keys"): {"owner", "admin"},
    ("DELETE", "/api/v1/api-keys/{kid}"): {"owner", "admin"},
    ("POST", "/api/v1/api-keys/{kid}/revoke"): {"owner", "admin"},
}


def test_every_mutating_route_is_covered_by_matrix():
    """Fail if any mutating API route is added without being registered in EXPECTED_MATRIX."""
    discovered: set[tuple[str, str]] = set()
    for path, ops in app.openapi()["paths"].items():
        if not path.startswith("/api/v1/"):
            continue
        for method in ops:
            upper = method.upper()
            if upper in {"POST", "PUT", "PATCH", "DELETE"}:
                discovered.add((upper, path))

    accounted = set(EXPECTED_MATRIX.keys()) | PUBLIC_OR_SELF_SERVICE_MUTATIONS
    missing = discovered - accounted
    extra = accounted - discovered
    assert not missing, f"Mutating routes missing from permission matrix: {sorted(missing)}"
    assert not extra, f"Routes in matrix no longer exist on app: {sorted(extra)}"


@pytest.fixture
def role_clients(user_factory):
    """Create one organization with 5 users (one per role) plus a second preparer for four-eyes."""
    owner_email, owner_pw = user_factory(role="owner", name="Org Owner")
    clients: dict[str, TestClient] = {}
    c_owner = TestClient(app)
    r = c_owner.post("/api/v1/auth/login", json={"email": owner_email, "password": owner_pw})
    assert r.status_code == 200
    org_id = uuid.UUID(r.json()["org_id"])
    clients["owner"] = c_owner

    for role in ("admin", "preparer", "reviewer", "viewer"):
        em, pw = user_factory(role=role, org_id=org_id, name=f"Org {role.title()}")
        c = TestClient(app)
        resp = c.post("/api/v1/auth/login", json={"email": em, "password": pw})
        assert resp.status_code == 200
        clients[role] = c

    # Extra target user so admin/owner role-change/deactivate calls hit a non-owner user.
    target_em, target_pw = user_factory(role="viewer", org_id=org_id, name="Target User")
    c_target = TestClient(app)
    r_target = c_target.post("/api/v1/auth/login", json={"email": target_em, "password": target_pw})
    assert r_target.status_code == 200
    target_uid = r_target.json()["user_id"]
    c_target.close()

    try:
        yield clients, target_uid
    finally:
        for c in clients.values():
            c.close()


def _seed_org_fixtures(clients: dict[str, TestClient]):
    """Create minimal fixtures owned by the org using preparer/reviewer so every endpoint has real IDs."""
    prep = clients["preparer"]
    rev = clients["reviewer"]
    owner = clients["owner"]

    prop = prep.post(
        "/api/v1/properties",
        json={"name": "Matrix Prop", "property_type": "retail", "total_rsf": "10000"},
    ).json()
    pid = prop["id"]
    per = prep.post(
        f"/api/v1/properties/{pid}/periods",
        json={
            "label": "FY2026",
            "fiscal_year_start": "2026-01-01",
            "fiscal_year_end": "2026-12-31",
            "through_date": "2026-12-31",
        },
    ).json()
    prep.post(f"/api/v1/properties/{pid}/categories", json={"code": "LAND", "name": "Landscaping", "pool": "CAM"})
    tenant = prep.post(
        f"/api/v1/properties/{pid}/tenants",
        json={
            "name": "Alpha",
            "suite": "100",
            "rentable_area": "1000",
            "lease_start": "2026-01-01",
            "lease_end": "2026-12-31",
        },
    ).json()
    # Upload a GL CSV and commit it so we have a batch and a GL transaction.
    prev = prep.post(
        f"/api/v1/properties/{pid}/imports",
        data={"kind": "gl"},
        files={"file": ("gl.csv", b"Account,Date,Amount\n6100,2026-03-01,100.00\n", "text/csv")},
    ).json()
    bid = prev["batch"]["id"]
    prep.post(f"/api/v1/imports/{bid}/commit", json={"column_map": prev["suggested_map"]})
    txns = rev.get(f"/api/v1/properties/{pid}/gl-transactions").json()["items"]
    txn_id = txns[0]["id"]

    # Draft lease rule created by preparer (so reviewer/admin/owner can approve without four-eyes collision).
    rule = prep.post(
        f"/api/v1/properties/{pid}/lease-rules",
        json={"ref": "LR-M1", "pools": [{"pool": "CAM", "method": "pro_rata", "denominator_sqft": "10000"}]},
    ).json()

    # Audit run created by preparer (so reviewer/admin/owner can accept exceptions without four-eyes collision).
    run = prep.post(f"/api/v1/properties/{pid}/audit-runs", json={"period_id": per["id"]}).json()
    exc = prep.get(f"/api/v1/audit-runs/{run['id']}/exceptions").json()[0]

    # Workflow created & run by preparer with an approval gate.
    wf = prep.post(
        "/api/v1/workflows",
        json={"name": "Matrix WF", "template_key": "cam_preclose_readiness", "property_id": pid},
    ).json()
    wf_run_created = prep.post(f"/api/v1/workflows/{wf['id']}/runs", json={"inputs": {}}).json()
    wf_run = prep.get(f"/api/v1/workflow-runs/{wf_run_created['id']}").json()
    gate = next(s for s in wf_run["steps"] if s.get("approval"))
    approval_id = gate["approval"]["id"]

    # Pending invitation & API key created by owner.
    inv = owner.post(
        "/api/v1/users/invitations",
        json={"email": f"inv-{uuid.uuid4().hex[:6]}@test.local", "role": "viewer"},
    ).json()
    key = owner.post(
        "/api/v1/api-keys",
        json={"name": "Matrix Key", "role": "viewer", "scopes": ["read"]},
    ).json()

    return {
        "pid": pid,
        "period_id": per["id"],
        "tid": tenant["id"],
        "bid": bid,
        "txn_id": txn_id,
        "rid": rule["id"],
        "audit_run_id": run["id"],
        "eid": exc["id"],
        "wid": wf["id"],
        "wf_run_id": wf_run["id"],
        "aid": approval_id,
        "iid": inv["id"],
        "kid": key["id"],
    }


def _call_route(c: TestClient, method: str, path: str, fx: dict[str, str], target_uid: str):
    """Issue a representative request to (method, path) with valid-shaped payloads."""
    p = path
    if p == "/api/v1/properties":
        return c.post(p, json={"name": f"P-{uuid.uuid4().hex[:6]}", "property_type": "retail", "total_rsf": "5000"})
    if p == "/api/v1/properties/{pid}":
        return c.put(
            f"/api/v1/properties/{fx['pid']}",
            json={"name": "Matrix Prop", "property_type": "retail", "total_rsf": "10000"},
        )
    if p == "/api/v1/properties/{pid}/periods":
        return c.post(
            f"/api/v1/properties/{fx['pid']}/periods",
            json={
                "label": f"FY-{uuid.uuid4().hex[:4]}",
                "fiscal_year_start": "2027-01-01",
                "fiscal_year_end": "2027-12-31",
                "through_date": "2027-12-31",
            },
        )
    if p == "/api/v1/properties/{pid}/tenants":
        return c.post(
            f"/api/v1/properties/{fx['pid']}/tenants",
            json={
                "name": f"T-{uuid.uuid4().hex[:4]}",
                "suite": uuid.uuid4().hex[:4],
                "rentable_area": "500",
                "lease_start": "2026-01-01",
                "lease_end": "2026-12-31",
            },
        )
    if p == "/api/v1/tenants/{tid}":
        if method == "PUT":
            return c.put(
                f"/api/v1/tenants/{fx['tid']}",
                json={
                    "name": "Alpha",
                    "suite": "100",
                    "rentable_area": "1000",
                    "lease_start": "2026-01-01",
                    "lease_end": "2026-12-31",
                },
            )
        # Use a dummy UUID for DELETE so the fixture tenant stays intact; RBAC runs before 404.
        return c.delete(f"/api/v1/tenants/{uuid.uuid4()}")
    if p == "/api/v1/properties/{pid}/categories":
        return c.post(
            f"/api/v1/properties/{fx['pid']}/categories",
            json={"code": f"C{uuid.uuid4().hex[:4]}", "name": "Cat", "pool": "CAM"},
        )
    if p == "/api/v1/properties/{pid}/imports":
        return c.post(
            f"/api/v1/properties/{fx['pid']}/imports",
            data={"kind": "gl"},
            files={"file": ("m.csv", b"Account,Date,Amount\n6100,2026-03-02,10.00\n", "text/csv")},
        )
    if p == "/api/v1/imports/{bid}/validate":
        return c.post(f"/api/v1/imports/{fx['bid']}/validate", json={"column_map": {}})
    if p == "/api/v1/imports/{bid}/commit":
        return c.post(f"/api/v1/imports/{fx['bid']}/commit", json={"column_map": {}})
    if p == "/api/v1/imports/{bid}/commit-async":
        return c.post(f"/api/v1/imports/{fx['bid']}/commit-async", json={"column_map": {}})
    if p == "/api/v1/audit-runs/{rid}/reports/{kind}/jobs":
        return c.post(f"/api/v1/audit-runs/{fx['audit_run_id']}/reports/readiness/jobs")
    if p == "/api/v1/jobs/{jid}/retry":
        return c.post(f"/api/v1/jobs/{uuid.uuid4()}/retry")
    if p == "/api/v1/organization/retention":
        return c.patch("/api/v1/organization/retention", json={"retention_days": 365})
    if p == "/api/v1/organization/retention/purge":
        return c.post("/api/v1/organization/retention/purge")
    if p == "/api/v1/gl-transactions/{tid}/exclude":
        return c.post(f"/api/v1/gl-transactions/{fx['txn_id']}/exclude", json={"note": "review"})
    if p == "/api/v1/gl-transactions/{tid}/include":
        return c.post(f"/api/v1/gl-transactions/{fx['txn_id']}/include", json={"note": "review"})
    if p == "/api/v1/properties/{pid}/mappings/{gl_account}":
        return c.put(
            f"/api/v1/properties/{fx['pid']}/mappings/6100",
            json={"status": "recoverable", "category_code": "LAND", "explanation": "lease 6.1"},
        )
    if p == "/api/v1/properties/{pid}/mappings/bulk":
        return c.post(
            f"/api/v1/properties/{fx['pid']}/mappings/bulk",
            json={"gl_accounts": ["6100"], "status": "recoverable", "category_code": "LAND", "explanation": "bulk"},
        )
    if p == "/api/v1/properties/{pid}/lease-rules":
        return c.post(
            f"/api/v1/properties/{fx['pid']}/lease-rules",
            json={
                "ref": f"LR-{uuid.uuid4().hex[:6]}",
                "pools": [{"pool": "CAM", "method": "pro_rata", "denominator_sqft": "10000"}],
            },
        )
    if p == "/api/v1/lease-rules/{rid}":
        return c.put(
            f"/api/v1/lease-rules/{fx['rid']}",
            json={"ref": "LR-M1", "pools": [{"pool": "CAM", "method": "pro_rata", "denominator_sqft": "10000"}]},
        )
    if p == "/api/v1/lease-rules/{rid}/approve":
        return c.post(f"/api/v1/lease-rules/{fx['rid']}/approve", json={"note": "approved"})
    if p == "/api/v1/lease-rules/{rid}/unapprove":
        return c.post(f"/api/v1/lease-rules/{fx['rid']}/unapprove", json={"note": "reopen"})
    if p == "/api/v1/properties/{pid}/audit-runs":
        return c.post(f"/api/v1/properties/{fx['pid']}/audit-runs", json={"period_id": fx["period_id"]})
    if p == "/api/v1/audit-runs/{rid}/verify":
        return c.post(f"/api/v1/audit-runs/{fx['audit_run_id']}/verify")
    if p == "/api/v1/exceptions/{eid}/assignee":
        return c.put(f"/api/v1/exceptions/{fx['eid']}/assignee", json={"user_id": None})
    if p == "/api/v1/exceptions/{eid}":
        return c.patch(f"/api/v1/exceptions/{fx['eid']}", json={"status": "accepted", "note": "reviewed"})
    if p == "/api/v1/workflows":
        return c.post("/api/v1/workflows", json={"name": f"WF-{uuid.uuid4().hex[:6]}"})
    if p == "/api/v1/workflows/{wid}":
        return c.put(f"/api/v1/workflows/{fx['wid']}", json={"description": "updated"})
    if p == "/api/v1/workflows/validate":
        return c.post("/api/v1/workflows/validate", json={"nodes": [], "edges": []})
    if p == "/api/v1/workflow-files":
        return c.post("/api/v1/workflow-files", files={"file": ("w.csv", b"a,b\n1,2\n", "text/csv")})
    if p == "/api/v1/workflows/{wid}/runs":
        return c.post(f"/api/v1/workflows/{fx['wid']}/runs", json={"inputs": {}})
    if p == "/api/v1/workflow-runs/{rid}/cancel":
        return c.post(f"/api/v1/workflow-runs/{uuid.uuid4()}/cancel")
    if p == "/api/v1/workflow-runs/{rid}/retry":
        return c.post(f"/api/v1/workflow-runs/{uuid.uuid4()}/retry")
    if p == "/api/v1/workflow-approvals/{aid}":
        return c.post(f"/api/v1/workflow-approvals/{uuid.uuid4()}", json={"decision": "approve", "note": "checked"})
    if p == "/api/v1/users/invitations":
        return c.post(
            "/api/v1/users/invitations",
            json={"email": f"m-{uuid.uuid4().hex[:6]}@test.local", "role": "viewer"},
        )
    if p == "/api/v1/users/invitations/{iid}":
        return c.delete(f"/api/v1/users/invitations/{uuid.uuid4()}")
    if p == "/api/v1/users/{uid}/role":
        return c.patch(f"/api/v1/users/{target_uid}/role", json={"role": "viewer"})
    if p == "/api/v1/users/{uid}/deactivate":
        return c.post(f"/api/v1/users/{target_uid}/deactivate")
    if p == "/api/v1/users/{uid}/reactivate":
        return c.post(f"/api/v1/users/{target_uid}/reactivate")
    if p == "/api/v1/users/{uid}/unlock":
        return c.post(f"/api/v1/users/{target_uid}/unlock")
    if p == "/api/v1/api-keys":
        return c.post(
            "/api/v1/api-keys", json={"name": f"K-{uuid.uuid4().hex[:4]}", "role": "viewer", "scopes": ["read"]}
        )
    if p == "/api/v1/api-keys/{kid}":
        return c.delete(f"/api/v1/api-keys/{uuid.uuid4()}")
    if p == "/api/v1/api-keys/{kid}/revoke":
        return c.post(f"/api/v1/api-keys/{uuid.uuid4()}/revoke")
    raise AssertionError(f"Unhandled route in _call_route: {method} {path}")


def test_permission_matrix_every_role_every_mutating_endpoint(role_clients):
    """Run all 5 roles against every mutating endpoint in EXPECTED_MATRIX."""
    clients, target_uid = role_clients
    fx = _seed_org_fixtures(clients)

    failures: list[str] = []
    for (method, path), allowed_roles in sorted(EXPECTED_MATRIX.items()):
        for role in ROLES:
            resp = _call_route(clients[role], method, path, fx, target_uid)
            if role in allowed_roles:
                if resp.status_code in (401, 403):
                    failures.append(f"ALLOWED role={role} got {resp.status_code} on {method} {path}: {resp.text}")
            else:
                if resp.status_code != 403:
                    failures.append(f"DENIED role={role} got {resp.status_code} (expected 403) on {method} {path}")
    assert not failures, "\n".join(failures)


def test_viewer_can_read_but_never_mutate(role_clients):
    clients, _ = role_clients
    fx = _seed_org_fixtures(clients)
    viewer = clients["viewer"]
    assert viewer.get("/api/v1/properties").status_code == 200
    assert viewer.get(f"/api/v1/properties/{fx['pid']}/lease-rules").status_code == 200
    assert viewer.get(f"/api/v1/audit-runs/{fx['audit_run_id']}").status_code == 200
    assert viewer.get("/api/v1/workflows").status_code == 200
    assert viewer.get("/api/v1/users").status_code == 200
    # Cannot even set exception to in_review.
    assert (
        viewer.patch(f"/api/v1/exceptions/{fx['eid']}", json={"status": "in_review", "note": "look"}).status_code == 403
    )


def test_four_eyes_separation_on_all_three_approval_surfaces(role_clients):
    """Same person cannot both prepare and approve lease rules, audit exceptions, or workflow gates."""
    clients, _ = role_clients
    owner = clients["owner"]
    admin = clients["admin"]
    reviewer = clients["reviewer"]
    preparer = clients["preparer"]

    prop = owner.post(
        "/api/v1/properties",
        json={"name": "Four Eyes Prop", "property_type": "retail", "total_rsf": "10000"},
    ).json()
    pid = prop["id"]
    per = owner.post(
        f"/api/v1/properties/{pid}/periods",
        json={
            "label": "FY2026",
            "fiscal_year_start": "2026-01-01",
            "fiscal_year_end": "2026-12-31",
            "through_date": "2026-12-31",
        },
    ).json()
    owner.post(
        f"/api/v1/properties/{pid}/tenants",
        json={
            "name": "NoRule Tenant",
            "suite": "100",
            "rentable_area": "1000",
            "lease_start": "2026-01-01",
            "lease_end": "2026-12-31",
        },
    )

    # 1. Lease rule drafted by owner -> owner cannot self-approve; reviewer API key cannot bypass; human reviewer can.
    rule = owner.post(
        f"/api/v1/properties/{pid}/lease-rules",
        json={"ref": "LR-4E", "pools": [{"pool": "CAM", "method": "pro_rata", "denominator_sqft": "10000"}]},
    ).json()
    assert owner.post(f"/api/v1/lease-rules/{rule['id']}/approve", json={"note": "self"}).status_code == 403
    assert preparer.post(f"/api/v1/lease-rules/{rule['id']}/approve", json={"note": "prep"}).status_code == 403
    rev_key = owner.post(
        "/api/v1/api-keys", json={"name": "Bypass Attempt", "role": "reviewer", "scopes": ["reviews"]}
    ).json()["key"]
    with TestClient(app) as api_c:
        assert (
            api_c.post(
                f"/api/v1/lease-rules/{rule['id']}/approve",
                json={"note": "api key"},
                headers={"X-API-Key": rev_key},
            ).status_code
            == 403
        )
    assert reviewer.post(f"/api/v1/lease-rules/{rule['id']}/approve", json={"note": "independent"}).status_code == 200

    # If unapproved and updated by admin, admin cannot self-approve, while owner now can.
    assert reviewer.post(f"/api/v1/lease-rules/{rule['id']}/unapprove", json={"note": "edit"}).status_code == 200
    assert (
        admin.put(
            f"/api/v1/lease-rules/{rule['id']}",
            json={"ref": "LR-4E", "pools": [{"pool": "CAM", "method": "pro_rata", "denominator_sqft": "12000"}]},
        ).status_code
        == 200
    )
    assert admin.post(f"/api/v1/lease-rules/{rule['id']}/approve", json={"note": "self"}).status_code == 403
    assert owner.post(f"/api/v1/lease-rules/{rule['id']}/approve", json={"note": "second eyes"}).status_code == 200

    # 2. Audit exception accepted -> same person who ran audit cannot accept it; another reviewer can.
    run = owner.post(f"/api/v1/properties/{pid}/audit-runs", json={"period_id": per["id"]}).json()
    exc = owner.get(f"/api/v1/audit-runs/{run['id']}/exceptions").json()[0]
    assert (
        owner.patch(f"/api/v1/exceptions/{exc['id']}", json={"status": "accepted", "note": "self"}).status_code == 403
    )
    assert (
        preparer.patch(f"/api/v1/exceptions/{exc['id']}", json={"status": "accepted", "note": "prep"}).status_code
        == 403
    )
    assert (
        reviewer.patch(
            f"/api/v1/exceptions/{exc['id']}", json={"status": "accepted", "note": "independent"}
        ).status_code
        == 200
    )

    # 3. Workflow approval gate -> same person who triggered run cannot approve; another reviewer can.
    wf = owner.post(
        "/api/v1/workflows",
        json={"name": "Four Eyes WF", "template_key": "cam_preclose_readiness", "property_id": pid},
    ).json()
    wf_run_created = owner.post(f"/api/v1/workflows/{wf['id']}/runs", json={"inputs": {}}).json()
    wf_run = owner.get(f"/api/v1/workflow-runs/{wf_run_created['id']}").json()
    aid = next(s["approval"]["id"] for s in wf_run["steps"] if s.get("approval"))
    assert (
        owner.post(f"/api/v1/workflow-approvals/{aid}", json={"decision": "approve", "note": "self"}).status_code == 403
    )
    assert (
        preparer.post(f"/api/v1/workflow-approvals/{aid}", json={"decision": "approve", "note": "prep"}).status_code
        == 403
    )
    assert (
        reviewer.post(
            f"/api/v1/workflow-approvals/{aid}", json={"decision": "approve", "note": "independent review"}
        ).status_code
        == 200
    )
