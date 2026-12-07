"""The only images a chat answer or a `Source.images` entry may carry: a
released document's own artifact (Weave-Ingest's
`/api/v1/portal/releases/{release_id}/artifacts/{filename}`), always as a
host-less path. Weave-Chat shows such an image
through its own same-origin proxy; any other image URL -- an external host,
a manipulated artifact URL, a reference-style image -- would make the
reader's browser call a foreign host with whatever the URL carries, so it
never leaves the runtime as an image.

`AnswerImageFilter` applies this to answer markdown, also across streamed
deltas: a `![alt](url)` with an artifact URL is kept (URL rewritten to the
host-less path); every other `![` loses its image marker (`!` becomes the
entity `&#33;`, which no markdown renderer reads as syntax), so it renders
as a plain link or text. Raw HTML in an answer is not touched here: Weave-
Chat never renders it, and any other client has to keep raw HTML disabled.
"""

import re
import uuid
from urllib.parse import quote, unquote, urlsplit

_ARTIFACT_PATH_RE = re.compile(r'/api/v1/portal/releases/([^/]+)/artifacts/([^/]+)\Z')
_UNSAFE_FILENAME_RE = re.compile(r'[/\\?#\x00-\x1f\x7f]')


def release_artifact_path(url: str) -> str | None:
    """The canonical host-less path of a release-artifact image URL, or
    `None` for every other URL. Host, query and fragment are dropped; the
    release id must be a UUID and the filename one plain path segment."""
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    if parts.scheme not in ('', 'http', 'https'):
        return None
    match = _ARTIFACT_PATH_RE.search(parts.path)
    if match is None:
        return None
    try:
        release_id = uuid.UUID(unquote(match.group(1)))
    except ValueError:
        return None
    filename = unquote(match.group(2))
    if filename in ('', '.', '..') or _UNSAFE_FILENAME_RE.search(filename):
        return None
    return f'/api/v1/portal/releases/{release_id}/artifacts/{quote(filename, safe="")}'


# Alt text may not contain anything a markdown parser binds more tightly than
# the image brackets (escapes, code spans, HTML) or another bracket: then the
# first `]` after `![` is exactly the one the renderer closes the image with.
_ALT_STOP = frozenset('[]\\`<\n\r')
_URL_STOP = frozenset(' \t\n\r()<>')
_MAX_ALT = 1000
_MAX_URL = 2048
_NOT_AN_IMAGE = '&#33;'


class AnswerImageFilter:
    """Streaming filter for answer markdown: `feed` each delta in order, then
    `flush` once at the end. The concatenated output is the filtered answer;
    a possible image that is still incomplete is held back until it can be
    decided (at most `_MAX_ALT + _MAX_URL` characters)."""

    def __init__(self) -> None:
        self._pending = ''

    def feed(self, text: str) -> str:
        out, self._pending = _scan(self._pending + text, final=False)
        return out

    def flush(self) -> str:
        out, self._pending = _scan(self._pending, final=True)
        return out


def filter_answer_images(text: str) -> str:
    """`AnswerImageFilter` for a complete answer."""
    image_filter = AnswerImageFilter()
    return image_filter.feed(text) + image_filter.flush()


def _scan(data: str, *, final: bool) -> tuple[str, str]:
    out: list[str] = []
    pos = 0
    while True:
        bang = data.find('!', pos)
        if bang < 0:
            out.append(data[pos:])
            return ''.join(out), ''
        out.append(data[pos:bang])
        verdict, end, image = _image_at(data, bang, final=final)
        if verdict == 'incomplete' and not final:
            return ''.join(out), data[bang:]
        if verdict == 'keep':
            out.append(image)
            pos = end
        elif verdict == 'text':
            out.append('!')
            pos = bang + 1
        else:  # 'drop', or still incomplete at the end of the answer
            out.append(_NOT_AN_IMAGE)
            pos = bang + 1


def _image_at(data: str, bang: int, *, final: bool) -> tuple[str, int, str]:
    """Decide the `!` at `data[bang]`: 'text' (not followed by `[`), 'keep'
    (a simple inline image with an artifact URL; returns its end and the
    rewritten image), 'drop' (anything else after `![`) or 'incomplete'."""
    size = len(data)
    if bang + 1 >= size:
        return ('text' if final else 'incomplete'), 0, ''
    if data[bang + 1] != '[':
        return 'text', 0, ''
    index = bang + 2
    while index < size and data[index] != ']':
        if data[index] in _ALT_STOP or index - bang - 2 >= _MAX_ALT:
            return 'drop', 0, ''
        index += 1
    if index >= size:
        return 'incomplete', 0, ''
    alt = data[bang + 2:index]
    index += 1
    if index >= size:
        return 'incomplete', 0, ''
    if data[index] != '(':
        return 'drop', 0, ''
    url_start = index + 1
    index = url_start
    while index < size and data[index] != ')':
        if data[index] in _URL_STOP or index - url_start >= _MAX_URL:
            return 'drop', 0, ''
        index += 1
    if index >= size:
        return 'incomplete', 0, ''
    path = release_artifact_path(data[url_start:index])
    if path is None:
        return 'drop', 0, ''
    return 'keep', index + 1, f'![{alt}]({path})'
