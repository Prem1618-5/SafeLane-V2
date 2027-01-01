"""Work out what an unfamiliar Python repository needs, and fetch it, without running its code.

Everything here reads files from an untrusted repository on the host, so it only ever parses:
setup.py is read as a syntax tree, never executed. Dependencies are installed from PyPI as wheels,
which are unpacked, not run. The repository's own index URLs, pip options and direct links are
ignored and reported: they would let a pull request choose where code is downloaded from.
"""
from __future__ import annotations

import ast
import configparser
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name

PYPI = "https://pypi.org/simple"
DEV_NAME = re.compile(r"test|dev|^ci$|check", re.I)
MAX_MANIFEST_BYTES = 5_000_000


MAX_REQUIREMENTS = 400
TOO_MANY = f"only the first {MAX_REQUIREMENTS} dependencies were read"
MAX_INSTALL_BYTES = 4 * 1024**3
INSTALL_SECONDS = 300  # for everything one test run installs
KEEP_DAYS = 7


class DependencyError(RuntimeError):
    """The dependencies could not be fetched. Report it; never fall back to running without them."""


@dataclass
class Project:
    name: str = "project"
    version: str = "0.0.0"
    requires_python: str = ""
    runtime: list[str] = field(default_factory=list)
    dev: list[str] = field(default_factory=list)
    locked: list[str] = field(default_factory=list)  # exact versions from a lock file
    notes: list[str] = field(default_factory=list)  # what was ignored, and why


def _one_requirement(text: str) -> bool:
    """True if this is exactly one plain requirement. A quoted value inside a marker can hide a
    line break, and the next line could then be an installer option such as another index."""
    return text.isprintable() and bool(re.match(r"[A-Za-z0-9]", text)) and " @ " not in text


