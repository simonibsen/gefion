"""Which trading date's daily bar is safe to ingest at a given moment.

US equities trade 23 hours a day from 2026-12-06: overnight 9pm-4am ET,
premarket 4-9:30am, regular 9:30am-4pm, after-hours 4-8pm. A daily bar is
only final once trading for that date has ended (8pm ET). Price ingest uses
ON CONFLICT DO NOTHING, so a bar stored before then would never be replaced
by the final one.
"""
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from gefion.ingest.universe import _expected_market_date

ET = ZoneInfo("America/New_York")


def _et(y: int, m: int, d: int, hh: int, mm: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=ET)


@pytest.mark.parametrize("now, expected", [
    # Nightly cron on sloth: 02:30 PT == 05:30 ET, during premarket.
    (_et(2026, 12, 7, 5, 30), date(2026, 12, 4)),    # Mon -> previous Fri
    (_et(2026, 12, 8, 5, 30), date(2026, 12, 7)),    # Tue -> Mon
    # Regular session: today's bar is still forming.
    (_et(2026, 12, 8, 12, 0), date(2026, 12, 7)),
    # After the 4pm close but inside after-hours: still forming.
    (_et(2026, 12, 8, 16, 30), date(2026, 12, 7)),
    (_et(2026, 12, 8, 19, 59), date(2026, 12, 7)),
    # Trading for the date has ended at 8pm ET.
    (_et(2026, 12, 8, 20, 0), date(2026, 12, 8)),
    (_et(2026, 12, 8, 22, 0), date(2026, 12, 8)),
    # Friday after the session ends, and the weekend.
    (_et(2026, 12, 11, 20, 30), date(2026, 12, 11)),
    (_et(2026, 12, 12, 21, 0), date(2026, 12, 11)),  # Saturday night
    (_et(2026, 12, 13, 22, 0), date(2026, 12, 11)),  # Sunday, overnight open
])
def test_expected_market_date_waits_for_session_end(now: datetime, expected: date) -> None:
    assert _expected_market_date(now=now) == expected


def test_now_in_another_zone_is_converted_to_eastern() -> None:
    """02:30 PT Monday is 05:30 ET Monday -> previous Friday."""
    now_pt = datetime(2026, 12, 7, 2, 30, tzinfo=ZoneInfo("America/Los_Angeles"))
    assert _expected_market_date(now=now_pt) == date(2026, 12, 4)


def test_naive_now_is_rejected() -> None:
    """A naive datetime has no zone, so the session it falls in is unknowable."""
    with pytest.raises(ValueError):
        _expected_market_date(now=datetime(2026, 12, 8, 21, 0))
