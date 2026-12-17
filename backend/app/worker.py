"""Dedicated background worker process for Veyra.

Usage (from backend/):
    uv run python -m app.worker           # run continuously until SIGTERM/SIGINT
    uv run python -m app.worker --once    # sweep, drain available jobs once, and exit
"""

from __future__ import annotations

import argparse
import logging
import signal
import time

from .config import settings
from .core import middleware
from .db import SessionLocal
from .services import jobs as job_svc
from .services import retention

logger = logging.getLogger("veyra.worker")


def run_worker(*, once: bool = False, worker_id: str | None = None) -> int:
    middleware.configure_logging(settings.log_level)
    settings.validate_for_runtime()
    wid = worker_id or job_svc.default_worker_id()
    stopping = False

    def _handle_signal(signum: int, _frame: object) -> None:
        nonlocal stopping
        logger.info("worker_signal_received", extra={"worker_id": wid, "signal": signum})
        stopping = True

    if not once:
        signal.signal(signal.SIGTERM, _handle_signal)
        signal.signal(signal.SIGINT, _handle_signal)

    logger.info("worker_started", extra={"worker_id": wid, "once": once})
    processed = 0
    last_sweep = 0.0
    last_retention = 0.0

    while not stopping:
        now_mono = time.monotonic()
        if once or (now_mono - last_sweep) >= settings.worker_sweep_interval_seconds:
            try:
                with SessionLocal() as db:
                    swept = job_svc.sweep_expired_leases(db)
                if swept["requeued"] or swept["dead_lettered"]:
                    logger.warning("worker_swept_leases", extra={"worker_id": wid, **swept})
            except Exception:
                logger.exception("worker_sweep_failed", extra={"worker_id": wid})
            last_sweep = now_mono

        if not once and (now_mono - last_retention) >= settings.worker_retention_interval_seconds:
            try:
                with SessionLocal() as db:
                    purged = retention.purge_expired_objects(db)
                if purged["source_files"] or purged["workflow_artifacts"]:
                    logger.info("worker_retention_purged", extra={"worker_id": wid, **purged})
            except Exception:
                logger.exception("worker_retention_failed", extra={"worker_id": wid})
            last_retention = now_mono

        with SessionLocal() as db:
            job = job_svc.claim_next_job(db, wid)

        if job is None:
            if once:
                break
            time.sleep(settings.worker_poll_interval_seconds)
            continue

        status = job_svc.execute_claimed_job(SessionLocal, job, wid)
        processed += 1
        logger.info(
            "worker_job_finished",
            extra={"worker_id": wid, "job_id": str(job.id), "job_type": job.job_type, "status": status},
        )

    logger.info("worker_stopped", extra={"worker_id": wid, "processed": processed})
    return processed


def main() -> None:
    ap = argparse.ArgumentParser(description="Veyra background job worker.")
    ap.add_argument("--once", action="store_true", help="Sweep and process currently queued jobs, then exit.")
    args = ap.parse_args()
    run_worker(once=args.once)


if __name__ == "__main__":
    main()
