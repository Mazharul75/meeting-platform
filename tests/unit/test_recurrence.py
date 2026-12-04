from datetime import UTC, datetime, timedelta

import pytest

from app.services.recurrence import occurrences


def _start(y, m, d, h=4):
    start = datetime(y, m, d, h, 0, tzinfo=UTC)
    return start, start + timedelta(hours=1)


def test_weekly_keeps_the_local_time_and_length():
    dates = occurrences(*_start(2026, 11, 2), "Asia/Dhaka", "weekly", 3)
    assert [s.date().isoformat() for s, _ in dates] == ["2026-11-02", "2026-11-09", "2026-11-16"]
    assert all(e - s == timedelta(hours=1) and s.hour == 4 for s, e in dates)


def test_biweekly_and_daily_spacing():
    assert [s.day for s, _ in occurrences(*_start(2026, 11, 2), "Asia/Dhaka", "biweekly", 3)] == [2, 16, 30]
    assert [s.day for s, _ in occurrences(*_start(2026, 11, 2), "Asia/Dhaka", "daily", 3)] == [2, 3, 4]


def test_weekdays_skip_the_bangladesh_weekend():
    # 2026-11-05 is a Thursday: the next working days are Sunday 8th and Monday 9th.
    dates = occurrences(*_start(2026, 11, 5), "Asia/Dhaka", "weekdays", 3)
    assert [s.strftime("%a %d") for s, _ in dates] == ["Thu 05", "Sun 08", "Mon 09"]


def test_monthly_on_the_31st_falls_on_the_last_day_of_short_months():
    dates = occurrences(*_start(2026, 1, 31), "Asia/Dhaka", "monthly", 3)
    assert [s.date().isoformat() for s, _ in dates] == ["2026-01-31", "2026-02-28", "2026-03-31"]


def test_local_time_survives_a_clock_change():
    # 10:00 in London stays 10:00 local after the clocks go back on 25 Oct 2026.
    start = datetime(2026, 10, 20, 9, 0, tzinfo=UTC)  # 10:00 BST
    dates = occurrences(start, start + timedelta(hours=1), "Europe/London", "weekly", 2)
    assert [s.hour for s, _ in dates] == [9, 10]  # UTC hour moves, local stays 10:00


def test_no_repeat_and_bad_repeat():
    start, end = _start(2026, 11, 2)
    assert occurrences(start, end, "Asia/Dhaka", "none", 9) == [(start, end)]
    with pytest.raises(ValueError):
        occurrences(start, end, "Asia/Dhaka", "yearly", 2)
