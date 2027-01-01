import json
import shutil
from types import SimpleNamespace

import pytest

from safelane import cli
from safelane.core import memory, project
from safelane.core.memory import Guard, place, read_store, valid_test, write_store
from safelane.core.testrun import Setup, TestRun, compare, compare_commits
from tests.core.test_check import commit, run_git
from tests.core.test_testrun import needs_gvisor, offline  # noqa: F401

CODE = "def half(n):\n    return n // 2\n"  # wrong for odd numbers
FIXED = "def half(n):\n    return n / 2\n"
OLD_TEST = "from calc import half\n\ndef test_even():\n    assert half(4) == 2\n"
NEW_TEST = OLD_TEST + "\ndef test_odd():\n    assert half(3) == 1.5\n\ndef test_zero():\n    assert half(0) == 0\n"


def build(path):
    """main holds a bug; the branch `fix` corrects it and adds a test for it."""
    (path / "tests").mkdir(parents=True)
    run_git(path, "init", "-q", "-b", "main")
    (path / "calc.py").write_text(CODE)
    commit(path, "tests/test_calc.py", OLD_TEST)
    run_git(path, "checkout", "-qb", "fix")
    (path / "calc.py").write_text(FIXED)
    commit(path, "tests/test_calc.py", NEW_TEST)
    return path


@pytest.fixture
def repo(tmp_path):
    return build(tmp_path / "repo")


@pytest.fixture(scope="module")
def learned_once(tmp_path_factory, sandbox_site):
    """The fix and its memory are on main. Learning takes several sandbox runs, so it is done once."""
    with pytest.MonkeyPatch.context() as mp:
        base = tmp_path_factory.mktemp("learned")
        mp.setenv("XDG_STATE_HOME", str(base))
        mp.setattr(project, "install", lambda *a: (sandbox_site, []))
        path = build(base / "repo")
        assert cli.main(["learn", str(path), "--note", "Half of odd numbers"]) == 0
        commit(path, "x.txt", "")
        run_git(path, "branch", "-f", "main")
        run_git(path, "checkout", "-qb", "next")
        return path


@pytest.fixture
def remembered(learned_once, offline, tmp_path):
    return shutil.copytree(learned_once, tmp_path / "repo")


@needs_gvisor
def test_learns_only_the_test_that_proves_the_fix(remembered):
    assert [(g.test, g.note, g.text.decode()) for g in read_store(remembered)] == [
        ("tests/test_calc.py::test_odd", "Half of odd numbers", NEW_TEST)]


@needs_gvisor
@pytest.mark.parametrize("test", [
    NEW_TEST,  # left alone
    NEW_TEST.replace("== 1.5", "== 1"),  # weakened to match the bug
    NEW_TEST.replace("    assert half(3) == 1.5", "    pass"),  # emptied
    OLD_TEST,  # deleted
    None,  # the whole file is gone
])
def test_a_returning_bug_is_caught_whatever_happens_to_its_test(remembered, tmp_path, test):
    (remembered / "calc.py").write_text(CODE)
    path = remembered / "tests/test_calc.py"
    path.write_text(test) if test else path.unlink()
    (remembered / "tests/test_other.py").write_text("def test_other():\n    pass\n")
    result = compare(remembered, tmp_path, accept_dropped=True)
    assert [g.test for g in result.replay.returned] == ["tests/test_calc.py::test_odd"] and result.exit_code == 1


@needs_gvisor
def test_a_harmless_change_passes_even_if_it_rewrites_the_test(remembered, tmp_path):
    (remembered / "calc.py").write_text("def half(n):\n    return n * 0.5\n")
    (remembered / "tests/test_calc.py").write_text(NEW_TEST.replace("half(3) == 1.5", "half(5) == 2.5"))
    result = compare(remembered, tmp_path)
    assert (result.exit_code, result.replay.checked) == (0, 1)


@needs_gvisor
def test_a_rename_that_stops_the_replay_needs_a_person(remembered, tmp_path):
    (remembered / "calc.py").write_text(FIXED.replace("half", "halve"))
    (remembered / "tests/test_calc.py").write_text(NEW_TEST.replace("half", "halve"))
    result = compare(remembered, tmp_path)
    assert result.exit_code == 2 and len(result.replay.unclear) == 1


@needs_gvisor
def test_memory_cannot_be_edited_by_the_change_it_judges(remembered, tmp_path):
    (remembered / "calc.py").write_text(CODE)
    (remembered / "tests/test_calc.py").write_text(OLD_TEST)
    (remembered / ".safelane/guards.json").write_text('{"guards": []}')
    result = compare(remembered, tmp_path, accept_dropped=True)
    assert len(result.replay.returned) == 1 and result.exit_code == 1


