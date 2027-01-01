"""Abuse tests: each fails if the control it covers is removed."""
import os
import shutil
import subprocess
import time
import uuid

import pytest

from safelane.core import sandbox
from safelane.core.sandbox import Limits, Mount, SandboxUnavailable, run
from safelane.core.workspace import snapshot

needs_gvisor = pytest.mark.skipif(not shutil.which("runsc") or "gvisor" in open("/proc/version").read().lower(),
                                  reason="gVisor is not installed, or this already runs inside it")


def py(code, **kw):
    return run([sandbox.system_python(), "-I", "-c", code], **kw)


@needs_gvisor
def test_self_test_sees_every_guarantee():
    assert sandbox.self_test() == sandbox.GUARANTEES


@needs_gvisor
def test_host_secrets_are_not_visible(monkeypatch, tmp_path):
    monkeypatch.setenv("SECRET_TOKEN", "leak-me")
    (tmp_path / "secret").write_text("leak-me")
    result = py(f"import os; print(os.environ.get('SECRET_TOKEN'), os.path.exists({str(tmp_path)!r}), sorted(os.listdir('/')))")
    assert result.completed and result.stdout.startswith("None False")
    assert "leak-me" not in result.stdout


@needs_gvisor
def test_writes_never_reach_the_host(tmp_path):
    work, extra = tmp_path / "w", tmp_path / "x"
    for d in (work, extra):
        d.mkdir()
        (d / "f").write_text("original")
        (d / "f").chmod(0o666)
        d.chmod(0o777)
    result = py("""
open('/work/f','w').write('changed'); open('/work/new','w').write('x')
print(open('/work/f').read())
for p in ('/mnt/x/f', '/usr/owned', '/etc/passwd'):
    try: open(p,'w'); print('WROTE', p)
    except OSError: pass
""", workspace=work, mounts=(Mount(extra, "/mnt/x"),))
    assert result.stdout == "changed\n"
    assert (work / "f").read_text() == (extra / "f").read_text() == "original"
    assert not (work / "new").exists()


@needs_gvisor
def test_loopback_works_so_servers_can_be_tested():
    result = py("""
import socket
s=socket.socket(); s.bind(('127.0.0.1',0)); s.listen()
socket.create_connection(s.getsockname(),2); print('ok')""")
    assert result.stdout == "ok\n"


@needs_gvisor
def test_time_limit_kills_background_children_too(monkeypatch):
    run_id = uuid.uuid4()
    monkeypatch.setattr(sandbox.uuid, "uuid4", lambda: run_id)
    start = time.monotonic()
    result = py("import os,time\nos.fork(); os.setsid() if os.getpid()!=1 else None\ntime.sleep(60)", limits=Limits(seconds=1))
    assert result.limit_hit == "time" and not result.completed and result.exit_code is None
    assert time.monotonic() - start < 15
    assert run_id.hex not in subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True).stdout


@needs_gvisor
def test_memory_is_capped_across_processes():
    result = py("""
import os,time
for _ in range(6):
    if os.fork()==0:
        x=bytearray(b'1')*(90*1024*1024); time.sleep(10); os._exit(0)
time.sleep(10); print('SURVIVED')""", limits=Limits(seconds=12, memory_mb=128))
    assert not result.completed and "SURVIVED" not in result.stdout


@needs_gvisor
def test_fork_bomb_is_contained():
    result = py("import os\nwhile True: os.fork()", limits=Limits(seconds=8, memory_mb=128))
    assert not result.completed or result.exit_code != 0
    assert sandbox.self_test()  # the machine is still usable


@needs_gvisor
def test_output_flood_is_cut():
    result = py("while True: print('x'*1000)", limits=Limits(seconds=20, output_bytes=10_000))
    assert result.limit_hit == "output" and len(result.stdout) <= 10_000


@needs_gvisor
@pytest.mark.parametrize("code,limit", [("pass", None), ("import time; time.sleep(60)", "time")])
def test_nothing_is_left_behind(tmp_path, monkeypatch, code, limit):
    monkeypatch.setattr(sandbox.tempfile, "tempdir", str(tmp_path))
    assert py(code, limits=Limits(seconds=1.5)).limit_hit == limit
    assert list(tmp_path.iterdir()) == [] and str(tmp_path) not in open("/proc/self/mountinfo").read()


def test_old_leftovers_are_cleared_but_nothing_else(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox.tempfile, "tempdir", str(tmp_path))
    names = ["safelane-sbx-old", "safelane-sbx-new", "other-old", "target"]
    for name in names:
        (tmp_path / name).mkdir()
        (tmp_path / name / "file").write_text("x")
    (tmp_path / "safelane-sbx-link").symlink_to(tmp_path / "target")
    for name in names:
        if name != "safelane-sbx-new":
            os.utime(tmp_path / name, (1, 1))
    os.utime(tmp_path / "safelane-sbx-link", (1, 1), follow_symlinks=False)
    sandbox._clear_leftovers.cache_clear()
    sandbox._clear_leftovers()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["other-old", "safelane-sbx-link", "safelane-sbx-new", "target"]
    assert (tmp_path / "target/file").exists()


@needs_gvisor
def test_exit_code_and_stderr_are_reported():
    result = py("import sys; print('no', file=sys.stderr); sys.exit(3)")
    assert (result.exit_code, result.completed, result.stderr.strip()) == (3, True, "no")


def test_there_is_no_fallback_without_gvisor(monkeypatch):
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: None)
    with pytest.raises(SandboxUnavailable):
        run(["true"])


def test_snapshot_leaves_secrets_and_outside_files_behind(tmp_path):
    repo, dest = tmp_path / "repo", tmp_path / "dest"
    repo.mkdir()
    dest.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (tmp_path / "outside").write_text("OUTSIDE")
    for name, text in {".gitignore": "ignored\n", "ignored": "x", "app.py": "x", ".env": "K=1", ".env.example": "K=",
                       "certs/server.key": "k", "new.py": "x"}.items():
        (repo / name).parent.mkdir(exist_ok=True)
        (repo / name).write_text(text)
    (repo / "link").symlink_to(tmp_path / "outside")
    subprocess.run(["git", "-C", str(repo), "add", "-f", "app.py", ".env"], check=True)

    snap = snapshot(repo, dest)
    assert sorted(snap.withheld) == [".env", "certs/server.key"]
    assert sorted(str(p.relative_to(dest)) for p in dest.rglob("*") if not p.is_dir() or p.is_symlink()) == \
        [".env.example", ".gitignore", "app.py", "link", "new.py"]
    assert (dest / "link").is_symlink()
