import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from safelane import cli
from safelane.ai.providers import Reply
from safelane.ai.team import Budget, Team
from safelane.core.check import check, check_push

ROOT = Path(__file__).parents[2]


def run_git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
                          check=True, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    run_git(path, "init", "-q", "-b", "main")
    (path / "app.py").write_text("x = 1\n")
    (path / "old.py").write_text('password = "hunter2hunter2"\n')
    run_git(path, "add", ".")
    run_git(path, "commit", "-qm", "base")
    run_git(path, "checkout", "-qb", "work")
    return path


class Model:
    name, model = "fake", "m"

    def __init__(self, answer):
        self.answer, self.prompts = answer, []

    def ask(self, system, prompt, max_output_tokens):
        self.prompts.append(prompt)
        return Reply(json.dumps(self.answer), 1, 1, 0.0, "m")


def test_removing_a_secret_is_fine(repo):
    (repo / "old.py").unlink()
    (repo / "app.py").write_text("x = 2\n")
    result = check(repo)
    assert (result.verdict, sorted(result.files)) == ("nothing found", ["app.py", "old.py"])


@pytest.mark.parametrize("stage", ["committed", "staged", "unstaged", "untracked"])
def test_a_new_secret_is_found_wherever_it_is(repo, stage):
    name = "new.py" if stage == "untracked" else "app.py"
    (repo / name).write_text('x = 1\npassword = "hunter2hunter2"\n')
    if stage in ("committed", "staged"):
        run_git(repo, "add", ".")
    if stage == "committed":
        run_git(repo, "commit", "-qm", "x")
    result = check(repo)
    assert result.exit_code == 1 and result.findings[0].file == f"{name}:2"


def test_binary_files_are_not_passed_silently(repo):
    (repo / "blob.bin").write_bytes(b"\0\1")
    run_git(repo, "add", "blob.bin")
    (repo / "new.bin").write_bytes(b"\0\1")
    result = check(repo)
    assert result.exit_code == 2 and len(result.not_analysed) == 2


def test_new_symlinks_are_not_followed(repo, tmp_path):
    (tmp_path / "secret").write_text('password = "hunter2hunter2"\n')
    (repo / "link.py").symlink_to(tmp_path / "secret")
    assert check(repo).findings == []


def test_leads_never_block_and_invented_ones_are_dropped(repo):
    (repo / "app.py").write_text("x = 1\ny = 2\n")
    lead = {"file": "app.py", "line": 2, "kind": "sql_injection", "why": "w"}
    model = Model({"leads": [lead, lead | {"line": 99}, lead | {"file": "/etc/passwd"}]})
    result = check(repo, team=Team(model))
    assert [(x.file, x.line) for x in result.leads] == [("app.py", 2)]
    assert (result.exit_code, result.verdict) == (0, "review needed")
    assert "+    2 y = 2" in model.prompts[0]


def test_unfinished_ai_review_is_inconclusive(repo):
    (repo / "app.py").write_text("x = 2\n")
    assert check(repo, team=Team(Model({"leads": []}), budget=Budget(max_calls=0))).exit_code == 2


def test_cli_reports_a_bad_base_instead_of_passing(repo, capsys):
    assert cli.main(["check", str(repo), "--base", "nope"]) == 2
    assert cli.main(["check", str(repo), "--base=--output=/tmp/x"]) == 2


def test_hook_stops_a_push_and_ignores_a_planted_module(repo, tmp_path):
    remote = tmp_path / "remote.git"
    run_git(repo, "init", "-q", "--bare", str(remote))
    run_git(repo, "remote", "add", "origin", str(remote))
    assert cli.main(["install-hook", str(repo)]) == 0
    hook = repo / ".git/hooks/pre-push"
    assert " -P -m safelane check" in hook.read_text()
    (repo / "safelane").mkdir()
    (repo / "safelane/__init__.py").write_text("")
    (repo / "safelane/__main__.py").write_text("print('PLANTED')\n")
    (repo / "app.py").write_text('password = "hunter2hunter2"\n')
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-qm", "x")
    push = subprocess.run(["git", "-C", str(repo), "push", "origin", "work"], capture_output=True, text=True,
                          env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "PYTHONPATH": f"{ROOT}:{os.environ.get('PYTHONPATH', '')}"})
    assert push.returncode != 0 and "BLOCKED" in push.stdout + push.stderr
    assert "PLANTED" not in push.stdout + push.stderr


SECRET = 'password = "hunter2hunter2"\n'


