"""Stage 2 tests: Postgres SKIP LOCKED job queue, worker leases/sweeper/backoff/dead-letter,
content-addressed object storage + signed URLs + S3 SigV4, batch blob migration, retention purge,
and org isolation.
"""

from __future__ import annotations

import threading
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import models as M
from app.db import SessionLocal
from app.services import jobs as job_svc
from app.services import storage
from app.storage_migrate import migrate_legacy_blobs
from app.worker import run_worker


@pytest.fixture(autouse=True)
def isolated_local_store(tmp_path):
    """Give every Stage 2 test a clean LocalObjectStore directory."""
    prev = storage.get_store()
    storage.set_store(storage.LocalObjectStore(tmp_path / "objects"))
    try:
        yield storage.get_store()
    finally:
        storage.set_store(prev)


def _client_org_and_user(client: TestClient) -> tuple[uuid.UUID, uuid.UUID]:
    me = client.get("/api/v1/auth/me").json()
    return uuid.UUID(me["org_id"]), uuid.UUID(me["user_id"])


# --- Job Queue: Idempotency, SKIP LOCKED concurrency, Leases, Heartbeat, Sweeper, Backoff, Dead-letter ---


def test_enqueue_idempotency(client: TestClient):
    org_id, user_id = _client_org_and_user(client)
    with SessionLocal() as db:
        j1, c1 = job_svc.enqueue_job(
            db,
            org_id=org_id,
            job_type="retention_purge",
            payload={"organization_id": str(org_id)},
            idempotency_key="idem-test-1",
            created_by=user_id,
        )
        db.commit()
        j2, c2 = job_svc.enqueue_job(
            db,
            org_id=org_id,
            job_type="retention_purge",
            payload={"organization_id": str(org_id)},
            idempotency_key="idem-test-1",
            created_by=user_id,
        )
        db.commit()
        assert c1 is True
        assert c2 is False
        assert j1.id == j2.id


def test_two_workers_skip_locked_no_duplicate_claims(client: TestClient):
    org_id, user_id = _client_org_and_user(client)
    job_ids: list[uuid.UUID] = []
    with SessionLocal() as db:
        for i in range(6):
            j, _ = job_svc.enqueue_job(
                db,
                org_id=org_id,
                job_type="retention_purge",
                payload={"index": i},
                idempotency_key=f"concurrent-{i}",
                created_by=user_id,
            )
            job_ids.append(j.id)
        db.commit()

    barrier = threading.Barrier(2)
    claimed_by: dict[str, list[uuid.UUID]] = {"w1": [], "w2": []}

    def worker_loop(name: str):
        barrier.wait()
        while True:
            with SessionLocal() as db:
                j = job_svc.claim_next_job(db, worker_id=name)
                if j is None:
                    return
                claimed_by[name].append(j.id)
                job_svc.complete_job(db, j.id, name, result={"worker": name})

    t1 = threading.Thread(target=worker_loop, args=("w1",))
    t2 = threading.Thread(target=worker_loop, args=("w2",))
    t1.start()
    t2.start()
    t1.join(timeout=15)
    t2.join(timeout=15)

    all_claimed = claimed_by["w1"] + claimed_by["w2"]
    assert set(job_ids).issubset(set(all_claimed))
    # Zero duplicate claims across or within workers
    assert len(all_claimed) == len(set(all_claimed))
    assert set(claimed_by["w1"]).isdisjoint(set(claimed_by["w2"]))


