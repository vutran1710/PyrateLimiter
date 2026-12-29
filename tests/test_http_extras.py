"""The sync HTTP helpers refuse an async bucket instead of skipping the limit."""
import httpx
import httpx2
import pytest
import requests

from pyrate_limiter import BucketAsyncWrapper
from pyrate_limiter import InMemoryBucket
from pyrate_limiter import Limiter
from pyrate_limiter import Rate
from pyrate_limiter.extras import httpx2_limiter
from pyrate_limiter.extras import httpx_limiter
from pyrate_limiter.extras.requests_limiter import RateLimitedRequestsSession


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "module, client",
    [(httpx_limiter, httpx), (httpx2_limiter, httpx2)],
    ids=["httpx", "httpx2"],
)
async def test_sync_transport_rejects_async_bucket(monkeypatch, module, client):
    sent = []
    monkeypatch.setattr(client.HTTPTransport, "handle_request", lambda self, request, **kw: sent.append(request))
    limiter = Limiter(BucketAsyncWrapper(InMemoryBucket([Rate(2, 10_000)])))
    transport = module.RateLimiterTransport(limiter=limiter)
    try:
        with pytest.raises(RuntimeError, match="async bucket with sync transport"):
            transport.handle_request(client.Request("GET", "https://example.com"))
        assert sent == []
    finally:
        limiter.close()


@pytest.mark.asyncio
async def test_requests_session_rejects_async_bucket(monkeypatch):
    sent = []
    monkeypatch.setattr(requests.Session, "request", lambda self, method, url, *a, **kw: sent.append(url))
    limiter = Limiter(BucketAsyncWrapper(InMemoryBucket([Rate(2, 10_000)])))
    session = RateLimitedRequestsSession(limiter)
    try:
        with pytest.raises(RuntimeError, match="async bucket with sync session"):
            session.get("https://example.com")
        assert sent == []
    finally:
        limiter.close()


def test_sync_helpers_still_limit_with_a_sync_bucket(monkeypatch):
    sent = []
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, request, **kw: sent.append(request))
    monkeypatch.setattr(requests.Session, "request", lambda self, method, url, *a, **kw: sent.append(url))
    limiter = Limiter(InMemoryBucket([Rate(3, 10_000)]))
    try:
        httpx_limiter.RateLimiterTransport(limiter=limiter).handle_request(httpx.Request("GET", "https://example.com"))
        RateLimitedRequestsSession(limiter).get("https://example.com")
        assert len(sent) == 2
        assert limiter.try_acquire("pyrate", blocking=False) is True
        assert limiter.try_acquire("pyrate", blocking=False) is False
    finally:
        limiter.close()
