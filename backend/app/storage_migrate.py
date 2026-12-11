"""Batch-migrate legacy Postgres file bytes into ObjectStore, verify SHA-256, and clear DB bytes.

Usage (from backend/):
    uv run python -m app.storage_migrate --batch-size 100
"""

from __future__ import annotations

import argparse

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import models as M
from .db import SessionLocal
from .services.storage import compute_sha256, get_store, object_key


def _migrate_table(
    db: Session,
    model: type[M.SourceFile] | type[M.WorkflowArtifact],
    *,
    batch_size: int,
    verify: bool,
    clear_db_bytes: bool,
) -> int:
    migrated = 0
    store = get_store()
    while True:
        rows = list(
            db.scalars(
                select(model)
                .where(model.content.is_not(None), model.purged_at.is_(None))
                .order_by(model.created_at)
                .limit(batch_size)
            ).all()
        )
        if not rows:
            break
        for row in rows:
            data = row.content
            assert data is not None
            digest = compute_sha256(data)
            if row.sha256 and digest != row.sha256.lower():
                raise RuntimeError(
                    f"SHA-256 mismatch on {model.__tablename__} {row.id}: db={row.sha256} actual={digest}"
                )
            key = object_key(row.organization_id, digest)
            store.put_bytes(key, data, content_type=row.content_type or "application/octet-stream")
            if verify:
                roundtrip = store.get_bytes(key, expected_sha256=digest)
                if len(roundtrip) != len(data):
                    raise RuntimeError(f"Roundtrip size mismatch for {model.__tablename__} {row.id}")
            row.storage_key = key
            row.sha256 = digest
            if clear_db_bytes:
                row.content = None
            migrated += 1
        db.commit()
    return migrated


def migrate_legacy_blobs(
    db: Session,
    *,
    batch_size: int = 100,
    verify: bool = True,
    clear_db_bytes: bool = True,
) -> dict[str, int]:
    """Migrate all legacy DB-stored SourceFile and WorkflowArtifact rows in batches."""
    sf_count = _migrate_table(db, M.SourceFile, batch_size=batch_size, verify=verify, clear_db_bytes=clear_db_bytes)
    art_count = _migrate_table(
        db, M.WorkflowArtifact, batch_size=batch_size, verify=verify, clear_db_bytes=clear_db_bytes
    )
    return {"source_files": sf_count, "workflow_artifacts": art_count}


def main() -> None:
    ap = argparse.ArgumentParser(description="Migrate legacy DB file blobs to object storage in batches.")
    ap.add_argument("--batch-size", type=int, default=100)
    ap.add_argument("--keep-db-bytes", action="store_true", help="Keep DB content column populated after upload.")
    args = ap.parse_args()
    with SessionLocal() as db:
        counts = migrate_legacy_blobs(
            db, batch_size=max(1, args.batch_size), verify=True, clear_db_bytes=not args.keep_db_bytes
        )
    print(f"Migrated {counts['source_files']} source_files and {counts['workflow_artifacts']} workflow_artifacts.")


if __name__ == "__main__":
    main()
