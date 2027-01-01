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


async def revoke_token(token: str) -> None:
    """Ask GitHub to end a user's token now instead of when it expires."""
    client_id, secret = os.environ.get("GITHUB_CLIENT_ID", ""), os.environ.get("GITHUB_CLIENT_SECRET", "")
    async with httpx.AsyncClient(timeout=10) as client:
        await client.request("DELETE", f"{GITHUB_API_BASE}/applications/{client_id}/token", auth=(client_id, secret),
                             json={"access_token": token}, headers={"Accept": "application/vnd.github+json"})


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
