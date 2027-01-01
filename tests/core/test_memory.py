import json
import shutil
import time
from types import SimpleNamespace

import pytest

from safelane import cli
from safelane.core import memory, project
from safelane.core.memory import Guard, StoreProblem, place, read_store, valid_test, write_store
from safelane.core.testrun import Runner, Setup, TestRun, compare, compare_commits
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
    result = compare(remembered, tmp_path)
    assert len(result.replay.returned) == len(result.replay.forgotten) == 1 and result.exit_code == 1


@needs_gvisor
@pytest.mark.parametrize("damage", ["{", '{"guards": [{"test": "a.py::t", "file": "000000000000000000000000"}]}', "no copy"])
def test_a_damaged_memory_cannot_be_merged(remembered, tmp_path, damage):
    if damage == "no copy":
        next((remembered / ".safelane/guards").iterdir()).unlink()
    else:
        (remembered / ".safelane/guards.json").write_text(damage)
    result = compare(remembered, tmp_path, accept_dropped=True)
    assert result.exit_code == 2 and "memory is damaged" in " ".join(result.not_analysed)


CONFTEST = "import pytest\n\n@pytest.fixture\ndef expected():\n    return 1.5\n"
USES_IT = "from calc import half\n\ndef test_odd(expected):\n    assert half(3) == expected\n"


@needs_gvisor
@pytest.mark.parametrize("code,conftest,kind", [
    (CODE, CONFTEST.replace("1.5", "1"), "unclear"),  # the bug returns and the fixture is bent to match
    (FIXED, CONFTEST.replace("import pytest", "import pytest  # tidy"), None),
])
def test_a_returning_bug_cannot_hide_in_a_fixture(repo, offline, tmp_path, code, conftest, kind):
    (repo / "tests/conftest.py").write_text(CONFTEST)
    start = commit(repo, "tests/test_calc.py", USES_IT)
    (repo / "calc.py").write_text(code)
    head = commit(repo, "tests/conftest.py", conftest)
    result = compare_commits(repo, start, head, tmp_path, [Guard("tests/test_calc.py::test_odd", USES_IT.encode())])
    assert [k for k in ("returned", "unclear", "unread", "stale") if getattr(result.replay, k)] == ([kind] if kind else [])
    assert result.exit_code == (2 if kind else 0)


@needs_gvisor
def test_many_versions_of_one_file_fit_in_one_run(repo, offline, tmp_path, monkeypatch):
    guards = [Guard("tests/test_calc.py::test_odd", f"{NEW_TEST}\n# version {i}\n".encode()) for i in range(12)]
    runs = []
    real = Runner.run_once
    monkeypatch.setattr(Runner, "run_once", lambda self, *a: runs.append(a) or real(self, *a))
    (repo / "tests/test_calc.py").write_text(NEW_TEST + "\n")
    head = commit(repo, "x.txt", "")
    result = compare_commits(repo, run_git(repo, "rev-parse", "HEAD~1").stdout.strip(), head, tmp_path, guards)
    assert (result.exit_code, result.replay.checked, len(runs)) == (0, 12, 3)


@needs_gvisor
def test_one_blocked_path_does_not_affect_other_entries(repo, offline, tmp_path):
    other = "from calc import half\n\ndef test_even():\n    assert half(8) == 4\n"
    start = commit(repo, "tests/test_more.py", other)
    (repo / "tests/test_calc.py").unlink()
    (repo / "tests/test_calc.py").mkdir()
    head = commit(repo, "tests/test_calc.py/keep.txt", "")
    guards = [Guard("tests/test_calc.py::test_odd", NEW_TEST.encode()), Guard("tests/test_more.py::test_even", other.encode() + b"# old")]
    result = compare_commits(repo, start, head, tmp_path, guards)
    assert [g.test for g in result.replay.unclear] == ["tests/test_calc.py::test_odd"] and result.replay.unread == []


def scripted(tmp_path, *runs):
    """Replay one guard against scripted results, in order: new, new again, old, old again."""
    for name in ("old", "new"):
        (tmp_path / name).mkdir()
    queue = list(runs)
    runner = SimpleNamespace(run_once=lambda *a: queue.pop(0))
    out = memory.replay(runner, [Guard("test_a.py::t", b"x")], tmp_path / "old", tmp_path / "new", Setup(), TestRun(), Setup(), time.monotonic() + 99)
    return [k for k in ("returned", "unclear", "unread", "stale") if getattr(out, k)], len(queue)


T = "test_a.py::t"
OK, BAD, CUT, NONE = (lambda: TestRun(passed={T})), (lambda: TestRun(failed={T})), (lambda: TestRun(problem="stopped")), (lambda: TestRun())


@pytest.mark.parametrize("runs,expected", [
    ((BAD, OK), []),  # flaky on the new code
    ((BAD, BAD, OK), ["returned"]),
    ((BAD, BAD, BAD, OK), ["returned"]),  # flaky on the old code is not "already broken"
    ((BAD, BAD, BAD, BAD), ["stale"]),
    ((BAD, BAD, CUT, CUT), ["unread"]),  # the old code could not be checked: never a pass
    ((CUT, CUT, OK), ["unread"]),
    ((NONE, NONE, OK), ["unclear"]),
])
def test_each_outcome(tmp_path, runs, expected):
    assert scripted(tmp_path, *(r() for r in runs)) == (expected, 0)


def test_out_of_time_is_never_a_pass(tmp_path):
    for name in ("old", "new"):
        (tmp_path / name).mkdir()
    out = memory.replay(None, [Guard(T, b"x")], tmp_path / "old", tmp_path / "new", Setup(), TestRun(), Setup(), time.monotonic())
    assert len(out.unread) == 1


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
    assert [g.test for g in result.replay.unread] == ["tests/test_gone.py::test_x"] and result.learned == []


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
    learned = memory.learn(runner, old, new, Setup(), TestRun(passed={t + "real", t + "lucky", t + "late"}), Setup(), time.monotonic() + 99)
    assert [g.test for g in learned] == [t + "real"] and runs == []


@pytest.mark.parametrize("entry", [{"test": "../x.py::t", "file": "0" * 24}, {"test": "a.py::t", "file": "../../../outside"}, {"test": 3, "file": "0" * 24}, 7])
def test_a_store_with_a_strange_entry_is_damaged_not_shorter(tmp_path, entry):
    write_store(tmp_path, [Guard("tests/a.py::t", b"good"), Guard("tests/a.py::u", b"good")], "n")
    index = tmp_path / ".safelane/guards.json"
    store = json.loads(index.read_text())
    assert len(read_store(tmp_path)) == len(store["guards"]) == 2
    index.write_text(json.dumps({"guards": [*store["guards"], entry]}))
    with pytest.raises(StoreProblem):
        read_store(tmp_path)


def test_learning_replaces_a_planted_link_instead_of_writing_through_it(tmp_path):
    hook = tmp_path / ".git/hooks/pre-push"
    hook.parent.mkdir(parents=True)
    hook.write_text("mine")
    name = memory._digest(b"planted")
    (tmp_path / ".safelane/guards").mkdir(parents=True)
    (tmp_path / f".safelane/guards/{name}.txt").symlink_to("../../.git/hooks/pre-push")
    write_store(tmp_path, [Guard("a.py::t", b"planted")], "n")
    assert hook.read_text() == "mine" and [g.text for g in read_store(tmp_path)] == [b"planted"]


@pytest.mark.parametrize("link", [".safelane", ".safelane/guards"])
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
