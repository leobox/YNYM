"""T-205 frozen, close-only observations. Age is in market sessions."""
import numpy as np
import pandas as pd


def features(frame, calendar):
    x = frame.reindex(calendar)
    valid = ((x.Volume > 0) & (x.Low > 0) & (x.High >= x.Low)
             & x.Open.between(x.Low, x.High) & x.Close.between(x.Low, x.High))
    v = x.loc[valid]
    amount = v.Close * v.Volume
    base = amount.shift().rolling(20).median()
    ratio = amount / base
    spike = (amount >= 5e9) & (ratio >= 5)
    peak = v.High.shift().rolling(252).max()
    reg = spike & (v.Close >= .90 * peak)
    f = v.assign(base=base, ratio=ratio, peak=peak, spike=spike, reg=reg,
                 ret=v.Close.pct_change(fill_method=None),
                 body=(v.Close-v.Open)/v.Close.shift()).reindex(calendar)
    f[['reg','spike']] = f[['reg','spike']].eq(True)
    return stages(f)


def stages(f):
    idx = pd.Series(np.arange(len(f)), index=f.index)
    f['age'] = idx - idx.where(f.reg).ffill()
    f['active'] = f.age < 60
    f['possible'] = f.active & (f.age > 0) & (f.ratio < 10)
    support = ((f.age == 3) & (f.body.shift(3) >= .03)
               & (f.Low.rolling(3).min() >= (f.Open+f.Close).shift(3)/2)
               & ((f.High-f.Low) < (f.High-f.Low).shift(3)))
    def width(n):
        return f.High.shift().rolling(n).max() - f.Low.shift().rolling(n).min()
    rebreak = ((f.age >= 10) & (width(5) <= width(20)/2)
               & ((f.Close*f.Volume).shift().rolling(5).median() >= f.base.where(f.reg).ffill())
               & (f.Close > f.High.shift().rolling(10).max())
               & f.ret.between(.03-1e-12, .09+1e-12) & f.ratio.between(2, 6))
    f['support'] = f.possible & support
    f['rebreak'] = f.possible & rebreak
    f['price'] = f.support | f.rebreak
    return f


def outcome(previous, bars, event=False):
    """One next-session attempt, no substitutions. None means missing, short list means pending."""
    if not bars:
        return dict(status='pending')
    if bars[0] is None:
        return dict(status='missing')
    op, high, low, close = bars[0]
    if low == high and op >= previous * 1.29:
        return dict(status='limit_up')
    if (op > previous * 1.08 if event else low > previous):
        return dict(status='unfilled')
    entry = op if event else min(previous, op)
    if len(bars) < 5:
        return dict(status='pending')
    last = previous
    for i, bar in enumerate(bars):
        if bar is None:
            return dict(status='missing')
        op, high, low, close = bar
        if i >= 4 and not (high == low and close <= last * .71):
            exit_price = close if i == 4 else op
            def net(k):
                return exit_price*(1-.00245*k)/(entry*(1+.00065*k))-1
            return dict(status='completed', entry=entry, exit=exit_price, sessions=i+1,
                        net=net(1), double=net(2))
        last = close
    return dict(status='carry')


def metrics(rows):
    completed = [x for x in rows if x['status'] == 'completed']
    pnl = pd.Series([x['net'] for x in completed], dtype=float)
    loss = -pnl[pnl < 0].sum()
    n = len(pnl)
    result = dict(signals=len(rows), statuses=pd.Series([x['status'] for x in rows],
                  dtype=str).value_counts().to_dict(), n=n, days=len({x['day'] for x in completed}),
                  wins=int((pnl > 0).sum()), failures=int((pnl <= 0).sum()), passed=False)
    if not n:
        return result
    codes = pd.Series([x['code'] for x in completed])
    other = pnl[codes != pnl.groupby(codes).sum().idxmax()]
    result.update(win=result['wins']/n, mean=float(pnl.mean()), worst=float(pnl.min()),
                  pf=float(pnl[pnl > 0].sum()/loss) if loss else None,
                  double=float(np.mean([x['double'] for x in completed])),
                  ex_best=float(other.mean()) if len(other) else None)
    result['passed'] = bool(n >= 100 and result['days'] >= 60 and result['win'] >= .65
                            and (result['pf'] or 0) >= 1.35 and result['mean'] > .0025
                            and result['double'] > 0 and len(other) and other.mean() > 0)
    return result
