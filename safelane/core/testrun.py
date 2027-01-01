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
from dataclasses import dataclass, field, replace
from pathlib import Path

from pydantic import Field, field_validator

from safelane.ai.context import Section, pack
from safelane.ai.providers import ProviderError
from safelane.ai.team import Answer, BudgetExceeded, Team
from safelane.core import memory, project as projects
from safelane.core.check import find_base, root
from safelane.core.sandbox import Limits, Mount, SandboxResult, run
from safelane.core.workspace import git, snapshot, snapshot_commit

LIMITS = Limits(seconds=300, memory_mb=2048, processes=512, output_bytes=50_000_000, tmp_mb=256)
STATUS = re.compile(r" (PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b")
SUMMARY_ERROR = re.compile(r"^ERROR (\S+?)(?: - .*)?$", re.M)
SECTION = re.compile(r"^=+ (?:FAILURES|ERRORS|PASSES|warnings summary|short test summary info|.* in [\d.]+s.*) =+$")
FINAL = re.compile(r"^=+ (.{0,300}) in [\d.]+s.{0,40}=+$", re.M)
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
    left_out: list[str] = field(default_factory=list)  # packages that could not be installed
    setup: "Setup | None" = None  # what was added to make it start


@dataclass
class Comparison:
    base: str
    before: TestRun
    after: TestRun
    flaky: set[str] = field(default_factory=set)
    accept_dropped: bool = False  # a person said the removals are intended
    replay: memory.Replay = field(default_factory=memory.Replay)
    learned: list[memory.Guard] = field(default_factory=list)  # fail without this change, pass with it
    learned_more: int = 0  # others that were left out, to keep one change from filling the memory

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
        unread = sorted(x for x in self.after.failed & self.before.failed if "::" not in x)
        if unread:
            reasons.append(f"{len(unread)} test files could not be loaded, before or after, e.g. {unread[0]}")
        if set(self.before.left_out) != set(self.after.left_out):
            reasons.append("the two runs got different packages, so they cannot be compared fairly")
        if not self.after.passed and not reasons:
            reasons.append("after: no test passed, so nothing was confirmed")
        reasons += [f"this change keeps a remembered test from being checked: {g.test}" for g in self.replay.unclear[:20]]
        reasons += [f"a remembered test could not be checked: {g.test}" for g in self.replay.unread[:20]]
        if self.replay.problem:
            reasons.append(f"the repository's memory is damaged: {self.replay.problem}")
        return reasons

    @property
    def exit_code(self) -> int:
        # With an unreliable baseline a failure cannot be blamed on the change.
        fair = not self.before.problem and not self.after.problem and set(self.before.left_out) == set(self.after.left_out)
        # A remembered test is compared with its own run on the old code, so it needs no other baseline.
        if self.replay.returned or (self.replay.forgotten and not self.accept_dropped):
            return 1
        if fair and (self.broken or (self.dropped and not self.accept_dropped)):
            return 1
        return 2 if self.not_analysed else 0

    @property
    def verdict(self) -> str:
        return {0: "no test got worse", 1: "blocked", 2: "inconclusive"}[self.exit_code]


