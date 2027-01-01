"""Run a repository's own tests in the sandbox, before and after a change, and compare.

Coding agents sometimes reach green by deleting, skipping or breaking tests. This runs the tests
at the merge base and on the change, and reports every test that used to pass and no longer does.

Limit: the results are printed by the code under test, so code written to lie about its own
tests can do so. This catches breakage and quietly dropped tests, not deliberate forgery.
"""
from __future__ import annotations

import re
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import Field, field_validator

from safelane.ai.context import Section, pack
from safelane.ai.providers import ProviderError
from safelane.ai.team import Answer, BudgetExceeded, Team
from safelane.core import project as projects
from safelane.core.check import find_base, root
from safelane.core.sandbox import Limits, Mount, SandboxResult, run
from safelane.core.workspace import git, snapshot, snapshot_commit

LIMITS = Limits(seconds=300, memory_mb=2048, processes=512, output_bytes=50_000_000, tmp_mb=256)
LINE = re.compile(r"^(\S.*?::.*?) (PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b", re.M)
SUMMARY_ERROR = re.compile(r"^ERROR (\S+?)(?: - .*)?$", re.M)
PACKAGE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,60}[A-Za-z0-9])?")
RESERVED_ENV = re.compile(r"(?:PATH|HOME|PYTHON.*|LD_.*|PYTEST.*)")


class Setup(Answer):
    """A model's suggestion for starting a project. It can only name packages and set variables."""
    packages: list[str] = Field(default=[], max_length=30, description="PyPI package names that are missing")
    env: dict[str, str] = Field(default={}, max_length=40, description="environment variables with harmless dummy values")

    @field_validator("packages")
    @classmethod
    def plain_names(cls, value: list[str]) -> list[str]:
        if not all(PACKAGE.fullmatch(p) for p in value):
            raise ValueError("package names only: no versions, links or options")
        return value

    @field_validator("env")
    @classmethod
    def plain_variables(cls, value: dict[str, str]) -> dict[str, str]:
        for name, text in value.items():
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,60}", name) or RESERVED_ENV.fullmatch(name) or "\0" in text:
                raise ValueError(f"{name} cannot be set")
        return value


@dataclass
class TestRun:
    __test__ = False  # not a pytest class
    passed: set[str] = field(default_factory=set)
    failed: set[str] = field(default_factory=set)
    other: set[str] = field(default_factory=set)  # skipped or expected to fail
    problem: str | None = None  # why the results cannot be trusted as complete
    notes: list[str] = field(default_factory=list)
    output: str = ""  # the end of it, for people and models
    output_all: str = ""
    failed_to_install: bool = False
    setup: "Setup | None" = None  # what was added to make it start


@dataclass
class Comparison:
    base: str
    before: TestRun
    after: TestRun
    flaky: set[str] = field(default_factory=set)
    accept_dropped: bool = False  # a person said the removals are intended

    @property
    def broken(self) -> list[str]:
        """Failing now, and not already failing before."""
        return sorted(self.after.failed - self.before.failed - self.flaky)

    @property
    def dropped(self) -> list[str]:
        """Passed before; now gone or skipped."""
        return sorted(self.before.passed - self.after.passed - self.after.failed - self.flaky)

    @property
    def not_analysed(self) -> list[str]:
        reasons = [f"{label}: {r.problem}" for label, r in (("before", self.before), ("after", self.after)) if r.problem]
        if not self.after.passed and not reasons:
            reasons.append("after: no test passed, so nothing was confirmed")
        return reasons

    @property
    def exit_code(self) -> int:
        # With an unreliable baseline a failure cannot be blamed on the change.
        if (self.broken or (self.dropped and not self.accept_dropped)) and not self.before.problem and not self.after.problem:
            return 1
        return 2 if self.not_analysed else 0

    @property
    def verdict(self) -> str:
        return {0: "no test got worse", 1: "blocked", 2: "inconclusive"}[self.exit_code]


def parse(result: SandboxResult) -> TestRun:
    text = result.stdout + result.stderr
    out = TestRun(output=text[-6000:], output_all=text)
    for name, status in LINE.findall(result.stdout):
        {"PASSED": out.passed, "XPASS": out.passed, "FAILED": out.failed, "ERROR": out.failed}.get(status, out.other).add(name)
    out.failed |= set(SUMMARY_ERROR.findall(result.stdout))  # files that could not even be imported
    out.passed -= out.failed  # a test can pass and then fail while cleaning up
    if not result.completed:
        out.problem = f"the run was stopped ({result.limit_hit} limit)" if result.limit_hit else f"the run crashed (code {result.exit_code})"
    elif result.exit_code == 5 or (result.exit_code == 0 and not out.passed | out.failed | out.other):
        out.problem = "no tests were found"
    elif result.exit_code != 0 and not out.failed:
        out.problem = f"pytest could not start (code {result.exit_code}): {_last_line(out.output)}"
    return out


def _last_line(text: str) -> str:
    return next((x.strip()[:200] for x in reversed(text.splitlines()) if x.strip()), "no output")


