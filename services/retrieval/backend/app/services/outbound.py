"""One outbound JSON POST bounded by a monotonic deadline -- the shared
transport of the request-path providers (app/services/embeddings.py,
app/services/reranker.py).

httpx timeouts apply per phase (connect, each read, ...), so a server that
drips its body slowly never trips them; the body is therefore streamed and
the deadline checked after every chunk. Each network wait is capped at the
budget left when the attempt starts, so one blocked read can overshoot the
deadline by at most that much -- a slow drip is cut off at its next chunk.
"""

import time

import httpx

# Connecting is quick or broken; never spend more of the budget on it.
_CONNECT_TIMEOUT_SECONDS = 1.0


def post_json_within(url: str, *, headers: dict, json: dict, deadline: float) -> httpx.Response:
    """POST `json` to `url` and read the complete response by `deadline`
    (a time.monotonic() value). Raises httpx.TimeoutException (an
    httpx.HTTPError, like every transport failure) once the deadline is
    reached."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise httpx.TimeoutException('deadline reached before the request was sent')
    timeout = httpx.Timeout(remaining, connect=min(remaining, _CONNECT_TIMEOUT_SECONDS))
    with httpx.stream('POST', url, headers=headers, json=json, timeout=timeout) as response:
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
