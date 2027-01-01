"""The queue between GitHub's webhooks and the worker, kept in the database.

v2 analysed inside the web request and lost everything on a restart. Here a webhook only writes a
row. A worker claims it with a lease; if the worker dies, the lease runs out and the job is tried
again. A job that keeps failing ends as a failed check, and if even that cannot be posted, the
worker's regular sweep finds the pull request again.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from platform_app.server.services import db
from platform_app.server.services.db import Job

LEASE = timedelta(minutes=5)
MAX_ATTEMPTS = 3  # to analyse
MAX_REPORTS = 12  # in total, to at least report the failure; about half a day with the growing pauses


def now() -> datetime:
    return datetime.now(timezone.utc)


async def enqueue(delivery_id: str, **fields) -> int | None:
    """Add a job. Returns None if this delivery was already accepted (GitHub may resend one).
    A queued job for the same PR and check is replaced: only the newest commit matters."""
    async with db.async_session() as session:
        job = Job(delivery_id=delivery_id, **fields)
        session.add(job)
        try:
            await session.flush()
        except IntegrityError:
            return None
        await session.execute(update(Job).where(
            Job.repo_id == job.repo_id, Job.pr_number == job.pr_number, Job.check_name == job.check_name,
            Job.status == "queued", Job.id < job.id).values(status="superseded", finished_at=now()))
        await session.commit()
        return job.id


async def claim() -> Job | None:
    """Take the oldest waiting job. Safe with several workers: the second update finds the row changed."""
    waiting = or_(and_(Job.status == "queued", or_(Job.lease_until.is_(None), Job.lease_until < now())), and_(Job.status == "running", Job.lease_until < now()))
    async with db.async_session() as session:
        oldest = select(Job.id).where(waiting).order_by(Job.id).limit(1).scalar_subquery()
        found = (await session.execute(
            update(Job).where(Job.id == oldest, waiting)
            .values(status="running", attempts=Job.attempts + 1, lease_until=now() + LEASE)
            .returning(Job.id).execution_options(synchronize_session=False))).scalar()
        await session.commit()
        return await session.get(Job, found) if found else None


async def extend(job_id: int) -> None:
    async with db.async_session() as session:
        await session.execute(update(Job).where(Job.id == job_id).values(lease_until=now() + LEASE))
        await session.commit()


async def set_check_run(job_id: int, check_run_id: int) -> None:
    async with db.async_session() as session:
        await session.execute(update(Job).where(Job.id == job_id).values(check_run_id=check_run_id))
        await session.commit()


async def retry(job: Job, error: str) -> None:
    """Put a job back, to be tried again after a growing pause."""
    async with db.async_session() as session:
        await session.execute(update(Job).where(Job.id == job.id, Job.status == "running").values(
            status="queued", error=error, lease_until=now() + timedelta(seconds=min(3600, 30 * 2 ** (job.attempts - 1)))))
        await session.commit()


async def finish(job_id: int, status: str, error: str | None = None) -> None:
    """status: done | failed | superseded."""
    async with db.async_session() as session:
        await session.execute(update(Job).where(Job.id == job_id).values(
            status=status, error=error, finished_at=now()))
        await session.commit()


async def get(job_id: int) -> Job | None:
    async with db.async_session() as session:
        return await session.get(Job, job_id)


async def latest_for_commit(repo_id: int, head_sha: str) -> list[Job]:
    """The newest job for each PR that has this commit at its head."""
    async with db.async_session() as session:
        newest = select(func.max(Job.id)).where(Job.repo_id == repo_id, Job.head_sha == head_sha).group_by(Job.pr_number, Job.check_name)
        return list((await session.execute(select(Job).where(Job.id.in_(newest)))).scalars())


async def latest_for_pr(repo_id: int, pr_number: int, head_sha: str, check_name: str) -> Job | None:
    async with db.async_session() as session:
        return (await session.execute(select(Job).where(
            Job.repo_id == repo_id, Job.pr_number == pr_number, Job.head_sha == head_sha, Job.check_name == check_name)
            .order_by(Job.id.desc()).limit(1))).scalars().first()


async def actors(repo_id: int, head_sha: str) -> list[str | None]:
    async with db.async_session() as session:
        return list((await session.execute(select(Job.actor).where(Job.repo_id == repo_id, Job.head_sha == head_sha))).scalars())


async def count_today(repo_id: int, from_fork: bool) -> int:
    """Runs in the last day. Forks are counted apart, so outsiders cannot use up the team's runs."""
    async with db.async_session() as session:
        return (await session.execute(select(func.count(Job.id)).where(
            Job.repo_id == repo_id, Job.from_fork == from_fork, Job.status != "superseded", Job.created_at > now() - timedelta(days=1)))).scalar() or 0