def test_lease_heartbeat_sweeper_backoff_and_dead_letter(client: TestClient):
    org_id, user_id = _client_org_and_user(client)
    with SessionLocal() as db:
        j, _ = job_svc.enqueue_job(
            db,
            org_id=org_id,
            job_type="retention_purge",
            payload={},
            idempotency_key="lease-test-1",
            created_by=user_id,
            max_attempts=2,
        )
        db.commit()
        jid = j.id

    # Claim and renew lease via heartbeat
    with SessionLocal() as db:
        claimed = job_svc.claim_job_by_id(db, jid, worker_id="worker-a", lease_seconds=30)
        assert claimed is not None
        assert claimed.status == "running"
        assert claimed.attempts == 1
        first_exp = claimed.lease_expires_at
        assert first_exp is not None
        ok = job_svc.renew_lease(SessionLocal, jid, "worker-a", lease_seconds=300)
        assert ok is True
        db.refresh(claimed)
        assert claimed.lease_expires_at is not None and claimed.lease_expires_at > first_exp
        assert claimed.heartbeat_at is not None
        # Wrong worker cannot renew lease
        assert job_svc.renew_lease(SessionLocal, jid, "worker-wrong", lease_seconds=300) is False

    # Simulate worker crash: expire lease in the past -> sweeper requeues with backoff
    with SessionLocal() as db:
        j_row = db.get(M.BackgroundJob, jid)
        assert j_row is not None
        j_row.lease_expires_at = datetime.now(UTC) - timedelta(seconds=10)
        db.commit()

        swept = job_svc.sweep_expired_leases(db)
        assert swept == {"requeued": 1, "dead_lettered": 0}
        db.refresh(j_row)
        assert j_row.status == "queued"
        assert j_row.next_run_at > datetime.now(UTC)  # exponential backoff applied
        assert "lease expired" in (j_row.last_error or "").lower()

        # Make it immediately due again for attempt 2 (max_attempts=2)
        j_row.next_run_at = datetime.now(UTC) - timedelta(seconds=1)
        db.commit()

    # Claim attempt 2 and fail -> transitions to dead_letter
    with SessionLocal() as db:
        claimed2 = job_svc.claim_job_by_id(db, jid, worker_id="worker-b")
        assert claimed2 is not None
        assert claimed2.attempts == 2
        job_svc.fail_job(db, jid, "worker-b", "boom: synthetic failure")
        db.refresh(claimed2)
        assert claimed2.status == "dead_letter"
        assert claimed2.dead_lettered_at is not None
        assert "boom" in (claimed2.last_error or "")

    # Manual retry via API resets attempts and requeues (runs inline in test env)
    r = client.post(f"/api/v1/jobs/{jid}/retry")
    assert r.status_code == 200, r.text
    g = client.get(f"/api/v1/jobs/{jid}")
    assert g.status_code == 200
    assert g.json()["status"] == "completed"


def test_worker_once_processes_queued_job(client: TestClient):
    org_id, user_id = _client_org_and_user(client)
    with SessionLocal() as db:
        j, _ = job_svc.enqueue_job(
            db,
            org_id=org_id,
            job_type="retention_purge",
            payload={"organization_id": str(org_id)},
            idempotency_key="worker-once-1",
            created_by=user_id,
        )
        db.commit()
        jid = j.id

    processed = run_worker(once=True, worker_id="test-worker-once")
    assert processed >= 1

    with SessionLocal() as db:
        j_row = db.get(M.BackgroundJob, jid)
        assert j_row is not None
        assert j_row.status == "completed"


# --- Object Storage, SHA-256 Integrity, Signed URLs, S3 SigV4, Batch Migration ---


def test_local_object_store_integrity_and_signed_urls(client: TestClient):
    # Upload a workflow source file -> stored in object storage (DB content is NULL)
    csv_bytes = b"tenant,amount\nAcme,100.00\n"
    r = client.post(
        "/api/v1/workflow-files",
        files={"file": ("ledger.csv", csv_bytes, "text/csv")},
    )
    assert r.status_code == 201, r.text
    fid = uuid.UUID(r.json()["id"])

    with SessionLocal() as db:
        sf = db.get(M.SourceFile, fid)
        assert sf is not None
        assert sf.storage_key is not None
        assert sf.content is None
        assert sf.sha256 == storage.compute_sha256(csv_bytes)
        skey = sf.storage_key

    # Request a short-lived signed download URL and fetch it
    r_url = client.get(f"/api/v1/source-files/{fid}/download-url")
    assert r_url.status_code == 200, r_url.text
    body = r_url.json()
    assert body["url"].startswith("/api/v1/storage/download?token=")
    assert body["sha256"] == storage.compute_sha256(csv_bytes)

    r_dl = client.get(body["url"])
    assert r_dl.status_code == 200
    assert r_dl.content == csv_bytes
    assert r_dl.headers["X-Content-SHA256"] == body["sha256"]

    # Tampered token rejected with 401
    r_bad = client.get(body["url"] + "tampered")
    assert r_bad.status_code == 401

    # Expired token rejected with 401
    prev_ttl = storage.settings.signed_url_ttl_seconds
    storage.settings.signed_url_ttl_seconds = -1
    try:
        r_exp = client.get(body["url"])
        assert r_exp.status_code == 401
    finally:
        storage.settings.signed_url_ttl_seconds = prev_ttl

    # Tampered bytes on disk fail SHA-256 verification (500)
    store = storage.get_store()
    assert isinstance(store, storage.LocalObjectStore)
    disk_path = store._path(skey)
    disk_path.write_bytes(b"corrupted bytes")
    r_corrupt = client.get(body["url"])
    assert r_corrupt.status_code == 500


