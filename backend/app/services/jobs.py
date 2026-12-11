"""Postgres-backed durable job queue (SELECT ... FOR UPDATE SKIP LOCKED).

Supports:
- Idempotent enqueue via unique (organization_id, idempotency_key)
- Leases with periodic background heartbeats
- Sweeper that reclaims expired leases from crashed workers
- Exponential backoff between retries
- Dead-letter state after max_attempts are exhausted
"""

from __future__ import annotations

import logging
import socket
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import models as M
from ..config import settings
from . import retention, storage

logger = logging.getLogger("veyra.jobs")

JOB_TYPES = ("workflow_run", "import_commit", "report_generate", "retention_purge")
HandlerFn = Callable[[Any, M.BackgroundJob], dict[str, Any]]
_HANDLERS: dict[str, HandlerFn] = {}


def register_handler(job_type: str, fn: HandlerFn) -> None:
    _HANDLERS[job_type] = fn


def default_worker_id() -> str:
    return f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}"


def backoff_seconds(attempts: int) -> int:
    """Exponential backoff: base * 2^(attempts-1), capped at job_backoff_max_seconds."""
    base = max(1, settings.job_backoff_base_seconds)
    cap = max(base, settings.job_backoff_max_seconds)
    exp = max(0, attempts - 1)
    return int(min(base * (2**exp), cap))


def enqueue_job(
    db: Session,
    *,
    org_id: uuid.UUID,
    job_type: str,
    payload: dict[str, Any],
    idempotency_key: str | None = None,
    created_by: uuid.UUID | None = None,
    max_attempts: int | None = None,
    next_run_at: datetime | None = None,
) -> tuple[M.BackgroundJob, bool]:
    """Enqueue a durable background job. Returns (job, created).

    If idempotency_key was already enqueued for org_id, returns the existing job with created=False.
    """
    if job_type not in JOB_TYPES and job_type not in _HANDLERS:
        raise ValueError(f"Unknown job_type: {job_type}")
    if idempotency_key:
        existing = db.scalar(
            select(M.BackgroundJob).where(
                M.BackgroundJob.organization_id == org_id,
                M.BackgroundJob.idempotency_key == idempotency_key,
            )
        )
        if existing is not None:
            return existing, False

    job = M.BackgroundJob(
        organization_id=org_id,
        job_type=job_type,
        status="queued",
        idempotency_key=idempotency_key,
        payload=payload,
        max_attempts=max_attempts if max_attempts is not None else settings.job_max_attempts,
        next_run_at=next_run_at or datetime.now(UTC),
        created_by=created_by,
    )
    try:
        with db.begin_nested():
            db.add(job)
            db.flush()
        return job, True
    except IntegrityError:
        if idempotency_key:
            existing = db.scalar(
                select(M.BackgroundJob).where(
                    M.BackgroundJob.organization_id == org_id,
                    M.BackgroundJob.idempotency_key == idempotency_key,
                )
            )
            if existing is not None:
                return existing, False
        raise


