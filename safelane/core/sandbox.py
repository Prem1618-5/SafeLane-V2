"""Disposable sandbox for running untrusted code, built on gVisor (no Docker).

Threat model. The code inside is hostile: it may try to read secrets, reach the network,
modify the project, exhaust the machine, flood output, or outlive its time limit.

What stops it:
- gVisor gives it a separate user-space kernel, so it never talks to the host kernel directly.
- Only loopback networking exists. Nothing is inherited from the host environment.
- It sees system libraries (read-only), an empty /tmp, and a throwaway copy of the workspace.
  Writes go to memory and vanish; host files are never modified.
- Time, memory and output limits are enforced from outside the sandbox. As root a process limit
  applies too; without root, the memory and time limits are what stop a fork bomb.

There is no weaker fallback: without gVisor, `run` raises SandboxUnavailable. No sandbox is
perfect; a bug in gVisor itself or a hardware side channel is outside what this can stop.
"""
from __future__ import annotations

import ctypes
import functools
import glob
import json
import os
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

GUEST_WORKSPACE = "/work"
GUEST_UID = 65534


class SandboxUnavailable(RuntimeError):
    """The sandbox cannot run here. Callers must report "not analysed", never run unsandboxed."""


@dataclass(frozen=True)
class Limits:
    seconds: float = 30
    memory_mb: int = 512
    processes: int = 128
    output_bytes: int = 1_000_000
    tmp_mb: int = 64


@dataclass
class SandboxResult:
    exit_code: int | None
    stdout: str
    stderr: str
    seconds: float
    limit_hit: str | None = None  # "time" | "memory" | "output"

    @property
    def completed(self) -> bool:
        """The program ran to its own end. A killed run proves nothing either way."""
        return self.limit_hit is None and self.exit_code is not None and 0 <= self.exit_code < 128


@dataclass(frozen=True)
class Mount:
    source: Path
    target: str


def find_runsc() -> str:
    path = shutil.which("runsc")
    if not path:
        raise SandboxUnavailable("gVisor (runsc) is not installed. See https://gvisor.dev/docs/user_guide/install/")
    return path


