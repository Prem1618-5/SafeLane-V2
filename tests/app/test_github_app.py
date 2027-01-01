"""The GitHub App from signed webhook to finished check, against a fake GitHub and a real git repository."""
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import time
from datetime import timedelta
from types import SimpleNamespace

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from platform_app import setup_github_app as setup
from platform_app.server import worker
from platform_app.server.services import access, auth_service, db, github_app, guards, jobs, migrations
from safelane.core import project
from safelane.core.memory import Replay

APP_ID, SECRET = 77, "a-webhook-secret-of-good-length"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()).decode()
needs_gvisor = pytest.mark.skipif(not shutil.which("runsc") or "gvisor" in open("/proc/version").read().lower(), reason="needs gVisor")


class GitHub:
    """Just enough of GitHub's API. Anything unexpected is a 404, and every token is checked."""

    def __init__(self, origin):
        self.origin, self.checks, self.calls, self.fail = origin, {}, [], {}
        self.pr = {"number": 5, "title": "Change", "state": "open", "updated_at": "2026-09-02T12:00:00Z", "user": {"login": "author"},
                   "head": {"sha": "", "repo": {"id": 100}},
                   "base": {"ref": "main", "sha": "", "repo": {"id": 100, "default_branch": "main"}}}
        self.roles = {"boss": "admin", "author": "admin", "dev": "write"}
        self.rules = [{"type": "required_status_checks", "parameters": {
            "strict_required_status_checks_policy": True, "required_status_checks": [{"context": "SafeLane", "integration_id": APP_ID}]}}]
        self.user_repos, self.same_commit, self.commit_authors = {}, [], ["author"]

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.origin), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, **files):
        for name, text in files.items():
            path = self.origin / name.replace("__", "/").replace("_py", ".py")
            path.parent.mkdir(exist_ok=True)
            path.unlink() if text is None else path.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", "x")
        self.pr["head"]["sha"] = self.git("rev-parse", "HEAD")

    def __call__(self, request):
        path, method = request.url.path, request.method
        body = json.loads(request.content) if request.content else {}
        self.calls.append((method, path, body))
        token = request.headers["authorization"].removeprefix("Bearer ")
        for pattern, status in self.fail.items():
            if re.search(pattern, f"{method} {path}"):
                return httpx.Response(status)
        if m := re.fullmatch(r"/app/installations/(\d+)/access_tokens", path):
            claims = jwt.decode(token, KEY.public_key(), algorithms=["RS256"])
            assert claims["iss"] == str(APP_ID) and claims["exp"] - claims["iat"] <= 600
            return httpx.Response(201, json={"token": json.dumps([int(m[1]), body["repository_ids"], body["permissions"]])})
        if path.startswith("/user/"):
            repos = self.user_repos.get(token, [])
            if path == "/user/installations":
                return httpx.Response(200, json={"installations": [{"id": 2}, {"id": 1}] if repos else []})
            if path == "/user/installations/2/repositories":
                return httpx.Response(403)  # a suspended installation
            return httpx.Response(200, json={"repositories": repos})
        installation, repo_ids, granted = json.loads(token)
        assert (installation, repo_ids) == (1, [100]), "token is not limited to the repository"
        rest = path.removeprefix("/repos/acme/app")
        if rest.startswith("/check-runs"):
            assert granted.get("checks") == "write" and "contents" not in granted
            if method == "POST":
                self.checks[len(self.checks) + 1] = dict(body)
                return httpx.Response(201, json={"id": len(self.checks)})
            self.checks[int(rest.rsplit("/", 1)[1])] |= body
            return httpx.Response(200, json={})
        if m := re.fullmatch(r"/collaborators/(\w+)/permission", rest):
            return httpx.Response(200, json={"permission": self.roles.get(m[1], "read")})
        assert "write" not in granted.values(), "reading with a token that can write"
        if rest == "/pulls/5":
            return httpx.Response(200, json=self.pr)
        if m := re.fullmatch(r"/compare/(\w+)\.\.\.(\w+)", rest):
            return httpx.Response(200, json={"merge_base_commit": {"sha": self.git("merge-base", m[1], m[2])}})
        if rest == "/pulls":
            return httpx.Response(200, json=[self.pr])
        if rest == "/pulls/5/commits":
            return httpx.Response(200, json=[{"author": {"login": a} if a else None} for a in self.commit_authors])
        if m := re.fullmatch(r"/commits/(\w+)/pulls", rest):
            return httpx.Response(200, json=[self.pr, *self.same_commit])
        if rest == "/rules/branches/main":
            return httpx.Response(200, json=self.rules)
        if m := re.fullmatch(r"/branches/(\w+)", rest):
            return httpx.Response(200, json={"commit": {"sha": self.git("rev-parse", m[1])}, "protection": {"required_status_checks": {"checks": []}}})
        return httpx.Response(404)

    @property
    def check(self):
        return self.checks[max(self.checks)]


