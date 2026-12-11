"""Stage 2 router: background job inspection/retry, signed object storage downloads, and org retention policy."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import models as M
from ..auth import ADMIN_ROLES, Actor, require_admin, require_preparer, require_read
from ..config import settings
from ..db import SessionLocal, get_session
from ..scoping import get_owned, log, scoped
from ..services import jobs as job_svc
from ..services import storage

router = APIRouter()


class RetentionUpdateIn(BaseModel):
    retention_days: int | None = Field(default=None, ge=1, le=3650)


def _job_out(job: M.BackgroundJob) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": str(job.id),
        "job_type": job.job_type,
        "status": job.status,
        "idempotency_key": job.idempotency_key,
        "attempts": job.attempts,
        "max_attempts": job.max_attempts,
        "next_run_at": job.next_run_at.isoformat() if job.next_run_at else None,
        "lease_expires_at": job.lease_expires_at.isoformat() if job.lease_expires_at else None,
        "heartbeat_at": job.heartbeat_at.isoformat() if job.heartbeat_at else None,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
        "dead_lettered_at": job.dead_lettered_at.isoformat() if job.dead_lettered_at else None,
        "last_error": job.last_error,
        "result": job.result or {},
        "created_at": job.created_at.isoformat() if job.created_at else None,
    }
    if job.job_type == "report_generate" and job.status == "completed":
        res = job.result or {}
        if res.get("storage_key") and res.get("sha256"):
            url, exp = storage.signed_download_url(
                org_id=job.organization_id,
                storage_key=str(res["storage_key"]),
                filename=str(res.get("filename") or "report.xlsx"),
                content_type=str(
                    res.get("content_type") or "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                ),
                expected_sha256=str(res["sha256"]),
            )
            out["download_url"] = url
            out["download_url_expires_at"] = exp.isoformat()
    return out


# --- Background Jobs ---------------------------------------------------------


@router.get("/jobs")
def list_jobs(
    status: str | None = None,
    job_type: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    actor: Actor = Depends(require_read),
    db: Session = Depends(get_session),
) -> list[dict[str, Any]]:
    stmt = scoped(M.BackgroundJob, actor)
    if status:
        stmt = stmt.where(M.BackgroundJob.status == status)
    if job_type:
        stmt = stmt.where(M.BackgroundJob.job_type == job_type)
    rows = db.scalars(stmt.order_by(M.BackgroundJob.created_at.desc()).limit(limit)).all()
    return [_job_out(j) for j in rows]


@router.get("/jobs/{jid}")
def get_job(jid: uuid.UUID, actor: Actor = Depends(require_read), db: Session = Depends(get_session)) -> dict[str, Any]:
    job = get_owned(db, M.BackgroundJob, jid, actor)
    return _job_out(job)


def _enforce_job_retry_permission(actor: Actor, job_type: str) -> None:
    """Enforce the original action's role and API key scope before retrying a job."""
    if job_type == "retention_purge":
        if actor.api_key_id is not None or actor.role not in ADMIN_ROLES:
            raise HTTPException(403, "Only organization administrators can retry retention purge jobs.")
        return
    required_scope = {
        "import_commit": "imports",
        "workflow_run": "workflows",
    }.get(job_type)
    if required_scope and actor.api_key_id is not None and not ({"*", required_scope} & set(actor.api_key_scopes)):
        raise HTTPException(403, f"API key lacks required scope '{required_scope}' to retry {job_type} jobs.")