def _spec(argv, rootfs: Path, env, limits: Limits, workspace: Path | None, mounts, cwd, hidden) -> dict:
    size = limits.memory_mb * 1024 * 1024
    binds = [{"destination": "/proc", "type": "proc", "source": "proc"},
             {"destination": "/tmp", "type": "tmpfs", "source": "tmpfs",
              "options": ["nosuid", "nodev", f"size={limits.tmp_mb}m"]},
             {"destination": "/usr", "type": "bind", "source": "/usr", "options": ["ro", "rbind"]}]
    binds += [{"destination": m.target, "type": "bind", "source": str(m.source.resolve()), "options": ["ro", "rbind"]}
              for m in mounts]
    # Packages installed on this machine would make results differ from one machine to the next.
    binds += [{"destination": d, "type": "tmpfs", "source": "tmpfs", "options": ["ro"]} for d in hidden]
    if workspace:
        binds.append({"destination": GUEST_WORKSPACE, "type": "bind", "source": str(workspace.resolve()),
                      "options": ["rw", "rbind"]})  # writes land in the in-memory overlay
    return {
        "ociVersion": "1.0.0",
        "hostname": "sandbox",
        "root": {"path": str(rootfs), "readonly": True},
        "mounts": binds,
        "process": {
            "args": list(argv),
            "cwd": cwd or (GUEST_WORKSPACE if workspace else "/tmp"),
            "env": [f"{k}={v}" for k, v in {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp", **env}.items()],
            "user": {"uid": GUEST_UID, "gid": GUEST_UID},
            "noNewPrivileges": True,
            "capabilities": {"bounding": [], "effective": [], "permitted": [], "inheritable": [], "ambient": []},
            "rlimits": [
                # Address space, not use: threads reserve far more than they touch. Real use is
                # limited by the cgroup (as root) and by the watchdog in run().
                {"type": "RLIMIT_AS", "hard": 4 * size, "soft": 4 * size},
                {"type": "RLIMIT_NOFILE", "hard": 512, "soft": 512},
                {"type": "RLIMIT_CORE", "hard": 0, "soft": 0},
            ],
        },
        "linux": {
            "namespaces": [{"type": t} for t in ("pid", "mount", "ipc", "uts", "network")],
            # Head-room for gVisor's own kernel, which lives in the same cgroup.
            "resources": {"memory": {"limit": size + 128 * 1024 * 1024}, "pids": {"limit": limits.processes}},
        },
    }


def _rootfs(base: Path, mounts) -> Path:
    root = base / "rootfs"
    for name in ("usr", "proc", "tmp", "dev", "etc", GUEST_WORKSPACE[1:]):
        (root / name).mkdir(parents=True)
    for name in ("bin", "sbin", "lib", "lib64"):
        if Path("/", name).is_symlink():
            (root / name).symlink_to(f"usr/{name}")
    for m in mounts:
        (root / m.target.lstrip("/")).mkdir(parents=True, exist_ok=True)
    (root / "etc/passwd").write_text(f"sandbox:x:{GUEST_UID}:{GUEST_UID}::/tmp:/bin/false\n")
    (root / "etc/hosts").write_text("127.0.0.1 localhost\n")
    return root


def _tree_memory(pid: int) -> int:
    """Resident memory of a process and its descendants, in bytes."""
    children: dict[int, list[int]] = {}
    rss: dict[int, int] = {}
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        try:
            fields = dict(line.split(":", 1) for line in Path(entry.path, "status").read_text().splitlines())
            children.setdefault(int(fields["PPid"]), []).append(int(entry.name))
            rss[int(entry.name)] = 1024 * sum(int(fields.get(k, "0 kB").split()[0]) for k in ("RssAnon", "RssShmem"))
        except (OSError, KeyError, ValueError):
            continue
    total, queue = 0, [pid]
    while queue:
        current = queue.pop()
        total += rss.get(current, 0)
        queue += children.get(current, [])
    return total


def run(argv: list[str], *, workspace: Path | None = None, env: dict[str, str] | None = None,
        mounts: tuple[Mount, ...] = (), cwd: str | None = None, limits: Limits = Limits(),
        hide_system_packages: bool = False) -> SandboxResult:
    """Run `argv` in a fresh sandbox and destroy it. `workspace` appears at /work."""
    runsc = find_runsc()
    _clear_leftovers()
    rootless = os.geteuid() != 0
    name = f"safelane-{uuid.uuid4().hex}"
    hidden = system_package_dirs() if hide_system_packages else []
    base = Path(tempfile.mkdtemp(prefix="safelane-sbx-"))
    flags = [runsc, "--root", str(base / "state"), "--network=none", "--overlay2=all:memory"]
    if rootless:
        flags += ["--rootless", "--ignore-cgroups"]  # the watchdog below still limits memory
    try:
        (base / "state").mkdir()
        rootfs = _rootfs(base, mounts)
        (base / "config.json").write_text(json.dumps(
            _spec(argv, rootfs, env or {}, limits, workspace, mounts, cwd, hidden)))
        start = time.monotonic()
        proc = subprocess.Popen([*flags, "run", "--bundle", str(base), name], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                                env={"PATH": os.environ.get("PATH", "")})
        buffers, flooded = (bytearray(), bytearray()), threading.Event()

        def drain(stream, buffer):
            while chunk := stream.read1(65536):
                room = limits.output_bytes - len(buffer)
                buffer += chunk[:max(0, room)]
                if len(chunk) > room:
                    flooded.set()  # keep draining so the pipe cannot block; the loop below kills it

        readers = [threading.Thread(target=drain, args=pair, daemon=True)
                   for pair in zip((proc.stdout, proc.stderr), buffers)]
        for r in readers:
            r.start()

        ceiling = (limits.memory_mb + 128) * 1024 * 1024
        limit_hit = None
        while proc.poll() is None and limit_hit is None:
            if time.monotonic() - start > limits.seconds:
                limit_hit = "time"
            elif flooded.is_set():
                limit_hit = "output"
            elif _tree_memory(proc.pid) > ceiling:
                limit_hit = "memory"
            else:
                time.sleep(0.05)
        if limit_hit:
            _destroy(flags, name, proc)
        for r in readers:
            r.join(timeout=5)
        code = proc.returncode
        if limit_hit is None and flooded.is_set():
            limit_hit = "output"
        if limit_hit is None and code in (137, -9):
            limit_hit = "memory"  # the kernel killed it at the cgroup limit
        stderr = buffers[1].decode("utf-8", "replace")
        if code == 128 and "running container:" in stderr:
            raise SandboxUnavailable(f"gVisor could not start: {stderr.strip()[:300]}")
        return SandboxResult(None if limit_hit else code, buffers[0].decode("utf-8", "replace"), stderr,
                             time.monotonic() - start, limit_hit)
    finally:
        _unmount_below(base)
        shutil.rmtree(base, ignore_errors=True)


def _unmount_below(base: Path) -> None:
    """gVisor can leave a mounted file in its state folder. Each one left behind would use up a
    kernel mount and keep the folder from being deleted."""
    with open("/proc/self/mountinfo") as f:
        points = [line.split()[4] for line in f]
    libc = ctypes.CDLL(None, use_errno=True)
    for point in points:
        if point.startswith(f"{base}/"):
            libc.umount2(point.encode(), 2)  # MNT_DETACH: also works while something still holds it


@functools.cache
def _clear_leftovers() -> None:
    """Once per process, remove what runs left behind when they were killed or the machine crashed.
    Only our own folders, and only ones far older than any run can last."""
    for base in Path(tempfile.gettempdir()).glob("safelane-sbx-*"):
        try:
            info = base.lstat()
            if stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and time.time() - info.st_mtime > 6 * 3600:
                _unmount_below(base)
                shutil.rmtree(base, ignore_errors=True)
        except OSError:
            continue


def _destroy(flags, name, proc) -> None:
    for action in (["kill", name, "KILL"], ["delete", "--force", name]):
        try:
            subprocess.run([*flags, *action], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        except subprocess.TimeoutExpired:
            pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait(timeout=10)


_PROBE = """
import os, socket
ok = []
# Look at the interfaces, not at whether a connection fails: behind a firewall every
# connection fails, and the sandbox would look isolated when it is not.
if {name for _, name in socket.if_nameindex()} <= {"lo"}:
    ok.append("no-network")
if "gvisor" in open("/proc/version").read().lower():
    ok.append("own-kernel")
if set(os.environ) <= {"PATH", "HOME", "LC_CTYPE"}:
    ok.append("clean-env")
if not os.path.exists("/root") and not os.path.exists("/home"):
    ok.append("no-host-files")
print(",".join(ok))
"""
GUARANTEES = frozenset({"no-network", "own-kernel", "clean-env", "no-host-files"})


def system_pythons() -> list[tuple[str, str]]:
    """(version, path) of each Python that exists inside the sandbox, newest first."""
    found = []
    for minor in range(20, 7, -1):
        for folder in ("/usr/bin", "/usr/local/bin"):
            real = os.path.realpath(f"{folder}/python3.{minor}")
            if os.access(real, os.X_OK) and real.startswith("/usr/"):
                found.append((f"3.{minor}", real))
                break
    if not found:
        raise SandboxUnavailable("No system Python found under /usr to run inside the sandbox.")
    return found


def system_python() -> str:
    return system_pythons()[0][1]


def system_package_dirs() -> list[str]:
    patterns = ("/usr/lib/python3/dist-packages", "/usr/lib/python3*/site-packages",
                "/usr/local/lib/python3*/dist-packages", "/usr/local/lib/python3*/site-packages")
    return sorted(d for p in patterns for d in glob.glob(p) if os.path.isdir(d) and not os.path.islink(d))


def self_test() -> frozenset[str]:
    """Start a sandbox and return the guarantees observed from inside. Raises if any is missing."""
    result = run([system_python(), "-I", "-c", _PROBE], limits=Limits(seconds=20))
    seen = frozenset(filter(None, result.stdout.strip().split(",")))
    if not result.completed or seen != GUARANTEES:
        missing = ", ".join(sorted(GUARANTEES - seen)) or "clean exit"
        raise SandboxUnavailable(f"Sandbox self-test failed, missing: {missing}. {result.stderr.strip()[:200]}")
    return seen