@pytest.fixture
async def hub(tmp_path, monkeypatch):
    for name, value in {"GITHUB_APP_ID": str(APP_ID), "GITHUB_APP_PRIVATE_KEY": PEM.replace("\n", "\\n"), "GITHUB_WEBHOOK_SECRET": SECRET,
                        "GITHUB_APP_SLUG": "safelane-x", "FRONTEND_URL": "https://sl.example", "XDG_STATE_HOME": str(tmp_path / "state"),
                        "JWT_SECRET": "x" * 40, "ENCRYPTION_KEY": "x" * 43 + "="}.items():
        monkeypatch.setenv(name, value)
    for name in ("RUN_REPO_TESTS", "REQUIRE_SECOND_PERSON", "MAX_RUNS_PER_REPO_PER_DAY"):
        monkeypatch.delenv(name, raising=False)
    auth_service.reset_singletons()
    github_app._tokens.clear()
    access._cache.clear()
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/db")
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(migrations, "engine", engine)
    monkeypatch.setattr(db, "async_session", async_sessionmaker(engine, expire_on_commit=False))
    await db.init_db()
    origin = tmp_path / "git/acme/app.git"
    origin.mkdir(parents=True)
    fake = GitHub(origin)
    fake.git("init", "-q", "-b", "main")
    fake.commit(calc_py="def add(a, b):\n    return a + b\n",
                tests__test_calc_py="from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n\ndef test_zero():\n    assert add(0, 0) == 0\n")
    fake.pr["base"]["sha"] = fake.pr["head"]["sha"]
    fake.git("branch", "side")
    fake.git("checkout", "-qb", "work")
    monkeypatch.setattr(github_app, "make_client", lambda: httpx.AsyncClient(base_url=github_app.API, transport=httpx.MockTransport(fake)))
    monkeypatch.setattr(worker, "GIT_BASE", f"file://{tmp_path}/git")
    monkeypatch.setattr(worker, "git_environment", lambda token: dict(os.environ))
    yield fake
    await engine.dispose()
    auth_service.reset_singletons()


