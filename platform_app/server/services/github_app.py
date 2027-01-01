"""Talk to GitHub as the SafeLane GitHub App.

The App proves who it is with its private key and trades that for short-lived tokens. Each token
is limited to one repository and to the permissions one task needs, and is never stored. This
replaces v2, which kept a token with full access to all of a user's private code.
"""
from __future__ import annotations

import base64
import os
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import httpx
import jwt

API = "https://api.github.com"
READ = {"contents": "read", "pull_requests": "read", "metadata": "read"}
CHECKS = {"checks": "write", "metadata": "read"}


class GitHubError(RuntimeError):
    """GitHub could not be asked, or said no. `status` is its HTTP answer, if there was one."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class AppConfig:
    app_id: int
    private_key: str
    webhook_secret: str
    slug: str


def load_config() -> AppConfig | None:
    """The App's settings, or None if it is not set up. Half a setup is an error, not a None."""
    app_id, secret = os.environ.get("GITHUB_APP_ID"), os.environ.get("GITHUB_WEBHOOK_SECRET", "")
    if not app_id:
        return None
    key, path = os.environ.get("GITHUB_APP_PRIVATE_KEY", ""), os.environ.get("GITHUB_APP_PRIVATE_KEY_PATH")
    if not key and path:
        key = Path(path).read_text()
    if not key or len(secret) < 20:
        raise GitHubError("The GitHub App needs a private key and a webhook secret of at least 20 characters.")
    return AppConfig(int(app_id), key.replace("\\n", "\n"), secret, os.environ.get("GITHUB_APP_SLUG", ""))


def make_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=API, timeout=30.0, headers={
        "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "SafeLane"})


async def request(token: str, method: str, path: str, ok: tuple[int, ...] = (200, 201), **kw) -> httpx.Response:
    try:
        async with make_client() as client:
            response = await client.request(method, path, headers={"Authorization": f"Bearer {token}"}, **kw)
    except httpx.HTTPError as e:
        raise GitHubError(f"Could not reach GitHub ({type(e).__name__}).") from e
    if response.status_code not in ok:
        raise GitHubError(f"GitHub answered HTTP {response.status_code} to {method} {path.split('?')[0]}.", response.status_code)
    return response


_tokens: dict[tuple, tuple[str, float]] = {}


async def repo_token(config: AppConfig, installation_id: int, repo_id: int, permissions: dict[str, str]) -> str:
    """A token for one repository and only these permissions. It expires within the hour."""
    key = (installation_id, repo_id, tuple(sorted(permissions.items())))
    token, until = _tokens.get(key, ("", 0.0))
    if time.time() < until:
        return token
    now = int(time.time())
    proof = jwt.encode({"iat": now - 60, "exp": now + 540, "iss": str(config.app_id)}, config.private_key, algorithm="RS256")
    response = await request(proof, "POST", f"/app/installations/{installation_id}/access_tokens",
                             json={"repository_ids": [repo_id], "permissions": permissions})
    token = response.json()["token"]
    for old in [k for k, (_, t) in _tokens.items() if t < time.time()]:
        del _tokens[old]
    _tokens[key] = (token, time.time() + 45 * 60)
    return token


def git_environment(token: str) -> dict[str, str]:
    """Settings for a `git fetch` with this token. In the environment, not in the arguments, where
    every user of the machine could read it; and user or system git settings are left out."""
    keep = {k: v for k, v in os.environ.items()
            if k in ("PATH", "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy", "SSL_CERT_FILE", "GIT_SSL_CAINFO")}
    header = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    settings = {"http.https://github.com/.extraheader": f"Authorization: Basic {header}", "http.followRedirects": "false",
                "protocol.allow": "never", "protocol.https.allow": "always", "core.hooksPath": "/dev/null"}
    for i, (name, value) in enumerate(settings.items()):
        keep |= {f"GIT_CONFIG_KEY_{i}": name, f"GIT_CONFIG_VALUE_{i}": value}
    return keep | {"GIT_CONFIG_COUNT": str(len(settings)), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
                   "GIT_TERMINAL_PROMPT": "0", "HOME": "/nonexistent"}


async def branch_info(token: str, full_name: str, branch: str) -> dict:
    return (await request(token, "GET", f"/repos/{full_name}/branches/{quote(branch, safe='')}")).json()


REQUIRED = "required"


async def gate_status(token: str, full_name: str, branch: str, check: str, app_id: int) -> str:
    """Whether this check really stops a merge into `branch`. Only REQUIRED is the full protection.

    A pass describes a change against the branch as it was. If the branch moves on, merging can
    give a different result, such as undoing a fix that landed in between. So the branch must also
    demand that pull requests are up to date."""
    found: list[int | None] = []
    strict = False
    try:
        rules = (await request(token, "GET", f"/repos/{full_name}/rules/branches/{quote(branch, safe='')}", params={"per_page": 100})).json()
        for rule in rules:
            if rule.get("type") == "required_status_checks":
                mine = [c.get("integration_id") for c in rule["parameters"]["required_status_checks"] if c["context"] == check]
                found += mine
                strict |= app_id in mine and rule["parameters"].get("strict_required_status_checks_policy") is True
        info = await branch_info(token, full_name, branch)
        for c in info.get("protection", {}).get("required_status_checks", {}).get("checks", []):
            if c.get("context") == check:
                found.append(c.get("app_id"))
    except (GitHubError, KeyError, TypeError, AttributeError, ValueError):
        if not found:
            return "unknown"
    if app_id in found:
        return REQUIRED if strict else "required, but a pull request that is behind the branch can still merge"
    return "required by name only, so anyone who can push could fake it" if found else "not required"
