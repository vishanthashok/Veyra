"""Per-organization file retention policy enforcement and audited object purging."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import models as M
from . import storage

logger = logging.getLogger("veyra.retention")


def _key_still_referenced(
    db: Session,
    org_id: uuid.UUID,
    storage_key: str,
    *,
    exclude_model: type[M.SourceFile] | type[M.WorkflowArtifact] | None = None,
    exclude_id: uuid.UUID | None = None,
) -> bool:
    sf_stmt = (
        select(func.count())
        .select_from(M.SourceFile)
        .where(
            M.SourceFile.organization_id == org_id,
            M.SourceFile.storage_key == storage_key,
            M.SourceFile.purged_at.is_(None),
        )
    )
    if exclude_model is M.SourceFile and exclude_id is not None:
        sf_stmt = sf_stmt.where(M.SourceFile.id != exclude_id)
    if (db.scalar(sf_stmt) or 0) > 0:
        return True

    art_stmt = (
        select(func.count())
        .select_from(M.WorkflowArtifact)
        .where(
            M.WorkflowArtifact.organization_id == org_id,
            M.WorkflowArtifact.storage_key == storage_key,
            M.WorkflowArtifact.purged_at.is_(None),
        )
    )
    if exclude_model is M.WorkflowArtifact and exclude_id is not None:
        art_stmt = art_stmt.where(M.WorkflowArtifact.id != exclude_id)
    return (db.scalar(art_stmt) or 0) > 0


def purge_expired_objects(
    db: Session,
    *,
    org_id: uuid.UUID | None = None,
    actor_user_id: uuid.UUID | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Purge expired SourceFile and WorkflowArtifact objects for organizations with retention_days set.

    Serializes each key via Postgres transaction-scoped advisory locks against concurrent uploads,
    leaves purged_at unset when object deletion fails so the next sweep retries, and writes an
    audit_log entry for every purged object.
    """
    ts = now or datetime.now(UTC)
    stmt = select(M.Organization).where(M.Organization.retention_days.is_not(None))
    if org_id is not None:
        stmt = stmt.where(M.Organization.id == org_id)
    orgs = list(db.scalars(stmt).all())

    store = storage.get_store()
    totals = {"source_files": 0, "workflow_artifacts": 0, "objects_deleted": 0}

    for org in orgs:
        days = org.retention_days
        if days is None or days < 0:
            continue
        cutoff = ts - timedelta(days=days)

        for model, counter_key in ((M.SourceFile, "source_files"), (M.WorkflowArtifact, "workflow_artifacts")):
            expired = list(
                db.scalars(
                    select(model).where(
                        model.organization_id == org.id,
                        model.purged_at.is_(None),
                        model.created_at < cutoff,
                    )
                ).all()
            )
            for row in expired:
                key = row.storage_key
                deleted_from_store = False
                if key:
                    storage.lock_storage_key(db, key)
                    if not _key_still_referenced(db, org.id, key, exclude_model=model, exclude_id=row.id):
                        try:
                            deleted_from_store = store.delete(key)
                        except Exception:
                            # Do NOT mark purged_at; leave the row eligible for retry on the next sweep.
                            logger.exception("retention_delete_failed", extra={"org_id": str(org.id), "key": key})
                            db.rollback()
                            continue

                row.purged_at = ts
                row.content = None
                if deleted_from_store:
                    totals["objects_deleted"] += 1

                db.add(
                    M.AuditLog(
                        organization_id=org.id,
                        actor_id=actor_user_id,
                        action="retention_purge",
                        entity_type=model.__tablename__,
                        entity_id=str(row.id),
                        after={
                            "sha256": row.sha256,
                            "storage_key": key,
                            "retention_days": days,
                            "deleted_from_store": deleted_from_store,
                        },
                    )
                )
                db.commit()
                totals[counter_key] += 1

    return totals
