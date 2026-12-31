"""Shared clock gate for Actions and the closing journal, independent of quotes."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
# Confirmed KRX closures only. Display estimates are not authorization to collect.
# https://kind.krx.co.kr/external/2026/12/17/000119/20261216003059/99303.htm
HOLIDAYS = {date(2026, 12, 31), date(2027, 1, 1)}


def closed_day(day):
    return day.weekday() >= 5 or day in HOLIDAYS


def latest_session(now):
    """Last possible close, including delayed runs after a quarter boundary."""
    local = now.astimezone(KST)
    latest = local.date() if local.hour >= 20 else local.date() - timedelta(days=1)
    while closed_day(latest):
        latest -= timedelta(days=1)
    return latest


def check_window(now, as_of=None):
    local = now.astimezone(KST)
    day = local.date()
    if 8 <= local.hour < 20 and not closed_day(day):
        raise ValueError(f"{local:%F %R} KST 장중 수집 차단. 20시 이후 다시 실행하세요.")
    # Do not accept weekend/holiday bars or relax the three-day receipt limit.
    latest = latest_session(local)
    if (day - latest).days > 3:
        raise ValueError(f"{latest} 마감분은 3일 검증 범위 밖입니다.")
    if as_of is not None and (closed_day(as_of) or as_of > latest or
                              (closed_day(day) and as_of != latest)):
        raise ValueError(f"마감 기준일 불일치: {as_of} (최근 가능일 {latest})")
    return latest


if __name__ == "__main__":
    try:
        print(check_window(datetime.now(KST)))
    except ValueError as exc:
        raise SystemExit(str(exc))