async def send(event, data, delivery=None, secret=SECRET, **headers):
    from platform_app.server.app import app
    body = json.dumps(data).encode()
    headers = {"x-github-event": event, "x-github-delivery": delivery or os.urandom(8).hex(),
               "x-hub-signature-256": "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest(), **headers}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        return await client.post("/webhooks/github", content=body, headers=headers)


REPO = {"installation": {"id": 1}, "repository": {"id": 100, "name": "app", "owner": {"login": "acme"}, "default_branch": "main"},
        "sender": {"login": "author", "type": "User"}}


def pr_event(hub, action="synchronize", **extra):
    return {**REPO, "action": action, "pull_request": hub.pr, **extra}


async def work():
    config = github_app.load_config()
    while await worker.step(config):
        pass


async def all_jobs():
    async with db.async_session() as session:
        return list((await session.execute(select(db.Job).order_by(db.Job.id))).scalars())


async def run_pr(hub, **files):
    hub.commit(**files)
    assert (await send("pull_request", pr_event(hub))).json() == {"status": "queued"}
    await work()
    return hub.check


def button(hub, who="boss", identifier="accept", **run):
    job = int(hub.check["external_id"])
    return {**REPO, "action": "requested_action", "requested_action": {"identifier": identifier}, "sender": {"login": who, "type": "User"},
            "check_run": {"id": max(hub.checks), "app": {"id": APP_ID}, "external_id": str(job), "head_sha": hub.check["head_sha"],
                          "status": "completed", "output": hub.check["output"], **run}}


# ── The whole path ──

async def test_clean_change_passes(hub):
    check = await run_pr(hub, calc_py="def add(a, b):\n    return b + a\n")
    assert (check["name"], check["conclusion"], check["head_sha"]) == ("SafeLane", "success", hub.pr["head"]["sha"])
    assert "Tests: not run" in check["output"]["summary"] and "does not mean the change is secure" in check["output"]["summary"]
    assert "cannot fully protect" not in check["output"]["summary"]
    assert "actions" not in check
    reg = (await db.list_app_repos({100}))[0]
    assert reg.gate_status == "required" and (await db.get_analysis_by_pr(reg.id, 5)).decision == "greenlight"


async def test_secret_blocks_with_an_annotation_and_without_the_secret(hub):
    check = await run_pr(hub, calc_py="x = 1\nkey = 'AKIA" + "IOSFODNN7EXAMPLE'\n")
    assert (check["conclusion"], check["output"]["title"]) == ("failure", "Blocked")
    assert check["output"]["annotations"][0] | {"message": ""} == {
        "path": "calc.py", "start_line": 2, "end_line": 2, "annotation_level": "failure", "message": ""}
    assert "IOSFODNN7" not in json.dumps(check)


async def test_unreadable_content_is_a_failure_not_a_pass(hub):
    (hub.origin / "lib.so").write_bytes(b"\0\1")
    check = await run_pr(hub)
    assert (check["conclusion"], check["output"]["title"]) == ("failure", "Could not analyse everything")


async def test_a_pr_far_over_githubs_diff_limit_is_read_in_full(hub):
    check = await run_pr(hub, calc_py="x = 0\n" * 60_000 + "password = 'hunter2hunter2'\n")
    assert check["output"]["annotations"][0]["start_line"] == 60_001


@needs_gvisor
async def test_repository_tests_run_before_and_after(hub, monkeypatch, sandbox_site):
    monkeypatch.setenv("RUN_REPO_TESTS", "true")
    monkeypatch.setattr(project, "install", lambda *a: (sandbox_site, []))
    check = await run_pr(hub, tests__test_calc_py="from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n")
    assert check["output"]["title"] == "Blocked"
    assert "Test gone or skipped: tests/test_calc.py::test_zero" in check["output"]["summary"]
    assert json.loads((await db.get_analysis_by_pr(1, 5)).tests_json)["dropped"] == ["tests/test_calc.py::test_zero"]


async def test_tests_switched_on_without_a_sandbox_is_not_a_pass(hub, monkeypatch):
    monkeypatch.setenv("RUN_REPO_TESTS", "true")
    monkeypatch.setattr("safelane.core.sandbox.shutil.which", lambda name: None)
    monkeypatch.setattr(jobs, "MAX_ATTEMPTS", 1)
    monkeypatch.setattr(project, "install", lambda *a: (hub.origin, []))
    check = await run_pr(hub, calc_py="x = 1\n")
    assert (check["conclusion"], check["output"]["title"]) == ("failure", "Could not analyse")


# ── Memory ──

BUG, FIX = "def half(n):\n    return n // 2\n", "def half(n):\n    return n / 2\n"
PROOF = "from half import half\n\ndef test_odd():\n    assert half(3) == 1.5\n"


@pytest.fixture
async def learning(hub, monkeypatch, sandbox_site):
    """main holds a bug. Repository tests are on."""
    monkeypatch.setenv("RUN_REPO_TESTS", "true")
    monkeypatch.setattr(project, "install", lambda *a: (sandbox_site, []))
    hub.git("checkout", "-q", "main")
    hub.commit(half_py=BUG)
    hub.git("checkout", "-qB", "work")
    return hub


async def merge(hub, merged=True, event=True):
    """Close the pull request, and start the next one from the new main."""
    if merged:
        hub.git("checkout", "-q", "main")
        hub.git("merge", "-q", "--squash", "work")
        hub.git("commit", "-qm", "squashed")
    hub.pr |= {"state": "closed", "merged": merged}
    if event:
        await send("pull_request", pr_event(hub, "closed"))
    closed = json.loads(json.dumps(hub.pr))
    hub.git("branch", f"kept-{hub.pr['head']['sha']}", "work")  # GitHub keeps a pull request's commits
    hub.git("checkout", "-qB", "work", "main")
    hub.pr |= {"state": "open", "merged": False, "number": hub.pr["number"]}
    return closed


@needs_gvisor
async def test_a_fixed_bug_cannot_come_back(learning):
    hub = learning
    hub.pr["title"] = "Fix half of odd numbers"
    check = await run_pr(hub, half_py=FIX, tests__test_half_py=PROOF)
    assert check["conclusion"] == "success" and "1 test(s) fail without this change and pass with it" in check["output"]["summary"]
    assert await guards.listing(1) == []  # not before it is merged
    await merge(hub)
    [guard] = await guards.listing(1)
    assert (guard.test, guard.note) == ("tests/test_half.py::test_odd", "Fix half of odd numbers")

    # A later change brings the bug back and bends the test to match.
    hub.pr["title"] = "Speed up half"
    check = await run_pr(hub, half_py=BUG, tests__test_half_py=PROOF.replace("1.5", "1"))
    assert check["output"]["title"] == "Blocked"
    assert "will be remembered" not in check["output"]["summary"]
    assert "A fixed bug is back: Fix half of odd numbers" in check["output"]["summary"]
    assert "where PR #5 fixed: Fix half of odd numbers" in check["output"]["summary"]
    assert json.loads((await db.get_analysis_by_pr(1, 5)).tests_json)["returned"][0]["id"] == guard.id

    # An admin accepts and it is merged: the old expectation no longer applies.
    await send("check_run", button(hub))
    await merge(hub)
    assert await guards.listing(1) == [] and (await guards.listing(1, "retired"))[0].retired_by == "boss"


@needs_gvisor
@pytest.mark.parametrize("merged,base,event,kept", [(True, "main", True, 1), (True, "main", False, 1), (False, "main", True, 0), (True, "side", True, 0)])
async def test_only_merges_into_the_default_branch_teach(learning, merged, base, event, kept):
    hub = learning
    hub.git("branch", "-f", "side", "main")
    hub.pr["base"]["ref"] = base
    await run_pr(hub, half_py=FIX, tests__test_half_py=PROOF)
    closed = await merge(hub, merged, event)
    if not event:  # the event was lost; the sweep notices
        hub.pr = closed
        await worker.sweep(github_app.load_config())
    assert len(await guards.listing(1)) == kept and await guards.listing(1, "pending") == []


@needs_gvisor
async def test_a_commit_pushed_after_the_analysis_teaches_nothing(learning):
    await run_pr(learning, half_py=FIX, tests__test_half_py=PROOF)
    learning.commit(half_py=FIX + "\n")
    await merge(learning)
    assert await guards.listing(1) == [] == await guards.listing(1, "pending")


async def test_one_commit_in_two_pull_requests_is_remembered_once(hub):
    reg = await db.upsert_app_repo(1, 100, "acme", "app")
    for number in (5, 6):
        await guards.propose(reg.id, number, "c" * 40, "n", [], {"tests/a.py::t": "b" * 40})
    await guards.settle(reg.id, 5, "c" * 40, False)  # merged into another branch, or closed
    assert await guards.listing(reg.id) == []
    await guards.settle(reg.id, 6, "c" * 40, True)
    await guards.propose(reg.id, 7, "c" * 40, "n", [], {"tests/a.py::t": "b" * 40})
    await guards.settle(reg.id, 7, "c" * 40, True)
    assert [g.pr_number for g in await guards.listing(reg.id)] == [6] and await guards.listing(reg.id, "pending") == []


async def test_accepting_retires_only_what_the_change_broke(hub):
    reg = await db.upsert_app_repo(1, 100, "acme", "app")
    await guards.propose(reg.id, 1, "c" * 40, "n", [], {f"tests/a.py::t{i}": "b" * 40 for i in range(4)})
    await guards.settle(reg.id, 1, "c" * 40, True)
    report = SimpleNamespace(confidence_score=1, decision="blocked", risk_brief="", rollback_playbook=None, evidence_results=[], security_findings=[])
    kinds = ("returned", "unclear", "unread", "stale")
    await db.save_analysis_record(reg.id, 5, "d" * 40, report, tests={k: [{"id": i + 1}] for i, k in enumerate(kinds)})
    await db.mark_accepted(reg.id, 5, "d" * 40, "boss")
    hub.pr |= {"state": "closed", "merged": True}
    hub.pr["head"]["sha"] = "d" * 40
    await send("pull_request", pr_event(hub, "closed"))
    assert [g.id for g in await guards.listing(reg.id)] == [3, 4]


async def test_only_admins_retire_and_only_in_their_own_repository(hub):
    reg, other = await db.upsert_app_repo(1, 100, "acme", "app"), await db.upsert_app_repo(1, 200, "acme", "other")
    for r in (reg, other):
        await guards.propose(r.id, 5, "c" * 40, "n", [], {"tests/a.py::t": "b" * 40})
        await guards.settle(r.id, 5, "c" * 40, True)
    for github_id, name, permissions in ((1, "boss", {"push": True, "admin": True}), (2, "dev", {"push": True}), (3, "reader", {"pull": True})):
        await db.upsert_user(github_id, name, auth_service.encrypt_token(name))
        hub.user_repos[name] = [{"id": 100, "permissions": permissions}]
    assert [(await dashboard("/repos/1/memory", i)).status_code for i in (1, 2, 3)] == [200, 200, 404]
    retire = [(await dashboard(path, i, "POST")).status_code for path, i in (
        ("/repos/1/memory/1/retire", 2), ("/repos/1/memory/1/retire", 3), ("/repos/1/memory/2/retire", 1), ("/repos/2/memory/2/retire", 1))]
    assert retire == [403, 404, 404, 404] and len(await guards.listing(1)) == len(await guards.listing(2)) == 1
    assert (await dashboard("/repos/1/memory/1/retire", 1, "POST")).status_code == 200 and await guards.listing(1) == []


# ── Webhook ──

async def test_unsigned_or_wrongly_signed_events_are_refused(hub):
    assert (await send("ping", {})).json() == {"status": "pong"}
    assert (await send("ping", {}, secret="wrong")).status_code == 401


@pytest.mark.parametrize("name,value", [("GITHUB_APP_ID", None), ("GITHUB_WEBHOOK_SECRET", None), ("GITHUB_WEBHOOK_SECRET", "short"), ("GITHUB_APP_PRIVATE_KEY", None)])
async def test_half_a_setup_refuses_everything(hub, monkeypatch, name, value):
    monkeypatch.delenv(name) if value is None else monkeypatch.setenv(name, value)
    assert (await send("pull_request", pr_event(hub), secret=value or "")).status_code == 503


@pytest.mark.parametrize("data", [{}, [], {"action": "opened"}, {**REPO, "action": "opened", "pull_request": {"number": 1}}])
async def test_malformed_events_do_not_crash(hub, data):
    assert (await send("pull_request", data)).status_code == 400


async def test_a_repeated_delivery_runs_once(hub):
    hub.commit(calc_py="x = 1\n")
    answers = [(await send("pull_request", pr_event(hub), delivery="same")).json()["status"] for _ in range(2)]
    assert answers == ["queued", "duplicate"] and len(await all_jobs()) == 1


async def test_only_the_newest_commit_is_analysed(hub):
    for i in range(3):
        hub.commit(calc_py=f"x = {i}\n")
        await send("pull_request", pr_event(hub))
    await work()
    assert [j.status for j in await all_jobs()] == ["superseded", "superseded", "done"] and len(hub.checks) == 1


async def test_late_events_cannot_hide_the_current_commit(hub):
    hub.commit(calc_py="x = 1\n")
    old = json.loads(json.dumps(pr_event(hub)))
    hub.commit(calc_py="x = 2\n")
    await send("pull_request", pr_event(hub))
    await send("pull_request", old)  # arrives last, and replaces the newer job in the queue
    await work()
    assert hub.check["head_sha"] == hub.pr["head"]["sha"] and hub.check["conclusion"] == "success"


async def test_a_side_branch_cannot_earn_the_main_branchs_check(hub):
    hub.pr["base"]["ref"] = "side"
    assert (await run_pr(hub, calc_py="x = 1\n"))["name"] == "SafeLane (side)"
    hub.pr["base"]["ref"] = "main"
    assert (await send("pull_request", pr_event(hub, "edited", changes={"title": {}}))).json()["status"] == "ignored"
    await send("pull_request", pr_event(hub, "edited", changes={"base": {"ref": {"from": "side"}}}))
    await work()
    assert hub.check["name"] == "SafeLane"


async def test_removed_repositories_are_not_analysed(hub):
    hub.commit(calc_py="x = 1\n")
    await send("pull_request", pr_event(hub))
    await send("installation_repositories", {"action": "removed", "installation": {"id": 1}, "repositories_removed": [{"id": 100}]})
    await work()
    assert hub.checks == {} and await db.list_app_repos({100}) == []


async def test_a_new_repository_under_an_old_name_starts_empty(hub):
    first = await db.upsert_app_repo(1, 100, "acme", "app")
    renamed = await db.upsert_app_repo(2, 100, "other", "renamed")
    fresh = await db.upsert_app_repo(1, 101, "acme", "app")
    assert first.id == renamed.id != fresh.id


# ── Failure ──

async def test_an_outage_is_retried_then_reported(hub):
    hub.fail["GET .*/compare"] = 500
    hub.commit(calc_py="x = 1\n")
    await send("pull_request", pr_event(hub))
    for _ in range(jobs.MAX_ATTEMPTS):
        await work()
        async with db.async_session() as session:  # skip the pause between attempts
            await session.execute(update(db.Job).values(lease_until=None))
            await session.commit()
    assert len(hub.checks) == 1 and hub.check["conclusion"] == "failure" and "HTTP 500" in hub.check["output"]["summary"]
    assert (await all_jobs())[0].status == "failed"


async def skip_pauses():
    async with db.async_session() as session:
        await session.execute(update(db.Job).where(db.Job.status.in_(["queued", "running"])).values(lease_until=jobs.now() - timedelta(seconds=1)))
        await session.commit()


async def test_a_job_that_kills_its_worker_still_ends_as_a_failed_check(hub):
    hub.commit(calc_py="x = 1\n")
    await send("pull_request", pr_event(hub))
    for _ in range(jobs.MAX_ATTEMPTS):
        assert (await jobs.claim()).id == 1
        assert await jobs.claim() is None  # leased
        await skip_pauses()
    await work()
    assert (await all_jobs())[0].status == "failed" and hub.check["conclusion"] == "failure"


@pytest.mark.parametrize("down", ["check-runs", "access_tokens", "PATCH"])
async def test_a_failure_is_reported_once_github_is_back(hub, down):
    hub.fail |= {down: 503, "GET .*/compare": 503}
    hub.commit(calc_py="x = 1\n")
    await send("pull_request", pr_event(hub))
    for _ in range(jobs.MAX_ATTEMPTS + 2):
        await work()
        await skip_pauses()
    assert (await all_jobs())[0].status == "queued" and all(c.get("conclusion") is None for c in hub.checks.values())
    hub.fail.clear()
    await work()
    assert len(hub.checks) == 1 and hub.check["conclusion"] == "failure" and (await all_jobs())[0].status == "failed"


async def test_sweep_finds_pull_requests_without_an_answer_once(hub):
    hub.commit(calc_py="x = 1\n")
    await send("installation", {"action": "created", "installation": {"id": 1}, "repositories": [{"id": 100, "full_name": "acme/app"}]})
    config = github_app.load_config()
    for _ in range(2):
        await worker.sweep(config)
        await work()
    assert len(hub.checks) == 1 and hub.check["conclusion"] == "success"


async def test_the_change_is_compared_with_the_branch_as_it_is_now(hub):
    """A fix lands on main while an older branch quietly undoes it. Against the old base nothing is visible."""
    hub.git("checkout", "-q", "main")
    hub.commit(calc_py="FIXED = True\n")
    hub.git("checkout", "-qB", "work")
    check = await run_pr(hub, calc_py="key = 'AKIA" + "IOSFODNN7EXAMPLE'\n")
    tip = hub.git("rev-parse", "main")
    assert hub.pr["base"]["sha"] != tip and any(f"/compare/{tip}..." in path for _, path, _ in hub.calls)
    assert check["conclusion"] == "failure"


async def test_web_server_does_not_start_a_second_worker_unasked(hub, monkeypatch):
    from platform_app.server import app as web
    started = []

    async def loop():
        started.append(1)
    monkeypatch.setattr(worker, "loop", loop)
    for value, expected in ((None, 0), ("true", 1)):
        monkeypatch.setenv("WORKER_IN_WEB", value) if value else monkeypatch.delenv("WORKER_IN_WEB", raising=False)
        async with web.lifespan(web.app):
            await __import__("asyncio").sleep(0)
        assert len(started) == expected


@pytest.mark.parametrize("decision,code,passes", [("greenlight", 0, True), ("greenlight", None, True), ("greenlight", 2, False), ("something new", 0, False)])
def test_only_a_clear_pass_passes(decision, code, passes):
    report = SimpleNamespace(decision=decision, not_analysed=[], security_findings=[], evidence_results=[])
    run = SimpleNamespace(passed={"a"})
    tests = None if code is None else SimpleNamespace(exit_code=code, before=run, after=run, not_analysed=[], broken=[], dropped=[],
                                                         replay=Replay(), learned=[], learned_more=0)
    assert (worker.decide(report, tests).conclusion == "success") is passes


async def test_forks_cannot_use_up_the_teams_runs(hub, monkeypatch):
    monkeypatch.setenv("MAX_RUNS_PER_REPO_PER_DAY", "1")
    hub.pr["head"]["repo"] = {"id": 999}
    for i in range(2):
        check = await run_pr(hub, calc_py=f"x = {i}\n")
    assert check["output"]["title"] == "Daily limit reached" and "from forks" in check["output"]["summary"]
    hub.pr["head"]["repo"] = {"id": 100}
    assert (await run_pr(hub, calc_py="x = 5\n"))["conclusion"] == "success"


async def test_daily_limit_is_a_failure(hub, monkeypatch):
    monkeypatch.setenv("MAX_RUNS_PER_REPO_PER_DAY", "0")
    assert (await run_pr(hub, calc_py="x = 1\n"))["output"]["title"] == "Daily limit reached"
    assert hub.check["conclusion"] == "failure"


@pytest.mark.parametrize("rules,expected", [
    ([], "not required"),
    ([{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "SafeLane"}]}}], "required by name only"),
    ([{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "SafeLane", "integration_id": APP_ID}]}}],
     "required, but a pull request that is behind"),
])
async def test_says_when_it_cannot_really_block(hub, rules, expected):
    hub.rules = rules
    check = await run_pr(hub, calc_py="x = 1\n")
    assert f"cannot fully protect the branch yet:** {expected}" in check["output"]["summary"]


