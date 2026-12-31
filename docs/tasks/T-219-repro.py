"""Recompute the short week from dated snapshots only, even after later updates."""
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
from statistics import mean
import sys

QR = Path(__file__).resolve().parents[2] / "quant-research"
sys.path.insert(0, str(QR))
from research import watch_history, weak_swing

DATA = QR / "data/research"
DAYS = ("2026-12-28", "2026-12-29", "2026-12-30")
PREV = "2026-12-24"


def snapshot(task, day):
    path = DATA / f"T-{task}/runs/{day}.json"
    raw = path.read_bytes()
    value = json.loads(raw)
    assert value["as_of"] == day
    if day == DAYS[-1]:
        print(task, len(raw), sha256(raw.replace(b"\r\n", b"\n")).hexdigest())
    return value


def stats(label, results):
    returns = [x["net_pct"] for x in results if x["status"] == "완료"]
    print(label, dict(Counter(x["status"] for x in results)),
          sum(x > 0 for x in returns), f"{mean(returns):+.4f}%" if returns else "—")


for day in DAYS:
    stock, etf, watch, swing = (snapshot(n, day) for n in (110, 150, 205, 207))
    assert etf["status"] == "OK" and watch["calendar"][-1] == day
    print(day, stock["fresh_count"], stock["market_breadth_pct"],
          stock["evaluation_meta"]["technical_pass_counts"],
          {k: len(v["candidates"]) for k, v in stock["strategies"].items()},
          etf["result"]["counts"]["weekly_actionable_candidates"],
          len(watch["bars"]), len(watch["watch"]), watch["signals"], swing["state"])

for signal_day, entry_day in zip((PREV, *DAYS[:-1]), DAYS):
    signal = snapshot(207, signal_day)["signals"][0]
    bars = [snapshot(205, d)["bars"][signal["code"]] for d in DAYS if d >= entry_day]
    state = weak_swing.evaluate(signal, bars)["status"]
    print(signal["name"], entry_day, signal["close"], bars[0], state)
    if state == "pending":
        print("평가등락(비용 전)", 100 * (bars[-1][3] / min(signal["close"], bars[0][0]) - 1))

rows = []
for lane in ("stock", "etf"):
    records = watch_history.load(DATA / "T-198", lane, DAYS[-1])
    assert set(DAYS) <= records.keys()
    rows.extend(watch_history.evaluate(records))
for group in watch_history.GROUPS:
    group_rows = [r for r in rows if r["group"] == group]
    shown = [r for r in group_rows if r["day"] in DAYS]
    print(group, len(shown), len({r["code"] for r in shown}))
    stats("주중 표시 후 1일", [r["outcomes"]["1"] for r in shown])
    for period in ("1", "5"):
        stats(f"주중 만기 {period}일", [r["outcomes"][period] for r in group_rows
                                  if r["outcomes"][period].get("exit_day") in DAYS])
