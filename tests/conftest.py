import httpx
import pytest


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch):
    """Tests never leave the machine. Mock transports and ASGI clients still work."""
    async def refuse(self, request):
        raise httpx.ConnectError(f"network is disabled in tests: {request.url.host}", request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)
    monkeypatch.setattr("safelane.fabric.publisher.RETRY_DELAYS", (0, 0))