# ── Accepting the risk ──

@pytest.fixture
async def blocked(hub):
    await run_pr(hub, calc_py="key = 'AKIA" + "IOSFODNN7EXAMPLE'\n")
    return hub


async def test_an_admin_can_accept_and_it_is_recorded(blocked):
    assert (await send("check_run", button(blocked))).json()["status"] == "accepted"
    assert blocked.check["conclusion"] == "success" and blocked.check["output"]["title"] == "Accepted by boss"
    assert (await db.get_analysis_by_pr(1, 5)).accepted_by == "boss"
    async with db.async_session() as session:
        event = (await session.execute(select(db.ActivityEvent))).scalars().one()
    assert json.loads(event.payload_json) == {"by": "boss", "own_change": False, "sha": blocked.check["head_sha"], "pr": 5, "was": "Blocked"}


async def test_acceptance_ends_with_the_next_commit(blocked):
    await send("check_run", button(blocked))
    assert (await run_pr(blocked, tests__x_py="x = 1\n"))["conclusion"] == "failure"


@pytest.mark.parametrize("who,change", [
    ("dev", {}), ("stranger", {}), ("boss", {"app": {"id": 1}}), ("boss", {"external_id": "999"}), ("boss", {"external_id": "x"}),
    ("boss", {"head_sha": "0" * 40}), ("boss", {"status": "in_progress"}),
])
async def test_nobody_else_can_accept(blocked, who, change):
    assert (await send("check_run", button(blocked, who, **change))).json()["status"] in ("refused", "ignored")
    assert blocked.check["conclusion"] == "failure"


