"""A deliberately tiny JSON path dialect for API source configurations
(app/services/api_source.py, validated in app/schemas/import_.py).

Syntax, over the decoded JSON document:
- keys: `data.result`
- quoted keys: `data["sabio-auth-token"]` (also `['x']`; `\\"`/`\\'`/`\\\\`
  escapes inside the quotes)
- indexes: `items[0]` (non-negative only)
- wildcards: `fragments[*].content` (also `fragments.*.content`); on an
  object a wildcard yields its values
- `$` or `""` for the root; a leading `$` before the first segment is
  optional (`$.data` == `data`)

A path evaluates to a flat list of values (wildcards flatten). There are no
filters, no recursion and no expressions -- a configuration can address
data, never compute anything. No third-party dependency.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

MAX_PATH_CHARS = 256

_KEY_STOP = frozenset('.[]"\' \t\r\n')
_WILDCARD = ('wildcard', None)

Segment = tuple[str, Any]


def _parse_bracket(path: str, pos: int) -> tuple[Segment, int]:
    """Parse one `[...]` segment starting at `path[pos] == '['`. Returns the
    segment and the position after the closing bracket."""
    pos += 1
    if pos >= len(path):
        raise ValueError('unterminated "[" in path')
    char = path[pos]
    if char == '*':
        if path[pos + 1:pos + 2] != ']':
            raise ValueError('expected "]" after "[*"')
        return _WILDCARD, pos + 2
    if char in ('"', "'"):
        quote = char
        pos += 1
        key_chars: list[str] = []
        while pos < len(path):
            char = path[pos]
            if char == '\\' and pos + 1 < len(path) and path[pos + 1] in (quote, '\\'):
                key_chars.append(path[pos + 1])
                pos += 2
                continue
            if char == quote:
                break
            key_chars.append(char)
            pos += 1
        else:
            raise ValueError('unterminated quoted key in path')
        if path[pos + 1:pos + 2] != ']':
            raise ValueError('expected "]" after a quoted key')
        return ('key', ''.join(key_chars)), pos + 2
    end = path.find(']', pos)
    if end == -1:
        raise ValueError('unterminated "[" in path')
    token = path[pos:end]
    if not token.isdigit():
        raise ValueError(f'invalid index {token!r} in path (only non-negative integers, "*" or a quoted key)')
    return ('index', int(token)), end + 1


@lru_cache(maxsize=1024)
def parse(path: str) -> tuple[Segment, ...]:
    """Parse `path` into segments; raises ValueError on invalid syntax."""
    if not isinstance(path, str):
        raise ValueError('path must be a string')
    if len(path) > MAX_PATH_CHARS:
        raise ValueError(f'path is longer than {MAX_PATH_CHARS} characters')
    if path in ('', '$'):
        return ()
    if path.startswith('$'):
        rest = path[1:]
        if not rest.startswith(('.', '[')):
            # '$foo' is an ordinary key, not the root marker.
            rest = path
        elif rest.startswith('.'):
            rest = rest[1:]
            if not rest:
                raise ValueError('path ends with "."')
    else:
        rest = path

    segments: list[Segment] = []
    pos = 0
    expect_segment = True
    while pos < len(rest):
        char = rest[pos]
        if char == '[':
            segment, pos = _parse_bracket(rest, pos)
            segments.append(segment)
            expect_segment = False
            continue
        if char == '.':
            if expect_segment:
                raise ValueError('empty segment in path')
            pos += 1
            expect_segment = True
            if pos >= len(rest):
                raise ValueError('path ends with "."')
            continue
        if not expect_segment:
            raise ValueError(f'unexpected {char!r} in path')
        start = pos
        while pos < len(rest) and rest[pos] not in _KEY_STOP:
            pos += 1
        token = rest[start:pos]
        if not token:
            raise ValueError(f'unexpected {char!r} in path')
        segments.append(_WILDCARD if token == '*' else ('key', token))
        expect_segment = False
    return tuple(segments)


def values(doc: Any, path: str) -> list:
    """Every value `path` addresses in `doc`, in document order; missing
    keys, out-of-range indexes and JSON nulls contribute nothing. A list
    value at the end of the path is returned as ONE value (see
    `flat_values`)."""
    current = [doc]
    for kind, arg in parse(path):
        following: list = []
        for value in current:
            if kind == 'key':
                if isinstance(value, dict) and arg in value:
                    following.append(value[arg])
            elif kind == 'index':
                if isinstance(value, list) and arg < len(value):
                    following.append(value[arg])
            elif isinstance(value, list):
                following.extend(value)
            elif isinstance(value, dict):
                following.extend(value.values())
        current = following
    return [value for value in current if value is not None]


def flat_values(doc: Any, path: str) -> list:
    """`values`, with list values expanded one level: `data.result` over
    `{"data": {"result": [a, b]}}` gives `[a, b]` -- what item lists, tags
    and multi-valued metadata want."""
    flattened: list = []
    for value in values(doc, path):
        if isinstance(value, list):
            flattened.extend(item for item in value if item is not None)
        else:
            flattened.append(value)
    return flattened


def first(doc: Any, path: str) -> Any | None:
    """The first value `path` addresses in `doc`, or None."""
    found = values(doc, path)
    return found[0] if found else None


def has_wildcard(path: str) -> bool:
    return any(segment == _WILDCARD for segment in parse(path))