def claim_next_job(
    db: Session,
    worker_id: str,
    *,
    lease_seconds: int | None = None,
    job_types: tuple[str, ...] | None = None,
    now: datetime | None = None,
) -> M.BackgroundJob | None:
    """Atomically claim one eligible queued job using SELECT ... FOR UPDATE SKIP LOCKED."""
    ts = now or datetime.now(UTC)
    lease = lease_seconds if lease_seconds is not None else settings.worker_lease_seconds
    stmt = (
        select(M.BackgroundJob)
        .where(M.BackgroundJob.status == "queued", M.BackgroundJob.next_run_at <= ts)
        .order_by(M.BackgroundJob.next_run_at, M.BackgroundJob.created_at)
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    if job_types:
        stmt = stmt.where(M.BackgroundJob.job_type.in_(job_types))
    job = db.scalar(stmt)
    if job is None:
        return None
    job.status = "running"
    job.worker_id = worker_id
    job.attempts = (job.attempts or 0) + 1
    if job.started_at is None:
        job.started_at = ts
    job.heartbeat_at = ts
    job.lease_expires_at = ts + timedelta(seconds=lease)
    db.commit()
    db.refresh(job)
    return job


def claim_job_by_id(
    db: Session,
    job_id: uuid.UUID,
    worker_id: str,
    *,
    lease_seconds: int | None = None,
    now: datetime | None = None,
) -> M.BackgroundJob | None:
    """Claim a specific queued job by ID (used when worker_inline=True)."""
    ts = now or datetime.now(UTC)
    lease = lease_seconds if lease_seconds is not None else settings.worker_lease_seconds
    job = db.scalar(
        select(M.BackgroundJob)
        .where(M.BackgroundJob.id == job_id, M.BackgroundJob.status == "queued")
        .with_for_update(skip_locked=True)
    )
    if job is None:
        return None
    job.status = "running"
    job.worker_id = worker_id
    job.attempts = (job.attempts or 0) + 1
    if job.started_at is None:
        job.started_at = ts
    job.heartbeat_at = ts
    job.lease_expires_at = ts + timedelta(seconds=lease)
    db.commit()
    db.refresh(job)
    return job


def renew_lease(session_factory: Any, job_id: uuid.UUID, worker_id: str, lease_seconds: int) -> bool:
    """Extend a running job's lease and heartbeat timestamp."""
    ts = datetime.now(UTC)
    with session_factory() as db:
        res = db.execute(
            update(M.BackgroundJob)
            .where(
                M.BackgroundJob.id == job_id,
                M.BackgroundJob.status == "running",
                M.BackgroundJob.worker_id == worker_id,
            )
            .values(heartbeat_at=ts, lease_expires_at=ts + timedelta(seconds=lease_seconds))
            .returning(M.BackgroundJob.id)
        ).first()
        db.commit()
        return res is not None


def complete_job(db: Session, job_id: uuid.UUID, worker_id: str, result: dict[str, Any] | None = None) -> None:
    ts = datetime.now(UTC)
    db.execute(
        update(M.BackgroundJob)
        .where(M.BackgroundJob.id == job_id, M.BackgroundJob.worker_id == worker_id)
        .values(
            status="completed",
            result=result or {},
            finished_at=ts,
            lease_expires_at=None,
            worker_id=None,
            last_error="",
        )
    )
    db.commit()


def fail_job(
    db: Session,
    job_id: uuid.UUID,
    worker_id: str | None,
    error: str,
    *,
    retryable: bool = True,
    now: datetime | None = None,
) -> str:
    """Handle a job failure: requeue with exponential backoff, or move to dead_letter."""
    ts = now or datetime.now(UTC)
    stmt = select(M.BackgroundJob).where(M.BackgroundJob.id == job_id).with_for_update()
    if worker_id is not None:
        stmt = stmt.where(M.BackgroundJob.worker_id == worker_id)
    job = db.scalar(stmt)
    if job is None:
        return "missing"
    msg = (error or "Job failed")[:2000]
    if retryable and job.attempts < job.max_attempts:
        delay = backoff_seconds(job.attempts)
        job.status = "queued"
        job.next_run_at = ts + timedelta(seconds=delay)
        job.lease_expires_at = None
        job.worker_id = None
        job.last_error = msg
        db.commit()
        return "queued"
    job.status = "dead_letter"
    job.dead_lettered_at = ts
    job.finished_at = ts
    job.lease_expires_at = None
    job.worker_id = None
    job.last_error = msg
    db.commit()
    return "dead_letter"


def _reset_stuck_workflow_run(db: Session, run_id_str: str | None, *, dead_letter: bool, now: datetime) -> None:
    if not run_id_str:
        return
    try:
        rid = uuid.UUID(str(run_id_str))
    except ValueError:
        return
    run = db.get(M.WorkflowRun, rid)
    if run is None or run.status != "running":
        return
    if dead_letter:
        run.status = "failed"
        run.error = "Worker lease expired after maximum retry attempts."
        run.finished_at = now
        for s in db.scalars(select(M.WorkflowStepRun).where(M.WorkflowStepRun.run_id == rid)):
            if s.status == "running":
                s.status = "failed"
            elif s.status == "pending":
                s.status = "skipped"
    else:
        run.status = "queued"
        for s in db.scalars(select(M.WorkflowStepRun).where(M.WorkflowStepRun.run_id == rid)):
            if s.status == "running":
                s.status = "pending"


def sweep_expired_leases(db: Session, *, now: datetime | None = None) -> dict[str, int]:
    """Reclaim jobs whose worker stopped heartbeating past lease_expires_at."""
    ts = now or datetime.now(UTC)
    stuck = list(
        db.scalars(
            select(M.BackgroundJob)
            .where(M.BackgroundJob.status == "running", M.BackgroundJob.lease_expires_at <= ts)
            .with_for_update(skip_locked=True)
        ).all()
    )
    counts = {"requeued": 0, "dead_lettered": 0}
    for job in stuck:
        if job.attempts < job.max_attempts:
            delay = backoff_seconds(job.attempts)
            job.status = "queued"
            job.next_run_at = ts + timedelta(seconds=delay)
            job.lease_expires_at = None
            job.worker_id = None
            job.last_error = "Worker lease expired; requeued by sweeper."
            if job.job_type == "workflow_run":
                _reset_stuck_workflow_run(db, (job.payload or {}).get("run_id"), dead_letter=False, now=ts)
            counts["requeued"] += 1
        else:
            job.status = "dead_letter"
            job.dead_lettered_at = ts
            job.finished_at = ts
            job.lease_expires_at = None
            job.worker_id = None
            job.last_error = "Worker lease expired after max attempts; moved to dead_letter."
            if job.job_type == "workflow_run":
                _reset_stuck_workflow_run(db, (job.payload or {}).get("run_id"), dead_letter=True, now=ts)
            counts["dead_lettered"] += 1
    db.commit()
    return counts


def retry_dead_letter_job(db: Session, job: M.BackgroundJob) -> M.BackgroundJob:
    """Requeue a dead-lettered or failed job from scratch."""
    now = datetime.now(UTC)
    job.status = "queued"
    job.attempts = 0
    job.next_run_at = now
    job.lease_expires_at = None
    job.worker_id = None
    job.finished_at = None
    job.dead_lettered_at = None
    job.last_error = ""
    if job.job_type == "workflow_run":
        rid_str = (job.payload or {}).get("run_id")
        if rid_str:
            run = db.get(M.WorkflowRun, uuid.UUID(str(rid_str)))
            if run is not None and run.status == "failed":
                run.status = "queued"
                run.error = ""
                run.finished_at = None
                for s in db.scalars(select(M.WorkflowStepRun).where(M.WorkflowStepRun.run_id == run.id)):
                    if s.status in ("failed", "skipped"):
                        s.status = "pending"
    db.commit()
    db.refresh(job)
    return job


# --- Built-in job handlers ---------------------------------------------------


def _handle_workflow_run(session_factory: Any, job: M.BackgroundJob) -> dict[str, Any]:
    from ..workflows import engine

    run_id = uuid.UUID(str(job.payload["run_id"]))
    engine.execute(session_factory, run_id)
    with session_factory() as db:
        run = db.get(M.WorkflowRun, run_id)
        return {"run_id": str(run_id), "status": run.status if run else "missing"}


def _handle_report_generate(session_factory: Any, job: M.BackgroundJob) -> dict[str, Any]:
    from ..services import reports as R

    run_id = uuid.UUID(str(job.payload["run_id"]))
    kind = str(job.payload["kind"])
    with session_factory() as db:
        run = db.get(M.AuditRun, run_id)
        if run is None or run.organization_id != job.organization_id:
            raise ValueError("AuditRun not found")
        prop = db.get(M.Property, run.property_id)
        period = db.get(M.ReconciliationPeriod, run.period_id)
        assert prop is not None and period is not None
        tenants = {
            t.id: t for t in db.scalars(select(M.Tenant).where(M.Tenant.property_id == run.property_id))
        }
        categories = {
            c.code: c for c in db.scalars(select(M.ExpenseCategory).where(M.ExpenseCategory.property_id == run.property_id))
        }
        mappings = {
            m.gl_account: m for m in db.scalars(select(M.GLMapping).where(M.GLMapping.property_id == run.property_id))
        }
        txns = list(db.scalars(select(M.GLTransaction).where(M.GLTransaction.property_id == run.property_id)))
        excs = list(db.scalars(select(M.AuditException).where(M.AuditException.audit_run_id == run.id)))
        fn = R.GENERATORS.get(kind)
        if fn is None:
            raise ValueError(f"Unknown report kind: {kind}")
        data = fn(prop, period, run, tenants, categories, mappings, txns, excs)
        filename = f"{prop.name.lower().replace(' ', '_')}_{kind}_PROVISIONAL.xlsx"
        ctype = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        digest, key = storage.store_blob(job.organization_id, data, content_type=ctype)
        return {
            "audit_run_id": str(run_id),
            "kind": kind,
            "filename": filename,
            "content_type": ctype,
            "sha256": digest,
            "storage_key": key,
            "size_bytes": len(data),
        }


def _handle_import_commit(session_factory: Any, job: M.BackgroundJob) -> dict[str, Any]:
    from ..auth import Actor
    from ..routers.imports import commit_batch_in_db
    from ..schemas import CommitIn

    batch_id = uuid.UUID(str(job.payload["batch_id"]))
    column_map = dict(job.payload.get("column_map") or {})
    allow_dup = bool(job.payload.get("allow_duplicate_file", False))
    with session_factory() as db:
        batch = db.get(M.ImportBatch, batch_id)
        if batch is None or batch.organization_id != job.organization_id:
            raise ValueError("ImportBatch not found")
        user = db.get(M.User, job.created_by) if job.created_by else None
        actor = Actor(
            user_id=user.id if user else None,
            org_id=job.organization_id,
            email=user.email if user else "worker@veyra.local",
            name=user.name if user else "Worker",
            role=user.role if user else "preparer",
        )
        out = commit_batch_in_db(db, actor, batch, CommitIn(column_map=column_map, allow_duplicate_file=allow_dup))
        return {"batch_id": str(batch_id), "status": out.status, "accepted_count": out.accepted_count}


def _handle_retention_purge(session_factory: Any, job: M.BackgroundJob) -> dict[str, Any]:
    org_id_raw = (job.payload or {}).get("organization_id")
    target_org = uuid.UUID(str(org_id_raw)) if org_id_raw else job.organization_id
    with session_factory() as db:
        return retention.purge_expired_objects(db, org_id=target_org, actor_user_id=job.created_by)


register_handler("workflow_run", _handle_workflow_run)
register_handler("report_generate", _handle_report_generate)
register_handler("import_commit", _handle_import_commit)
register_handler("retention_purge", _handle_retention_purge)


def execute_claimed_job(
    session_factory: Any,
    job: M.BackgroundJob,
    worker_id: str,
    *,
    lease_seconds: int | None = None,
) -> str:
    """Execute a claimed job with a background lease-heartbeat thread. Returns final status."""
    lease = lease_seconds if lease_seconds is not None else settings.worker_lease_seconds
    stop_evt = threading.Event()

    def _heartbeat() -> None:
        interval = max(1.0, lease / 3.0)
        while not stop_evt.wait(interval):
            try:
                if not renew_lease(session_factory, job.id, worker_id, lease):
                    break
            except Exception:
                logger.exception("job_heartbeat_failed", extra={"job_id": str(job.id)})

    hb = threading.Thread(target=_heartbeat, name=f"hb-{job.id.hex[:8]}", daemon=True)
    hb.start()
    try:
        handler = _HANDLERS.get(job.job_type)
        if handler is None:
            raise ValueError(f"No handler registered for job_type={job.job_type}")
        result = handler(session_factory, job)
        with session_factory() as db:
            complete_job(db, job.id, worker_id, result)
        return "completed"
    except Exception as exc:
        logger.exception("job_execution_failed", extra={"job_id": str(job.id), "job_type": job.job_type})
        retryable = not isinstance(exc, ValueError)
        with session_factory() as db:
            return fail_job(db, job.id, worker_id, f"{type(exc).__name__}: {exc}", retryable=retryable)
    finally:
        stop_evt.set()
        hb.join(timeout=2.0)


def run_job_inline(session_factory: Any, job_id: uuid.UUID) -> str:
    """Claim and run a single queued job inline (used in dev/test when worker_inline=True)."""
    wid = f"inline-{uuid.uuid4().hex[:8]}"
    with session_factory() as db:
        job = claim_job_by_id(db, job_id, wid)
    if job is None:
        return "skipped"
    return execute_claimed_job(session_factory, job, wid)
