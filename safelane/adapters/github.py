import os
import hmac
import hashlib
import logging
import json
from typing import Optional

from fastapi import APIRouter, Request, BackgroundTasks, HTTPException, Header
from safelane.contracts import PRPayload, RepoContext
from safelane.fabric.controller import orchestrate
from safelane.fabric.publisher import publish_verdict, publish_commit_verdict, publish_status, status_context, status_for

logger = logging.getLogger('safelane.server')

router = APIRouter()


async def get_repo_context(repo: str) -> Optional[RepoContext]:
    """Resolve repository credentials from the database, falling back to env var for local dev."""
    if '/' not in repo:
        return None

    owner, repo_name = repo.split('/', 1)

    # Try database lookup first
    try:
        from platform_app.server.services.db import get_registration
        from platform_app.server.services.auth_service import decrypt_token

        registration = await get_registration(owner, repo_name)
        if registration and registration.is_active:
            token = decrypt_token(registration.encrypted_token)
            custom_holidays = None
            if registration.custom_holiday_dates:
                try:
                    custom_holidays = json.loads(registration.custom_holiday_dates)
                except (json.JSONDecodeError, TypeError):
                    custom_holidays = None

            return RepoContext(
                registration_id=str(registration.id),
                owner=owner,
                repo=repo_name,
                gh_token=token,
                rollback_strategy=registration.rollback_strategy or "branch",
                custom_holiday_dates=custom_holidays,
                deploy_window_start_utc=registration.deploy_window_start_utc,
                deploy_window_end_utc=registration.deploy_window_end_utc,
            )
    except Exception as e:
        logger.warning(f"DB lookup failed for {repo}, falling back to env: {e}")

    # Fallback to env var for local development / testing
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        return None
    return RepoContext(
        registration_id="env-fallback",
        owner=owner,
        repo=repo_name,
        gh_token=token,
    )


@router.get("/health")
async def health():
    return {"status": "ok", "service": "safelane"}


async def _run_analysis(payload: PRPayload, repo_context: RepoContext, context: str):
    try:
        report = await orchestrate(payload, repo_context)
        # The status comes first: it is what can hold the merge, the comment only explains it.
        if payload.head_sha:
            await publish_status(payload.repo, payload.head_sha, repo_context.gh_token, *status_for(report), context)
        await publish_verdict(report, payload.repo, payload.pr_number, repo_context.gh_token)

        # Persist analysis record to DB
        try:
            from platform_app.server.services.db import save_analysis_record
            await save_analysis_record(
                registration_id=int(repo_context.registration_id) if repo_context.registration_id and repo_context.registration_id.isdigit() else None,
                pr_number=payload.pr_number,
                head_sha=payload.head_sha,
                report=report,
            )
        except Exception as db_err:
            logger.warning(f"Failed to save analysis record: {db_err}")

    except Exception as e:
        logger.error(f"Analysis failed: {e}")
        if payload.head_sha:
            await publish_status(payload.repo, payload.head_sha, repo_context.gh_token, "error", "SafeLane could not complete the analysis", context)

async def _run_push_analysis(payload: PRPayload, repo_context: RepoContext):
    try:
        report = await orchestrate(payload, repo_context)
        
        target_url = "" # Can link to safelane dashboard
        await publish_commit_verdict(report, payload.repo, payload.head_sha, repo_context.gh_token, target_url)

        try:
            from platform_app.server.services.db import save_analysis_record
            await save_analysis_record(
                registration_id=int(repo_context.registration_id) if repo_context.registration_id and repo_context.registration_id.isdigit() else None,
                pr_number=0, # Push event
                head_sha=payload.head_sha,
                report=report,
            )
        except Exception as db_err:
            logger.warning(f"Failed to save analysis record for push: {db_err}")

    except Exception as e:
        logger.error(f"Push Analysis failed: {e}")

