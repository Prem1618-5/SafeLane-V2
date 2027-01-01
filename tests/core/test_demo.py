import pytest

from safelane import cli, demo
from tests.core.test_testrun import needs_gvisor, offline  # noqa: F401


@needs_gvisor
def test_the_demo_tells_the_truth(offline, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert cli.main(["demo"]) == 0
    out = capsys.readouterr().out
    assert "so the bug was real" in out and "BLOCKED: a fixed bug is back" in out


@needs_gvisor
@pytest.mark.parametrize("name,value,says", [("BUGGY", demo.FIXED, "proven the fix"), ("FIXED", demo.BUGGY, "should have passed")])
def test_the_demo_fails_if_its_story_is_not_true(offline, tmp_path, monkeypatch, capsys, name, value, says):
    monkeypatch.setattr(demo, name, value)
    assert demo.main(tmp_path, None) == 1
    assert says in capsys.readouterr().out


def test_the_demo_uses_the_lines_v2_shipped():
    """The heart of v2's serve_spa, as released."""
    for line in ("static_file = build / full_path", "if static_file.exists() and static_file.is_file():"):
        assert line in demo.BUGGY
