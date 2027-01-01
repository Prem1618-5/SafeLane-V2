"""Regression memory: bugs a repository fixed once must not come back.

Learning. A test that fails on the old code and passes with the change proves the change fixed
something. That exact version of the test is remembered.

Replaying. On later changes the remembered version is put back in place and run, so editing,
weakening or deleting the test does not help a change that brings the bug back. If a change edits
the files tests rely on (fixtures, helpers, data), the remembered tests also run with the old
copies of those. If a test fails on the code before the change too, the change is not to blame, and
it is only reported. Every failure is tried twice, on both sides.

The remembered tests are the repository's own. They run in the sandbox, like all of its code.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from safelane.core.workspace import open_up

if TYPE_CHECKING:
    from safelane.core.testrun import Runner, Setup, TestRun

FOLDER = ".safelane"
MAX_TEST_BYTES = 1_000_000
MAX_SUPPORT_BYTES = 20_000_000
MAX_LEARNED = 20  # from one change
MAX_STORED = 1000
SECONDS = 900  # for everything memory does in one comparison


@dataclass(frozen=True)
class Guard:
    test: str  # pytest id, such as tests/test_a.py::test_b
    text: bytes | None  # the remembered file; None if it could not be read
    note: str = ""
    key: str = ""

    @property
    def path(self) -> str:
        return self.test.split("::", 1)[0]


@dataclass
class Replay:
    checked: int = 0
    returned: list[Guard] = field(default_factory=list)  # worked before this change, fails with it
    unclear: list[Guard] = field(default_factory=list)  # worked before, but this change keeps it from being checked
    unread: list[Guard] = field(default_factory=list)  # could not be checked, for reasons outside the change
    stale: list[Guard] = field(default_factory=list)  # did not work before this change either
    forgotten: list[Guard] = field(default_factory=list)  # removed from the repository's memory by this change
    problem: str | None = None  # the repository's own memory is damaged


def valid_test(test: object) -> bool:
    """A plain test id whose file is inside the repository."""
    if not isinstance(test, str) or "::" not in test or not test.isprintable() or len(test) > 1000:
        return False
    path = PurePosixPath(test.split("::", 1)[0])
    return path.suffix == ".py" and not path.is_absolute() and ".." not in path.parts and ".git" not in path.parts


def is_test_path(path: str) -> bool:
    parts = PurePosixPath(path).parts
    name = parts[-1]
    return (any(p in ("test", "tests", "testing") for p in parts[:-1])
            or bool(re.fullmatch(r"test_.*\.py|.*_test\.py|conftest\.py", name)))


def read_inside(root: Path, name: str, limit: int = MAX_TEST_BYTES) -> bytes | None:
    """A file's content, if it is a plain file inside `root`. The tree is untrusted."""
    path = root / name
    try:
        if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()) or not path.is_file() or path.stat().st_size > limit:
            return None
        return path.read_bytes()
    except (OSError, ValueError):
        return None


def place(root: Path, name: str, data: bytes) -> bool:
    """Write a file inside `root`, never through a link that leads out of it."""
    path = root / name
    try:
        if not path.parent.resolve().is_relative_to(root.resolve()) or path.is_dir():
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        path.write_bytes(data)
        return True
    except OSError:  # a file where a folder is needed
        return False


def _run_with(runner: Runner, source: Path, files: dict[str, bytes], setup: Setup, only: list[str],
              deadline: float) -> tuple[TestRun | None, set[str]]:
    """Run the `only` test files on a copy of `source` with `files` put in place. Returns the run,
    or None if time is up, and the files that could be placed."""
    from safelane.core.testrun import TestRun
    left = deadline - time.monotonic()
    if left < 5:
        return None, set()
    with tempfile.TemporaryDirectory(prefix="safelane-mem-") as tmp:
        copy = Path(tmp, "copy")
        shutil.copytree(source, copy, symlinks=True)
        placed = {name for name, data in files.items() if place(copy, name, data)}
        only = [name for name in only if name in placed or name not in files]
        if not only:
            return TestRun(), placed
        open_up(copy)
        return runner.run_once(copy, setup, only, left), placed


