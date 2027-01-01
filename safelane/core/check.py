"""Check the change in a local clone: everything since it left the base branch, committed or not."""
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
from safelane.fabric.security_preflight import run_preflight

MAX_FILE_BYTES = 2_000_000
REVIEW_CONTEXT_TOKENS = 30_000
GIT_DIFF = ("diff", "--no-color", "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/")


class Lead(BaseModel):
    file: str
    line: int
    kind: Literal["path_traversal", "sql_injection", "access_control"]
    why: str = Field(max_length=400)


class Leads(Answer):
    leads: list[Lead] = Field(max_length=20)


@dataclass
class CheckResult:
    base: str
    files: list[str] = field(default_factory=list)
    findings: list[SecurityFinding] = field(default_factory=list)
    leads: list[Lead] = field(default_factory=list)  # a model's suspicions: unproven, never blocking
    not_analysed: list[str] = field(default_factory=list)

    @property
    def verdict(self) -> str:
        if any(f.severity == "critical" for f in self.findings):
            return "blocked"
        if self.not_analysed:
            return "inconclusive"
        return "review the leads" if self.leads else "nothing found"

    @property
    def exit_code(self) -> int:
        return {"nothing found": 0, "review the leads": 0, "blocked": 1, "inconclusive": 2}[self.verdict]


def find_base(repo: Path) -> str:
    for ref in ("origin/HEAD", "origin/main", "origin/master", "main", "master"):
        try:
            return git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}") and ref
        except RuntimeError:
            continue
    raise RuntimeError("No base branch found. Name one with --base.")


def read_change(repo: Path, base: str) -> tuple[str, str, list[str]]:
    """(merge base, diff including new files, problems)."""
    start = git(repo, "merge-base", "--end-of-options", base, "HEAD").strip()
    diff, problems = git(repo, "-c", "core.quotePath=false", *GIT_DIFF, start, "--"), []
    for name in filter(None, git(repo, "ls-files", "-z", "-o", "--exclude-standard").split("\0")):
        path = repo / name
        if path.is_symlink():
            diff += diffs.for_new_file(name, str(path.readlink()))
        elif path.is_file():
            data = path.read_bytes() if path.stat().st_size <= MAX_FILE_BYTES else b"\0"
            try:
                if b"\0" in data:
                    raise ValueError
                diff += diffs.for_new_file(name, data.decode())
            except ValueError:
                problems.append(f"{name}: new file is binary or too large to read")
    return start, diff, problems


def check(repo: Path, base: str | None = None, team: Team | None = None) -> CheckResult:
    repo = Path(git(repo, "rev-parse", "--show-toplevel").strip())
    start, diff, problems = read_change(repo, base or find_base(repo))
    changes = diffs.parse(diff)
    result = CheckResult(start[:12], [c.path for c in changes], not_analysed=problems)
    result.not_analysed += [f"{c.path}: binary file" for c in changes if c.binary and c.status != "deleted"]
    result.findings = run_preflight(diff, result.files) if diff else []
    result.not_analysed += [f.evidence for f in result.findings if f.rule_id == "preflight_crash"]
    if team:
        _review(repo, changes, team, result)
    return result


def _review(repo: Path, changes: list[diffs.FileChange], team: Team, result: CheckResult) -> None:
    """Ask the model where to look. It can add leads; it cannot clear or hide anything."""
    sections, lengths = [], {}
    for c in changes:
        path = repo / c.path
        if not c.path.endswith(".py") or c.status == "deleted" or path.is_symlink() or not path.is_file():
            continue
        lines = path.read_text(errors="replace").split("\n")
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
    if answer.unsure:
        result.not_analysed.append("AI review was unsure about this change")
    # Keep only leads that point at a real line we showed it.
    result.leads = [x for x in answer.leads if x.file not in packed.dropped and 1 <= x.line <= lengths.get(x.file, 0)]