async def test_bots_cannot_accept(blocked):
    data = button(blocked)
    data["sender"]["type"] = "Bot"
    assert (await send("check_run", data)).json()["status"] == "refused"


@pytest.mark.parametrize("who,pushed_by,authors,other_pr", [
    ("author", "author", ["author"], None),
    ("boss", "boss", ["author"], None),  # pushed to someone else's pull request
    ("boss", "author", ["boss"], None),  # wrote the commit
    ("boss", "author", ["author"], "boss"),  # opened another pull request with the same commit
    ("boss", "author", [None], None),  # someone GitHub cannot name
])
async def test_second_person_rule(hub, monkeypatch, who, pushed_by, authors, other_pr):
    hub.commit(calc_py="key = 'AKIA" + "IOSFODNN7EXAMPLE'\n")
    await send("pull_request", {**pr_event(hub), "sender": {"login": pushed_by, "type": "User"}})
    await work()
    hub.commit_authors, hub.same_commit = authors, [{"user": {"login": other_pr}}] if other_pr else []
    monkeypatch.setenv("REQUIRE_SECOND_PERSON", "true")
    assert (await send("check_run", button(hub, who))).json()["status"] == "refused"
    monkeypatch.setenv("REQUIRE_SECOND_PERSON", "false")
    await send("check_run", button(hub, who))
    assert hub.check["conclusion"] == "success"
    assert ("also" in hub.check["output"]["title"]) is (authors != [None])