def test_s3_sigv4_presigned_url_format():
    s3 = storage.S3ObjectStore(
        bucket="veyra-private-prod",
        region="us-east-1",
        access_key_id="AKIAEXAMPLE123456",
        secret_access_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        endpoint_url="",
        force_path_style=False,
    )
    org_id = uuid.uuid4()
    digest = "a" * 64
    key = f"orgs/{org_id}/sha256/aa/aa/{digest}"
    url = s3.presign_get(
        org_id=org_id,
        key=key,
        filename="report.xlsx",
        content_type="application/octet-stream",
        expected_sha256=digest,
        ttl_seconds=120,
    )
    parsed = urlparse(url)
    assert parsed.scheme == "https"
    assert parsed.netloc == "veyra-private-prod.s3.us-east-1.amazonaws.com"
    qs = parse_qs(parsed.query)
    assert qs["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"]
    assert qs["X-Amz-Expires"] == ["120"]
    assert qs["X-Amz-SignedHeaders"] == ["host"]
    assert len(qs["X-Amz-Signature"][0]) == 64


def test_batch_migration_moves_legacy_db_blobs_and_verifies_sha256(client: TestClient):
    org_id, user_id = _client_org_and_user(client)
    legacy_bytes = b"legacy,csv\n1,2\n"
    legacy_sha = storage.compute_sha256(legacy_bytes)
    with SessionLocal() as db:
        sf = M.SourceFile(
            organization_id=org_id,
            filename="legacy.csv",
            content_type="text/csv",
            sha256=legacy_sha,
            size_bytes=len(legacy_bytes),
            storage_key=None,
            content=legacy_bytes,
            uploaded_by=user_id,
        )
        db.add(sf)
        db.commit()
        sf_id = sf.id

    with SessionLocal() as db:
        stats = migrate_legacy_blobs(db, batch_size=10, clear_db_bytes=True)
        assert stats["source_files"] >= 1

    with SessionLocal() as db:
        sf = db.get(M.SourceFile, sf_id)
        assert sf is not None
        assert sf.storage_key is not None
        assert sf.content is None
        assert storage.read_source_file(sf) == legacy_bytes


# --- Retention Policy & Purge (including shared-object refcount protection & audit log) ---


def test_retention_policy_purge_audit_and_shared_blob_protection(client: TestClient):
    # Set retention_days = 30 via API
    r_set = client.patch("/api/v1/organization/retention", json={"retention_days": 30})
    assert r_set.status_code == 200
    assert r_set.json() == {"retention_days": 30}

    r_get = client.get("/api/v1/organization/retention")
    assert r_get.status_code == 200
    assert r_get.json() == {"retention_days": 30}

    # Upload an old file (expired) and a recent file with DIFFERENT content, plus a shared-content pair
    org_id, user_id = _client_org_and_user(client)
    unique_old = b"unique old file content"
    shared_bytes = b"shared content between old and new"
    sha_old, key_old = storage.store_blob(org_id, unique_old, content_type="text/plain")
    sha_shared, key_shared = storage.store_blob(org_id, shared_bytes, content_type="text/plain")

    old_ts = datetime.now(UTC) - timedelta(days=60)
    new_ts = datetime.now(UTC) - timedelta(days=2)

    with SessionLocal() as db:
        sf_old_unique = M.SourceFile(
            organization_id=org_id,
            filename="old_unique.txt",
            content_type="text/plain",
            sha256=sha_old,
            size_bytes=len(unique_old),
            storage_key=key_old,
            content=None,
            uploaded_by=user_id,
            created_at=old_ts,
        )
        sf_old_shared = M.SourceFile(
            organization_id=org_id,
            filename="old_shared.txt",
            content_type="text/plain",
            sha256=sha_shared,
            size_bytes=len(shared_bytes),
            storage_key=key_shared,
            content=None,
            uploaded_by=user_id,
            created_at=old_ts,
        )
        sf_new_shared = M.SourceFile(
            organization_id=org_id,
            filename="new_shared.txt",
            content_type="text/plain",
            sha256=sha_shared,
            size_bytes=len(shared_bytes),
            storage_key=key_shared,
            content=None,
            uploaded_by=user_id,
            created_at=new_ts,
        )
        db.add_all([sf_old_unique, sf_old_shared, sf_new_shared])
        db.commit()
        old_unique_id = sf_old_unique.id
        old_shared_id = sf_old_shared.id
        new_shared_id = sf_new_shared.id

    # Trigger retention purge via API (executes inline in test env)
    r_purge = client.post("/api/v1/organization/retention/purge")
    assert r_purge.status_code == 202, r_purge.text

    store = storage.get_store()
    # Unique expired object was deleted from storage
    assert store.exists(key_old) is False
    # Shared object is STILL in storage because sf_new_shared still references it!
    assert store.exists(key_shared) is True

    # Purged rows have purged_at set and download-url returns 410 Gone
    assert client.get(f"/api/v1/source-files/{old_unique_id}/download-url").status_code == 410
    assert client.get(f"/api/v1/source-files/{old_shared_id}/download-url").status_code == 410
    # Non-expired shared file still downloads cleanly
    r_still = client.get(f"/api/v1/source-files/{new_shared_id}/download-url")
    assert r_still.status_code == 200
    assert client.get(r_still.json()["url"]).content == shared_bytes

    # Every purge is logged in AuditLog (one row per purged object)
    with SessionLocal() as db:
        logs = db.scalars(
            select(M.AuditLog).where(
                M.AuditLog.organization_id == org_id,
                M.AuditLog.action == "retention_purge",
            )
        ).all()
        assert len(logs) >= 2
        assert any(log.after.get("deleted_from_store") is True for log in logs)
        assert any(log.after.get("deleted_from_store") is False for log in logs)


