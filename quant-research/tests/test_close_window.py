from datetime import date, datetime

import pytest

from scripts.close_window import check_window
from scripts.fetch_daily_history import quarterly_universe_path


@pytest.mark.parametrize("stamp", [
    "2026-12-30T23:18:41Z", "2026-12-30T23:19:27Z", "2026-12-31T04:37:29Z",
    "2026-12-31T20:17:00+09:00", "2027-01-01T13:30:00+09:00", "2027-01-02T12:00:00+09:00",
])
def test_delayed_jobs_and_dispatch_use_last_closing_quarter(stamp):
    now = datetime.fromisoformat(stamp)
    day = date(2026, 12, 30)
    assert check_window(now, day) == day
    assert quarterly_universe_path(now)[0] == "2026Q4"
    for invalid in (date(2026, 12, 29), date(2026, 12, 31), date(2027, 1, 1)):
        with pytest.raises(ValueError):
            check_window(now, invalid)


def test_regular_day_boundaries_and_long_closure():
    def at(hour, minute):
        return datetime.fromisoformat(f"2027-01-05T{hour:02}:{minute:02}:00+09:00")
    assert check_window(at(7, 59)) == date(2027, 1, 4)
    for now in (at(8, 0), at(19, 59), datetime.fromisoformat("2027-01-03T10:00:00+09:00")):
        with pytest.raises(ValueError):
            check_window(now)
    assert check_window(at(20, 0)) == date(2027, 1, 5)
    assert quarterly_universe_path(at(20, 0))[0] == "2027Q1"
    with pytest.raises(ValueError):
        check_window(at(7, 59), date(2027, 1, 5))