def parse(result: SandboxResult) -> TestRun:
    text = result.stdout + result.stderr
    out = TestRun(output=text[-6000:], output_all=text)
    passed_lines = 0
    for line in result.stdout.split("\n"):
        if SECTION.match(line[:400]):
            break  # below here is captured output, which can contain anything
        found = STATUS.search(line) if "::" in line and not line[:1].isspace() else None
        if found and "::" in (name := line[:found.start()]):
            status = found.group(1)
            passed_lines += status == "PASSED"
            {"PASSED": out.passed, "XPASS": out.passed, "FAILED": out.failed, "ERROR": out.failed}.get(status, out.other).add(name)
    out.failed |= set(SUMMARY_ERROR.findall(result.stdout))  # files that could not even be imported
    out.passed -= out.failed  # a test can pass and then fail while cleaning up
    if not result.completed:
        out.problem = f"the run was stopped ({result.limit_hit} limit)" if result.limit_hit else f"the run crashed (code {result.exit_code})"
    elif result.exit_code == 5 or (result.exit_code == 0 and not out.passed | out.failed | out.other):
        out.problem = "no tests were found"
    elif result.exit_code not in (0, 1) or (result.exit_code == 1 and not out.failed):
        out.problem = f"pytest stopped early (code {result.exit_code}): {_last_line(out.output)}"
    if not out.problem:
        # Cross-check with pytest's own totals, in case a plugin or setting changed the format.
        final = FINAL.findall(result.stdout[-4000:])
        total = re.search(r"\b(\d+) passed", final[-1]) if final else None
        if not final or (int(total.group(1)) if total else 0) != passed_lines:
            out.problem = "the results could not be read reliably"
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

    def run_once(self, source: Path, setup: Setup, only: list[str] | None = None, seconds: float | None = None) -> TestRun:
        """One run, of everything or of the `only` test files, in at most `seconds`."""
        limits = replace(self.limits, seconds=min(self.limits.seconds, seconds)) if seconds else self.limits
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
            # The repository first: otherwise a project that pytest itself depends on would be
            # tested as its published release instead of as this change.
            path = ["/meta", *(["/work/src"] if (source / "src").is_dir() else []), "/work", "/deps"]
            result = run([python, "-m", "pytest", "-vv", "--color=no", "--tb=short", "-p", "no:cacheprovider",
                          "-o", "addopts=", "-o", "log_cli=false", f"--timeout={self.test_seconds}", "--continue-on-collection-errors", "--rootdir=/work",
                          *(f"./{name}" for name in only or [])],
                         workspace=source, mounts=(Mount(deps, "/deps"), Mount(Path(meta), "/meta")), limits=limits,
                         hide_system_packages=True,
                         env={**setup.env, "PYTHONPATH": ":".join(path), "PYTHONDONTWRITEBYTECODE": "1", "CI": "1",
                              "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"})
        out = parse(result)
        out.notes, out.left_out = found.notes, left_out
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


def compare(repo: Path, cache: Path, base: str | None = None, team: Team | None = None, accept_dropped: bool = False,
            learn: bool = False) -> Comparison:
    """Run the tests at the merge base and on the working copy."""
    repo = root(repo)
    start = git(repo, "merge-base", "--end-of-options", base or find_base(repo), "HEAD").strip()
    return _compare(repo, start, None, cache, team, accept_dropped, learn=learn)


def compare_commits(repo: Path, start: str, commit: str, cache: Path, guards: list[memory.Guard] | None = None,
                    learn: bool = False) -> Comparison:
    """Run the tests at two commits. Works on a bare repository."""
    return _compare(repo, start, commit, cache, None, False, guards, learn)


def _compare(repo: Path, start: str, commit: str | None, cache: Path, team: Team | None, accept_dropped: bool,
             guards: list[memory.Guard] | None = None, learn: bool = False) -> Comparison:
    runner = Runner(cache, team)
    with tempfile.TemporaryDirectory(prefix="safelane-src-") as tmp:
        old, new = Path(tmp, "old"), Path(tmp, "new")
        for folder in (old, new):
            folder.mkdir()
        withheld = (snapshot_commit(repo, commit, new) if commit else snapshot(repo, new)).withheld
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
        if result.exit_code == 1:
            # Run everything again, both sides, and keep only what goes wrong twice. Not just the
            # suspects: a test broken by another test's leftovers passes when it runs alone.
            with ThreadPoolExecutor(2) as pool:
                old_again, new_again = pool.map(lambda x: runner.run_once(*x), ((old, before.setup or Setup()), (new, after.setup or Setup())))
            if not old_again.problem and not new_again.problem:
                again = Comparison(start[:12], old_again, new_again)
                result.flaky = (set(result.broken) | set(result.dropped)) - set(again.broken) - set(again.dropped)
        # The memory as it was before this change: a change cannot edit what it is checked against.
        # Its own copy must be in order too, or the damage would reach everyone after the merge.
        own, kept, problem = [], [], None
        try:
            kept = memory.read_store(new)
            own = memory.read_store(old)
        except memory.StoreProblem as e:
            problem = str(e)
        keys = {g.key for g in kept}
        forgotten = [g for g in own if g.key not in keys]
        asked = [g for g in own if not (accept_dropped and g.key not in keys)] + (guards or [])
        old_setup, new_setup = before.setup or Setup(), after.setup or Setup()
        deadline = time.monotonic() + memory.SECONDS
        if asked:
            result.replay = memory.replay(runner, asked, old, new, old_setup, after, new_setup, deadline)
        result.replay.forgotten, result.replay.problem = forgotten, problem
        if learn and result.exit_code == 0:  # a change that is not clean has nothing to teach
            found = memory.learn(runner, old, new, old_setup, after, new_setup, deadline)
            result.learned, result.learned_more = found[:memory.MAX_LEARNED], len(found[memory.MAX_LEARNED:])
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
