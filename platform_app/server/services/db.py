import os
import json
import logging
from datetime import datetime, timezone
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy import BigInteger, String, Integer, DateTime, Boolean, Text, select, update, UniqueConstraint

logger = logging.getLogger('safelane.platform')

DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite+aiosqlite:///./safelane.db")

# Auto-normalize: Railway injects postgresql:// but SQLAlchemy needs postgresql+asyncpg://
# Without this, SQLAlchemy defaults to psycopg2 which is not installed.
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+asyncpg://", 1)
    logger.info("Auto-converted DATABASE_URL: postgres:// → postgresql+asyncpg://")
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+asyncpg://", 1)
    logger.info("Auto-converted DATABASE_URL: postgresql:// → postgresql+asyncpg://")

engine_kwargs = {}
if DATABASE_URL.startswith("postgresql+asyncpg"):
    if os.environ.get("DB_SSL_INSECURE") == "true":
        logger.warning("DB_SSL_INSECURE is set to true. Bypassing SSL verification. DO NOT USE IN PRODUCTION.")
        import ssl
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE
        engine_kwargs["connect_args"] = {"ssl": ssl_ctx}
    else:
        # Proper SSL context
        import ssl
        ssl_ctx = ssl.create_default_context()
        engine_kwargs["connect_args"] = {"ssl": ssl_ctx}

engine = create_async_engine(DATABASE_URL, **engine_kwargs)
async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

class Base(DeclarativeBase):
    pass


# ── User ──

class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    github_username: Mapped[str] = mapped_column(String, nullable=False)
    github_id: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    encrypted_token: Mapped[str] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))


# ── Registration (connected repository) ──
# Rows without an installation_id come from v2, where any user could register any repository.
# They keep their history but are never shown or analysed again.

class Registration(Base):
    __tablename__ = "registrations"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # v2 only
    github_repo_id: Mapped[int] = mapped_column(BigInteger, nullable=True)
    installation_id: Mapped[int] = mapped_column(BigInteger, nullable=True)
    gate_status: Mapped[str] = mapped_column(String, nullable=True)  # does the check hold merges?
    owner: Mapped[str] = mapped_column(String, nullable=False)
    repo: Mapped[str] = mapped_column(String, nullable=False)
    encrypted_token: Mapped[str] = mapped_column(String, nullable=False, default="")  # v2 only
    orchestrator_url: Mapped[str] = mapped_column(String, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)
    sync_error: Mapped[str] = mapped_column(String, nullable=True)
    rollback_strategy: Mapped[str] = mapped_column(String, nullable=False, default="branch")
    custom_holiday_dates: Mapped[str] = mapped_column(Text, nullable=True)
    deploy_window_start_utc: Mapped[int] = mapped_column(Integer, nullable=True)
    deploy_window_end_utc: Mapped[int] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))


# ── Analysis Record ──

class AnalysisRecord(Base):
    __tablename__ = "analysis_records"
    __table_args__ = (
        UniqueConstraint('registration_id', 'pr_number', 'head_sha', name='uq_analysis_reg_pr_sha'),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    registration_id: Mapped[int] = mapped_column(Integer, nullable=True)
    pr_number: Mapped[int] = mapped_column(Integer, nullable=False)
    head_sha: Mapped[str] = mapped_column(String, nullable=True)
    confidence_score: Mapped[int] = mapped_column(Integer, nullable=False)
    decision: Mapped[str] = mapped_column(String, nullable=False)
    risk_brief: Mapped[str] = mapped_column(Text, nullable=True)
    rollback_playbook: Mapped[str] = mapped_column(Text, nullable=True)
    evidence_json: Mapped[str] = mapped_column(Text, nullable=True)
    security_findings_json: Mapped[str] = mapped_column(Text, nullable=True)
    tests_json: Mapped[str] = mapped_column(Text, nullable=True)
    accepted_by: Mapped[str] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


# ── Pull Request Record ──

class PullRequestRecord(Base):
    __tablename__ = "pull_request_records"
    __table_args__ = (
        UniqueConstraint('registration_id', 'pr_number', name='uq_pr_record_reg_pr'),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    registration_id: Mapped[int] = mapped_column(Integer, nullable=False)
    pr_number: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=True)
    state: Mapped[str] = mapped_column(String, nullable=True)
    head_sha: Mapped[str] = mapped_column(String, nullable=True)
    author: Mapped[str] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))


# ── Job (one analysis of one commit) ──

