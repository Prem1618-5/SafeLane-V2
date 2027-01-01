"""Check a change in a local clone: the working copy, or exactly the commits being pushed."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from safelane import diffs
from safelane.ai.context import Section, pack
from safelane.ai.providers import ProviderError
from safelane.ai.team import Answer, BudgetExceeded, Team
from safelane.contracts import SecurityFinding
from safelane.core.workspace import git
from safelane.fabric.security_preflight import CODE_SUFFIXES, run_preflight

MAX_FILE_BYTES = 2_000_000
REVIEW_CONTEXT_TOKENS = 30_000
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
GIT_DIFF = ("--no-color", "--ignore-submodules=none", "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/")


class Lead(BaseModel):
    file: str
    line: int
    kind: Literal["path_traversal", "sql_injection", "access_control"]
    why: str = Field(max_length=400)


class Leads(Answer):
    leads: list[Lead] = Field(max_length=20)

    def merge(self, draft: "Leads") -> "Leads":
        """The advisor can add leads but never clear the worker's."""
        known = {(x.file, x.line, x.kind) for x in self.leads}
        extra = [x for x in draft.leads if (x.file, x.line, x.kind) not in known]
        return self.model_copy(update={"leads": self.leads + extra})


@dataclass
class CheckResult:
    base: str
    files: list[str] = field(default_factory=list)
    findings: list[SecurityFinding] = field(default_factory=list)
    leads: list[Lead] = field(default_factory=list)  # a model's suspicions: unproven, never blocking
    not_analysed: list[str] = field(default_factory=list)
    ai_reviewed: int = 0  # files the model was shown

    @property
    def verdict(self) -> str:
        if any(f.severity == "critical" for f in self.findings):
            return "blocked"
        if self.not_analysed:
            return "inconclusive"
        if self.findings or self.leads:
            return "review needed"
        return "nothing found" if self.files else "nothing to check"

    @property
    def exit_code(self) -> int:
        return {"nothing found": 0, "nothing to check": 0, "review needed": 0, "blocked": 1, "inconclusive": 2}[self.verdict]


def _commit(repo: Path, ref: str) -> str | None:
    try:
        return git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}").strip()
    except RuntimeError:
        return None


def find_base(repo: Path) -> str:
    for ref in ("origin/HEAD", "origin/main", "origin/master", "main", "master"):
        if _commit(repo, ref):
            return ref
    raise RuntimeError("No base branch found. Name one with --base.")


def _diff(repo: Path, *args: str) -> str:
    return git(repo, "-c", "core.quotePath=false", *args[:1], *GIT_DIFF, *args[1:], "--")


def diff_commits(repo: Path, start: str, commit: str) -> str:
    return _diff(repo, "diff", start, commit)


def _new_files(repo: Path) -> tuple[str, list[str]]:
    """Files git does not track yet, as a diff, plus the ones that cannot be read."""
    diff, problems = "", []
    for name in filter(None, git(repo, "ls-files", "-z", "-o", "--exclude-standard").split("\0")):
        path = repo / name
        if not name.isprintable():  # a newline in a name could forge a diff header
            problems.append(f"{name!r}: unusual file name")
        elif path.is_symlink():
            diff += diffs.for_new_file(name, str(path.readlink()))
        elif path.is_file():
            data = path.read_bytes() if path.stat().st_size <= MAX_FILE_BYTES else b"\0"
            try:
                if b"\0" in data:
                    raise ValueError
                diff += diffs.for_new_file(name, data.decode())
            except ValueError:
                if not name.lower().endswith(diffs.INERT_SUFFIXES):
                    problems.append(f"{name}: new file is binary or too large to read")
    return diff, problems


def check(repo: Path, base: str | None = None, team: Team | None = None) -> CheckResult:
    """Check the working copy: committed, staged, unstaged and new files."""
    repo = root(repo)
    start = git(repo, "merge-base", "--end-of-options", base or find_base(repo), "HEAD").strip()
    extra, problems = _new_files(repo)
    return _run(repo, start, _diff(repo, "diff", start) + extra, problems, None, team)


