import importlib
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from safelane.core.sandbox import system_python


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch):
    """Tests never leave the machine. Mock transports and ASGI clients still work."""
    async def refuse(self, request):
        raise httpx.ConnectError(f"network is disabled in tests: {request.url.host}", request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)


@pytest.fixture(scope="session")
def sandbox_site(tmp_path_factory):
    """Just pytest and what it needs, to mount in the sandbox instead of downloading it. The full
    environment has about a hundred packages, which makes every sandbox run slower."""
    site = tmp_path_factory.mktemp("site")
    for name in ("pytest", "_pytest", "py", "pluggy", "iniconfig", "packaging", "pygments", "pytest_timeout"):
        source = Path(importlib.import_module(name).__file__)
        if source.name == "__init__.py":
            shutil.copytree(source.parent, site / name)
        else:
            shutil.copy(source, site)
    for info in Path(pytest.__file__).parents[1].glob("*.dist-info"):
        if info.name.split("-")[0] in ("pytest", "pytest_timeout", "pluggy", "iniconfig", "packaging", "pygments"):
            shutil.copytree(info, site / info.name)
    subprocess.run([system_python(), "-m", "compileall", "-q", str(site)], check=True)  # as the installer does
    site.chmod(0o755)
    site.parent.chmod(0o755)
    return site
