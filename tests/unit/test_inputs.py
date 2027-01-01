import pytest
from safelane.contracts import PRPayload
from safelane.fabric.inputs import clean_untrusted_text, sanitize_payload, MAX_DIFF_CHARS, MAX_PATH_LENGTH

@pytest.mark.unit
def test_clean_untrusted_text_strips_null_bytes():
    raw = "hello\x00world"
    assert clean_untrusted_text(raw, 100) == "helloworld"

@pytest.mark.unit
def test_clean_untrusted_text_caps_length():
    raw = "a" * 100
    assert clean_untrusted_text(raw, 50) == "a" * 50

@pytest.mark.unit
def test_clean_untrusted_text_normalizes_unicode():
    raw = "ﬁ"  # Ligature fi
    assert clean_untrusted_text(raw, 10) == "fi"

def _payload(**kw):
    return PRPayload(pr_number=1, repo="owner/repo", **kw)

@pytest.mark.unit
def test_oversized_diff_is_reported_not_silently_cut():
    payload, problems = sanitize_payload(_payload(diff="a" * (MAX_DIFF_CHARS + 100)))
    assert len(payload.diff) == MAX_DIFF_CHARS
    assert any("larger than" in p for p in problems)

@pytest.mark.unit
def test_overlong_path_is_reported():
    payload, problems = sanitize_payload(_payload(diff="+x", changed_files=["a" * (MAX_PATH_LENGTH + 1), "ok.py"]))
    assert payload.changed_files == ["ok.py"]
    assert problems

@pytest.mark.unit
def test_code_is_not_unicode_normalised():
    payload, problems = sanitize_payload(_payload(diff="+x = 'ﬁ'\x00"))
    assert payload.diff == "+x = 'ﬁ'"
    assert problems == []

@pytest.mark.unit
def test_empty_diff_is_a_problem():
    assert sanitize_payload(_payload(diff="  "))[1]