class _Reader:
    def __init__(self, root: Path):
        self.root, self.project, self._seen = root.resolve(), Project(), set()

    def text(self, name: str) -> str | None:
        """A file's text, if it is a plain file of sensible size inside the repository."""
        path = self.root / name
        try:
            inside = path.resolve().is_relative_to(self.root)
            if path.is_symlink() or not inside or not path.is_file() or path.stat().st_size > MAX_MANIFEST_BYTES:
                return None
            return path.read_text("utf-8", errors="replace")
        except (OSError, ValueError):
            return None

    def add(self, into: list[str], raw: object, source: str) -> None:
        if not isinstance(raw, str):
            return
        try:
            req = Requirement(raw)
        except InvalidRequirement:
            self.project.notes.append(f"{source}: ignored {raw[:80]!r}, not a PyPI package")
            return
        if req.url:
            self.project.notes.append(f"{source}: ignored the link for {req.name}; using PyPI")
            req.url = None
        text = str(req)
        if not _one_requirement(text):
            self.project.notes.append(f"{source}: ignored {raw[:80]!r}, it holds control characters")
        elif len(self.project.runtime) + len(self.project.dev) >= MAX_REQUIREMENTS:
            if TOO_MANY not in self.project.notes:
                self.project.notes.append(TOO_MANY)
        elif canonicalize_name(req.name) != canonicalize_name(self.project.name):
            into.append(text)

    def requirements_file(self, name: str, into: list[str]) -> None:
        text = self.text(name)
        if text is None or name in self._seen:
            return
        self._seen.add(name)
        for line in re.sub(r"\\\r?\n", " ", text).splitlines():
            line = re.split(r"(?:^|\s)#|\s--hash", line, maxsplit=1)[0].strip()
            nested = re.match(r"(?:-r|--requirement)[ =]?\s*(.+)", line)
            if nested:
                self.requirements_file(os.path.normpath(os.path.join(os.path.dirname(name), nested.group(1))), into)
            elif line.startswith("-"):
                if not re.match(r"(?:-e|--editable)[ =]\s*\.", line) and not line.startswith(("-c", "--constraint")):
                    self.project.notes.append(f"{name}: ignored option {line.split()[0]}")
            elif line and line not in (".", "./"):
                self.add(into, line, name)

    def pyproject(self) -> None:
        try:
            data = tomllib.loads(self.text("pyproject.toml") or "")
            project = data.get("project", {})
            p = self.project
            p.name, p.version = str(project.get("name", p.name)), str(project.get("version", p.version))
            p.requires_python = str(project.get("requires-python", ""))
            for raw in project.get("dependencies", []):
                self.add(p.runtime, raw, "pyproject.toml")
            for group, items in {**project.get("optional-dependencies", {}), **data.get("dependency-groups", {})}.items():
                if DEV_NAME.search(group):
                    for raw in items:
                        self.add(p.dev, raw, "pyproject.toml")
            poetry = data.get("tool", {}).get("poetry", {})
            if poetry:
                p.name = str(poetry.get("name", p.name))
                dev = dict(poetry.get("dev-dependencies", {}))
                for group in poetry.get("group", {}).values():
                    dev |= group.get("dependencies", {})
                for into, table in ((p.runtime, poetry.get("dependencies", {})), (p.dev, dev)):
                    for name, spec in table.items():
                        if name.lower() != "python":
                            self.add(into, name + _poetry_spec(spec), "pyproject.toml")
        except (tomllib.TOMLDecodeError, AttributeError, TypeError) as e:
            self.project.notes.append(f"pyproject.toml could not be read: {type(e).__name__}")

    def ini(self) -> None:
        for name in ("setup.cfg", "tox.ini"):
            parser = configparser.RawConfigParser(strict=False)
            try:
                parser.read_string(self.text(name) or "")
            except configparser.Error:
                continue
            p = self.project
            if name == "setup.cfg":
                p.requires_python = p.requires_python or parser.get("options", "python_requires", fallback="")
                for line in parser.get("options", "install_requires", fallback="").splitlines():
                    if line.strip():
                        self.add(p.runtime, line.strip(), name)
                for group, block in (parser["options.extras_require"] if "options.extras_require" in parser else {}).items():
                    for line in block.splitlines() if DEV_NAME.search(group) else ():
                        if line.strip():
                            self.add(p.dev, line.strip(), name)
            else:
                for line in parser.get("testenv", "deps", fallback="").splitlines():
                    line = line.strip()
                    if re.fullmatch(r"[A-Za-z0-9][\w.\[\],<>=!~ -]*", line):  # skips factors and {substitutions}
                        self.add(p.dev, line, name)

    def setup_py(self) -> None:
        try:
            tree = ast.parse(self.text("setup.py") or "")
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            return
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call) or getattr(call.func, "id", getattr(call.func, "attr", "")) != "setup":
                continue
            for kw in call.keywords:
                try:
                    value = ast.literal_eval(kw.value)
                except (ValueError, TypeError, SyntaxError, RecursionError, MemoryError):
                    if kw.arg == "install_requires":
                        self.project.notes.append("setup.py: dependencies are computed by code, so they were not read")
                    continue
                if kw.arg == "install_requires" and isinstance(value, (list, tuple)):
                    for raw in value:
                        self.add(self.project.runtime, raw, "setup.py")
                elif kw.arg == "python_requires" and isinstance(value, str):
                    self.project.requires_python = self.project.requires_python or value


    def lock(self) -> None:
        """Versions the project is known to work with. Without them a new release of some
        test tool can fail every test, before and after the change alike."""
        versions: dict[str, dict[str, list[str]]] = {}
        for name in ("uv.lock", "poetry.lock"):
            try:
                packages = tomllib.loads(self.text(name) or "").get("package", [])
                for p in packages:
                    versions.setdefault(canonicalize_name(p["name"]), {})[str(p.get("version", ""))] = p.get("resolution-markers", [])
            except (tomllib.TOMLDecodeError, AttributeError, KeyError, TypeError):
                continue
        for name, found in versions.items():
            for version, markers in found.items():
                # Several versions of one package: each applies to its own Python versions or platforms.
                for marker in markers if len(found) > 1 else [""]:
                    try:
                        self.project.locked.append(str(Requirement(f"{name}=={version}" + (f" ; {marker}" if marker else ""))))
                    except (InvalidRequirement, TypeError):
                        continue