@router.post("/jobs/{jid}/retry")
def retry_job(
    jid: uuid.UUID,
    background: BackgroundTasks,
    actor: Actor = Depends(require_preparer),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    job = get_owned(db, M.BackgroundJob, jid, actor)
    _enforce_job_retry_permission(actor, job.job_type)
    if job.status not in ("dead_letter", "failed"):
        raise HTTPException(409, "Only dead-lettered or failed jobs can be retried.")
    job = job_svc.retry_dead_letter_job(db, job)
    log(db, actor, "job_retry", job, after={"job_type": job.job_type})
    db.commit()
    if settings.run_jobs_inline:
        background.add_task(job_svc.run_job_inline, SessionLocal, job.id)
    return _job_out(job)


# --- Signed Object Storage Downloads -----------------------------------------


@router.get("/workflow-artifacts/{aid}/download-url")
def artifact_download_url(
    aid: uuid.UUID,
    actor: Actor = Depends(require_read),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    art = get_owned(db, M.WorkflowArtifact, aid, actor)
    if art.kind != "output":
        raise HTTPException(404, "WorkflowArtifact not found")
    if art.purged_at is not None:
        raise HTTPException(410, "This artifact was purged under the organization's retention policy.")
    if not art.storage_key:
        # Backfill on demand if a legacy DB row has not been migrated yet.
        data = storage.read_artifact(art)
        _, skey = storage.store_blob(art.organization_id, data, content_type=art.content_type)
        art.storage_key = skey
        db.commit()
    assert art.storage_key is not None
    url, exp = storage.signed_download_url(
        org_id=art.organization_id,
        storage_key=art.storage_key,
        filename=art.name,
        content_type=art.content_type,
        expected_sha256=art.sha256,
        entity_type="workflow_artifact",
        entity_id=art.id,
    )
    return {
        "url": url,
        "expires_at": exp.isoformat(),
        "filename": art.name,
        "content_type": art.content_type,
        "sha256": art.sha256,
        "size_bytes": art.size_bytes,
    }


@router.get("/source-files/{fid}/download-url")
def source_file_download_url(
    fid: uuid.UUID,
    actor: Actor = Depends(require_read),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    sf = get_owned(db, M.SourceFile, fid, actor)
    if sf.purged_at is not None:
        raise HTTPException(410, "This source file was purged under the organization's retention policy.")
    if not sf.storage_key:
        data = storage.read_source_file(sf)
        _, skey = storage.store_blob(sf.organization_id, data, content_type=sf.content_type)
        sf.storage_key = skey
        db.commit()
    assert sf.storage_key is not None
    url, exp = storage.signed_download_url(
        org_id=sf.organization_id,
        storage_key=sf.storage_key,
        filename=sf.filename,
        content_type=sf.content_type or "application/octet-stream",
        expected_sha256=sf.sha256,
        entity_type="source_file",
        entity_id=sf.id,
    )
    return {
        "url": url,
        "expires_at": exp.isoformat(),
        "filename": sf.filename,
        "content_type": sf.content_type or "application/octet-stream",
        "sha256": sf.sha256,
        "size_bytes": sf.size_bytes,
    }


@router.get("/storage/download")
def download_signed_object(
    token: str = Query(..., min_length=1),
    db: Session = Depends(get_session),
) -> Response:
    """Serve a short-lived signed download token (used by LocalObjectStore)."""
    claims = storage.load_download_token(token)
    expected_prefix = f"orgs/{claims['org']}/sha256/"
    if not claims["key"].startswith(expected_prefix):
        raise HTTPException(403, "Invalid storage key scope.")
    et = claims.get("et")
    eid = claims.get("eid")
    if et and eid:
        try:
            entity_uuid = uuid.UUID(eid)
            org_uuid = uuid.UUID(claims["org"])
        except ValueError as exc:
            raise HTTPException(401, "Download link is invalid.") from exc
        model = {"source_file": M.SourceFile, "workflow_artifact": M.WorkflowArtifact}.get(et)
        if model is None:
            raise HTTPException(401, "Download link is invalid.")
        row = db.get(model, entity_uuid)
        if row is None or row.organization_id != org_uuid:
            raise HTTPException(404, "File not found.")
        if row.purged_at is not None:
            raise HTTPException(410, "This file was purged under the organization's retention policy.")
    try:
        data = storage.get_store().get_bytes(claims["key"], expected_sha256=claims["sha"])
    except storage.StorageIntegrityError as exc:
        raise HTTPException(500, "Stored file failed integrity verification.") from exc
    except storage.StorageError as exc:
        raise HTTPException(404, "File not found.") from exc
    return Response(
        content=data,
        media_type=claims["ct"],
        headers={
            "Content-Disposition": f'attachment; filename="{storage.safe_filename(claims["fn"])}"',
            "X-Content-Type-Options": "nosniff",
            "X-Content-SHA256": claims["sha"],
            "Cache-Control": "private, no-store",
        },
    )


# --- Organization Retention Policy & Purge -----------------------------------


@router.get("/organization/retention")
def get_retention(actor: Actor = Depends(require_admin), db: Session = Depends(get_session)) -> dict[str, int | None]:
    org = db.get(M.Organization, actor.org_id)
    assert org is not None
    return {"retention_days": org.retention_days}


@router.patch("/organization/retention")
def update_retention(
    body: RetentionUpdateIn,
    actor: Actor = Depends(require_admin),
    db: Session = Depends(get_session),
) -> dict[str, int | None]:
    org = db.get(M.Organization, actor.org_id)
    assert org is not None
    before = {"retention_days": org.retention_days}
    org.retention_days = body.retention_days
    log(db, actor, "retention_policy_update", org, before=before, after={"retention_days": org.retention_days})
    db.commit()
    return {"retention_days": org.retention_days}


@router.post("/organization/retention/purge", status_code=202)
def trigger_retention_purge(
    background: BackgroundTasks,
    actor: Actor = Depends(require_admin),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    org = db.get(M.Organization, actor.org_id)
    assert org is not None
    if org.retention_days is None:
        raise HTTPException(409, "Set a retention period (retention_days) before running a purge.")
    job, created = job_svc.enqueue_job(
        db,
        org_id=actor.org_id,
        job_type="retention_purge",
        payload={"organization_id": str(actor.org_id)},
        idempotency_key=f"retention-purge:{actor.org_id}:{datetime.now().strftime('%Y%m%d%H%M%S%f')}",
        created_by=actor.user_id,
    )
    log(db, actor, "retention_purge_enqueue", job, after={"retention_days": org.retention_days})
    db.commit()
    if created and settings.run_jobs_inline:
        background.add_task(job_svc.run_job_inline, SessionLocal, job.id)
    return _job_out(job)
