"""Decide which repositories a signed-in user may see. GitHub decides; SafeLane only asks.

A finding can describe a weakness, so seeing one needs write access to the repository. Reading a
public repository is not enough.
"""
from __future__ import annotations

import time

from fastapi import HTTPException

from platform_app.server.services import db
from platform_app.server.services.auth_service import decrypt_token
from platform_app.server.services.github_app import GitHubError, request

CACHE_SECONDS = 120  # how long removed access can still work here
_cache: dict[int, tuple[float, dict[int, bool]]] = {}  # user -> GitHub repository id -> is admin


async def _pages(token: str, path: str, key: str) -> list[dict]:
    items: list[dict] = []
    for page in range(1, 31):
        batch = (await request(token, "GET", path, params={"per_page": 100, "page": page})).json()[key]
        items += batch
        if len(batch) < 100:
            break
    return items


async def visible_repo_ids(github_id: int) -> dict[int, bool]:
    """Repositories where the App is installed and this user can write: GitHub id -> is an admin."""
    until, ids = _cache.get(github_id, (0.0, {}))
    if time.time() < until:
        return ids
    user = await db.get_user_by_github_id(github_id)
    if not user or not user.encrypted_token:
        raise HTTPException(status_code=401, detail="Please sign in again.")
    token = decrypt_token(user.encrypted_token)
    try:
        ids = {}
        for installation in await _pages(token, "/user/installations", "installations"):
            try:
                repos = await _pages(token, f"/user/installations/{installation['id']}/repositories", "repositories")
            except GitHubError as e:
                if e.status in (403, 404):  # suspended, or this organization needs a fresh sign-in: show none of its
                    continue
                raise
            ids |= {r["id"]: r["permissions"].get("admin") is True for r in repos if r.get("permissions", {}).get("push") is True}
    except (GitHubError, KeyError, TypeError, ValueError) as e:
        raise HTTPException(status_code=401, detail="GitHub did not confirm your access. Please sign in again.") from e
    if len(_cache) > 10_000:
        _cache.clear()
    _cache[github_id] = (time.time() + CACHE_SECONDS, ids)
    return ids


async def repo_for(github_id: int, reg_id: int, admin: bool = False) -> db.Registration:
    """The repository, or 404. The answer is the same whether it is missing or not yours."""
    reg = await db.get_registration_by_id(reg_id)
    if not reg or not reg.is_active or not reg.github_repo_id or reg.github_repo_id not in await visible_repo_ids(github_id):
        raise HTTPException(status_code=404, detail="Repository not found")
    if admin and not (await visible_repo_ids(github_id))[reg.github_repo_id]:
        raise HTTPException(status_code=403, detail="Only an admin of the repository can do this.")
    return reg


def forget(github_id: int) -> None:
    _cache.pop(github_id, None)
