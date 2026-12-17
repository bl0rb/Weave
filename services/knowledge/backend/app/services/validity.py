"""Validity period of a document (`documents.valid_from`/`valid_until`), read
from its frontmatter. API sources and the Markdown editor fill these keys
freely, so nothing here ever raises: a value that is not an ISO date or
date-time counts as "not set".
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, time, timezone

logger = logging.getLogger(__name__)

# '9999-12-31' is a common "no end". Kept away from the edge of datetime:
# read back in a session time zone ahead of UTC it would be in year 10000,
# which psycopg cannot load.
_MIN = datetime(1, 1, 2, tzinfo=timezone.utc)
_MAX = datetime(9999, 12, 30, tzinfo=timezone.utc)
# xsd:date may name a zone without a time. datetime.fromisoformat would take
# the zone for a time of day ('2026-12-31+01:00' is 01:00 to it).
_ZONED_DATE = re.compile(r'(\d{4}-?\d{2}-?\d{2})(Z|[+-]\d{2}:?\d{2})')


def _parse(value, *, day_edge: time) -> datetime | None:
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if zoned := _ZONED_DATE.fullmatch(text):
            text = f'{zoned[1]}T{day_edge.isoformat()}{zoned[2]}'
        try:
            value = date.fromisoformat(text)
        except ValueError:
            try:
                value = datetime.fromisoformat(text.replace('Z', '+00:00'))
            except ValueError:
                logger.info('ignoring invalid validity date %r', text[:40])
                return None
    if not isinstance(value, date):
        return None
    if not isinstance(value, datetime):
        value = datetime.combine(value, day_edge)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return min(max(value, _MIN), _MAX).astimezone(timezone.utc)


def validity_period(frontmatter: dict) -> tuple[datetime | None, datetime | None]:
    """(valid_from, valid_until), both inclusive, None = no limit. A date
    without a time means the whole day, in UTC unless it names a zone. `valid_to` is an alias of
    `valid_until` (the key of the Sabio preset)."""
    start = _parse(frontmatter.get('valid_from'), day_edge=time.min)
    until = (
        _parse(frontmatter.get('valid_until'), day_edge=time.max)
        or _parse(frontmatter.get('valid_to'), day_edge=time.max)
    )
    return start, until