# --- Async Import Commit & Async Report Generation ---


def test_async_import_commit_and_async_report_generation(client: TestClient):
    # Create property + period
    prop = client.post(
        "/api/v1/properties",
        json={"name": "Stage2 Plaza", "property_type": "retail", "total_rsf": "10000"},
    ).json()
    pid = prop["id"]

    # Upload GL CSV and commit via /commit-async
    csv_gl = b"Account,Date,Amount,Description\n6100,2026-02-01,250.00,Landscaping\n"
    up = client.post(
        f"/api/v1/properties/{pid}/imports",
        data={"kind": "gl"},
        files={"file": ("gl.csv", csv_gl, "text/csv")},
    )
    assert up.status_code == 201, up.text
    bid = up.json()["batch"]["id"]

    r_async = client.post(
        f"/api/v1/imports/{bid}/commit-async",
        json={
            "column_map": {
                "gl_account": "Account",
                "txn_date": "Date",
                "amount": "Amount",
                "description": "Description",
            }
        },
    )
    assert r_async.status_code == 202, r_async.text
    job_id = r_async.json()["job_id"]

    r_job = client.get(f"/api/v1/jobs/{job_id}")
    assert r_job.status_code == 200
    assert r_job.json()["status"] == "completed"
    assert r_job.json()["result"]["accepted_count"] == 1

    # Create period, run audit, and generate report asynchronously
    period = client.post(
        f"/api/v1/properties/{pid}/periods",
        json={
            "label": "2026",
            "fiscal_year_start": "2026-01-01",
            "fiscal_year_end": "2026-12-31",
            "through_date": "2026-12-31",
        },
    ).json()
    run = client.post(
        f"/api/v1/properties/{pid}/audit-runs",
        json={"period_id": period["id"], "variance_threshold": "100.00"},
    )
    assert run.status_code == 201, run.text
    rid = run.json()["id"]

    r_rep = client.post(f"/api/v1/audit-runs/{rid}/reports/readiness/jobs")
    assert r_rep.status_code == 202, r_rep.text
    rep_job = client.get(f"/api/v1/jobs/{r_rep.json()['job_id']}").json()
    assert rep_job["status"] == "completed"
    assert rep_job["download_url"].startswith("/api/v1/storage/download?token=")
    dl = client.get(rep_job["download_url"])
    assert dl.status_code == 200
    assert dl.content[:2] == b"PK"  # valid XLSX zip header


# --- Organization Isolation on Jobs & Storage ---


def test_org_isolation_jobs_and_signed_urls(client: TestClient, user_factory):
    # Create a second organization via user_factory
    from app.main import app

    email_b, pw_b = user_factory()
    other_client = TestClient(app)
    r_login = other_client.post("/api/v1/auth/login", json={"email": email_b, "password": pw_b})
    assert r_login.status_code == 200, r_login.text

    # Org A uploads a file and enqueues a job
    r_file = client.post(
        "/api/v1/workflow-files",
        files={"file": ("secret.csv", b"a,b\n1,2\n", "text/csv")},
    )
    assert r_file.status_code == 201
    fid = r_file.json()["id"]

    org_id, user_id = _client_org_and_user(client)
    with SessionLocal() as db:
        j, _ = job_svc.enqueue_job(
            db,
            org_id=org_id,
            job_type="retention_purge",
            payload={},
            idempotency_key="iso-job-1",
            created_by=user_id,
        )
        db.commit()
        jid = j.id

    # Org B cannot see Org A's job, retry it, or request a signed URL for Org A's file
    assert other_client.get(f"/api/v1/jobs/{jid}").status_code == 404
    assert other_client.post(f"/api/v1/jobs/{jid}/retry").status_code == 404
    assert other_client.get(f"/api/v1/source-files/{fid}/download-url").status_code == 404
    assert all(item["id"] != str(jid) for item in other_client.get("/api/v1/jobs").json())