@router.post("/webhook/pr")
async def webhook_pr(
    request: Request,
    background_tasks: BackgroundTasks,
    x_hub_signature_256: Optional[str] = Header(None),
):
    body = await request.body()
    secret = os.environ.get("GITHUB_WEBHOOK_SECRET")

    if not secret:
        logger.error("GITHUB_WEBHOOK_SECRET is not set; refusing unverifiable webhook.")
        raise HTTPException(status_code=503, detail="Webhook verification is not configured")
    if not x_hub_signature_256:
        raise HTTPException(status_code=401, detail="Missing signature")
    expected_sig = f"sha256={hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()}"
    if not hmac.compare_digest(x_hub_signature_256.encode(), expected_sig.encode()):
        raise HTTPException(status_code=401, detail="Invalid signature")

    data = await request.json()

    event = request.headers.get("x-github-event")
    
    if event not in ["pull_request", "push"]:
        return {"status": "ignored", "reason": f"not a supported event: {event}"}
        
    action = data.get("action")
    # "edited" matters only when the PR was pointed at another branch: that changes what it merges.
    retargeted = action == "edited" and "base" in (data.get("changes") or {})
    if event == "pull_request" and action not in ["opened", "synchronize", "reopened"] and not retargeted:
        return {"status": "ignored", "reason": f"action {action} ignored"}
    
    repo_data = data.get("repository", {})
    repo_name = repo_data.get("full_name")
    if not repo_name:
        raise HTTPException(status_code=400, detail="Missing repository full_name")

    repo_context = await get_repo_context(repo_name)
    if not repo_context:
        raise HTTPException(status_code=404, detail="Repo context not found")
    if repo_context.registration_id != "env-fallback":
        from platform_app.server.services.github_service import user_administers_repo
        if not await user_administers_repo(repo_context.gh_token, repo_context.owner, repo_context.repo):
            raise HTTPException(status_code=403, detail="The connected account does not administer this repository")
        
    if event == "push":
        ref = data.get("ref", "")
        if ref not in ["refs/heads/main", "refs/heads/master"] and ref != f"refs/heads/{repo_data.get('default_branch', 'main')}":
            return {"status": "ignored", "reason": "not default branch push"}
            
        after = data.get("after")
        if not after or after == "0000000000000000000000000000000000000000":
            return {"status": "ignored", "reason": "deleted branch"}
            
        before = data.get("before")
        
        diff_text = ""
        changed_files = []
        problem = None
        try:
            from platform_app.server.services.github_service import get_compare_diff
            diff_text, changed_files = await get_compare_diff(repo_context.gh_token, repo_context.owner, repo_context.repo, before, after)
        except Exception as e:
            logger.error(f"Failed to fetch push diff: {e}")
            problem = "Could not fetch the pushed change from GitHub."
            
        payload = PRPayload(
            pr_number=0,
            repo=repo_name,
            changed_files=changed_files,
            diff=diff_text,
            timestamp=data.get("head_commit", {}).get("timestamp", "1970-01-01T00:00:00Z"),
            head_sha=after,
            skip_autofix=False,
            incomplete_reason=problem,
        )

        background_tasks.add_task(_run_push_analysis, payload, repo_context)
        return {"status": "accepted"}

    pr_data = data.get("pull_request", {})

    from platform_app.server.services.github_service import get_pr_change
    head_sha = pr_data.get("head", {}).get("sha", "")
    base_ref = pr_data.get("base", {}).get("ref")
    context = status_context(base_ref, repo_data.get("default_branch"))
    if head_sha:
        await publish_status(repo_name, head_sha, repo_context.gh_token, "pending", "Analysis in progress", context)
    diff_text, changed_files, problem = await get_pr_change(
        repo_context.gh_token, repo_name, pr_data.get("number", 0), head_sha, base_ref
    )

    payload = PRPayload(
        pr_number=pr_data.get("number", 0),
        repo=repo_name,
        changed_files=changed_files,
        diff=diff_text,
        timestamp=pr_data.get("updated_at", "1970-01-01T00:00:00Z"),
        head_sha=head_sha,
        skip_autofix=False,
        incomplete_reason=problem,
    )

    background_tasks.add_task(_run_analysis, payload, repo_context, context)
    return {"status": "accepted"}
