import json
import subprocess
import sys
from pathlib import Path

import pytest

from safelane import cli
from safelane.ai.providers import Reply
from safelane.ai.team import Budget, Team
from safelane.core.check import check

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
    assert (result.exit_code, result.verdict) == (0, "review the leads")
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
                          env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "PYTHONPATH": str(ROOT)})
    assert push.returncode != 0 and "BLOCKED" in push.stdout + push.stderr
    assert "PLANTED" not in push.stdout + push.stderr


def test_existing_hooks_are_left_alone(repo):
    hook = repo / ".git/hooks/pre-push"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho mine\n")
    assert cli.main(["install-hook", str(repo)]) == 1
    assert hook.read_text() == "#!/bin/sh\necho mine\n"