@needs_gvisor
def test_forgetting_needs_a_person(remembered, tmp_path):
    (remembered / ".safelane/guards.json").unlink()
    assert compare(remembered, tmp_path).exit_code == 1
    assert compare(remembered, tmp_path, accept_dropped=True).exit_code == 0


@needs_gvisor
def test_a_bug_that_is_already_back_is_reported_but_not_blamed(remembered, tmp_path):
    commit(remembered, "calc.py", CODE)
    run_git(remembered, "branch", "-f", "main")
    (remembered / "y.txt").write_text("y")
    result = compare(remembered, tmp_path)
    assert result.exit_code == 0 and len(result.replay.stale) == 1


@needs_gvisor
def test_guards_from_outside_work_on_bare_commits_and_differing_versions(repo, offline, tmp_path):
    start, head = (run_git(repo, "rev-parse", x).stdout.strip() for x in ("fix", "main"))  # the fix is undone
    other = NEW_TEST + "\ndef test_seven():\n    assert half(7) == 3.5\n"
    guards = [Guard("tests/test_calc.py::test_odd", NEW_TEST.encode()), Guard("tests/test_calc.py::test_seven", other.encode()),
              Guard("tests/test_gone.py::test_x", None)]
    result = compare_commits(repo, start, head, tmp_path, guards, learn=True)
    assert [g.test for g in result.replay.returned] == ["tests/test_calc.py::test_odd", "tests/test_calc.py::test_seven"]
    assert [g.test for g in result.replay.unclear] == ["tests/test_gone.py::test_x"] and result.learned == []


@needs_gvisor
def test_a_new_feature_is_not_mistaken_for_a_fix(repo, offline, tmp_path):
    (repo / "tests/test_new.py").write_text("from calc import brand_new\n\ndef test_new():\n    brand_new()\n")
    (repo / "calc.py").write_text(FIXED + "\ndef brand_new():\n    pass\n")
    assert [g.test for g in compare(repo, tmp_path, learn=True).learned] == ["tests/test_calc.py::test_odd"]


def test_flaky_tests_are_not_remembered(tmp_path):
    """Results of: old code, new code, old code, new code."""
    new, old, t = tmp_path / "new", tmp_path / "old", "test_a.py::"
    for folder in (new, old):
        folder.mkdir()
    (new / "test_a.py").write_text("x")
    runs = [TestRun(failed={t + "real", t + "lucky", t + "late"}), TestRun(passed={t + "real", t + "lucky", t + "late"}),
            TestRun(failed={t + "real", t + "late"}, passed={t + "lucky"}), TestRun(passed={t + "real"}, failed={t + "late"})]
    runner = SimpleNamespace(run_once=lambda *a: runs.pop(0))
    learned = memory.learn(runner, old, new, Setup(), TestRun(passed={t + "real", t + "lucky", t + "late"}), Setup())
    assert [g.test for g in learned] == [t + "real"] and runs == []


def test_store_ignores_what_it_cannot_trust(tmp_path):
    (tmp_path / "outside.txt").write_text("secret")
    repo = tmp_path / "r"
    repo.mkdir()
    write_store(repo, [Guard("tests/a.py::t", b"good"), Guard("tests/a.py::u", b"good")], "n")
    store = json.loads((repo / ".safelane/guards.json").read_text())
    store["guards"] += [{"test": "../x.py::t", "file": "0" * 24}, {"test": "a.py::t", "file": "../../../outside"}, {"test": 3, "file": "0" * 24}]
    (repo / ".safelane/guards.json").write_text(json.dumps(store))
    assert [g.test for g in read_store(repo)] == ["tests/a.py::t", "tests/a.py::u"]
    stored = next((repo / ".safelane/guards").iterdir())
    stored.write_bytes(b"edited")
    assert [g.text for g in read_store(repo)] == [None, None]
    stored.unlink()
    stored.symlink_to(tmp_path / "outside.txt")
    assert [g.text for g in read_store(repo)] == [None, None]


@pytest.mark.parametrize("link", [".safelane", ".safelane/guards", ".safelane/guards.json"])
def test_writing_never_follows_a_link_out(tmp_path, link):
    outside, repo = tmp_path / "outside", tmp_path / "r"
    outside.mkdir()
    (repo / link).parent.mkdir(parents=True)
    (repo / link).symlink_to(outside)
    with pytest.raises(RuntimeError):
        write_store(repo, [Guard("a.py::t", b"x")], "n")
    (repo / "tests").symlink_to(outside)
    assert place(repo, "tests/a.py", b"x") is False and list(outside.iterdir()) == []


@pytest.mark.parametrize("test,ok", [("tests/a.py::t[x y]", True), ("/etc/a.py::t", False), ("../a.py::t", False), ("a.py", False),
                                     ("a.txt::t", False), (".git/a.py::t", False), ("a.py::t\n-p evil", False), (None, False)])
def test_ids(test, ok):
    assert valid_test(test) is ok
