"""Reading and installing for a repository that may be hostile. Nothing in it may run on the host."""
import json
import subprocess
from pathlib import Path

import pytest

from safelane.core import project
from safelane.core.project import DependencyError, missing_packages, read_project


def make(root, files):
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    return root


def test_reads_every_common_format(tmp_path):
    p = read_project(make(tmp_path, {
        "pyproject.toml": '[project]\nname="demo"\nversion="1.2"\nrequires-python=">=3.10"\ndependencies=["a>=1"]\n'
                          '[project.optional-dependencies]\ntest=["b"]\ndocs=["sphinx"]\n[dependency-groups]\ndev=["c", {include-group="x"}]\n'
                          '[tool.poetry.dependencies]\npython="^3.10"\nd="^2.1"\ne={version="1.0"}\n',
        "setup.cfg": "[options]\ninstall_requires =\n    f\n",
        "setup.py": "from setuptools import setup\nsetup(install_requires=['g'])",
        "requirements.txt": "h==1  # note\n-r requirements/more.txt\n", "requirements/more.txt": "i\n",
        "requirements-dev.txt": "j\n", "tox.ini": "[testenv]\ndeps =\n    k\n    {toxinidir}/x\n"}))
    assert sorted(p.runtime) == ["a>=1", "d>=2.1", "e==1.0", "f", "g", "h==1", "i"]
    assert set(p.dev) == {"b", "c", "j", "k"}
    assert (p.name, p.version, p.requires_python) == ("demo", "1.2", ">=3.10")


def test_the_repository_cannot_choose_where_code_comes_from(tmp_path):
    p = read_project(make(tmp_path, {"requirements.txt": "\n".join([
        "--index-url https://evil.example/simple", "-i https://evil.example", "--extra-index-url=https://evil.example",
        "--find-links ./wheels", "--trusted-host evil.example", "git+https://evil.example/x.git", "https://evil.example/x.whl",
        "./local.whl", "named @ https://evil.example/named.whl", "ok>=1"])}))
    assert p.runtime == ["named", "ok>=1"]
    assert "evil" not in " ".join(p.runtime) and len(p.notes) == 9


def test_a_line_break_in_a_marker_cannot_add_an_installer_option(tmp_path, installer):
    hidden = 'six; platform_machine != "a\\x22\\n--option\\n#"'
    p = read_project(make(tmp_path, {"pyproject.toml": f"[project]\ndependencies = [{json.dumps(hidden)}]\n"}))
    assert p.runtime == [] and "control characters" in p.notes[0]
    with pytest.raises(DependencyError, match="Refused"):
        project.install(["six\n--option"], [], [], "/usr/bin/python3.12", tmp_path)
    with pytest.raises(DependencyError, match="Refused"):
        project._install(["six"], ["-e /x"], "/usr/bin/python3.12", tmp_path, 1e12)
    assert all("--option" not in line for _, _, lines in installer[0] for line in lines)


def test_a_flood_of_dependencies_is_capped(tmp_path):
    p = read_project(make(tmp_path, {"requirements-dev.txt": "\n".join(f"p{i}" for i in range(5000))}))
    assert len(p.dev) == project.MAX_REQUIREMENTS and project.TOO_MANY in p.notes


def test_setup_py_is_never_executed(tmp_path):
    marker = tmp_path / "ran"
    p = read_project(make(tmp_path, {"setup.py": f"open({str(marker)!r},'w')\nfrom setuptools import setup\nsetup(install_requires=open('x').read())"}))
    assert not marker.exists() and "computed by code" in p.notes[0]


def test_manifests_cannot_point_outside_the_repository(tmp_path):
    make(tmp_path, {"outside.txt": "leaked\n"})
    repo = make(tmp_path / "repo", {"requirements.txt": "-r ../outside.txt\n-r /etc/hostname\n"})
    (repo / "requirements-dev.txt").symlink_to(tmp_path / "outside.txt")
    p = read_project(repo)
    assert p.runtime == p.dev == []


@pytest.mark.parametrize("name,text", [("pyproject.toml", "[["), ("pyproject.toml", "project = 1"), ("pyproject.toml", '[project]\ndependencies = 3'),
                                       ("setup.cfg", "x"), ("setup.py", "(" * 5000), ("requirements.txt", "\0\n;;\n"), ("uv.lock", "package = 1")])
def test_broken_manifests_do_not_crash(tmp_path, name, text):
    read_project(make(tmp_path, {name: text}))


def test_circular_requirements_end(tmp_path):
    assert read_project(make(tmp_path, {"requirements.txt": "-r requirements.txt\na\n"})).runtime == ["a"]


def test_lock_file_versions_follow_the_python_version(tmp_path):
    p = read_project(make(tmp_path, {"uv.lock": '''
[[package]]
name = "one"
version = "1.0"
[[package]]
name = "two"
version = "1.0"
resolution-markers = ["python_full_version < '3.10'"]
[[package]]
name = "two"
version = "2.0"
resolution-markers = ["python_full_version >= '3.10'"]
[[package]]
name = "bad\\n--index-url https://evil"
version = "1"
'''}))
    assert [x.replace('"', "'") for x in p.locked] == ["one==1.0", "two==1.0; python_full_version < '3.10'", "two==2.0; python_full_version >= '3.10'"]


def test_missing_modules_become_packages_but_never_the_projects_own(tmp_path):
    make(tmp_path, {"mine/__init__.py": "", "src/lib.py": "", "packages/a/deep/__init__.py": ""})
    text = "".join(f"ModuleNotFoundError: No module named '{m}'\n" for m in ("yaml", "trio.testing", "mine.x", "lib", "json", "deep"))
    assert missing_packages(text, tmp_path) == ["pyyaml", "trio"]


@pytest.fixture
def installer(monkeypatch):
    """A stand-in for uv: fails if any requirement in `bad` is requested."""
    calls, bad = [], set()

    def run(command, **kw):
        listing = Path(command[command.index("-r") + 1]).read_text().split("\n")
        calls.append((command, kw["env"], [x for x in listing if x]))
        return subprocess.CompletedProcess(command, 1 if bad & set(listing) else 0, "", "no wheel")

    monkeypatch.setattr(project.subprocess, "run", run)
    return calls, bad


def test_install_uses_pypi_wheels_and_no_host_secrets(tmp_path, installer, monkeypatch):
    monkeypatch.setenv("UV_INDEX_URL", "https://evil.example")
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    project.install(["a"], [], [], "/usr/bin/python3.12", tmp_path)
    command, env, _ = installer[0][0]
    assert ":all:" in command and "--only-binary" in command and project.PYPI in command
    assert not {"UV_INDEX_URL", "GITHUB_TOKEN"} & env.keys()


def test_one_bad_optional_package_does_not_take_the_others_with_it(tmp_path, installer):
    calls, bad = installer
    bad |= {"x==1", "y"}
    _, left_out = project.install(["a"], ["b", "x==1", "c", "y"], [], "/usr/bin/python3.12", tmp_path)
    assert left_out == ["y"] and calls[-1][2] == ["a", "b", "c", "x"]  # x was relaxed from its pin


def test_a_bad_required_package_is_an_error(tmp_path, installer):
    installer[1].add("a")
    with pytest.raises(DependencyError):
        project.install(["a"], ["b"], [], "/usr/bin/python3.12", tmp_path)


def test_unsupported_python_is_an_error():
    with pytest.raises(DependencyError, match="needs Python"):
        project.choose_python(">=3.99")