def _walk(root: Path) -> set[str]:
    found = set()
    for folder, folders, names in os.walk(root):
        folders[:] = [f for f in folders if f not in (".git", FOLDER, "node_modules")]
        found.update(os.path.relpath(os.path.join(folder, n), root) for n in names)
    return found


# ── Learning ──

def _changed_test_files(old: Path, new: Path) -> dict[str, bytes]:
    found = {}
    for path in _walk(new):
        if is_test_path(path):
            data = read_inside(new, path)
            if data is not None and data != read_inside(old, path):
                found[path] = data
    return found


def learn(runner: Runner, old: Path, new: Path, before: Setup, after: TestRun, after_setup: Setup, deadline: float) -> list[Guard]:
    """Tests from this change that fail on the old code and pass on the new. Each must do both twice."""
    files = _changed_test_files(old, new)
    only = sorted(p for p in files if {t for t in after.passed if t.startswith(p + "::")})
    proving: set[str] | None = None
    for _ in range(2):
        if not only or proving == set():
            return []
        on_old, placed = _run_with(runner, old, files, before, only, deadline)
        on_new, _ = _run_with(runner, new, {}, after_setup, only, deadline)
        if not on_old or not on_new or placed != set(files) or (on_old.problem and not on_old.failed) or on_new.problem:
            return []
        # Only tests that ran and failed. A file that cannot even load on the old code shows
        # that something is new, not that something was wrong.
        both = {t for t in on_old.failed & on_new.passed & after.passed if valid_test(t) and t.split("::", 1)[0] in files}
        proving = both if proving is None else proving & both
        only = sorted({t.split("::", 1)[0] for t in proving})
    return [Guard(t, files[t.split("::", 1)[0]]) for t in sorted(proving)]


# ── Replaying ──

def _changed_support(old: Path, new: Path) -> tuple[dict[str, bytes], bool]:
    """The old copies of fixtures, helpers and data this change edits or removes, and whether all
    of them could be read."""
    found, complete = {}, True
    for path in _walk(old):
        name = PurePosixPath(path).name
        if not is_test_path(path) or re.fullmatch(r"test_.*\.py|.*_test\.py", name):
            continue
        before = read_inside(old, path, MAX_SUPPORT_BYTES)
        if before is None:
            complete &= (old / path).is_symlink() or not (old / path).is_file()
        elif before != read_inside(new, path, MAX_SUPPORT_BYTES):
            found[path] = before
    return found, complete


def _layout(guards: list[Guard]) -> tuple[dict[str, bytes], dict[Guard, tuple[str, str]]]:
    """Where to put each remembered version. A second version of the same file goes next to it
    under its own name, so that all of them fit in one run."""
    files: dict[str, bytes] = {}
    where = {}
    for g in guards:
        path, n = g.path, 1
        while files.setdefault(path, g.text) != g.text:
            n += 1
            path = str(PurePosixPath(g.path).with_suffix("")) + f"__safelane{n}.py"
        where[g] = (path, path + g.test[len(g.path):])
    return files, where


def _results(runner: Runner, source: Path, guards: list[Guard], extra: dict[str, bytes], setup: Setup, deadline: float) -> dict[Guard, str]:
    """"passed", "failed", "gone" (the code keeps it from running) or "unread" (we could not tell).
    Whatever does not pass is tried once more."""
    results: dict[Guard, str] = {}
    for _ in range(2):
        now = [g for g in guards if results.get(g) != "passed"]
        if not now:
            break
        files, where = _layout(now)
        run, placed = _run_with(runner, source, {**extra, **files}, setup, sorted(files), deadline)
        for g in now:
            file, test = where[g]
            if run is None:
                results.setdefault(g, "unread")
            elif test in run.passed:
                results[g] = "passed"
            elif test in run.failed:
                results[g] = "failed"
            elif not run.problem or file not in placed or file in run.failed or test in run.other:
                results[g] = "gone"
            else:
                results[g] = "unread"  # the run stopped before it got here
    return results


