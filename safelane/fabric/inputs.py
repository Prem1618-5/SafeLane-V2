"""Cleaning of untrusted PR text before analysis.

Code is never silently truncated or rewritten: a scanner that quietly drops everything past a
size cap tells an attacker where to put the payload. Oversized input is reported instead.
"""
import unicodedata
from safelane.contracts import PRPayload

MAX_DIFF_CHARS = 2_000_000
MAX_PATH_LENGTH = 1_024


def clean_untrusted_text(raw: str, max_length: int) -> str:
    """For display text only: strip null bytes, normalise unicode (NFKC), truncate."""
    if not isinstance(raw, str):
        return ""
    return unicodedata.normalize("NFKC", raw.replace("\x00", ""))[:max_length]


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
    return payload.model_copy(update={"diff": diff, "changed_files": files}), problems
