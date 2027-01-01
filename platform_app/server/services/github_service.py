import os
import httpx
import logging

logger = logging.getLogger('safelane.platform')

GITHUB_API_BASE = "https://api.github.com"
GITHUB_OAUTH_BASE = "https://github.com/login/oauth"


async def exchange_code_for_token(code: str, code_verifier: str | None = None) -> str:
    """Exchange an OAuth authorization code for a GitHub access token.
    If code_verifier is provided (PKCE flow), it is included in the token exchange."""
    client_id = os.environ.get("GITHUB_CLIENT_ID")
    client_secret = os.environ.get("GITHUB_CLIENT_SECRET")

    if not client_id or not client_secret:
        raise ValueError("GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET must be set")

    payload = {
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
    }
    # PKCE: include code_verifier if present (S256 challenge flow)
    if code_verifier:
        payload["code_verifier"] = code_verifier

    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{GITHUB_OAUTH_BASE}/access_token",
            json=payload,
            headers={"Accept": "application/json"},
        )
        if response.status_code != 200:
            raise ValueError(f"GitHub OAuth token exchange failed: {response.status_code}")

        data = response.json()
        token = data.get("access_token")
        if not token:
            error = data.get("error_description", data.get("error", "Unknown error"))
            raise ValueError(f"GitHub OAuth error: {error}")
        return token


async def get_github_user(token: str) -> dict:
    """Fetch the authenticated user's profile from GitHub."""
    async with httpx.AsyncClient() as client:
        response = await client.get(
            f"{GITHUB_API_BASE}/user",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github.v3+json",
            },
        )
        if response.status_code != 200:
            raise ValueError("Invalid GitHub token")
        return response.json()


async def validate_token(token: str) -> dict:
    """Validate a GitHub token by fetching the user profile. Alias for get_github_user."""
    return await get_github_user(token)


async def list_user_repos(token: str) -> list[dict]:
    """List repositories accessible by the authenticated user."""
    repos = []
    async with httpx.AsyncClient() as client:
        page = 1
        while page <= 5:  # Cap at 500 repos
            response = await client.get(
                f"{GITHUB_API_BASE}/user/repos",
                params={"per_page": 100, "sort": "updated", "page": page},
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github.v3+json",
                },
            )
            if response.status_code in (401, 403):
                raise ValueError("GitHub token expired or revoked. Please re-authenticate.")
            elif response.status_code != 200:
                raise ValueError(f"Failed to fetch repositories: {response.status_code}")

            batch = response.json()
            if not batch:
                break

            repos.extend([
                {
                    "name": r["name"],
                    "full_name": r["full_name"],
                    "owner": r["owner"]["login"],
                    "private": r["private"],
                    "description": r.get("description", ""),
                    "language": r.get("language"),
                    "updated_at": r.get("updated_at"),
                    "default_branch": r.get("default_branch", "main"),
                }
                for r in batch
            ])
            page += 1
    return repos

async def get_compare_diff(token: str, owner: str, repo: str, base: str, head: str) -> tuple[str, list[str]]:
    """Fetch compare diff and changed files."""
    async with httpx.AsyncClient() as client:
        response = await client.get(
            f"{GITHUB_API_BASE}/repos/{owner}/{repo}/compare/{base}...{head}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github.v3+json",
            }
        )
        if response.status_code != 200:
            return "", []
        
        data = response.json()
        changed_files = [f.get("filename", "") for f in data.get("files", [])]
        
        diff_resp = await client.get(
            f"{GITHUB_API_BASE}/repos/{owner}/{repo}/compare/{base}...{head}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github.v3.diff",
            }
        )
        diff = diff_resp.text if diff_resp.status_code == 200 else ""
        return diff, changed_files