async def test_second_person_can_accept(blocked, monkeypatch):
    monkeypatch.setenv("REQUIRE_SECOND_PERSON", "true")
    assert (await send("check_run", button(blocked))).json()["status"] == "accepted"


async def test_rerun_buttons(blocked):
    data = button(blocked)
    assert (await send("check_run", {**data, "action": "rerequested"})).json()["status"] == "queued"
    await work()
    suite = {**REPO, "action": "rerequested", "check_suite": {"app": {"id": APP_ID}, "head_sha": blocked.pr["head"]["sha"]}}
    assert (await send("check_suite", suite)).json()["status"] == "queued"
    await work()
    assert len(blocked.checks) == 3


# ── Who can see what ──

async def dashboard(path, github_id, method="GET"):
    from platform_app.server.app import app
    headers = {"Authorization": "Bearer " + auth_service.create_jwt({"github_username": "u", "github_id": github_id})}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        return await client.request(method, f"/api/dashboard{path}", headers=headers)


async def test_findings_are_shown_only_to_people_who_can_write_to_the_repository(blocked):
    for github_id, token, permissions in ((1, "writer", {"push": True}), (2, "reader", {"pull": True, "push": False}), (3, "stranger", None)):
        await db.upsert_user(github_id, token, auth_service.encrypt_token(token))
        blocked.user_repos[token] = [{"id": 100, "permissions": permissions}] if permissions else []
    for path in ("/repos/1", "/repos/1/prs", "/repos/1/prs/5"):
        assert [(await dashboard(path, i)).status_code for i in (1, 2, 3)] == [200, 404, 404], path
    assert [len((await dashboard("/repos", i)).json()) for i in (1, 2, 3)] == [1, 0, 0]


