"""Analyse queued pull requests and report each one as a GitHub check.

    python -m platform_app.server.worker

The change is read with git, at the exact commits named in the job, so very large pull requests
are not cut short. With RUN_REPO_TESTS=true the repository's tests also run before and after the
change, in the gVisor sandbox. The sandbox never receives a token, a key or the network.
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from platform_app.server.routers.webhooks import CHECK, check_name
from platform_app.server.services import db, jobs
from platform_app.server.services.github_app import (
    CHECKS, READ, AppConfig, GitHubError, gate_status, git_environment, load_config, repo_token, request,
)
from safelane import diffs
from safelane.ai.config import state_dir
from safelane.contracts import PRPayload, RepoContext, VerdictReport
from safelane.core.check import diff_commits
from safelane.core.testrun import Comparison, compare_commits
from safelane.core.workspace import git
from safelane.fabric.controller import orchestrate
from safelane.fabric.inputs import plain

logger = logging.getLogger("safelane.worker")

GIT_BASE = "https://github.com"
FETCH_SECONDS = 180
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


def decide(report: VerdictReport, tests: Comparison | None) -> Outcome:
    """Combine the results. GitHub counts "neutral" and "skipped" as passing, so everything that
    is not a complete pass is a failure."""
    reasons = [f"Not analysed: {plain(x)}" for x in report.not_analysed]
    blocked = report.decision == "blocked"
    lines = [f"{f.severity}: {plain(f.evidence)} (`{plain(f.file or 'unknown')}`)" for f in report.security_findings]
    lines += [f"{r.label}: {plain(x)}" for r in report.evidence_results if r.status != "pass" and r.analysed for x in r.findings[:10]]
    if tests:
        fair = tests.exit_code == 1
        blocked |= fair
        lines.append(f"Tests: {len(tests.before.passed)} passed before, {len(tests.after.passed)} pass now.")
        if fair:
            lines += [f"Test broken: {plain(x)}" for x in tests.broken[:20]] + [f"Test gone or skipped: {plain(x)}" for x in tests.dropped[:20]]
        else:
            reasons += [f"Tests, {plain(x)}" for x in tests.not_analysed]
    else:
        lines.append("Tests: not run by SafeLane.")
    if blocked:
        outcome = Outcome("failure", "Blocked")
    elif report.decision == "inconclusive" or reasons:
        outcome = Outcome("failure", "Could not analyse everything")
    else:
        outcome = Outcome("success", "No blocking problem found in the checks that ran")
    outcome.lines = reasons + lines
    for f in report.security_findings:
        path, _, line = (f.file or "").rpartition(":")
        if path and line.isdigit():
            outcome.annotations.append({"path": path, "start_line": int(line), "end_line": int(line), "message": plain(f.evidence),
                                        "annotation_level": "failure" if f.severity == "critical" else "warning"})
    return outcome


def _check_body(outcome: Outcome, gate: str | None, url: str | None) -> dict:
    summary = "\n".join(f"- {x}" for x in outcome.lines)[:60_000]
    if gate and gate != "required":
        summary = f"> **This check cannot stop a merge yet** ({gate}). Require it in the branch's rules.\n\n{summary}"
    summary += "\n\nSafeLane reports what it checked. A pass does not mean the change is secure."
    body = {"status": "completed", "conclusion": outcome.conclusion, "output": {
        "title": outcome.title, "summary": summary, "annotations": outcome.annotations[:MAX_ANNOTATIONS]}}
    if url:
        body["details_url"] = url
    if outcome.conclusion != "success":
        body["actions"] = [{"label": "Accept the risk", "identifier": "accept", "description": "Admins only. For this commit only."}]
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
                           base_ref=base, check_name=check_name(base, pr["base"]["repo"].get("default_branch")))
        raise Outdated
    return pr


async def analyse(config: AppConfig, reg: db.Registration, job: db.Job, pr: dict, token: str) -> tuple[Outcome, str | None]:
    name = f"{reg.owner}/{reg.repo}"
    compared = (await request(token, "GET", f"/repos/{name}/compare/{pr['base']['sha']}...{job.head_sha}", params={"per_page": 1})).json()
    start = compared["merge_base_commit"]["sha"]
    with tempfile.TemporaryDirectory(prefix="safelane-job-") as tmp:
        folder = Path(tmp, "repo.git")
        await asyncio.to_thread(fetch, name, [start, job.head_sha], token, folder)
        diff = await asyncio.to_thread(diff_commits, folder, start, job.head_sha)
        listing = await asyncio.to_thread(git, folder, "ls-tree", "-r", "-z", "--name-only", job.head_sha)
        report = await orchestrate(
            PRPayload(pr_number=job.pr_number, repo=name, diff=diff, head_sha=job.head_sha, timestamp=pr["updated_at"],
                      changed_files=[c.path for c in diffs.parse(diff)]),
            RepoContext(registration_id=str(reg.id), owner=reg.owner, repo=reg.repo, paths=set(listing.split("\0")),
                        rollback_strategy=reg.rollback_strategy or "branch"))
        tests = await asyncio.to_thread(compare_commits, folder, start, job.head_sha, state_dir()) if run_tests_enabled() else None
    gate = None
    if job.check_name == CHECK:
        gate = await gate_status(token, name, job.base_ref, job.check_name, config.app_id)
        await db.set_gate_status(reg.id, gate)
    outcome = decide(report, tests)
    await db.save_analysis_record(reg.id, job.pr_number, job.head_sha, report, tests={
        "before": len(tests.before.passed), "after": len(tests.after.passed), "broken": tests.broken[:100], "dropped": tests.dropped[:100],
        "flaky": sorted(tests.flaky)[:100], "not_analysed": tests.not_analysed, "verdict": tests.verdict} if tests else None,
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
        checks = await repo_token(config, reg.installation_id, reg.github_repo_id, CHECKS)
        if not job.check_run_id:
            started = await request(checks, "POST", runs, json={
                "name": job.check_name, "head_sha": job.head_sha, "status": "in_progress", "external_id": str(job.id),
                **({"details_url": url} if url else {})})
            job.check_run_id = started.json()["id"]
            await jobs.set_check_run(job.id, job.check_run_id)
        if await jobs.count_today(reg.id) > daily_limit():
            outcome = Outcome("failure", "Daily limit reached", ["This repository used all of today's runs. Re-run this check tomorrow."])
        else:
            outcome, gate = await analyse(config, reg, job, pr, token)
        await request(checks, "PATCH", f"{runs}/{job.check_run_id}", json=_check_body(outcome, gate, url))
        await jobs.finish(job.id, "done")
    except Outdated:
        await jobs.finish(job.id, "superseded")
    except Exception as e:
        logger.exception("Job %s failed (attempt %s)", job.id, job.attempts)
        if job.attempts < jobs.MAX_ATTEMPTS:
            return await jobs.retry(job, type(e).__name__)
        reason = str(e) if isinstance(e, GitHubError) else f"Internal error ({type(e).__name__})."
        await jobs.finish(job.id, "failed", reason)
        if job.check_run_id:
            checks = await repo_token(config, reg.installation_id, reg.github_repo_id, CHECKS)
            await request(checks, "PATCH", f"{runs}/{job.check_run_id}",
                          json=_check_body(Outcome("failure", "Could not analyse", [plain(reason)]), None, url))


async def _keep_lease(job_id: int) -> None:
    while True:
        await asyncio.sleep(60)
        await jobs.extend(job_id)


async def step(config: AppConfig) -> bool:
    """Run the next job, if there is one."""
    job = await jobs.claim()
    if not job:
        return False
    if job.attempts > jobs.MAX_ATTEMPTS:  # it took a worker down every time
        await jobs.finish(job.id, "failed", "The worker stopped while running this job.")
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
    while True:
        try:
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