class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    delivery_id: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    repo_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    pr_number: Mapped[int] = mapped_column(Integer, nullable=False)
    head_sha: Mapped[str] = mapped_column(String, nullable=False)
    base_ref: Mapped[str] = mapped_column(String, nullable=False)
    check_name: Mapped[str] = mapped_column(String, nullable=False)
    check_run_id: Mapped[int] = mapped_column(BigInteger, nullable=True)
    actor: Mapped[str] = mapped_column(String, nullable=True)  # who pushed or opened; None if not known
    from_fork: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="queued", index=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lease_until: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    finished_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)


# ── Guard (a remembered test that proved a fix) ──

class GuardRecord(Base):
    """Where to find the test, not the test itself: SafeLane keeps no copy of a repository's code."""
    __tablename__ = "guards"
    __table_args__ = (UniqueConstraint('repo_id', 'test', 'commit', 'pr_number', name='uq_guard'),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    repo_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    test: Mapped[str] = mapped_column(String, nullable=False)
    commit: Mapped[str] = mapped_column(String, nullable=False)
    blob: Mapped[str] = mapped_column(String, nullable=False)  # git's id of the test file's content
    pr_number: Mapped[int] = mapped_column(Integer, nullable=False)
    note: Mapped[str] = mapped_column(String, nullable=True)
    areas_json: Mapped[str] = mapped_column(Text, nullable=True)  # the files that fix changed
    status: Mapped[str] = mapped_column(String, nullable=False, default="pending")  # pending | active | retired
    retired_by: Mapped[str] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


# ── Activity Event ──

class ActivityEvent(Base):
    __tablename__ = "activity_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    registration_id: Mapped[int] = mapped_column(Integer, nullable=True)
    event_type: Mapped[str] = mapped_column(String, nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


# ── Database initialization ──

async def init_db():
    """Initialize database: create tables and run migrations."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    
    # Run migrations to add missing columns to existing tables
    from platform_app.server.services.migrations import add_missing_columns
    await add_missing_columns()


# ── User CRUD ──

async def upsert_user(github_id: int, github_username: str, encrypted_token: str | None = None) -> User:
    async with async_session() as session:
        result = await session.execute(select(User).where(User.github_id == github_id))
        user = result.scalars().first()
        if user:
            user.github_username = github_username
            if encrypted_token:
                user.encrypted_token = encrypted_token
            user.updated_at = datetime.now(timezone.utc)
        else:
            user = User(
                github_id=github_id,
                github_username=github_username,
                encrypted_token=encrypted_token,
            )
            session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


async def get_user_by_github_id(github_id: int) -> User | None:
    async with async_session() as session:
        result = await session.execute(select(User).where(User.github_id == github_id))
        return result.scalars().first()


# ── Registration CRUD ──

async def upsert_app_repo(installation_id: int, github_repo_id: int, owner: str, repo: str) -> Registration:
    """Record a repository the App is installed on. GitHub's id is the key, so a rename or a
    transfer updates the row, and a new repository under an old name does not inherit its history."""
    values = {"installation_id": installation_id, "owner": owner, "repo": repo, "is_active": True}
    for attempt in range(2):
        async with async_session() as session:
            reg = (await session.execute(select(Registration).where(Registration.github_repo_id == github_repo_id))).scalars().first()
            if not reg:
                reg = Registration(github_repo_id=github_repo_id)
                session.add(reg)
            for name, value in values.items():
                setattr(reg, name, value)
            try:
                await session.commit()
            except IntegrityError:  # a second event inserted it first
                if attempt:
                    raise
                continue
            await session.refresh(reg)
            return reg


async def deactivate_app_repos(installation_id: int, github_repo_ids: list[int] | None = None) -> None:
    async with async_session() as session:
        query = update(Registration).where(Registration.installation_id == installation_id)
        if github_repo_ids is not None:
            query = query.where(Registration.github_repo_id.in_(github_repo_ids))
        await session.execute(query.values(is_active=False))
        await session.commit()


async def list_app_repos(github_repo_ids: set[int]) -> list[Registration]:
    async with async_session() as session:
        result = await session.execute(select(Registration).where(
            Registration.github_repo_id.in_(github_repo_ids), Registration.is_active == True).order_by(Registration.id))
        return list(result.scalars().all())


async def set_gate_status(reg_id: int, status: str) -> None:
    async with async_session() as session:
        await session.execute(update(Registration).where(Registration.id == reg_id).values(gate_status=status))
        await session.commit()


async def list_active_app_repos() -> list[Registration]:
    async with async_session() as session:
        return list((await session.execute(select(Registration).where(
            Registration.is_active == True, Registration.installation_id.is_not(None)).order_by(Registration.id))).scalars())


async def take_user_token(github_id: int) -> str | None:
    """Remove and return a user's stored sign-in token."""
    async with async_session() as session:
        user = (await session.execute(select(User).where(User.github_id == github_id))).scalars().first()
        token = user.encrypted_token if user else None
        if token:
            user.encrypted_token = None
            await session.commit()
        return token


async def mark_accepted(registration_id: int, pr_number: int, head_sha: str, who: str) -> None:
    async with async_session() as session:
        await session.execute(update(AnalysisRecord).where(
            AnalysisRecord.registration_id == registration_id, AnalysisRecord.pr_number == pr_number,
            AnalysisRecord.head_sha == head_sha).values(accepted_by=who))
        await session.commit()


async def get_registration_by_id(reg_id: int) -> Registration | None:
    async with async_session() as session:
        result = await session.execute(select(Registration).where(Registration.id == reg_id))
        return result.scalars().first()


# ── Analysis Record CRUD ──

async def save_analysis_record(
    registration_id: int | None,
    pr_number: int,
    head_sha: str | None,
    report,
    tests: dict | None = None,
    decision: str | None = None,
) -> AnalysisRecord:
    """Store the analysis for a commit, replacing an earlier result for the same commit."""
    values = dict(
        confidence_score=report.confidence_score,
        decision=decision or report.decision,
        risk_brief=report.risk_brief,
        rollback_playbook=report.rollback_playbook,
        evidence_json=json.dumps([er.model_dump() for er in report.evidence_results]),
        security_findings_json=json.dumps([sf.model_dump() for sf in report.security_findings]),
        tests_json=json.dumps(tests) if tests else None,
        accepted_by=None,
    )
    async with async_session() as session:
        record = None
        if registration_id is not None and head_sha:
            record = (await session.execute(select(AnalysisRecord).where(
                AnalysisRecord.registration_id == registration_id,
                AnalysisRecord.pr_number == pr_number,
                AnalysisRecord.head_sha == head_sha,
            ))).scalars().first()
        if record:
            for name, value in values.items():
                setattr(record, name, value)
        else:
            record = AnalysisRecord(registration_id=registration_id, pr_number=pr_number, head_sha=head_sha, **values)
            session.add(record)
        await session.commit()
        await session.refresh(record)
        return record


async def get_analysis_records(registration_id: int, limit: int = 20) -> list[AnalysisRecord]:
    async with async_session() as session:
        result = await session.execute(
            select(AnalysisRecord)
            .where(AnalysisRecord.registration_id == registration_id)
            .order_by(AnalysisRecord.created_at.desc())
            .limit(limit)
        )
        return list(result.scalars().all())


async def get_analysis_by_pr(registration_id: int, pr_number: int) -> AnalysisRecord | None:
    async with async_session() as session:
        result = await session.execute(
            select(AnalysisRecord)
            .where(
                AnalysisRecord.registration_id == registration_id,
                AnalysisRecord.pr_number == pr_number,
            )
            .order_by(AnalysisRecord.created_at.desc())
        )
        return result.scalars().first()


# ── Pull Request Record CRUD ──

async def save_pr_record(**kwargs) -> PullRequestRecord:
    """Insert or update the single row for (registration, PR number)."""
    key = (
        PullRequestRecord.registration_id == kwargs["registration_id"],
        PullRequestRecord.pr_number == kwargs["pr_number"],
    )
    for attempt in range(2):
        async with async_session() as session:
            record = (await session.execute(
                select(PullRequestRecord).where(*key).order_by(PullRequestRecord.id)
            )).scalars().first()
            if record:
                for name, value in kwargs.items():
                    setattr(record, name, value)
            else:
                record = PullRequestRecord(**kwargs)
                session.add(record)
            try:
                await session.commit()
            except IntegrityError:  # a concurrent sync inserted it first
                if attempt:
                    raise
                continue
            await session.refresh(record)
            return record


async def get_pr_record(registration_id: int, pr_number: int) -> PullRequestRecord | None:
    async with async_session() as session:
        return (await session.execute(select(PullRequestRecord).where(
            PullRequestRecord.registration_id == registration_id, PullRequestRecord.pr_number == pr_number))).scalars().first()


async def get_pr_records(registration_id: int, limit: int = 20) -> list[PullRequestRecord]:
    async with async_session() as session:
        result = await session.execute(
            select(PullRequestRecord)
            .where(PullRequestRecord.registration_id == registration_id)
            .order_by(PullRequestRecord.created_at.desc())
            .limit(limit)
        )
        return list(result.scalars().all())


# ── Activity Event CRUD ──

async def save_activity_event(registration_id: int | None, event_type: str, payload: dict | None = None) -> ActivityEvent:
    async with async_session() as session:
        event = ActivityEvent(
            registration_id=registration_id,
            event_type=event_type,
            payload_json=json.dumps(payload) if payload else None,
        )
        session.add(event)
        await session.commit()
        await session.refresh(event)
        return event