async def test_v2_registrations_are_never_shown(hub):
    async with db.async_session() as session:
        session.add(db.Registration(user_id=1, owner="acme", repo="app", encrypted_token="t"))
        await session.commit()
    await db.upsert_user(1, "writer", auth_service.encrypt_token("writer"))
    hub.user_repos["writer"] = [{"id": 100, "permissions": {"push": True}}]
    assert (await dashboard("/repos", 1)).json() == [] and (await dashboard("/repos/1", 1)).status_code == 404


async def test_signing_out_deletes_the_token(blocked):
    from platform_app.server.app import app
    await db.upsert_user(1, "writer", auth_service.encrypt_token("writer"))
    headers = {"Authorization": "Bearer " + auth_service.create_jwt({"github_username": "u", "github_id": 1})}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        assert (await client.post("/api/auth/logout", headers=headers)).status_code == 200
    assert (await db.get_user_by_github_id(1)).encrypted_token is None


async def test_github_outage_shows_nothing(blocked):
    await db.upsert_user(1, "writer", auth_service.encrypt_token("writer"))
    blocked.fail["GET /user"] = 500
    assert (await dashboard("/repos/1", 1)).status_code == 401


# ── Keys and setup ──

def test_git_gets_the_token_without_showing_it_and_refuses_other_transports(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY", "secret")
    env = github_app.git_environment("tok")
    assert "GITHUB_APP_PRIVATE_KEY" not in env
    shown = subprocess.run(["git", "config", "--get", "http.https://github.com/.extraheader"], env=env, capture_output=True, text=True).stdout
    assert shown.startswith("Authorization: Basic ")
    for url in (f"ext::sh -c 'touch {tmp_path}/ran'", f"file://{tmp_path}", "http://127.0.0.1:1/x"):
        done = subprocess.run(["git", "ls-remote", url], env=env, capture_output=True, text=True)
        assert "not allowed" in done.stderr, url
    assert not (tmp_path / "ran").exists()


def test_setup_writes_keys_privately_and_keeps_other_settings(tmp_path):
    env = tmp_path / ".env"
    env.write_text("JWT_SECRET=keep\nGITHUB_CLIENT_ID=old\n")
    env.chmod(0o644)
    setup.write_env(env, {"id": 7, "slug": "s", "pem": PEM, "webhook_secret": "w", "client_id": "c", "client_secret": "d"}, "https://x")
    text = env.read_text()
    assert env.stat().st_mode & 0o777 == 0o600
    assert "JWT_SECRET=keep" in text and "old" not in text and text.count("GITHUB_CLIENT_ID=") == 1
    from dotenv import dotenv_values
    assert dotenv_values(env)["GITHUB_APP_PRIVATE_KEY"].replace("\\n", "\n").strip() == PEM.strip()


def test_setup_page_rejects_a_link_it_did_not_start(tmp_path):
    import threading
    from http.server import HTTPServer
    args = SimpleNamespace(org=None, name="N", url="https://x", port=0, public=False)
    app = {"id": 7, "slug": "s", "pem": PEM, "webhook_secret": "w", "client_id": "c", "client_secret": "d"}
    codes = []
    server = HTTPServer(("127.0.0.1", 0), setup.make_handler(args, tmp_path / ".env", "right", lambda code: codes.append(code) or app))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        assert "manifest" in httpx.get(base + "/").text
        assert httpx.get(base + "/done?code=abc&state=wrong").status_code == 400
        assert httpx.get(base + "/done?code=../x&state=right").status_code == 400
        assert codes == [] and not (tmp_path / ".env").exists()
        assert httpx.get(base + "/done?code=abc&state=right").status_code == 200 and (tmp_path / ".env").exists()
    finally:
        server.shutdown()


def test_the_app_asks_for_nothing_it_does_not_need():
    assert setup.PERMISSIONS == {"checks": "write", "contents": "read", "pull_requests": "read", "metadata": "read"}
