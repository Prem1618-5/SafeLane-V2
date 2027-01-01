"""Snapshot a repository for the sandbox, leaving secrets behind."""
from __future__ import annotations

import fnmatch
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

SECRET_NAMES = (".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_ed25519*", "id_ecdsa*",
                ".netrc", ".npmrc", ".pypirc", "credentials.json", "service-account*.json")
SAFE_NAMES = (".env.example", ".env.sample", ".env.template")


@dataclass
class Snapshot:
    path: Path
    files: int = 0
    withheld: list[str] = field(default_factory=list)  # likely secrets, never copied


def git(repo: Path, *args: str) -> str:
    """Run git without letting the repository's own config run programs."""
    done = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-C", str(repo), *args],
        capture_output=True)
    if done.returncode:
        raise RuntimeError(f"git {args[0]} failed: {done.stderr.decode('utf-8', 'replace').strip()[:300]}")
    # Not text=True: that turns a lone carriage return into a newline, and the text after it
    # would look like an unchanged line to the diff parser while Python still runs it.
    return done.stdout.decode("utf-8", "replace")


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
    for path in (dest, *dest.rglob("*")):  # the sandbox runs as an unprivileged user
        if not path.is_symlink():
            path.chmod(0o777 if path.is_dir() else path.stat().st_mode | 0o666)
    return snap


def hooks_dir(repo: Path) -> Path:
    """Where this repository's hooks live. Not via git(), which turns hooks off."""
    done = subprocess.run(["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-path", "hooks"],
                          capture_output=True, text=True)
    if done.returncode:
        raise RuntimeError(f"{repo} is not a git repository.")
    return Path(done.stdout.strip())