def _poetry_spec(spec: object) -> str:
    """Poetry's "^1.2" and "~1.2" have no direct equivalent; a lower bound is close enough here."""
    version = spec.get("version", "") if isinstance(spec, dict) else spec
    if not isinstance(version, str) or version in ("", "*"):
        return ""
    return re.sub(r"(^|,)\s*[\^~](?=\d)", r"\1>=", version) if version[0] in "^~<>=!" else f"=={version}"


def read_project(root: Path) -> Project:
    r = _Reader(root)
    r.pyproject()
    r.ini()
    r.setup_py()
    r.lock()
    names = sorted((str(p.relative_to(root)) for pattern in ("*requirements*.txt", "requirements/*.txt") for p in root.glob(pattern)),
                   key=lambda name: ("test" not in name, name))  # test needs win over lint and docs pins
    for name in names:
        stem = name.removesuffix(".txt").replace("requirements", "")
        if DEV_NAME.search(stem):
            r.requirements_file(name, r.project.dev)
        elif not stem.strip("/-_.") or stem.strip("/-_.") in ("base", "main", "prod", "common"):
            r.requirements_file(name, r.project.runtime)
    return r.project


def choose_python(requires: str) -> str:
    """Newest system Python the project accepts."""
    from safelane.core.sandbox import system_pythons
    try:
        spec = SpecifierSet(requires)
    except InvalidSpecifier:
        spec = SpecifierSet()
    found = system_pythons()
    for version, path in found:
        if spec.contains(f"{version}.99"):
            return path
    raise DependencyError(f"The project needs Python {requires}; this machine has {', '.join(v for v, _ in found)}.")


def install(required: list[str], optional: list[str], locked: list[str], python: str, cache: Path) -> tuple[Path, list[str]]:
    """Unpack wheels from PyPI into a cached folder. Returns it and the optional requirements that
    had to be left out. Raises if a required one cannot be installed."""
    required = sorted(set(required))
    optional = [x for x in dict.fromkeys(optional) if x not in required]  # in order of importance
    deadline = time.monotonic() + INSTALL_SECONDS
    _evict(cache / "deps")
    for constraints in ([locked, []] if locked else [[]]):
        try:
            return _install([*required, *optional], constraints, python, cache, deadline), []
        except DependencyError as e:
            error = e
    if not optional:
        raise error
    _install(required, [], python, cache, deadline)  # raises if these are the problem
    kept: list[str] = []

    def keep_what_fits(items: list[str]) -> None:
        try:
            _install([*required, *kept, *items], [], python, cache, deadline, dry_run=True)
            kept.extend(items)
        except DependencyError:
            if time.monotonic() > deadline:
                raise
            if len(items) > 1:
                half = len(items) // 2
                keep_what_fits(items[:half])
                keep_what_fits(items[half:])

    keep_what_fits(optional)
    # A pin may have no wheel for this Python, or clash with another: any version beats none.
    have = {canonicalize_name(Requirement(x).name) for x in (*required, *kept)}
    relaxed = {canonicalize_name(r.name): r.name for x in optional if x not in kept and (r := Requirement(x))}
    keep_what_fits([name for key, name in relaxed.items() if key not in have])
    have = {canonicalize_name(Requirement(x).name) for x in (*required, *kept)}
    return _install([*required, *kept], [], python, cache, deadline), sorted(name for key, name in relaxed.items() if key not in have)


