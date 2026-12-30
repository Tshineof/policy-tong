from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import time
import uuid
from datetime import timedelta

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import utc_now
from app.core.config import get_settings
from app.core.observability import bind_request_context, log_event
from app.core.winloop import run_async
from app.db.models import Job
from app.db.session import get_session_factory
from app.ingest.service import execute_ingest_job
from app.retrieval.service import execute_build_index_job
from app.review.graph import build_review_graph

logger = logging.getLogger("policy_tong.worker")


async def claim_next_job(session_factory: async_sessionmaker[AsyncSession]) -> Job | None:
    """Atomically claim one due job using FOR UPDATE SKIP LOCKED and release lock immediately."""
    settings = get_settings()
    now = utc_now()
    lease_token = uuid.uuid4()
    lease_until = now + timedelta(seconds=settings.worker_lease_seconds)

    async with session_factory() as db:
        stmt = (
            select(Job)
            .where(
                or_(
                    and_(Job.state == "queued", Job.available_at <= now),
                    and_(Job.state == "running", Job.lease_until.is_not(None), Job.lease_until <= now),
                )
            )
            .order_by(Job.available_at.asc(), Job.created_at.asc())
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        job = (await db.execute(stmt)).scalar_one_or_none()
        if job is None:
            return None

        job.state = "running"
        job.attempt += 1
        job.lease_token = lease_token
        job.lease_until = lease_until
        await db.commit()
        await db.refresh(job)
        return job


async def _renew_lease_loop(
    session_factory: async_sessionmaker[AsyncSession],
    job_id: uuid.UUID,
    lease_token: uuid.UUID,
    stop_event: asyncio.Event,
) -> None:
    settings = get_settings()
    interval = max(1.0, float(settings.worker_renew_seconds))
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
            return
        except TimeoutError:
            pass
        async with session_factory() as db:
            job = await db.get(Job, job_id)
            if job is None or job.lease_token != lease_token or job.state != "running":
                return
            job.lease_until = utc_now() + timedelta(seconds=settings.worker_lease_seconds)
            await db.commit()


async def process_claimed_job(
    session_factory: async_sessionmaker[AsyncSession], job: Job
) -> None:
    assert job.lease_token is not None
    stop_event = asyncio.Event()
    renew_task = asyncio.create_task(
        _renew_lease_loop(session_factory, job.id, job.lease_token, stop_event)
    )
    t0 = time.perf_counter()
    with bind_request_context(f"job:{job.id}", with_trace=True) as trace_acc:
        log_event(
            logger,
            "worker_job_started",
            job_id=str(job.id),
            job_type=job.type,
            attempt=job.attempt,
            revision_id=str(job.revision_id) if job.revision_id else None,
            source_id=str(job.source_id) if job.source_id else None,
        )
        try:
            if job.type == "ingest_source":
                async with session_factory() as db:
                    fresh = await db.get(Job, job.id)
                    if fresh and fresh.lease_token == job.lease_token:
                        await execute_ingest_job(db, fresh, expected_lease_token=job.lease_token)
            elif job.type == "analyze_revision":
                assert job.revision_id is not None
                graph = build_review_graph(session_factory)
                await graph.ainvoke(
                    {
                        "job_id": str(job.id),
                        "revision_id": str(job.revision_id),
                        "input_hash": job.input_hash,
                        "lease_token": str(job.lease_token),
                    }
                )
            elif job.type == "build_index":
                async with session_factory() as db:
                    fresh = await db.get(Job, job.id)
                    if fresh and fresh.lease_token == job.lease_token:
                        await execute_build_index_job(db, fresh, expected_lease_token=job.lease_token)
            else:
                async with session_factory() as db:
                    fresh = await db.get(Job, job.id)
                    if fresh:
                        fresh.state = "failed"
                        fresh.last_error = f"Unknown job type: {job.type}"
                        await db.commit()
            async with session_factory() as db:
                done_job = await db.get(Job, job.id)
                final_state = done_job.state if done_job else "unknown"
                final_error = done_job.last_error if done_job else None
            log_event(
                logger,
                "worker_job_finished",
                job_id=str(job.id),
                job_type=job.type,
                attempt=job.attempt,
                status=final_state,
                error=final_error,
                latency_ms=round((time.perf_counter() - t0) * 1000, 2),
                telemetry=trace_acc.summary() if trace_acc else None,
            )
        except Exception as exc:
            log_event(
                logger,
                "worker_job_failed",
                level=logging.ERROR,
                job_id=str(job.id),
                job_type=job.type,
                attempt=job.attempt,
                error_type=type(exc).__name__,
                error=str(exc)[:240],
                latency_ms=round((time.perf_counter() - t0) * 1000, 2),
            )
            async with session_factory() as db:
                fresh = await db.get(Job, job.id)
                if fresh and fresh.lease_token == job.lease_token:
                    fresh.state = "failed"
                    fresh.last_error = f"{type(exc).__name__}: {exc}"
                    fresh.lease_until = None
                    fresh.lease_token = None
                    await db.commit()
        finally:
            stop_event.set()
            renew_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await renew_task


async def run_pending_jobs_once(
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    max_jobs: int = 20,
) -> int:
    """Drain due jobs sequentially (handy for deterministic tests and CLI seeds)."""
    factory = session_factory or get_session_factory()
    processed = 0
    for _ in range(max_jobs):
        job = await claim_next_job(factory)
        if job is None:
            break
        await process_claimed_job(factory, job)
        processed += 1
    return processed


async def run_worker_forever() -> None:
    settings = get_settings()
    if settings.app_env.lower() == "production":
        settings.validate_runtime_config()
    factory = get_session_factory()
    stop = asyncio.Event()

    def _handle_stop(*_: object) -> None:
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(ValueError, OSError):
            signal.signal(sig, _handle_stop)

    sem = asyncio.Semaphore(settings.worker_concurrency)
    in_flight: set[asyncio.Task[None]] = set()
    logger.info("Policy Tong worker started (concurrency=%d)", settings.worker_concurrency)

    while not stop.is_set():
        await sem.acquire()
        job = await claim_next_job(factory)
        if job is None:
            sem.release()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=settings.worker_poll_interval_sec)
            continue

        async def _runner(j: Job) -> None:
            try:
                await process_claimed_job(factory, j)
            finally:
                sem.release()

        task = asyncio.create_task(_runner(job))
        in_flight.add(task)
        task.add_done_callback(in_flight.discard)

    if in_flight:
        await asyncio.gather(*in_flight, return_exceptions=True)
    logger.info("Policy Tong worker stopped")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    run_async(run_worker_forever())


if __name__ == "__main__":
    main()
