"""Receive events for the GitHub App.

One secret, known only to GitHub and this server, signs every event; repository owners never see
it. So the installation and repository named in an event can be believed, which makes installing
the App on a repository the proof that its owner agreed.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os

from fastapi import APIRouter, HTTPException, Request

from platform_app.server.services import db, guards, jobs
from platform_app.server.services.github_app import CHECKS, READ, AppConfig, GitHubError, load_config, repo_token, request as github

logger = logging.getLogger("safelane.webhooks")
router = APIRouter()

CHECK = "SafeLane"
MAX_BODY = 26 * 1024 * 1024  # GitHub sends at most 25 MB


def check_name(base_ref: str | None, default_branch: str | None) -> str:
    """A check belongs to a commit, not to a PR. With one shared name, a PR into a side branch
    could earn a pass that also unlocks the same commit for the main branch. So only PRs into
    the default branch use the plain name that the default branch should require."""
    return CHECK if base_ref and base_ref == default_branch else f"{CHECK} ({base_ref or 'unknown base'})"


def is_fork(pr: dict) -> bool:
    return (pr["head"].get("repo") or {}).get("id") != (pr["base"].get("repo") or {}).get("id")


async def _read_body(request: Request) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            raise HTTPException(status_code=413, detail="Too large")
    return bytes(body)


@router.post("/webhooks/github")
async def receive(request: Request):
    try:
        config = load_config()
    except (GitHubError, OSError, ValueError) as e:
        logger.error("GitHub App settings are incomplete: %s", e)
        config = None
    if not config:
        raise HTTPException(status_code=503, detail="The GitHub App is not set up")
    body = await _read_body(request)
    expected = "sha256=" + hmac.new(config.webhook_secret.encode(), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(request.headers.get("x-hub-signature-256", "").encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Invalid signature")
    event, delivery = request.headers.get("x-github-event", ""), request.headers.get("x-github-delivery", "")
    try:
        data = json.loads(body)
        handler = HANDLERS.get(event)
        return {"status": await handler(config, data, delivery) if handler and delivery else "ignored"}
    except (KeyError, TypeError, AttributeError, ValueError) as e:
        raise HTTPException(status_code=400, detail=f"Unexpected {event} event") from e


async def _repo(data: dict) -> db.Registration:
    repo = data["repository"]
    return await db.upsert_app_repo(data["installation"]["id"], repo["id"], repo["owner"]["login"], repo["name"])


async def _pull_request(config: AppConfig, data: dict, delivery: str) -> str:
    action, pr = data["action"], data["pull_request"]
    reg = await _repo(data)
    await db.save_pr_record(registration_id=reg.id, pr_number=pr["number"], title=str(pr["title"])[:500], state=pr["state"],
                            head_sha=pr["head"]["sha"], author=pr["user"]["login"])
    if action == "closed":
        await guards.close_pr(reg.id, pr)
        return "ok"
    # "edited" matters only when the PR was pointed at another branch: that changes what it merges.
    retargeted = action == "edited" and "base" in (data.get("changes") or {})
    if action not in ("opened", "synchronize", "reopened") and not retargeted:
        return "ignored"
    base = pr["base"]["ref"]
    job = await jobs.enqueue(delivery, repo_id=reg.id, pr_number=pr["number"], head_sha=pr["head"]["sha"], base_ref=base,
                             check_name=check_name(base, data["repository"].get("default_branch")),
                             actor=data["sender"]["login"], from_fork=is_fork(pr))
    return "queued" if job else "duplicate"


async def _again(old: db.Job, delivery: str) -> int | None:
    return await jobs.enqueue(delivery, repo_id=old.repo_id, pr_number=old.pr_number, head_sha=old.head_sha,
                              base_ref=old.base_ref, check_name=old.check_name, actor=old.actor, from_fork=old.from_fork)


async def _own_job(config: AppConfig, data: dict) -> tuple[db.Registration, db.Job] | None:
    """The job behind a check run, if the check is ours and belongs to this repository."""
    run = data["check_run"]
    if run["app"]["id"] != config.app_id or not str(run.get("external_id") or "").isdigit():
        return None
    reg, job = await _repo(data), await jobs.get(int(run["external_id"]))
    return (reg, job) if job and job.repo_id == reg.id and job.head_sha == run["head_sha"] else None


async def _check_run(config: AppConfig, data: dict, delivery: str) -> str:
    if data["action"] not in ("rerequested", "requested_action"):
        return "ignored"
    found = await _own_job(config, data)
    if not found:
        return "ignored"
    reg, job = found
    if data["action"] == "rerequested":
        return "queued" if await _again(job, delivery) else "duplicate"
    if data["requested_action"]["identifier"] != "accept":
        return "ignored"
    return await _accept(config, reg, job, data["check_run"], data["sender"])


async def _accept(config: AppConfig, reg: db.Registration, job: db.Job, run: dict, sender: dict) -> str:
    """A person takes responsibility for this commit. It is recorded, named in the check, and
    gone with the next commit."""
    who = sender["login"]
    if sender.get("type") != "User" or run["status"] != "completed":
        return "refused"
    try:
        token = await repo_token(config, reg.installation_id, reg.github_repo_id, CHECKS)
        role = (await github(token, "GET", f"/repos/{reg.owner}/{reg.repo}/collaborators/{who}/permission")).json()
        involved = await _involved(config, reg, job)
        own = who in involved
        second = os.environ.get("REQUIRE_SECOND_PERSON", "false").lower() == "true"
        if role.get("permission") != "admin" or (second and (own or None in involved)):
            await db.save_activity_event(reg.id, "accept_refused", {"by": who, "sha": job.head_sha, "pr": job.pr_number})
            return "refused"
        # Recorded first: an acceptance that could not be written down must not happen.
        await db.save_activity_event(reg.id, "accepted", {"by": who, "own_change": own, "sha": job.head_sha,
                                                          "pr": job.pr_number, "was": run["output"]["title"]})
        await db.mark_accepted(reg.id, job.pr_number, job.head_sha, who)
        await github(token, "PATCH", f"/repos/{reg.owner}/{reg.repo}/check-runs/{run['id']}", json={
            "conclusion": "success", "actions": [], "output": {
                "title": f"Accepted by {who}" + (", who also wrote the change" if own else ""),
                "summary": f"SafeLane did not pass this commit. {who} accepted the risk for this commit only.\n\n"
                           f"Before that: **{run['output']['title']}**"}})
    except GitHubError as e:
        logger.error("Could not accept: %s", e)
        return "failed"
    return "accepted"


async def _involved(config: AppConfig, reg: db.Registration, job: db.Job) -> set[str | None]:
    """Everyone with a hand in this commit: who pushed it, who opened a pull request with it, and
    who wrote the commits. None means someone is unknown."""
    token = await repo_token(config, reg.installation_id, reg.github_repo_id, READ)
    repo = f"/repos/{reg.owner}/{reg.repo}"
    people: set[str | None] = set(await jobs.actors(reg.id, job.head_sha))
    for pr in (await github(token, "GET", f"{repo}/commits/{job.head_sha}/pulls", params={"per_page": 100})).json():
        people.add((pr.get("user") or {}).get("login"))
    commits = (await github(token, "GET", f"{repo}/pulls/{job.pr_number}/commits", params={"per_page": 100})).json()
    for commit in commits:
        people.add((commit.get("author") or {}).get("login"))
    if len(commits) == 100:
        people.add(None)  # there may be more
    return people


async def _check_suite(config: AppConfig, data: dict, delivery: str) -> str:
    if data["action"] != "rerequested" or data["check_suite"]["app"]["id"] != config.app_id:
        return "ignored"
    reg = await _repo(data)
    old = await jobs.latest_for_commit(reg.id, data["check_suite"]["head_sha"])
    return "queued" if [await _again(j, f"{delivery}:{j.id}") for j in old] else "ignored"


async def _installation(config: AppConfig, data: dict, delivery: str) -> str:
    iid, action = data["installation"]["id"], data["action"]
    if action in ("deleted", "suspend"):
        await db.deactivate_app_repos(iid)
    elif action in ("created", "unsuspend", "new_permissions_accepted"):
        await _add(iid, data.get("repositories") or [])
    return "ok"


async def _installation_repositories(config: AppConfig, data: dict, delivery: str) -> str:
    iid = data["installation"]["id"]
    await _add(iid, data.get("repositories_added") or [])
    removed = [r["id"] for r in data.get("repositories_removed") or []]
    if removed:
        await db.deactivate_app_repos(iid, removed)
    return "ok"


async def _add(installation_id: int, repos: list[dict]) -> None:
    for repo in repos:
        owner, name = repo["full_name"].split("/", 1)
        await db.upsert_app_repo(installation_id, repo["id"], owner, name)


async def _ping(config: AppConfig, data: dict, delivery: str) -> str:
    return "pong"


HANDLERS = {"ping": _ping, "pull_request": _pull_request, "check_run": _check_run, "check_suite": _check_suite,
            "installation": _installation, "installation_repositories": _installation_repositories}
