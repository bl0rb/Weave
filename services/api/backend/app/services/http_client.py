"""One open httpx client per internal service, instead of one per call: building
a client costs several milliseconds, and calls in a row can share a connection.

Safe to use from several threads. A client is found by everything it was built
from, so changed settings mean another client, and a connection that failed or
whose answer was not read to the end is never used again."""

import contextlib
import functools
from collections.abc import Iterator
from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx

from app.core import telemetry
from app.core.config import settings

# Below the 5 s after which uvicorn (Weave-Retrieval, Weave-Ingest) closes an
# idle connection: a request sent on one the server is just closing would fail.
_KEEPALIVE_SECONDS = 3.0


@functools.lru_cache(maxsize=8)
def _build(base_url: str, token: str | None, connect_timeout: float, read_timeout: float) -> httpx.Client:
    return telemetry.instrument_httpx(httpx.Client(
        base_url=base_url,
        headers={'Authorization': f'Bearer {token}'} if token is not None else None,
        timeout=httpx.Timeout(connect=connect_timeout, read=read_timeout, write=read_timeout, pool=read_timeout),
        # No connection limit of its own: the server's worker threads are one.
        limits=httpx.Limits(keepalive_expiry=_KEEPALIVE_SECONDS),
        # Never carry a cookie from one caller's request into another's.
        cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
    ))


@contextlib.contextmanager
def shared_client(
    base_url: str = '', token: str | None = None, *,
    connect_timeout: float | None = None, read_timeout: float | None = None,
) -> Iterator[httpx.Client]:
    """The client for these values, left open on exit."""
    yield _build(
        base_url, token,
        settings.http_connect_timeout_seconds if connect_timeout is None else connect_timeout,
        settings.http_read_timeout_seconds if read_timeout is None else read_timeout,
    )
