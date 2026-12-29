from collections.abc import Iterator

import httpx


def iter_stream_lines(response: httpx.Response) -> Iterator[str]:
    pending: list[str] = []
    for text in response.iter_text():
        first, *rest = text.split('\n')
        pending.append(first)
        for part in rest:
            yield ''.join(pending).removesuffix('\r')
            pending = [part]
    if last := ''.join(pending):
        yield last.removesuffix('\r')
