"""Cleaning of untrusted PR text before analysis.

Code is never silently truncated or rewritten: a scanner that quietly drops everything past a
size cap tells an attacker where to put the payload. Oversized input is reported instead.
"""
import unicodedata
from safelane import diffs
from safelane.contracts import PRPayload

MAX_DIFF_CHARS = 2_000_000
MAX_PATH_LENGTH = 1_024


def clean_untrusted_text(raw: str, max_length: int) -> str:
    """For display text only: strip null bytes, normalise unicode (NFKC), truncate."""
    if not isinstance(raw, str):
        return ""
    return unicodedata.normalize("NFKC", raw.replace("\x00", ""))[:max_length]


def plain(text: str) -> str:
    """Untrusted text (often a file name) made inert for a GitHub comment: one line, no HTML,
    no links, no @mentions. An @mention could give instructions to a person or another bot."""
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    for char, safe in (("<", "&lt;"), ("@", "@\u200b"), ("[", "\\["), ("`", "'")):
        text = text.replace(char, safe)
    return text


def sanitize_payload(payload: PRPayload) -> tuple[PRPayload, list[str]]:
    """Return a cleaned payload and the reasons, if any, it cannot be analysed in full."""
    problems = [payload.incomplete_reason] if payload.incomplete_reason else []
    diff = payload.diff.replace("\x00", "")
    if not diff.strip() and not payload.incomplete_reason:
        problems.append("No diff content was received.")
    if len(diff) > MAX_DIFF_CHARS:
        problems.append(f"The diff is larger than {MAX_DIFF_CHARS:,} characters; only the start was analysed.")
        diff = diff[:MAX_DIFF_CHARS]
    files = []
    for name in payload.changed_files:
        if len(name) > MAX_PATH_LENGTH or "\x00" in name:
            problems.append("A changed file has an invalid path and was skipped.")
        else:
            files.append(name)
    changes = diffs.parse(diff)
    problems += diffs.unreadable(changes)
    if diff.strip():
        missing = sorted(set(files) - {c.path for c in changes})
        if missing:
            problems.append(f"{len(missing)} changed file(s) are missing from the diff, e.g. {missing[0]}")
    return payload.model_copy(update={"diff": diff, "changed_files": files}), problems
