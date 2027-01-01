"""Unified-diff parsing shared by every check.

Checks must know which lines a change *adds*. Matching a whole diff as text is what made
v2 block the removal of a password and report an edited test as deleted.
"""
import re
from dataclasses import dataclass, field

_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass
class FileChange:
    path: str
    status: str = "modified"  # added | modified | deleted | renamed
    binary: bool = False
    submodule: bool = False
    added: list[tuple[int, str]] = field(default_factory=list)  # (line number, text)
    removed: list[str] = field(default_factory=list)


def _name(raw: str) -> str:
    raw = raw.split("\t", 1)[0].strip()
    if len(raw) > 1 and raw[0] == raw[-1] == '"':  # git quotes unusual names, C style
        try:
            raw = raw[1:-1].encode("latin-1").decode("unicode_escape").encode("latin-1").decode("utf-8", "replace")
        except UnicodeError:
            raw = raw[1:-1]
    return raw[2:] if raw[:2] in ("a/", "b/") else raw


def looks_like_diff(text: str) -> bool:
    return bool(re.search(r"^(?:diff --git |@@ -|--- |\+)", text, re.M))


def parse(diff: str) -> list[FileChange]:
    """Parse a unified diff. Hunk line counts are honoured, so added text that itself
    looks like a header ("++ b/x") cannot be mistaken for one."""
    files: list[FileChange] = []
    cur: FileChange | None = None
    old_left = new_left = 0
    line_no = 1

    def current() -> FileChange:
        nonlocal cur
        if cur is None:
            cur = FileChange(path="unknown")
            files.append(cur)
        return cur

    for line in diff.split("\n"):
        in_hunk = old_left > 0 or new_left > 0
        if not in_hunk:
            if line.startswith("diff --git "):
                quoted = line.rfind(' "b/')
                cur = FileChange(path=_name(line[quoted + 1:] if quoted != -1 else line.rsplit(" b/", 1)[-1]))
                files.append(cur)
                continue
            if line.startswith("--- ") and not line.startswith("--- -"):
                if cur is None or cur.added or cur.removed:
                    cur = FileChange(path=_name(line[4:]))
                    files.append(cur)
                if _name(line[4:]) != "/dev/null":
                    cur.path = _name(line[4:])
                else:
                    cur.status = "added"
                continue
            if line.startswith("+++ "):
                name = _name(line[4:])
                if name == "/dev/null":
                    current().status = "deleted"
                else:
                    current().path = name
                continue
            if re.match(r"(?:index \S+|new file mode|new mode|deleted file mode) 160000$", line):
                current().submodule = True
            if line.startswith("deleted file mode"):
                current().status = "deleted"
                continue
            if line.startswith("new file mode"):
                current().status = "added"
                continue
            if line.startswith("rename to "):
                current().status, current().path = "renamed", line[10:].strip()
                continue
            if line.startswith(("Binary files ", "GIT binary patch")):
                current().binary = True
                continue
            m = _HUNK.match(line)
            if m:
                old_left = int(m.group(1)) if m.group(1) is not None else 1
                new_left = int(m.group(3)) if m.group(3) is not None else 1
                line_no = int(m.group(2))
                continue
        # Inside a hunk, or a header-less fragment.
        if line.startswith("+"):
            current().added.append((line_no, line[1:]))
            line_no += 1
            new_left = max(0, new_left - 1)
        elif line.startswith("-"):
            current().removed.append(line[1:])
            old_left = max(0, old_left - 1)
        elif line.startswith("\\"):
            continue
        elif in_hunk:
            line_no += 1
            old_left, new_left = max(0, old_left - 1), max(0, new_left - 1)
    return files


def for_new_file(path: str, text: str) -> str:
    """The diff git would show for a file it does not track yet."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return "\n".join([f"diff --git a/{path} b/{path}", "new file mode 100644", "--- /dev/null", f"+++ b/{path}",
                      f"@@ -0,0 +1,{len(lines)} @@", *(f"+{x}" for x in lines)]) + "\n"


# Pictures and fonts are not code. Every other binary must be reported as not analysed.
INERT_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".woff", ".woff2", ".ttf", ".otf")


def unreadable(changes: list[FileChange]) -> list[str]:
    """Reasons parts of this change cannot be checked by reading the diff."""
    reasons = []
    for c in changes:
        if c.status == "deleted":
            continue
        if c.submodule:
            reasons.append(f"{c.path}: submodule, its code is not in this change")
        elif c.binary and not c.path.lower().endswith(INERT_SUFFIXES):
            reasons.append(f"{c.path}: binary file")
    return reasons
