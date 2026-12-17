"""The tolerant parser behind documents.valid_from/valid_until."""

from datetime import date, datetime, timedelta, timezone

import pytest

from app.services.validity import validity_period

_UTC = timezone.utc
_END_OF_DAY = datetime(2026, 12, 31, 23, 59, 59, 999999, tzinfo=_UTC)


@pytest.mark.parametrize('value,start,until', [
    # Without a time: the whole UTC day on both sides.
    ('2026-12-31', datetime(2026, 12, 31, tzinfo=_UTC), _END_OF_DAY),
    (' 2026-12-31 ', datetime(2026, 12, 31, tzinfo=_UTC), _END_OF_DAY),
    (date(2026, 12, 31), datetime(2026, 12, 31, tzinfo=_UTC), _END_OF_DAY),
    ('2026-12-31Z', datetime(2026, 12, 31, tzinfo=_UTC), _END_OF_DAY),
    ('20261231Z', datetime(2026, 12, 31, tzinfo=_UTC), _END_OF_DAY),
    # xsd:date with an offset: the whole day there.
    ('2026-12-31+01:00', datetime(2026, 12, 30, 23, tzinfo=_UTC), _END_OF_DAY - timedelta(hours=1)),
    ('2026-12-31-05:00', datetime(2026, 12, 31, 5, tzinfo=_UTC), _END_OF_DAY + timedelta(hours=5)),
    # With a time: exactly that moment, UTC unless it names an offset.
    *((value, moment, moment) for value, moment in (
        ('2026-12-31T00:00:00Z', datetime(2026, 12, 31, tzinfo=_UTC)),
        ('2026-12-31T08:30:00', datetime(2026, 12, 31, 8, 30, tzinfo=_UTC)),
        ('2026-12-31T00:30:00.000+01:00', datetime(2026, 12, 30, 23, 30, tzinfo=_UTC)),
        (datetime(2026, 12, 31, 8, 30), datetime(2026, 12, 31, 8, 30, tzinfo=_UTC)),
        (datetime(2026, 12, 31, 8, tzinfo=timezone(timedelta(hours=2))), datetime(2026, 12, 31, 6, tzinfo=_UTC)),
    )),
    # "No end" and "since ever" stay storable and readable in every time zone.
    *((value, edge, edge) for value, edge in (
        ('9999-12-31', datetime(9999, 12, 30, tzinfo=_UTC)),
        ('9999-12-31T23:59:59-05:00', datetime(9999, 12, 30, tzinfo=_UTC)),
        ('0001-01-01T00:00:00+14:00', datetime(1, 1, 2, tzinfo=_UTC)),
    )),
    # Anything else counts as not set.
    *((value, None, None) for value in (
        None, '', '  ', 'bis auf Weiteres', '31.12.2026', '2026-13-01', '2026-02-30', '2026-02-30Z', 20261231, 1.5, True,
        ['2026-12-31'], {'date': '2026-12-31'},
    )),
])
def test_validity_values(value, start, until):
    assert validity_period({'valid_from': value, 'valid_until': value}) == (start, until)
    assert validity_period({'valid_to': value}) == (None, until)


def test_valid_until_wins_over_its_alias_unless_it_is_unusable():
    assert validity_period({}) == (None, None)
    assert validity_period({'valid_until': '2026-12-31', 'valid_to': '2027-12-31'})[1] == _END_OF_DAY
    assert validity_period({'valid_until': 'offen', 'valid_to': '2026-12-31'})[1] == _END_OF_DAY