def _install(requirements: list[str], constraints: list[str], python: str, cache: Path, deadline: float,
             dry_run: bool = False) -> Path:
    for line in (*requirements, *constraints):  # the last gate before the installer reads them
        if not _one_requirement(line):
            raise DependencyError(f"Refused an unusual requirement: {line[:80]!r}")
    # The date is part of the key: a copy from last week must not be compared with today's releases.
    key = hashlib.sha256("\n".join([time.strftime("%Y-%m-%d", time.gmtime()), os.path.basename(python), *sorted(requirements), "--", *sorted(constraints)]).encode()).hexdigest()[:32]
    target = cache / "deps" / key
    if target.is_dir():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    keep = ("PATH", "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR", "UV_SYSTEM_CERTS",
            "REQUESTS_CA_BUNDLE")
    with tempfile.TemporaryDirectory(dir=target.parent, prefix="new-") as tmp:
        # Our own files, holding only names and versions we parsed: no options can come through.
        listing, limits, build = Path(tmp, "requirements.txt"), Path(tmp, "constraints.txt"), Path(tmp, "site")
        listing.write_text("\n".join(requirements) + "\n")
        limits.write_text("\n".join(constraints) + "\n")
        env = {k: os.environ[k] for k in keep if k in os.environ} | {"HOME": tmp}
        command = [_uv(), "pip", "install", "--no-config", "--quiet", "--python", python, "--default-index", PYPI,
                   "--cache-dir", str(cache / "uv"),
                   "--compile-bytecode"]  # once here, instead of in every sandbox run
        command += ["--only-binary", ":all:", "--target", str(build), "-r", str(listing), "--constraint", str(limits)]
        try:
            done = subprocess.run(command + ["--dry-run"] * dry_run, cwd=tmp, env=env, capture_output=True, text=True,
                                  timeout=max(1.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired as e:
            raise DependencyError(f"Installing dependencies took longer than {INSTALL_SECONDS} s.") from e
        if done.returncode:
            raise DependencyError("Dependencies could not be installed: " + " ".join(done.stderr.split())[-400:])
        if not dry_run:
            build.mkdir(exist_ok=True)
            if sum(f.lstat().st_size for f in build.rglob("*")) > MAX_INSTALL_BYTES:
                raise DependencyError("The dependencies are too large to install.")
            try:
                build.rename(target)
            except OSError:  # another run finished first
                if not target.is_dir():
                    raise
    return target


def _evict(folder: Path) -> None:
    """Drop installs from earlier days; uv keeps its own download cache, so they come back quickly."""
    for old in folder.glob("*") if folder.is_dir() else ():
        try:
            if time.time() - old.stat().st_mtime > KEEP_DAYS * 86400:
                shutil.rmtree(old, ignore_errors=True)
        except OSError:
            continue


def _uv() -> str:
    try:
        import uv
        return uv.find_uv_bin()
    except (ImportError, FileNotFoundError):
        path = shutil.which("uv")
        if not path:
            raise DependencyError("uv is not installed (pip install uv).") from None
        return path


# Import names that differ from the package that provides them.
PROVIDES = {"yaml": "pyyaml", "PIL": "pillow", "cv2": "opencv-python-headless", "sklearn": "scikit-learn",
            "bs4": "beautifulsoup4", "dateutil": "python-dateutil", "dotenv": "python-dotenv", "jwt": "pyjwt", "attr": "attrs",
            "Crypto": "pycryptodome", "git": "gitpython", "multipart": "python-multipart", "OpenSSL": "pyopenssl",
            "psycopg2": "psycopg2-binary", "MySQLdb": "pymysql", "serial": "pyserial", "zmq": "pyzmq", "docx": "python-docx",
            "jose": "python-jose", "magic": "python-magic", "pkg_resources": "setuptools", "google.protobuf": "protobuf"}


def missing_packages(output: str, source: Path) -> list[str]:
    """Packages for modules the tests could not import. The project's own modules are not
    looked up on PyPI, where a stranger could have registered the same name."""
    names = re.findall(r"(?:No module named|Failed to import filter module) '([A-Za-z_][\w.]*)'", output)
    found, own = set(), set()
    for folder, folders, files in os.walk(source):  # anywhere: repositories may hold several packages
        own.update(folders)
        own.update(f.removesuffix(".py") for f in files if f.endswith(".py"))
    for name in names:
        top = name.split(".")[0]
        if top not in own and top not in sys.stdlib_module_names:
            found.add(PROVIDES.get(top, top.replace("_", "-")))
    return sorted(found)[:10]