def replay(runner: Runner, guards: list[Guard], old: Path, new: Path, before: Setup, after: TestRun, after_setup: Setup, deadline: float) -> Replay:
    out = Replay(checked=len(guards), unread=[g for g in guards if g.text is None])
    guards = [g for g in guards if g.text is not None]
    support, complete = _changed_support(old, new)
    if not complete:
        out.unread += guards
        return out
    fresh = [g for g in guards if not (g.test in after.passed and read_inside(new, g.path) == g.text)]  # the others just ran
    found = {g: kind for g, kind in _results(runner, new, fresh, {}, after_setup, deadline).items() if kind != "passed"}
    if support:
        rest = [g for g in guards if g not in found]
        for g, kind in _results(runner, new, rest, support, after_setup, deadline).items():
            if kind != "passed":
                found[g] = "unread" if kind == "unread" else "gone"  # passes only with the edited support files
    base = _results(runner, old, list(found), {}, before, deadline)
    for g, kind in found.items():
        if "unread" in (kind, base[g]):
            out.unread.append(g)
        elif base[g] != "passed":
            out.stale.append(g)
        else:
            (out.returned if kind == "failed" else out.unclear).append(g)
    return out


# ── The repository's own store ──

def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:24]


class StoreProblem(RuntimeError):
    """The .safelane folder is damaged. It must not read as an empty memory."""


def read_store(root: Path) -> list[Guard]:
    """Remembered tests kept in the repository itself, under .safelane/."""
    index = root / FOLDER / "guards.json"
    if not index.is_symlink() and not index.exists():
        return []
    raw = read_inside(root, f"{FOLDER}/guards.json", 5_000_000)
    try:
        entries = json.loads(raw)["guards"] if raw is not None else None
        if not isinstance(entries, list) or len(entries) > MAX_STORED:
            raise ValueError
        found = []
        for e in entries:
            if not valid_test(e["test"]) or not re.fullmatch(r"[0-9a-f]{24}", e["file"]):
                raise ValueError
            text = read_inside(root, f"{FOLDER}/guards/{e['file']}.txt")
            # The name is the content's hash, so an edited copy counts as missing.
            if text is None or _digest(text) != e["file"]:
                raise StoreProblem(f"the copy of {e['test']} in {FOLDER}/guards is missing or was edited")
            found.append(Guard(e["test"], text, str(e.get("note", ""))[:200], f"{e['test']} {e['file']}"))
        return found
    except (ValueError, KeyError, TypeError, RecursionError) as e:
        raise StoreProblem(f"{FOLDER}/guards.json cannot be read") from e


def write_store(root: Path, guards: list[Guard], note: str) -> int:
    """Add guards to the store. Returns how many were new. The branch being learned from may have
    prepared this folder, so nothing in it is followed or trusted."""
    for path in (root / FOLDER, root / FOLDER / "guards"):
        if path.is_symlink():
            raise RuntimeError(f"{path} is a link; refusing to write through it.")
    known = read_store(root)
    entries = [{"test": g.test, "file": g.key.split(" ")[-1], "note": g.note} for g in known]
    keys, files = {g.key for g in known}, {}
    for g in guards:
        name = _digest(g.text)
        if f"{g.test} {name}" not in keys:
            files[f"{FOLDER}/guards/{name}.txt"] = g.text
            entries.append({"test": g.test, "file": name, "note": note})
    if len(entries) > MAX_STORED:
        raise RuntimeError(f"The memory is full ({MAX_STORED} tests). Remove some first.")
    files[f"{FOLDER}/guards.json"] = (json.dumps({"version": 1, "guards": entries}, indent=2) + "\n").encode()
    for name, data in files.items():
        if not place(root, name, data):  # replaces a link instead of writing through it
            raise RuntimeError(f"Could not write {name}.")
    return len(entries) - len(known)
