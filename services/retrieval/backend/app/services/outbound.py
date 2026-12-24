"""One outbound JSON POST bounded by a monotonic deadline -- the shared
transport of the request-path providers (app/services/embeddings.py,
app/services/reranker.py).

httpx timeouts apply per phase (connect, each read, ...), so a server that
drips its body slowly never trips them; the body is therefore streamed and
the deadline checked after every chunk. Each network wait is capped at the
budget left when the attempt starts, so one blocked read can overshoot the
deadline by at most that much -- a slow drip is cut off at its next chunk.

All calls share one client, so that its open connections are reused instead of
connecting (and, for an external provider, negotiating TLS) on every search. It
knows nothing about a provider: address and key come with each call, so a
changed configuration counts at once, and a connection is only reused for the
address it was opened to.
"""

import functools
import time
from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx

from app.core import telemetry

# Connecting is quick or broken; never spend more of the budget on it.
_CONNECT_TIMEOUT_SECONDS = 1.0
# How long an unused connection is kept. A provider may close it earlier (the
# self-hosted ones after 5 s), which is noticed before its next use.
_KEEPALIVE_SECONDS = 30.0


@functools.cache
def _client() -> httpx.Client:
    return httpx.Client(
        # No limit on parallel calls: the callers' worker threads are one.
        limits=httpx.Limits(max_keepalive_connections=20, keepalive_expiry=_KEEPALIVE_SECONDS),
        # Unlike a connection, a provider's cookies would outlive the call: none.
        cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
    )


def post_json_within(url: str, *, headers: dict, json: dict, deadline: float) -> httpx.Response:
    """POST `json` to `url` and read the complete response by `deadline`
    (a time.monotonic() value). Raises httpx.TimeoutException (an
    httpx.HTTPError, like every transport failure) once the deadline is
    reached."""
    events: set[str] = set()
    try:
        return _post(_client(), url, headers, json, deadline, {'trace': lambda event, _info: events.add(event)})
    except (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError):
        if events & {'connection.connect_tcp.started', 'http11.receive_response_headers.complete'}:
            raise
    # The provider closed a kept connection just as it was used again. That says
    # nothing about the provider, and the calls change nothing there: once more
    # on a connection of its own.
    with httpx.Client() as client:
        return _post(client, url, headers, json, deadline, {})


def _post(
    client: httpx.Client, url: str, headers: dict, json: dict, deadline: float, extensions: dict,
) -> httpx.Response:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise httpx.TimeoutException('deadline reached before the request was sent')
    timeout = httpx.Timeout(remaining, connect=min(remaining, _CONNECT_TIMEOUT_SECONDS))
    with (
        telemetry.provider_call('POST', url) as current,
        client.stream('POST', url, headers=headers, json=json, timeout=timeout, extensions=extensions) as response,
    ):
        telemetry.record_response(current, response.status_code)
        body = bytearray()
        for chunk in response.iter_raw():
            body.extend(chunk)
            if time.monotonic() > deadline:
                raise httpx.ReadTimeout('response body not complete by the deadline', request=response.request)
        # Raw bytes plus the original headers: the new Response decodes any
        # Content-Encoding exactly as the streamed one would have.
        return httpx.Response(
            response.status_code, headers=response.headers, content=bytes(body), request=response.request,
        )
