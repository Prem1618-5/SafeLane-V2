"""Regression memory: bugs a repository fixed once must not come back.

Learning. A test that fails on the old code and passes with the change proves the change fixed
something. That exact version of the test is remembered.

Replaying. On later changes the remembered version is put back in place and run, so editing,
weakening or deleting the test does not help a change that brings the bug back. If it also fails
on the code before the change, the change is not to blame, and it is only reported.

The remembered tests are the repository's own. They run in the sandbox, like all of its code.
"""
from __future__ import annotations

import filecmp
import hashlib
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from safelane.core.workspace import open_up

if TYPE_CHECKING:
    from safelane.core.testrun import Runner, Setup, TestRun

FOLDER = ".safelane"
MAX_TEST_BYTES = 1_000_000
MAX_ROUNDS = 5  # different versions of one test file need separate runs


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
    unclear: list[Guard] = field(default_factory=list)  # worked before, cannot be run now
    stale: list[Guard] = field(default_factory=list)  # did not work before this change either
    forgotten: list[Guard] = field(default_factory=list)  # removed from the repository's memory by this change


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


def _run_with(runner: Runner, source: Path, files: dict[str, bytes], setup: Setup, only: list[str]) -> TestRun | None:
    """Run the `only` test files on a copy of `source` with `files` put in place."""
    with tempfile.TemporaryDirectory(prefix="safelane-mem-") as tmp:
        copy = Path(tmp, "copy")
        shutil.copytree(source, copy, symlinks=True)
        if not all([place(copy, name, data) for name, data in files.items()]):
            return None
        open_up(copy)
        return runner.run_once(copy, setup, only)


# ── Learning ──

def _changed_test_files(old: Path, new: Path) -> dict[str, bytes]:
    found = {}
    for folder, folders, names in os.walk(new):
        folders[:] = [f for f in folders if f not in (".git", FOLDER, "node_modules")]
        for name in names:
            path = os.path.relpath(os.path.join(folder, name), new)
            if is_test_path(path) and not ((old / path).is_file() and filecmp.cmp(old / path, new / path, shallow=False)):
                data = read_inside(new, path)
                if data is not None:
                    found[path] = data
    return found


def learn(runner: Runner, old: Path, new: Path, before: Setup, after: TestRun, after_setup: Setup) -> list[Guard]:
    """Tests from this change that fail on the old code and pass on the new. Each must do both twice."""
    files = _changed_test_files(old, new)
    only = sorted(p for p in files if {t for t in after.passed if t.startswith(p + "::")})
    proving: set[str] | None = None
    for _ in range(2):
        if not only or proving == set():
            return []
        on_old = _run_with(runner, old, files, before, only)
        on_new = runner.run_once(new, after_setup, only)
        if on_old is None or (on_old.problem and not on_old.failed) or on_new.problem:
            return []
        # Only tests that ran and failed. A file that cannot even load on the old code shows
        # that something is new, not that something was wrong.
        both = {t for t in on_old.failed & on_new.passed & after.passed if valid_test(t) and t.split("::", 1)[0] in files}
        proving = both if proving is None else proving & both
        only = sorted({t.split("::", 1)[0] for t in proving})
    return [Guard(t, files[t.split("::", 1)[0]]) for t in sorted(proving)]


# ── Replaying ──

def replay(runner: Runner, guards: list[Guard], old: Path, new: Path, before: Setup, after: TestRun, after_setup: Setup) -> Replay:
    out = Replay(checked=len(guards))
    todo = []
    for g in guards:
        if g.text is None:
            out.unclear.append(g)
        elif not (g.test in after.passed and read_inside(new, g.path) == g.text):  # otherwise it just ran
            todo.append(g)
    for _ in range(MAX_ROUNDS):
        files: dict[str, bytes] = {}
        now = [g for g in todo if files.setdefault(g.path, g.text) == g.text]
        if not now:
            break
        todo = [g for g in todo if g not in now]
        result = _run_with(runner, new, files, after_setup, sorted(files))
        passed, failed = (result.passed, result.failed) if result else (set(), set())
        bad = [g for g in now if g.test not in passed]
        if not bad:
            continue
        again = {g.path: g.text for g in bad}
        base = _run_with(runner, old, again, before, sorted(again))
        for g in bad:
            if base is None or (base.problem and not base.passed | base.failed):
                out.unclear.append(g)
            elif g.test not in base.passed:
                out.stale.append(g)
            elif g.test in failed:
                out.returned.append(g)
            else:
                out.unclear.append(g)
    out.unclear += todo
    return out


# ── The repository's own store ──

def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:24]


def read_store(root: Path) -> list[Guard]:
    """Remembered tests kept in the repository itself, under .safelane/."""
    raw = read_inside(root, f"{FOLDER}/guards.json")
    if raw is None:
        return []
    try:
        entries = json.loads(raw)["guards"]
        found = []
        for e in entries[:1000]:
            if valid_test(e["test"]) and re.fullmatch(r"[0-9a-f]{24}", e["file"]):
                text = read_inside(root, f"{FOLDER}/guards/{e['file']}.txt")
                # The name is the content's hash, so a changed copy counts as missing.
                found.append(Guard(e["test"], text if text is not None and _digest(text) == e["file"] else None,
                                   str(e.get("note", ""))[:200], f"{e['test']} {e['file']}"))
        return found
    except (ValueError, KeyError, TypeError):
        return []


def write_store(root: Path, guards: list[Guard], note: str) -> int:
    """Add guards to the store. Returns how many were new."""
    folder = root / FOLDER
    for path in (folder, folder / "guards", folder / "guards.json"):
        if path.is_symlink():
            raise RuntimeError(f"{path} is a link; refusing to write through it.")
    known = read_store(root)
    entries = [{"test": g.test, "file": g.key.split(" ")[-1], "note": g.note} for g in known]
    keys = {g.key for g in known}
    (folder / "guards").mkdir(parents=True, exist_ok=True)
    added = 0
    for g in guards:
        name = _digest(g.text)
        if f"{g.test} {name}" not in keys:
            (folder / "guards" / f"{name}.txt").write_bytes(g.text)
            entries.append({"test": g.test, "file": name, "note": note})
            added += 1
    (folder / "guards.json").write_text(json.dumps({"version": 1, "guards": entries}, indent=2) + "\n")
    return added