class Runner:
    def __init__(self, cache: Path, team: Team | None = None, limits: Limits = LIMITS, test_seconds: int = 30):
        self.cache, self.team, self.limits = cache, team, limits
        self.test_seconds = test_seconds  # one hanging test must not use up the whole run

    def run(self, source: Path, setup: Setup | None = None) -> TestRun:
        """Run the tests of the snapshot in `source`, adding packages its errors say are missing."""
        setup, best, start = setup or Setup(), None, time.monotonic()
        for _ in range(8):  # errors often reveal one missing package at a time
            out = self.run_once(source, setup)
            if best is None or len(out.passed) >= len(best.passed):
                best = out
            missing = set(projects.missing_packages(out.output_all, source)) - set(setup.packages)
            if not missing or out.failed_to_install or time.monotonic() - start > self.limits.seconds:
                break
            setup = setup.model_copy(update={"packages": [*setup.packages, *sorted(missing)]})
        best.setup = setup if best is out else Setup()
        return best

    def run_once(self, source: Path, setup: Setup, only: list[str] | None = None) -> TestRun:
        found = projects.read_project(source)
        try:
            python = projects.choose_python(found.requires_python)
            deps, left_out = projects.install([*found.runtime, "pytest", "pytest-timeout"], [*found.dev, *setup.packages],
                                              found.locked, python, self.cache)
        except projects.DependencyError as e:
            return TestRun(problem=str(e), notes=found.notes, failed_to_install=True)
        if left_out:
            found.notes.append(f"not installable, left out: {', '.join(left_out[:8])}")
        with tempfile.TemporaryDirectory(prefix="safelane-meta-") as meta:
            _metadata(Path(meta), found)
            path = ["/deps", "/meta", "/work", *(["/work/src"] if (source / "src").is_dir() else [])]
            result = run([python, "-m", "pytest", "-vv", "--color=no", "--tb=short", "-p", "no:cacheprovider",
                          "-o", "addopts=", f"--timeout={self.test_seconds}", "--continue-on-collection-errors", *(only or [])],
                         workspace=source, mounts=(Mount(deps, "/deps"), Mount(Path(meta), "/meta")), limits=self.limits,
                         hide_system_packages=True,
                         env={**setup.env, "PYTHONPATH": ":".join(path), "PYTHONDONTWRITEBYTECODE": "1", "CI": "1",
                              "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"})
        out = parse(result)
        out.notes = found.notes
        return out

    def suggest(self, source: Path, failed: TestRun) -> Setup | None:
        """Ask the model what the project is missing. Its answer is checked before use."""
        if not self.team:
            return None
        # The project's own files named in the traceback usually show what is missing.
        named = list(dict.fromkeys(re.findall(r"^(?:/work/)?([\w./-]+\.py):\d+: ", failed.output, re.M)))[-4:]
        files, root_dir = [], source.resolve()
        for name in (*named, "pyproject.toml", "setup.cfg", "tox.ini", "tests/conftest.py", "conftest.py", "README.md", ".env.example"):
            path = source / name
            if not path.is_symlink() and path.resolve().is_relative_to(root_dir) and path.is_file():
                with open(path, "rb") as f:
                    files.append(Section(name, f.read(20_000).decode("utf-8", "replace"), priority=1))
        packed = pack([Section("pytest output", failed.output, priority=2), *files], 12_000)
        try:
            answer = self.team.ask("start-project",
                                   "A Python project's tests do not start in an offline sandbox. From the output and files, say "
                                   "which PyPI packages are missing and which environment variables need a dummy value.",
                                   packed.text, Setup)
        except (ProviderError, BudgetExceeded):
            return None
        return answer if answer.packages or answer.env else None


def compare(repo: Path, cache: Path, base: str | None = None, team: Team | None = None, accept_dropped: bool = False) -> Comparison:
    """Run the tests at the merge base and on the working copy."""
    repo = root(repo)
    start = git(repo, "merge-base", "--end-of-options", base or find_base(repo), "HEAD").strip()
    runner = Runner(cache, team)
    with tempfile.TemporaryDirectory(prefix="safelane-src-") as tmp:
        old, new = Path(tmp, "old"), Path(tmp, "new")
        for folder in (old, new):
            folder.mkdir()
        withheld = snapshot(repo, new).withheld
        snapshot_commit(repo, start, old)
        with ThreadPoolExecutor(2) as pool:  # separate sandboxes, so they cannot affect each other
            before, after = pool.map(runner.run, (old, new))
        setup, last = Setup(), after
        for _ in range(3 if team and not after.passed else 0):  # fixing one gap often reveals the next
            more = runner.suggest(new, last)
            if not more or (set(more.packages) <= set(setup.packages) and more.env.items() <= setup.env.items()):
                break
            setup = Setup(packages=[*setup.packages, *more.packages], env={**setup.env, **more.env})
            last = runner.run(new, setup)
            if last.passed:
                before, after = runner.run(old, setup), last
                after.notes.append(f"started with the model's suggestion: packages {setup.packages}, variables {sorted(setup.env)}")
                break
        if after.setup and after.setup.packages:
            after.notes.append(f"added packages the tests needed: {', '.join(after.setup.packages)}")
        result = Comparison(start[:12], before, after, accept_dropped=accept_dropped)
        if result.before.problem == "no tests were found":
            result.before.problem = None  # a change may add the first tests
        suspects = result.broken
        if suspects and not result.not_analysed and len(suspects) <= 50:
            again = runner.run_once(new, after.setup or Setup(), [s for s in suspects if "::" in s] or None)
            result.flaky = set(suspects) & again.passed
        if withheld:
            after.notes.append(f"likely secrets kept out of the sandbox: {', '.join(withheld[:5])}")
    return result


def _metadata(folder: Path, found: projects.Project) -> None:
    """Many projects ask for their own installed version; answer without running their build."""
    name = re.sub(r"[^A-Za-z0-9.]+", "_", found.name)[:80] or "project"
    version = found.version if re.fullmatch(r"[0-9][0-9A-Za-z.+!-]{0,40}", found.version) else "0.0.0"
    folder.chmod(0o755)  # temporary folders are private; the sandbox runs as another user
    info = folder / f"{name}-{version}.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")
