"""The regression memory of each repository.

A test that proved a fix is stored as "pending" while its pull request is open and becomes active
when that pull request is merged into the default branch. From then on it is replayed on every
change, until an admin retires it or accepts a change that it no longer fits.
"""
from __future__ import annotations

import json

from sqlalchemy import delete, func, select, update

from platform_app.server.services import db
from platform_app.server.services.db import GuardRecord

MAX_ACTIVE = 500  # per repository


async def listing(repo_id: int, status: str = "active") -> list[GuardRecord]:
    async with db.async_session() as session:
        return list((await session.execute(select(GuardRecord).where(
            GuardRecord.repo_id == repo_id, GuardRecord.status == status).order_by(GuardRecord.id))).scalars())


async def get(repo_id: int, guard_id: int) -> GuardRecord | None:
    async with db.async_session() as session:
        guard = await session.get(GuardRecord, guard_id)
        return guard if guard and guard.repo_id == repo_id else None


async def propose(repo_id: int, pr_number: int, commit: str, note: str, areas: list[str], tests: dict[str, str]) -> None:
    """Replace what this pull request would teach. `tests` maps each test to its file's blob id."""
    async with db.async_session() as session:
        await session.execute(delete(GuardRecord).where(
            GuardRecord.repo_id == repo_id, GuardRecord.pr_number == pr_number, GuardRecord.status == "pending"))
        known = set((await session.execute(select(GuardRecord.test).where(
            GuardRecord.repo_id == repo_id, GuardRecord.commit == commit, GuardRecord.pr_number == pr_number))).scalars())
        session.add_all(GuardRecord(repo_id=repo_id, test=t, commit=commit, blob=blob, pr_number=pr_number, note=note[:200],
                                    areas_json=json.dumps(areas[:200])) for t, blob in tests.items() if t not in known)
        await session.commit()


async def settle(repo_id: int, pr_number: int, head_sha: str, merged_into_default: bool) -> None:
    """A pull request was closed. Keep what it taught if it was merged at the commit that was analysed."""
    async with db.async_session() as session:
        mine = (GuardRecord.repo_id == repo_id, GuardRecord.pr_number == pr_number, GuardRecord.status == "pending")
        if merged_into_default:
            active = (await session.execute(select(func.count(GuardRecord.id)).where(
                GuardRecord.repo_id == repo_id, GuardRecord.status == "active"))).scalar() or 0
            ids = list((await session.execute(select(GuardRecord.id).where(*mine, GuardRecord.commit == head_sha)
                                              .order_by(GuardRecord.id).limit(max(0, MAX_ACTIVE - active)))).scalars())
            # Two pull requests can carry the same commit; remember its tests once.
            twin = select(GuardRecord.test).where(GuardRecord.repo_id == repo_id, GuardRecord.commit == head_sha, GuardRecord.status == "active")
            await session.execute(update(GuardRecord).where(GuardRecord.id.in_(ids), GuardRecord.test.not_in(twin)).values(
                status="active").execution_options(synchronize_session=False))
        await session.execute(delete(GuardRecord).where(*mine))
        await session.commit()


async def retire(repo_id: int, guard_ids: list[int], who: str) -> int:
    async with db.async_session() as session:
        done = await session.execute(update(GuardRecord).where(
            GuardRecord.repo_id == repo_id, GuardRecord.id.in_(guard_ids), GuardRecord.status == "active")
            .values(status="retired", retired_by=who))
        await session.commit()
        return done.rowcount


async def pending_prs() -> dict[int, set[int]]:
    """Repository -> pull requests that still have something to teach."""
    async with db.async_session() as session:
        rows = (await session.execute(select(GuardRecord.repo_id, GuardRecord.pr_number).where(
            GuardRecord.status == "pending").distinct())).all()
    found: dict[int, set[int]] = {}
    for repo_id, pr_number in rows:
        found.setdefault(repo_id, set()).add(pr_number)
    return found


async def close_pr(repo_id: int, pr: dict) -> None:
    """Settle a closed pull request, and retire what an admin knowingly accepted breaking in it."""
    default = pr["base"]["ref"] == (pr["base"].get("repo") or {}).get("default_branch")
    merged = bool(pr.get("merged")) and default
    teaches = sum(g.pr_number == pr["number"] for g in await listing(repo_id, "pending"))
    if merged and len(await listing(repo_id)) + teaches > MAX_ACTIVE:
        await db.save_activity_event(repo_id, "memory_full", {"pr": pr["number"], "limit": MAX_ACTIVE})
    await settle(repo_id, pr["number"], pr["head"]["sha"], merged)
    analysis = await db.get_analysis_by_pr(repo_id, pr["number"])
    if merged and analysis and analysis.accepted_by and analysis.head_sha == pr["head"]["sha"] and analysis.tests_json:
        ids = [g["id"] for name in ("returned", "unclear")  # never "unread": that was not the change's doing
               for g in json.loads(analysis.tests_json).get(name, []) if g.get("id")]
        if ids and await retire(repo_id, ids, analysis.accepted_by):
            await db.save_activity_event(repo_id, "guards_retired", {"by": analysis.accepted_by, "pr": pr["number"], "guards": ids})
