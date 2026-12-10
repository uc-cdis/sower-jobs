"""Tests for report months and their UTC bounds."""

from datetime import datetime, timedelta, timezone

import pytest

from metrics_report.month import ReportMonth


def _utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "now, expected",
    [
        (_utc(2026, 10, 14, 12), ReportMonth(2026, 9)),
        (_utc(2026, 1, 3), ReportMonth(2025, 12)),
        (_utc(2026, 3, 1), ReportMonth(2026, 2)),
        # 01:00 on Oct 1 at UTC+5 is still Sep 30 in UTC.
        (
            datetime(2026, 10, 1, 1, tzinfo=timezone(timedelta(hours=5))),
            ReportMonth(2026, 8),
        ),
    ],
)
def test_last_full_month_is_the_previous_utc_month(
    now: datetime, expected: ReportMonth
) -> None:
    """The default month is the last calendar month that ended, in UTC."""
    assert ReportMonth.last_full_month(now) == expected


@pytest.mark.parametrize(
    "value, start, stop",
    [
        ("2026-09", _utc(2026, 9, 1), _utc(2026, 10, 1)),
        ("2026-12", _utc(2026, 12, 1), _utc(2027, 1, 1)),
    ],
)
def test_month_runs_between_utc_midnights(
    value: str, start: datetime, stop: datetime
) -> None:
    """A `YYYY-MM` month keeps its label and runs from UTC midnight on the 1st."""
    month = ReportMonth.parse(value)
    assert (month.label, month.start, month.stop) == (value, start, stop)


@pytest.mark.parametrize(
    "value",
    ["2026-13", "2026-00", "2026-9", "26-09", "2026-09-01", "", "２０２６-09"],
)
def test_parse_rejects_invalid_months(value: str) -> None:
    """Anything other than a `YYYY-MM` month from 01 to 12 in ASCII digits is rejected."""
    with pytest.raises(ValueError):
        ReportMonth.parse(value)


@pytest.mark.parametrize(
    "now, ended", [(_utc(2026, 10, 1), True), (_utc(2026, 9, 30, 23, 59, 59), False)]
)
def test_has_ended_at_the_stop_bound(now: datetime, ended: bool) -> None:
    """A month has ended once `now` reaches its exclusive stop bound."""
    assert ReportMonth(2026, 9).has_ended(now) is ended