def commit(repo, name, text):
    (repo / name).write_bytes(text.encode() if isinstance(text, str) else text)
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-qm", "x")
    return run_git(repo, "rev-parse", "HEAD").stdout.strip()


def push_result(repo, sha):
    results = check_push(repo, "origin", f"refs/heads/work {sha} refs/heads/work {'0' * 40}\n")
    return max(r.exit_code for r in results)


@pytest.fixture
def pushed(repo):
    run_git(repo, "update-ref", "refs/remotes/origin/main", "main")
    return repo


def test_push_checks_the_commits_not_the_folder(pushed):
    sha = commit(pushed, "app.py", SECRET)
    (pushed / "app.py").write_text("x = 1\n")
    assert push_result(pushed, sha) == 1


def test_push_checks_the_branch_named_not_the_one_checked_out(pushed):
    sha = commit(pushed, "app.py", SECRET)
    run_git(pushed, "checkout", "-q", "main")
    assert push_result(pushed, sha) == 1


def test_first_push_checks_everything(repo):
    assert push_result(repo, run_git(repo, "rev-parse", "main").stdout.strip()) == 1


def test_push_finds_a_secret_that_a_later_commit_removed(pushed):
    commit(pushed, "app.py", SECRET)
    assert push_result(pushed, commit(pushed, "app.py", "x = 2\n")) == 1


def test_clean_push_and_branch_deletion_pass(pushed):
    assert push_result(pushed, commit(pushed, "app.py", "x = 2\n")) == 0
    assert check_push(pushed, "origin", f"(delete) {'0' * 40} refs/heads/x {'1' * 40}\n") == []


@pytest.mark.parametrize("where", ["disk", "commit"])
def test_a_carriage_return_cannot_hide_code(pushed, where):
    text = b'x = 1\rpassword = "hunter2hunter2"\n'
    if where == "disk":
        (pushed / "app.py").write_bytes(text)
        assert check(pushed).exit_code == 1
    else:
        assert push_result(pushed, commit(pushed, "app.py", text)) == 1


def test_gitattributes_cannot_hide_source(repo):
    (repo / ".gitattributes").write_text("*.py -diff\n")
    (repo / "app.py").write_text(SECRET)
    assert check(repo).exit_code == 2


def test_submodules_are_reported_even_when_told_to_ignore(repo):
    (repo / ".gitmodules").write_text('[submodule "d"]\n\tpath = dep\n\turl = ./x\n\tignore = all\n')
    run_git(repo, "add", ".gitmodules")
    run_git(repo, "update-index", "--add", "--cacheinfo", "160000," + "1" * 40 + ",dep")
    run_git(repo, "commit", "-qm", "x")
    assert any(r.startswith("dep: submodule") for r in check_push(
        repo, "origin", f"r {run_git(repo, 'rev-parse', 'HEAD').stdout.strip()} r {'0' * 40}")[0].not_analysed)


def test_a_file_name_cannot_forge_a_diff_or_reach_outside(repo, tmp_path):
    (tmp_path / "outside.py").write_text("OUTSIDE = 1\n")
    name = "a\n+++ b/..\n"
    (repo / name).parent.mkdir(parents=True)
    (repo / name).write_text("x")
    model = Model({"leads": []})
    assert check(repo, team=Team(model)).exit_code == 2
    (repo / name).unlink()
    (repo / "pkg").symlink_to(tmp_path)
    (repo / "app.py").write_text("x = 2\n")
    check(repo, team=Team(model))
    assert all("OUTSIDE" not in p for p in model.prompts)


def test_warnings_are_not_called_nothing_found(repo):
    (repo / "app.py").write_text("eval(input())\n")
    assert check(repo).verdict == "review needed"


def test_ai_review_admits_which_code_it_skipped(repo):
    (repo / "app.js").write_text("let x = 1\n")
    (repo / "notes.md").write_text("hi\n")
    result = check(repo, team=Team(Model({"leads": []})))
    assert result.not_analysed == ["app.js: the AI review covers Python files only"]


def test_advisor_cannot_clear_a_lead(repo):
    (repo / "app.py").write_text("x = 1\ny = 2\n")
    lead = {"file": "app.py", "line": 2, "kind": "sql_injection", "why": "w"}
    result = check(repo, team=Team(Model({"leads": [lead], "unsure": True}), Model({"leads": []})))
    assert len(result.leads) == 1


def test_existing_hooks_are_left_alone(repo):
    hook = repo / ".git/hooks/pre-push"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho mine\n")
    assert cli.main(["install-hook", str(repo)]) == 1
    assert hook.read_text() == "#!/bin/sh\necho mine\n"
