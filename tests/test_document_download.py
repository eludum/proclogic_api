"""download_document_from_url: which failures are retried. Needs no database."""

import asyncio

import httpx
import pytest

from app.util import pubproc


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch):
    monkeypatch.setattr(pubproc, "SEARCH_RETRY_BACKOFF_SECONDS", 0)


def download(*outcomes):
    """Run one download against scripted outcomes; return (content, name, requests made)."""
    calls = []

    def handler(request):
        outcome = outcomes[min(len(calls), len(outcomes) - 1)]
        calls.append(request)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await pubproc.download_document_from_url(client, "http://x/doc", "bestek.pdf")

    f = asyncio.run(go())
    return (f.read() if f else None, f.name if f else None, len(calls))


DNS = httpx.ConnectError("[Errno -3] Temporary failure in name resolution")


class Broken(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"half"
        raise httpx.ReadError("connection lost")


def test_first_try():
    assert download(httpx.Response(200, content=b"pdf")) == (b"pdf", "bestek.pdf", 1)


@pytest.mark.parametrize("failure", [DNS, httpx.ReadTimeout("slow")])
def test_transport_failure_is_retried(failure):
    assert download(failure, failure, httpx.Response(200, content=b"pdf")) == (b"pdf", "bestek.pdf", 3)


def test_gateway_error_is_retried():
    assert download(httpx.Response(503), httpx.Response(200, content=b"pdf"))[0] == b"pdf"


def test_partial_body_is_not_kept():
    broken = httpx.Response(200, stream=Broken())
    assert download(broken, httpx.Response(200, content=b"whole")) == (b"whole", "bestek.pdf", 2)


def test_gives_up_after_the_last_attempt():
    assert download(DNS) == (None, None, pubproc.SEARCH_ATTEMPTS)
    assert download(httpx.Response(502)) == (None, None, pubproc.SEARCH_ATTEMPTS)


def test_permanent_error_is_not_retried():
    assert download(httpx.Response(404)) == (None, None, 1)