async def get_commit_diff(token: str, owner: str, repo: str, sha: str) -> tuple[str, list[str]]:
    """Fetch a single commit's diff and changed files."""
    async with httpx.AsyncClient() as client:
        response = await client.get(
            f"{GITHUB_API_BASE}/repos/{owner}/{repo}/commits/{sha}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github.v3+json",
            }
        )
        if response.status_code != 200:
            return "", []
            
        data = response.json()
        changed_files = [f.get("filename", "") for f in data.get("files", [])]
        
        diff_resp = await client.get(
            f"{GITHUB_API_BASE}/repos/{owner}/{repo}/commits/{sha}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github.v3.diff",
            }
        )
        diff = diff_resp.text if diff_resp.status_code == 200 else ""
        return diff, changed_files

async def post_commit_status(token: str, owner: str, repo: str, sha: str, state: str, description: str, target_url: str, context: str = "SafeLane Change Assurance") -> bool:
    """Post a commit status check to GitHub."""
    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{GITHUB_API_BASE}/repos/{owner}/{repo}/statuses/{sha}",
            json={
                "state": state,
                "description": description[:140],
                "target_url": target_url,
                "context": context
            },
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github.v3+json",
            }
        )
        return response.status_code == 201


async def user_administers_repo(token: str, owner: str, repo: str) -> bool:
    """True only if GitHub says this token's user has admin permission. Any error is a no."""
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                f"{GITHUB_API_BASE}/repos/{owner}/{repo}",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github.v3+json"},
            )
        return resp.status_code == 200 and resp.json().get("permissions", {}).get("admin") is True
    except (httpx.HTTPError, ValueError):
        return False


MAX_FILE_PAGES = 30  # GitHub lists at most 3000 files per PR


async def get_pr_head_and_base(client: httpx.AsyncClient, token: str, repo_full_name: str, number: int) -> tuple[str, str]:
    """(head commit, base branch) of a PR right now."""
    resp = await client.get(
        f"{GITHUB_API_BASE}/repos/{repo_full_name}/pulls/{number}",
        headers={"Authorization": f"Bearer {token}", "User-Agent": "SafeLane", "Accept": "application/vnd.github.v3+json"},
    )
    resp.raise_for_status()
    data = resp.json()
    return data["head"]["sha"], data["base"]["ref"]


async def get_pr_change(
    token: str, repo_full_name: str, number: int, head_sha: str | None = None, base_ref: str | None = None,
) -> tuple[str, list[str], str | None]:
    """Fetch a PR's diff and every changed file.

    Returns (diff, files, problem). `problem` is set whenever the change could not be read in
    full, or is not the commit and base branch the caller asked about; callers must report the
    analysis as incomplete rather than treat it as an empty change.
    """
    url = f"{GITHUB_API_BASE}/repos/{repo_full_name}/pulls/{number}"
    auth = {"Authorization": f"Bearer {token}", "User-Agent": "SafeLane"}
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(url, headers={**auth, "Accept": "application/vnd.github.v3.diff"})
            if resp.status_code != 200:
                return "", [], f"GitHub did not return the diff (HTTP {resp.status_code})."
            files: list[str] = []
            for page in range(1, MAX_FILE_PAGES + 1):
                listing = await client.get(
                    f"{url}/files", params={"per_page": 100, "page": page},
                    headers={**auth, "Accept": "application/vnd.github.v3+json"},
                )
                if listing.status_code != 200:
                    return resp.text, files, f"GitHub did not list every changed file (HTTP {listing.status_code})."
                batch = [f["filename"] for f in listing.json()]
                files.extend(batch)
                if len(batch) < 100:
                    break
            else:
                return resp.text, files, "The change has more files than GitHub will list."
            # The diff is fetched by PR number, so a push or retarget in between changes it.
            if head_sha:
                now = await get_pr_head_and_base(client, token, repo_full_name, number)
                if now != (head_sha, base_ref or now[1]):
                    return resp.text, files, "The pull request changed while it was being read."
            return resp.text, files, None
    except (httpx.HTTPError, ValueError, KeyError) as e:
        logger.error("Could not fetch PR %s#%s: %s", repo_full_name, number, type(e).__name__)
        return "", [], f"Could not reach GitHub ({type(e).__name__})."
