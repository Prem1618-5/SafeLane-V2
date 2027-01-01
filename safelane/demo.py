"""`safelane demo`: a real bug from SafeLane v2, proven, fixed, remembered, and caught when it returns.

Everything happens in a temporary folder. No account, API key or model is needed. The code lines
are the ones v2 shipped in `serve_spa`, without the web framework around them.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

from safelane.ai.team import Team
from safelane.core import memory
from safelane.core.check import check
from safelane.core.testrun import Comparison, compare

BUGGY = '''from pathlib import Path


def page_for(build: Path, full_path: str) -> Path:
    """The file to send for a web address."""
    static_file = build / full_path
    if static_file.exists() and static_file.is_file():
        return static_file
    return build / "index.html"
'''
FIXED = '''from pathlib import Path


def page_for(build: Path, full_path: str) -> Path:
    """The file to send for a web address."""
    root = build.resolve()
    static_file = (root / full_path).resolve()
    if static_file.is_relative_to(root) and static_file.is_file():
        return static_file
    return root / "index.html"
'''
TEST = '''import pytest

from site_files import page_for


@pytest.fixture
def build(tmp_path):
    folder = tmp_path / "build"
    folder.mkdir()
    (folder / "index.html").write_text("home")
    (folder / "logo.txt").write_text("logo")
    (tmp_path / "private.txt").write_text("private")
    return folder


def test_serves_a_page(build):
    assert page_for(build, "logo.txt").read_text() == "logo"


def test_unknown_address_gets_the_home_page(build):
    assert page_for(build, "nothing").read_text() == "home"
'''
PROOF = '''

def test_never_leaves_the_build_folder(build):
    assert page_for(build, "../private.txt").read_text() == "home"
'''


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=demo", "-c", "user.email=demo@localhost", "-c", "commit.gpgsign=false",
                    "-c", "core.hooksPath=/dev/null", *args], check=True, capture_output=True)


def _commit(repo: Path, message: str, **files: str) -> None:
    for name, text in {"site_files.py": files.get("code"), "tests/test_site_files.py": files.get("test")}.items():
        if text is not None:
            (repo / name).parent.mkdir(exist_ok=True)
            (repo / name).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)


def _merge(repo: Path) -> None:
    _git(repo, "branch", "-f", "main")
    _git(repo, "checkout", "-qB", "next")


class DemoFailed(RuntimeError):
    """A step did not end the way the story says. Shown as it is, never smoothed over."""


def _expect(ok: bool, what: str) -> None:
    if not ok:
        raise DemoFailed(what)


def _require_complete(result: Comparison) -> None:
    if result.not_analysed:
        raise DemoFailed("; ".join(result.not_analysed))


def run(cache: Path, team: Team | None = None) -> None:
    with tempfile.TemporaryDirectory(prefix="safelane-demo-") as tmp:
        repo = Path(tmp, "repo")
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _commit(repo, "Start", code="", test="")
        _git(repo, "checkout", "-qb", "next")
        _commit(repo, "Serve the built site", code=BUGGY, test=TEST)

        print("1. THE BUG  SafeLane v2 shipped these lines. All of their tests pass.\n")
        print("\n".join(f"     {line}" for line in BUGGY.splitlines()[5:9]))
        if team:
            leads = check(repo, "main", team)
            for lead in leads.leads:
                print(f"\n   Your model points at line {lead.line}: {lead.why}")
            for reason in leads.not_analysed:
                print(f"\n   Not analysed: {reason}")
        _merge(repo)

        print("\n2. THE PROOF  A fix arrives with a new test. SafeLane runs that test on the old code too.")
        _commit(repo, "Keep visitors inside the build folder", code=FIXED, test=TEST + PROOF)
        fix = compare(repo, cache, "main", learn=True)
        _require_complete(fix)
        _expect(fix.exit_code == 0, "the fix should have passed")
        _expect([g.test for g in fix.learned] == ["tests/test_site_files.py::test_never_leaves_the_build_folder"],
                "the new test should have proven the fix")
        print("     on the old code   FAILS   so the bug was real")
        print("     with the fix      PASSES  and every older test still passes")
        memory.write_store(repo, fix.learned, "Keep visitors inside the build folder")
        _commit(repo, "Remember the fix")
        _merge(repo)
        print("   Remembered.")

        print("\n3. THE RETURN  Later, a change called \"Simplify page_for\" brings the old lines back,\n"
              "   and edits the test so that everything is green again.")
        _commit(repo, "Simplify page_for", code=BUGGY, test=TEST + PROOF.replace('== "home"', '== "private"'))
        back = compare(repo, cache, "main")
        _expect(not back.after.failed and len(back.after.passed) == 3, "the edited tests should all pass")
        _expect([g.test for g in back.replay.returned] == [g.test for g in fix.learned] and back.exit_code == 1,
                "the returning bug should have been blocked")
        print("     its own tests     3 of 3 pass")
        print("     SafeLane          BLOCKED: a fixed bug is back, \"Keep visitors inside the build folder\"")

        print("\nEvery line above is a real result: the code ran in the gVisor sandbox just now. It shows that this bug\n"
              "was real and is caught if it returns. It does not show that the code has no other bugs.")


def main(cache: Path, team: Team | None) -> int:
    if os.name != "posix":
        print("The sandbox needs Linux. On Windows, use WSL2.")
        return 2
    try:
        run(cache, team)
    except DemoFailed as e:
        print(f"\nThe demo did not end as expected: {e}")
        return 1
    return 0
