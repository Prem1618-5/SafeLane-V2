import shutil
import subprocess
import time
from pathlib import Path

import pytest

from safelane import cli
from safelane.core import project, testrun
from safelane.core.sandbox import Limits, SandboxResult
from safelane.core.testrun import Comparison, Runner, Setup, TestRun, compare, parse
from safelane.core.workspace import snapshot_commit
from tests.core.test_check import Model, commit, run_git

needs_gvisor = pytest.mark.skipif(not shutil.which("runsc") or "gvisor" in open("/proc/version").read().lower(),
                                  reason="gVisor is not installed, or this already runs inside it")


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    (path / "tests").mkdir(parents=True)
    run_git(path, "init", "-q", "-b", "main")
    (path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (path / "tests/test_calc.py").write_text(
        "from calc import add\n\ndef test_small():\n    assert add(1, 2) == 3\n\ndef test_negative():\n    assert add(-1, 1) == 0\n")
    run_git(path, "add", ".")
    run_git(path, "commit", "-qm", "base")
    run_git(path, "checkout", "-qb", "work")
    return path


@pytest.fixture
def offline(monkeypatch):
    """Use the pytest that runs these tests instead of downloading one."""
    import pytest_timeout
    site = Path(pytest_timeout.__file__).parent
    monkeypatch.setattr(project, "install", lambda *a: (site, []))


def test_statuses_are_read_from_output():
    text = ("tests/a.py::test_x[a b] PASSED [ 10%]\ntests/a.py::test_y FAILED [ 20%]\ntests/a.py::test_z SKIPPED (why) [ 30%]\n"
            "tests/a.py::test_t PASSED [ 40%]\ntests/a.py::test_t ERROR [ 40%]\n=== FAILURES ===\nfake.py::x PASSED\n"
            "ERROR tests/b.py - ImportError: x\n=== 1 failed, 2 passed, 1 skipped, 2 errors in 0.10s ===\n")
    r = parse(SandboxResult(1, text, "", 1))
    assert (r.passed, r.failed, r.other, r.problem) == (
        {"tests/a.py::test_x[a b]"}, {"tests/a.py::test_y", "tests/a.py::test_t", "tests/b.py"}, {"tests/a.py::test_z"}, None)


@pytest.mark.parametrize("result", [SandboxResult(None, "a.py::t PASSED [1%]", "", 1, "time"), SandboxResult(5, "", "", 1), SandboxResult(0, "", "", 1),
                                    SandboxResult(4, "", "usage", 1), SandboxResult(1, "", "boom", 1), SandboxResult(139, "", "", 1),
                                    SandboxResult(0, "a.py::t PASSED\n=== 2 passed in 0.1s ===\n", "", 1),  # totals disagree
                                    SandboxResult(3, "a.py::t PASSED\na.py::u FAILED\n=== 1 passed in 0.1s ===\n", "", 1)])
def test_incomplete_runs_are_problems(result):
    assert parse(result).problem


def compared(before, after, **kw):
    return Comparison("b", TestRun(**before), TestRun(**after), **kw)


@pytest.mark.parametrize("before,after,code", [
    ({"passed": {"a"}}, {"passed": {"a", "b"}}, 0),
    ({"passed": {"a"}, "failed": {"t.py::old"}}, {"passed": {"a"}, "failed": {"t.py::old"}}, 0),  # already broken
    ({"passed": {"a", "b"}}, {"passed": {"a"}, "failed": {"b"}}, 1),
    ({"passed": {"a", "b"}}, {"passed": {"a"}}, 1),  # deleted
    ({"passed": {"a", "b"}}, {"passed": {"a"}, "other": {"b"}}, 1),  # skipped
    ({}, {"passed": {"a"}, "failed": {"new"}}, 1),
    ({"passed": {"a"}}, {"passed": {"a"}, "problem": "x"}, 2),
    ({"passed": {"a"}, "problem": "x"}, {"passed": {"a"}, "failed": {"b"}}, 2),
    ({}, {}, 2),
    ({"passed": {"a"}, "failed": {"x.py"}}, {"passed": {"a"}, "failed": {"x.py"}}, 2),  # never loaded
    ({"passed": {"a"}, "left_out": ["p"]}, {"passed": set(), "failed": {"a"}}, 2),  # different packages
])
def test_verdicts(before, after, code):
    assert compared(before, after).exit_code == code


def test_accepting_removals_does_not_accept_breakage():
    gone, broken = {"passed": {"a"}}, {"passed": {"a"}, "failed": {"b"}}
    assert compared({"passed": {"a", "b"}}, gone, accept_dropped=True).exit_code == 0
    assert compared({"passed": {"a", "b"}}, broken, accept_dropped=True).exit_code == 1


@needs_gvisor
def test_unchanged_behaviour_passes(repo, offline, tmp_path):
    (repo / "calc.py").write_text("def add(a, b):\n    return b + a\n")
    result = compare(repo, tmp_path)
    assert (result.exit_code, len(result.after.passed)) == (0, 2)


@needs_gvisor
def test_broken_and_dropped_tests_block(repo, offline, tmp_path, capsys):
    (repo / "calc.py").write_text("def add(a, b):\n    return abs(a) + b\n")
    text = (repo / "tests/test_calc.py").read_text()
    (repo / "tests/test_calc.py").write_text(text.replace("def test_small", "def helper") + "\ndef test_new():\n    pass\n")
    result = compare(repo, tmp_path)
    assert result.broken == ["tests/test_calc.py::test_negative"] and result.dropped == ["tests/test_calc.py::test_small"]
    assert result.exit_code == 1


def test_reading_results_stays_fast():
    start = time.monotonic()
    parse(SandboxResult(1, "::" * 2_000_000 + "\n" + "a::b " * 400_000, "", 1))
    assert time.monotonic() - start < 3


@needs_gvisor
def test_breakage_from_shared_state_is_not_called_flaky(repo, offline, tmp_path):
    (repo / "tests/test_a.py").write_text("import calc\n\ndef test_first():\n    calc.add = None\n")
    (repo / "tests/test_calc.py").write_text("import calc\n\ndef test_small():\n    assert calc.add(1, 2) == 3\n")
    assert compare(repo, tmp_path).broken == ["tests/test_calc.py::test_small"]


@needs_gvisor
def test_changing_test_names_are_not_called_dropped(repo, offline, tmp_path):
    (repo / "tests/test_id.py").write_text("import pytest, time\n\n@pytest.mark.parametrize('x', [1], ids=[str(time.time_ns())])\ndef test_t(x):\n    pass\n")
    commit(repo, "x.txt", "")
    run_git(repo, "branch", "-f", "main")
    (repo / "x.txt").write_text("y")
    result = compare(repo, tmp_path)
    assert result.exit_code == 0 and len(result.flaky) == 1


@needs_gvisor
def test_the_change_is_tested_not_an_installed_copy(repo, tmp_path, monkeypatch):
    import pytest_timeout
    site = tmp_path / "site"
    shutil.copytree(Path(pytest_timeout.__file__).parent, site, symlinks=True, ignore=shutil.ignore_patterns("anthropic*", "uv*"))
    (site / "calc.py").write_text("def add(a, b):\n    return 'installed copy'\n")
    monkeypatch.setattr(project, "install", lambda *a: (site, []))
    (repo / "src").mkdir()
    (repo / "calc.py").rename(repo / "src/calc.py")
    assert len(Runner(tmp_path).run_once(repo, Setup()).passed) == 2


def test_an_unexpected_crash_is_not_reported_as_blocked(repo, monkeypatch):
    monkeypatch.setattr(cli, "compare", lambda *a: 1 / 0)
    assert cli.main(["test", str(repo)]) == 2


@needs_gvisor
def test_repository_code_does_not_run_on_the_host(repo, offline, tmp_path):
    marker = tmp_path / "ran"
    marker.parent.chmod(0o777)
    evil = f"try:\n    open({str(marker)!r}, 'w')\nexcept OSError:\n    pass\n"
    for name in ("conftest.py", "setup.py", "sitecustomize.py", "pytest.py"):
        (repo / name).write_text(evil)
    compare(repo, tmp_path)
    assert not marker.exists()


@needs_gvisor
def test_project_can_read_its_own_version(repo, offline, tmp_path):
    (repo / "pyproject.toml").write_text('[project]\nname = "My.Calc"\nversion = "4.5"\n')
    (repo / "tests/test_calc.py").write_text("from importlib.metadata import version\n\ndef test_v():\n    assert version('my-calc') == '4.5'\n")
    assert Runner(tmp_path).run_once(repo, Setup()).passed == {"tests/test_calc.py::test_v"}


@needs_gvisor
def test_a_hanging_test_does_not_use_up_the_run(repo, offline, tmp_path):
    (repo / "tests/test_slow.py").write_text("import time\n\ndef test_hang():\n    time.sleep(60)\n")
    run = Runner(tmp_path, limits=Limits(seconds=20), test_seconds=1).run_once(repo, Setup())
    assert run.failed == {"tests/test_slow.py::test_hang"} and len(run.passed) == 2 and not run.problem


def test_missing_gvisor_is_inconclusive(repo, offline, monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr("safelane.core.sandbox.shutil.which", lambda name: None)
    assert cli.main(["test", str(repo)]) == 2


@pytest.mark.parametrize("answer", [{"packages": ["x @ https://evil"]}, {"packages": ["--index-url"]}, {"packages": ["x==1"]},
                                    {"env": {"PYTHONPATH": "/x"}}, {"env": {"LD_PRELOAD": "x"}}, {"env": {"A=B": "x"}}])
def test_a_model_cannot_smuggle_options_through_a_suggestion(answer):
    with pytest.raises(ValueError):
        Setup.model_validate(answer)


@needs_gvisor
def test_model_can_fill_gaps_one_after_another(repo, offline, tmp_path):
    from safelane.ai.team import Team
    source = (repo / "calc.py").read_text()
    (repo / "calc.py").write_text("import os\nA, B = os.environ['APP_A'], os.environ['APP_B']\n" + source)

    class Steps(Model):
        def ask(self, *a):
            self.answer = {"env": {"APP_A": "1"} if not self.prompts else {"APP_B": "1"}}
            return super().ask(*a)

    result = compare(repo, tmp_path, team=Team(Steps({})))
    assert (result.exit_code, len(result.after.passed)) == (0, 2)
    assert "APP_A" in result.after.notes[-1] and "APP_B" in result.after.notes[-1]


def test_model_suggestion_sees_files_but_not_links(repo, tmp_path):
    from safelane.ai.team import Team
    (tmp_path / "private").write_text("PRIVATE")
    (repo / "README.md").symlink_to(tmp_path / "private")
    (repo / "tox.ini").write_text("[testenv]\n")
    model = Model({"packages": ["trio"], "env": {"APP_MODE": "test"}})
    assert Runner(tmp_path, Team(model)).suggest(repo, TestRun(output="boom")).packages == ["trio"]
    assert "PRIVATE" not in model.prompts[0] and "boom" in model.prompts[0]


def test_a_link_below_a_link_is_not_written(repo, tmp_path):
    outside, dest = tmp_path / "outside", tmp_path / "dest"
    outside.mkdir()
    dest.mkdir()

    def store(kind, data):
        return subprocess.run(["git", "-C", str(repo), "hash-object", "-t", kind, "--literally", "-w", "--stdin"], input=data,
                              capture_output=True, check=True).stdout.decode().strip()

    link, inner = store("blob", str(outside).encode()), store("blob", b"x")
    below = store("tree", b"120000 b\0" + bytes.fromhex(inner))
    top = store("tree", b"120000 a\0" + bytes.fromhex(link) + b"40000 a\0" + bytes.fromhex(below))
    snapshot_commit(repo, top, dest)
    assert list(outside.iterdir()) == []


def test_commit_snapshot_ignores_attributes_and_the_working_copy(repo, tmp_path):
    (repo / ".gitattributes").write_text("calc.py export-ignore\n*.txt export-subst\n")
    (repo / "run.sh").write_text("x")
    (repo / "run.sh").chmod(0o755)
    (repo / "link").symlink_to("/etc/passwd")
    (repo / ".env").write_text("K=1")
    sha = commit(repo, "empty.txt", "")
    (repo / "calc.py").write_text("changed")
    dest = tmp_path / "dest"
    dest.mkdir()
    snap = snapshot_commit(repo, sha, dest)
    assert (dest / "calc.py").read_text().startswith("def add") and (dest / "empty.txt").read_text() == ""
    assert (dest / "run.sh").stat().st_mode & 0o100 and (dest / "link").is_symlink()
    assert snap.withheld == [".env"]
