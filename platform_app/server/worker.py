"""Analyse queued pull requests and report each one as a GitHub check.

    python -m platform_app.run_worker

The change is read with git, at the exact commits named in the job, so very large pull requests
are not cut short. With RUN_REPO_TESTS=true the repository's tests also run before and after the
change, in the gVisor sandbox. The sandbox never receives a token, a key or the network.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from platform_app.server.routers.webhooks import CHECK, check_name, is_fork
from platform_app.server.services import db, guards, jobs
from platform_app.server.services.github_app import (
    CHECKS, READ, REQUIRED, AppConfig, GitHubError, branch_info, gate_status, git_environment, load_config, repo_token, request,
)
from safelane import diffs
from safelane.ai.config import state_dir
from safelane.contracts import PRPayload, RepoContext, VerdictReport
from safelane.core.check import diff_commits
from safelane.core.memory import Guard, is_test_path
from safelane.core.testrun import Comparison, compare_commits
from safelane.core.workspace import git, git_bytes
from safelane.fabric.controller import orchestrate
from safelane.fabric.inputs import plain

logger = logging.getLogger("safelane.worker")

GIT_BASE = "https://github.com"
FETCH_SECONDS = 180
SWEEP_SECONDS = 600
MAX_ANNOTATIONS = 50  # GitHub's limit per request


def run_tests_enabled() -> bool:
    return os.environ.get("RUN_REPO_TESTS", "false").lower() == "true"


def daily_limit() -> int:
    return int(os.environ.get("MAX_RUNS_PER_REPO_PER_DAY", "200"))


class Outdated(Exception):
    """The pull request moved on; this commit no longer needs an answer."""


@dataclass
class Outcome:
    conclusion: str  # success | failure
    title: str
    lines: list[str] = field(default_factory=list)
    annotations: list[dict] = field(default_factory=list)


def fetch(full_name: str, commits: list[str], token: str, folder: Path) -> None:
    """Get just these commits into a bare repository. Nothing is checked out, so no file, filter
    or hook from the repository takes part."""
    env = git_environment(token)
    try:
        for args in (["init", "-q", "--bare", str(folder)],
                     ["-C", str(folder), "fetch", "-q", "--no-tags", "--depth=1", f"{GIT_BASE}/{full_name}.git", *commits]):
            subprocess.run(["git", *args], env=env, check=True, capture_output=True, timeout=FETCH_SECONDS)
    except subprocess.TimeoutExpired as e:
        raise GitHubError("Downloading the change took too long.") from e
    except subprocess.CalledProcessError as e:
        raise GitHubError(f"Could not download the change (git exited with {e.returncode}).") from e


def load_guards(full_name: str, records: list[db.GuardRecord], blobs: dict[str, str], head: str, token: str, folder: Path) -> list[Guard]:
    """Read the remembered tests from git. Most are unchanged in this commit and already here; the
    older versions of changed ones are fetched from the commits that taught them."""
    path = {r.id: r.test.split("::", 1)[0] for r in records}
    source = {r.id: head if blobs.get(path[r.id]) == r.blob else r.commit for r in records}
    missing = sorted({c for c in source.values() if c != head})
    for i in range(0, len(missing), 50):
        try:
            fetch(full_name, missing[i:i + 50], token, folder)
        except GitHubError:
            for commit in missing[i:i + 50]:  # one unavailable commit must not take the others with it
                try:
                    fetch(full_name, [commit], token, folder)
                except GitHubError as e:
                    logger.warning("Could not fetch a remembered test: %s", e)  # it is then reported as not checked
    found = []
    for r in records:
        try:
            text = git_bytes(folder, "cat-file", "blob", f"{source[r.id]}:{path[r.id]}")
        except RuntimeError:
            text = None
        found.append(Guard(r.test, text, r.note or f"PR #{r.pr_number}", str(r.id)))
    return found


def decide(report: VerdictReport, tests: Comparison | None) -> Outcome:
    """Combine the results. GitHub counts "neutral" and "skipped" as passing, so everything that
    is not a complete pass is a failure."""
    reasons = [f"Not analysed: {plain(x)}" for x in report.not_analysed]
    blocked = report.decision == "blocked"
    lines = [f"{f.severity}: {plain(f.evidence)} (`{plain(f.file or 'unknown')}`)" for f in report.security_findings]
    lines += [f"{r.label}: {plain(x)}" for r in report.evidence_results if r.status != "pass" and r.analysed for x in r.findings[:10]]
    if tests:
        memory = tests.replay
        for g in memory.returned:
            lines.append(f"A fixed bug is back: {plain(g.note or 'unnamed')} (`{plain(g.test)}` worked before this change)")
        for g in memory.forgotten:
            lines.append(f"Removed from the repository's memory: {plain(g.test)}")
        for g in memory.stale:
            lines.append(f"Outdated memory, not caused by this change: {plain(g.test)}")
        if memory.checked:
            lines.append(f"Memory: {memory.checked} remembered test(s) checked.")
        if tests.learned:
            lines.append(f"Proves a fix: {len(tests.learned)} test(s) fail without this change and pass with it. "
                         "They will be remembered once it is merged into the default branch."
                         + (f" {tests.learned_more} more were left out." if tests.learned_more else ""))
        if memory.checked >= guards.MAX_ACTIVE:
            lines.append("The memory is full, so new fixes are not remembered. Retire some entries in the dashboard.")
        worse = tests.exit_code == 1
        blocked |= worse
        lines.append(f"Tests: {len(tests.before.passed)} passed before, {len(tests.after.passed)} pass now.")
        if worse:
            lines += [f"Test broken: {plain(x)}" for x in tests.broken[:20]] + [f"Test gone or skipped: {plain(x)}" for x in tests.dropped[:20]]
        else:
            reasons += [f"Tests, {plain(x)}" for x in tests.not_analysed]
            if tests.exit_code != 0 and not tests.not_analysed:
                reasons.append("Tests: no clear result.")
    else:
        lines.append("Tests: not run by SafeLane.")
    if blocked:
        outcome = Outcome("failure", "Blocked")
    elif report.decision == "greenlight" and not reasons:  # the only way to pass
        outcome = Outcome("success", "No blocking problem found in the checks that ran")
    else:
        outcome = Outcome("failure", "Could not analyse everything")
    outcome.lines = reasons + lines
    for f in report.security_findings:
        path, _, line = (f.file or "").rpartition(":")
        if path and line.isdigit():
            outcome.annotations.append({"path": path, "start_line": int(line), "end_line": int(line), "message": plain(f.evidence),
                                        "annotation_level": "failure" if f.severity == "critical" else "warning"})
    return outcome


def _check_body(outcome: Outcome, gate: str | None, url: str | None) -> dict:
    summary = "\n".join(f"- {x}" for x in outcome.lines)[:60_000]
    if gate and gate != REQUIRED:
        summary = (f"> **This check cannot fully protect the branch yet:** {gate}. In the branch's rules, require `{CHECK}` from this "
                   f"App, and require branches to be up to date before merging.\n\n{summary}")
    summary += "\n\nSafeLane reports what it checked. A pass does not mean the change is secure."
    body = {"status": "completed", "conclusion": outcome.conclusion, "output": {
        "title": outcome.title, "summary": summary, "annotations": outcome.annotations[:MAX_ANNOTATIONS]}}
    if url:
        body["details_url"] = url
    if outcome.conclusion != "success":
        body["output"]["summary"] += ("\n\nAccepting applies to this commit only. If it is then merged, remembered tests it breaks or keeps from "
                                      "running are retired.")
        body["actions"] = [{"label": "Accept the risk", "identifier": "accept", "description": "Admins only. Retires memory it breaks."}]
    return body


async def _pull(token: str, name: str, job: db.Job) -> dict:
    """The PR as it is now. Raises Outdated unless this job still describes it."""
    pr = (await request(token, "GET", f"/repos/{name}/pulls/{job.pr_number}")).json()
    if pr["state"] != "open":
        raise Outdated
    base = pr["base"]["ref"]
    if (pr["head"]["sha"], base) != (job.head_sha, job.base_ref):
        # Events can arrive out of order. Make sure the current state gets its own job.
        await jobs.enqueue(f"follow-up:{job.id}", repo_id=job.repo_id, pr_number=job.pr_number, head_sha=pr["head"]["sha"],
                           base_ref=base, check_name=check_name(base, pr["base"]["repo"].get("default_branch")), from_fork=is_fork(pr))
        raise Outdated
    return pr


async def analyse(config: AppConfig, reg: db.Registration, job: db.Job, title: str, updated_at: str, token: str) -> tuple[Outcome, str | None]:
    name = f"{reg.owner}/{reg.repo}"
    # The branch as it is now. The PR's own record of its base can be older.
    tip = (await branch_info(token, name, job.base_ref))["commit"]["sha"]
    compared = (await request(token, "GET", f"/repos/{name}/compare/{tip}...{job.head_sha}", params={"per_page": 1})).json()
    start = compared["merge_base_commit"]["sha"]
    with tempfile.TemporaryDirectory(prefix="safelane-job-") as tmp:
        folder = Path(tmp, "repo.git")
        await asyncio.to_thread(fetch, name, [start, job.head_sha], token, folder)
        diff = await asyncio.to_thread(diff_commits, folder, start, job.head_sha)
        listing = await asyncio.to_thread(git, folder, "ls-tree", "-r", "-z", job.head_sha)
        blobs = {path: meta.split()[2] for meta, path in (e.split("\t", 1) for e in listing.split("\0") if e)}
        remembered = await guards.listing(reg.id)
        report = await orchestrate(
            PRPayload(pr_number=job.pr_number, repo=name, diff=diff, head_sha=job.head_sha, timestamp=updated_at,
                      changed_files=[c.path for c in diffs.parse(diff)]),
            RepoContext(registration_id=str(reg.id), owner=reg.owner, repo=reg.repo, paths=set(blobs),
                        fixes=[(g.pr_number, g.note or "", json.loads(g.areas_json or "[]")) for g in remembered],
                        rollback_strategy=reg.rollback_strategy or "branch"))
        tests = None
        if run_tests_enabled():
            known = await asyncio.to_thread(load_guards, name, remembered, blobs, job.head_sha, token, folder)
            tests = await asyncio.to_thread(compare_commits, folder, start, job.head_sha, state_dir(), known, True)
            areas = [c.path for c in diffs.parse(diff) if not is_test_path(c.path)]
            await guards.propose(reg.id, job.pr_number, job.head_sha, title, areas,
                                 {g.test: blobs[g.path] for g in tests.learned if g.path in blobs})
    gate = None
    if job.check_name == CHECK:
        gate = await gate_status(token, name, job.base_ref, job.check_name, config.app_id)
        await db.set_gate_status(reg.id, gate)
    outcome = decide(report, tests)
    await db.save_analysis_record(reg.id, job.pr_number, job.head_sha, report, tests={
        "before": len(tests.before.passed), "after": len(tests.after.passed), "broken": tests.broken[:100], "dropped": tests.dropped[:100],
        "flaky": sorted(tests.flaky)[:100], "not_analysed": tests.not_analysed, "verdict": tests.verdict,
        "remembered": tests.replay.checked, "learned": [g.test for g in tests.learned][:100],
        **{kind: [{"id": int(g.key) if g.key.isdigit() else None, "test": g.test, "note": g.note} for g in getattr(tests.replay, kind)][:100]
           for kind in ("returned", "unclear", "unread", "stale", "forgotten")}} if tests else None,
        decision={"success": "greenlight", "failure": "blocked" if outcome.title == "Blocked" else "inconclusive"}[outcome.conclusion])
    return outcome, gate


async def run_job(config: AppConfig, job: db.Job) -> None:
    """Take one job to an end. Whatever goes wrong, the check never ends as a pass."""
    reg = await db.get_registration_by_id(job.repo_id)
    if not reg or not reg.is_active or not reg.installation_id:
        return await jobs.finish(job.id, "superseded")
    runs = f"/repos/{reg.owner}/{reg.repo}/check-runs"
    url = f"{os.environ['FRONTEND_URL'].rstrip('/')}/repos/{reg.id}/prs/{job.pr_number}" if os.environ.get("FRONTEND_URL") else None
    gate = None
    try:
        token = await repo_token(config, reg.installation_id, reg.github_repo_id, READ)
        pr = await _pull(token, f"{reg.owner}/{reg.repo}", job)
        checks = await _start_check(config, reg, job, url)
        if await jobs.count_today(reg.id, job.from_fork) > daily_limit():
            outcome = Outcome("failure", "Daily limit reached", ["All of today's runs are used" + (" for pull requests from forks." if job.from_fork else ".") + " Re-run this check tomorrow."])
        else:
            outcome, gate = await analyse(config, reg, job, str(pr["title"]), pr["updated_at"], token)
        await request(checks, "PATCH", f"{runs}/{job.check_run_id}", json=_check_body(outcome, gate, url))
        await jobs.finish(job.id, "done")
    except Outdated:
        await jobs.finish(job.id, "superseded")
    except Exception as e:
        logger.exception("Job %s failed (attempt %s)", job.id, job.attempts)
        reason = str(e) if isinstance(e, GitHubError) else f"Internal error ({type(e).__name__})."
        if job.attempts < jobs.MAX_ATTEMPTS:
            await jobs.retry(job, reason)
        else:
            await report_failure(config, reg, job, reason)


async def _start_check(config: AppConfig, reg: db.Registration, job: db.Job, url: str | None) -> str:
    """Make sure the check exists on GitHub, and return a token that can complete it."""
    token = await repo_token(config, reg.installation_id, reg.github_repo_id, CHECKS)
    if not job.check_run_id:
        started = await request(token, "POST", f"/repos/{reg.owner}/{reg.repo}/check-runs", json={
            "name": job.check_name, "head_sha": job.head_sha, "status": "in_progress", "external_id": str(job.id),
            **({"details_url": url} if url else {})})
        job.check_run_id = started.json()["id"]
        await jobs.set_check_run(job.id, job.check_run_id)
    return token


async def report_failure(config: AppConfig, reg: db.Registration, job: db.Job, reason: str) -> None:
    """Tell GitHub the analysis failed. The job ends only once GitHub has the answer."""
    try:
        token = await _start_check(config, reg, job, None)
        await request(token, "PATCH", f"/repos/{reg.owner}/{reg.repo}/check-runs/{job.check_run_id}",
                      json=_check_body(Outcome("failure", "Could not analyse", [plain(reason)]), None, None))
    except Exception:
        logger.exception("Job %s: could not report the failure", job.id)
        if job.attempts < jobs.MAX_REPORTS:
            return await jobs.retry(job, reason)
    await jobs.finish(job.id, "failed", reason)


async def sweep(config: AppConfig) -> None:
    """Queue every open pull request that has no answer: those opened before the App was installed,
    and any whose event was lost while this server was down."""
    waiting = await guards.pending_prs()
    for reg in await db.list_active_app_repos():
        try:
            token = await repo_token(config, reg.installation_id, reg.github_repo_id, READ)
            for page in range(1, 11):
                prs = (await request(token, "GET", f"/repos/{reg.owner}/{reg.repo}/pulls",
                                     params={"state": "open", "per_page": 100, "page": page})).json()
                for pr in prs:
                    base, sha = pr["base"]["ref"], pr["head"]["sha"]
                    name = check_name(base, pr["base"]["repo"].get("default_branch"))
                    last = await jobs.latest_for_pr(reg.id, pr["number"], sha, name)
                    if last and last.status in ("queued", "running", "done"):
                        continue
                    # The date in the key allows one new try a day for a job that failed.
                    await jobs.enqueue(f"sweep:{reg.id}:{pr['number']}:{sha}:{name}:{jobs.now():%Y-%m-%d}", repo_id=reg.id,
                                       pr_number=pr["number"], head_sha=sha, base_ref=base, check_name=name, from_fork=is_fork(pr))
                    await db.save_pr_record(registration_id=reg.id, pr_number=pr["number"], title=str(pr["title"])[:500],
                                            state=pr["state"], head_sha=sha, author=(pr.get("user") or {}).get("login"))
                if len(prs) < 100:
                    break
            for number in waiting.get(reg.id, ()):  # the event that closed it may have been lost
                pr = (await request(token, "GET", f"/repos/{reg.owner}/{reg.repo}/pulls/{number}")).json()
                if pr["state"] != "open":
                    await guards.close_pr(reg.id, pr)
        except Exception as e:  # one repository must not stop the others
            logger.warning("Sweep of %s/%s failed: %s", reg.owner, reg.repo, e)


async def _keep_lease(job_id: int) -> None:
    while True:
        await asyncio.sleep(60)
        await jobs.extend(job_id)


async def step(config: AppConfig) -> bool:
    """Run the next job, if there is one."""
    job = await jobs.claim()
    if not job:
        return False
    if job.attempts > jobs.MAX_ATTEMPTS:  # analysing it failed or took a worker down every time
        reg = await db.get_registration_by_id(job.repo_id)
        if reg and reg.is_active:
            await report_failure(config, reg, job, job.error or "The worker stopped while running this job.")
        else:
            await jobs.finish(job.id, "superseded")
        return True
    lease = asyncio.create_task(_keep_lease(job.id))
    try:
        await run_job(config, job)
    finally:
        lease.cancel()
    return True


async def loop() -> None:
    config = load_config()
    if not config:
        raise SystemExit("The GitHub App is not set up. Run: python -m platform_app.setup_github_app")
    logger.info("Worker started. Repository tests: %s", "on" if run_tests_enabled() else "off")
    next_sweep = 0.0
    while True:
        try:
            if time.monotonic() >= next_sweep:
                next_sweep = time.monotonic() + SWEEP_SECONDS
                await sweep(config)
            busy = await step(config)
        except Exception:
            logger.exception("Worker step failed")
            busy = False
        if not busy:
            await asyncio.sleep(2)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s:%(name)s:%(message)s", stream=sys.stdout)
    if run_tests_enabled():
        from safelane.core.sandbox import self_test
        await asyncio.to_thread(self_test)  # refuse to start rather than fail every pull request
    await db.init_db()
    await loop()


if __name__ == "__main__":
    asyncio.run(main())