def check_push(repo: Path, remote: str, refs: str, team: Team | None = None) -> list[CheckResult]:
    """Check exactly the commits being pushed, which may differ from the files on disk.
    `refs` is what git gives a pre-push hook: "<local ref> <sha> <remote ref> <sha>" per line."""
    repo, results = root(repo), []
    for line in refs.splitlines():
        _, sha, _, _ = line.split()
        if set(sha) == {"0"}:
            continue  # deleting a remote branch publishes nothing
        target = next(filter(None, (_commit(repo, f"refs/remotes/{remote}/{b}") for b in ("HEAD", "main", "master"))), None)
        try:
            start = git(repo, "merge-base", "--end-of-options", target, sha).strip() if target else EMPTY_TREE
        except RuntimeError:
            start = EMPTY_TREE  # unrelated history: everything is new
        result = _run(repo, start, diff_commits(repo, start, sha), [], sha, team)
        # A secret removed by a later commit is still published in the history.
        commits = [sha] if start == EMPTY_TREE else [f"{start}..{sha}"]
        seen = {f.file for f in result.findings}
        for f in run_preflight(_diff(repo, "log", "-p", "--format=", *commits), []):
            if f.rule_id == "secret_exposure" and f.severity == "critical" and f.file not in seen:
                f.evidence += " (in an earlier commit of this push)"
                result.findings.append(f)
        results.append(result)
    return results


def root(repo: Path) -> Path:
    return Path(git(repo, "rev-parse", "--show-toplevel").rstrip("\n"))


def _run(repo: Path, start: str, diff: str, problems: list[str], commit: str | None, team: Team | None) -> CheckResult:
    changes = diffs.parse(diff)
    result = CheckResult(start[:12], [c.path for c in changes], not_analysed=problems + diffs.unreadable(changes))
    result.findings = run_preflight(diff, result.files) if diff else []
    result.not_analysed += [f.evidence for f in result.findings if f.rule_id == "preflight_crash"]
    if team:
        _review(repo, changes, commit, team, result)
    return result


def _read(repo: Path, name: str, commit: str | None) -> str | None:
    """A changed file's text, from the commit or from disk; None if it is not a plain file in the repo."""
    if commit:
        entry = git(repo, "ls-tree", "-z", commit, "--", f":(literal){name}")
        return git(repo, "show", f"{commit}:{name}") if entry.startswith("100") else None
    path = repo / name
    if path.is_symlink() or not path.resolve().is_relative_to(repo.resolve()) or not path.is_file():
        return None
    return path.read_bytes().decode("utf-8", "replace")


def _review(repo: Path, changes: list[diffs.FileChange], commit: str | None, team: Team, result: CheckResult) -> None:
    """Ask the model where to look. It can add leads; it cannot clear or hide anything."""
    sections, lengths = [], {}
    for c in changes:
        if c.status == "deleted" or not c.path.endswith(CODE_SUFFIXES):
            continue
        text = _read(repo, c.path, commit) if c.path.endswith(".py") else None
        if text is None:
            result.not_analysed.append(f"{c.path}: the AI review covers Python files only")
            continue
        lines = text.split("\n")
        lengths[c.path] = len(lines)
        touched = {n for n, _ in c.added}
        sections.append(Section(c.path, "\n".join(f"{'+' if i in touched else ' '}{i:5} {t}" for i, t in enumerate(lines, 1)),
                                priority=len(c.added)))
    if not sections:
        return
    packed = pack(sections, REVIEW_CONTEXT_TOKENS)
    result.not_analysed += [f"{name}: too large for the AI review" for name in packed.dropped]
    try:
        answer = team.ask("find-leads",
                          "You review a Python change for three weaknesses: path traversal, SQL injection and broken access "
                          "control. Lines marked + are new. List each place where untrusted input may reach a dangerous "
                          "operation, or a permission check looks missing, with its file and line. An empty list is a good "
                          "answer when nothing stands out. Do not report style issues.", packed.text, Leads)
    except (ProviderError, BudgetExceeded) as e:
        result.not_analysed.append(f"AI review did not finish: {e}")
        return
    result.ai_reviewed = len(sections) - len(packed.dropped)
    if answer.unsure:
        result.not_analysed.append("AI review was unsure about this change")
    # Keep only leads that point at a real line we showed it.
    result.leads = [x for x in answer.leads if x.file not in packed.dropped and 1 <= x.line <= lengths.get(x.file, 0)]
