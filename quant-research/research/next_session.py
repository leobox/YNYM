"""Read-only supplemental watch, independent of sector membership."""
import pandas as pd


def indicators(frame):
    c = frame.Close
    prev = c.shift()
    tr = pd.concat([frame.High-frame.Low, (frame.High-prev).abs(),
                    (frame.Low-prev).abs()], axis=1).max(axis=1)
    return frame.assign(ma20=c.rolling(20).mean(), ma60=c.rolling(60).mean(),
                        ma120=c.rolling(120).mean(), atr=tr.rolling(20).mean(),
                        ret20=c/c.shift(20)-1, ret60=c/c.shift(60)-1)


def trend_mask(frame, *, original=False):
    base = ((frame.Volume > 0) & (frame.Close > frame.ma60) &
            (frame.ma20 > frame.ma20.shift(5)) & (frame.Close > frame.ma20) &
            (frame.Close <= frame.ma20+2*frame.atr) & (frame.ret20 > 0) &
            ((frame.Volume*frame.Close).rolling(20).median() >= 500_000_000) &
            frame.Close.shift(124).notna())
    if original:
        return base
    c = frame.Close
    return (base & (c <= 1.18*frame.ma60) & (c.shift(4) <= 1.25*c.shift(59)) &
            (c <= 1.14*c.shift(5)) & (c <= 1.065*c.shift()))


def trend_watch(universe, names, as_of):
    rows = []
    for code, frame in universe.items():
        if as_of not in frame.index:
            continue
        hist = indicators(frame.loc[:as_of])
        if trend_mask(hist).iloc[-1]:
            bar = hist.iloc[-1]
            rows.append(dict(code=code, name=names[code], close=float(bar.Close),
                             ret20=float(bar.ret20), ma20=float(bar.ma20)))
    return sorted(rows, key=lambda r: (-r["ret20"], r["code"]))
