"""Snapshot a repository for the sandbox, leaving secrets behind."""
from __future__ import annotations

import fnmatch
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from safelane.core.sandbox import GUEST_UID

SECRET_NAMES = (".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_ed25519*", "id_ecdsa*",
                ".netrc", ".npmrc", ".pypirc", "credentials.json", "service-account*.json")
MAX_SNAPSHOT_BYTES = 1024**3
SAFE_NAMES = (".env.example", ".env.sample", ".env.template")


@dataclass
class Snapshot:
    path: Path
    files: int = 0
    withheld: list[str] = field(default_factory=list)  # likely secrets, never copied


def _git_env() -> dict[str, str]:
    # In a partial clone, reading an object can otherwise contact the remote.
    return {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}


def git_bytes(repo: Path, *args: str, ok: tuple[int, ...] = (0,), stdin: str | None = None) -> bytes:
    """Run git without letting the repository's own config run programs."""
    done = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-C", str(repo), *args],
        capture_output=True, env=_git_env(), input=stdin.encode() if stdin is not None else None)
    if done.returncode not in ok:
        raise RuntimeError(f"git {args[0]} failed: {done.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return done.stdout


def git(repo: Path, *args: str, ok: tuple[int, ...] = (0,), stdin: str | None = None) -> str:
    # Not text=True: that turns a lone carriage return into a newline, and the text after it
    # would look like an unchanged line to the diff parser while Python still runs it.
    return git_bytes(repo, *args, ok=ok, stdin=stdin).decode("utf-8", "replace")


def is_secret(name: str) -> bool:
    name = name.lower()
    return not any(fnmatch.fnmatch(name, p) for p in SAFE_NAMES) and any(fnmatch.fnmatch(name, p) for p in SECRET_NAMES)


def snapshot(repo: Path, dest: Path) -> Snapshot:
    """Copy tracked and new files. Git-ignored files, secrets and .git itself are not copied,
    and symlinks are recreated as links, so they cannot pull in files from outside."""
    snap, root = Snapshot(dest), repo.resolve()
    for name in filter(None, git(repo, "ls-files", "-z", "-co", "--exclude-standard").split("\0")):
        source, target = repo / name, dest / name
        if is_secret(source.name):
            snap.withheld.append(name)
            continue
        if not source.parent.resolve().is_relative_to(root):  # a folder swapped for a link
            snap.withheld.append(name)
            continue
        if not source.is_symlink() and not source.is_file():
            continue  # deleted in the working tree, or a submodule
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target, follow_symlinks=False)
        snap.files += 1
    open_up(dest)
    return snap


def open_up(dest: Path) -> None:
    """Let the sandbox's unprivileged user use the copy."""
    for path in (dest, *dest.rglob("*")):
        if os.geteuid() == 0:  # some tests change times or modes, which only an owner may do
            os.chown(path, GUEST_UID, GUEST_UID, follow_symlinks=False)
        if not path.is_symlink():
            path.chmod(0o777 if path.is_dir() else path.stat().st_mode | 0o666)


def snapshot_commit(repo: Path, commit: str, dest: Path) -> Snapshot:
    """Write one commit's files. Read from the object store, so no checkout, filter, hook or
    export rule from the repository takes part."""
    snap, links, wanted, total = Snapshot(dest), [], [], 0
    for entry in filter(None, git(repo, "ls-tree", "-r", "-l", "-z", commit).split("\0")):
        meta, name = entry.split("\t", 1)
        mode, kind, sha, size = meta.split()
        parts = Path(name).parts
        if kind != "blob" or Path(name).is_absolute() or ".." in parts or ".git" in parts:
            continue
        if is_secret(parts[-1]):
            snap.withheld.append(name)
        else:
            wanted.append((mode, sha, name))
            total += int(size)
    if total > MAX_SNAPSHOT_BYTES:
        raise RuntimeError("The repository is too large to copy into the sandbox.")
    done = subprocess.run(["git", "-C", str(repo), "cat-file", "--batch"], input="".join(f"{s}\n" for _, s, _ in wanted).encode(),
                          capture_output=True, env=_git_env())
    if done.returncode:
        raise RuntimeError("git could not read every file of the base commit.")
    data, at = done.stdout, 0
    for mode, _, name in wanted:
        end = data.index(b"\n", at)
        header = data[at:end].split()
        if len(header) != 3 or not header[2].isdigit():
            raise RuntimeError(f"git could not read {name} from the base commit.")
        size = int(header[2])
        body, at = data[end + 1:end + 1 + size], end + 2 + size
        if mode == "120000":
            links.append((name, body))
            continue
        target = dest / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
        target.chmod(0o755 if mode == "100755" else 0o644)
        snap.files += 1
    for name, body in links:  # last, so no file can be written through a link
        target = dest / name
        if not target.parent.resolve().is_relative_to(dest.resolve()):  # a malformed tree: a link below a link
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(body.decode("utf-8", "surrogateescape"))
        snap.files += 1
    open_up(dest)
    return snap


def hooks_dir(repo: Path) -> Path:
    """Where this repository's hooks live. Not via git(), which turns hooks off."""
    done = subprocess.run(["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-path", "hooks"],
                          capture_output=True, text=True)
    if done.returncode:
        raise RuntimeError(f"{repo} is not a git repository.")
    return Path(done.stdout.strip())
