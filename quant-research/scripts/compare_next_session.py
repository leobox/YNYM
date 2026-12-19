"""Exploratory T-196 diagnostic. Local trusted, hash-checked research cache only."""
import hashlib
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

QR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(QR))
from research.early_inception_engine import (compute_early_inception_rankings,
                                              compute_early_contraction_rankings)
from research.next_session import indicators, trend_mask
from research.sector_v1.public_observer import build_frozen_public_sector_mapping
from scripts.run_early_inception_forward import load_data

PARK = '153130'
START, END = '2024-04-01', '2026-12-11'


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def prepare(cache, data):
    source = cache / 'T186/daily.pkl'
    if sha(source) != '8be752a0c00361a28e8b9b4aac4b22310140ade53733f3f14c5f0e2079db2947':
        raise ValueError('Unexpected source')
    raw = pd.read_pickle(source)
    listing = cache / 'T186/raw/etfs.json'
    etfs = {r['itemcode'] for r in json.loads(listing.read_text(encoding='euc-kr'))['result']['etfItemList']}
    q = QR/'data/vcp_snapshots/universe_quarterly_2026Q4.csv'
    universe = set(pd.read_csv(q, dtype=str).code)
    assert not universe & etfs and len(universe) == 150
    frames, hashes, rejected = load_data(data)
    stocks = sorted(universe.intersection(frames))
    mapping = build_frozen_public_sector_mapping()
    regions = {v.code: mapping.benchmarks[k[0]].code for k, v in mapping.representatives.items()}
    bond = cache / 'T189_cache/153130.csv'
    all_frames = {k: raw[k] for k in set(regions) | set(regions.values())}
    all_frames[PARK] = pd.read_csv(bond, parse_dates=['Date'], index_col='Date')
    all_frames.update({k: frames[k] for k in stocks})
    f = {k: indicators(df.sort_index().loc[:END]) for k, df in all_frames.items()}
    days = f['069500'].loc[START:END].index
    assert days.is_unique and str(days[-1].date()) == END
    return f, days, stocks, regions, dict(inputs={p.name: sha(p) for p in [source, listing, q, bond]},
        daily=hashes, stock_count=len(stocks), invalid=rejected)


def ranks(f, days, stocks, regions):
    # Necessary conditions only. Delegate final stock eligibility and rankings to production.
    near, trend, original = {}, {}, {}
    for code in stocks:
        x = f[code]
        h = x.High.shift().rolling(20).max()
        near[code] = ((x.Close >= .97*h) & (x.Close >= x.ma20) &
                      (x.Close <= 1.18*x.ma60) & (x.Volume > 0))
        trend[code] = x.ret20.where(trend_mask(x))
        original[code] = x.ret20.where(trend_mask(x, original=True))
    near = pd.DataFrame(near).reindex(days).eq(True)
    trend = pd.DataFrame(trend).reindex(days)
    original = pd.DataFrame(original).reindex(days)
    tables = {k: [] for k in ['breakout', 'contraction', 'trend_v1', 'trend_v2', 'rs', 'simple']}
    rs, simple = {}, {}
    for code, index in regions.items():
        x, b = f[code], f[index]
        r = (1+x.ret20.reindex(b.index))/(1+b.ret20)-1
        ok = (b.Close >= b.ma120) & (x.Close > x.ma60) & (x.Volume > 0) & x.ma120.notna()
        rs[code] = r.where(ok & (r > 0) & (r > r.shift(5)))
        simple[code] = x.ret60.where(ok)
    for key, values in [('rs', rs), ('simple', simple)]:
        for _, row in pd.DataFrame(values).reindex(days).iterrows():
            tables[key].append(sorted(row.dropna().index, key=lambda c: (-row[c], c)))
    b = f['069500']
    for t in days:
        on = b.at[t,'Close'] >= b.at[t,'ma120']
        sub = {k:f[k] for k in near.columns[near.loc[t]]} if on else {}
        for key, fn in [('breakout', compute_early_inception_rankings),
                        ('contraction', compute_early_contraction_rankings)]:
            ranked = fn(sub, t)
            tables[key].append([] if ranked.empty else ranked.code.tolist())
        for key, prices in [('trend_v1',original), ('trend_v2',trend)]:
            row = prices.loc[t].dropna()
            tables[key].append(sorted(row.index, key=lambda c: (-row[c], c)) if on else [])
    return tables


def simulate(f, days, signals, stock=False, weekly=False, park=False, cost=1, lag=1):
    slots = 3 if stock else 2
    fee, tax = cost*.00065, cost*.0018 if stock else 0.
    cash = initial = 30_000_000.
    held, queue, nav, pnl = {}, {}, [initial], []
    last = {}
    units = missed = turns = no_signal = streak = maximum = 0
    parking_basis = realized_park = 0.
    def quote(code):
        return f[code].get(t)

    def trim(n, px):
        nonlocal cash, units, parking_basis, realized_park, turns
        basis = parking_basis*n/units
        cash += n*px*(1-fee)
        realized_park += n*px*(1-fee)-basis
        units -= n
        parking_basis -= basis
        turns += 1

    for i,t in enumerate(days):
        bond = quote(PARK) if park else None
        exits, orders = queue.pop(i, ([], []))
        exited = set()
        for c in exits:
            bar = quote(c)
            if not bar or not bar.Volume > 0:
                continue
            n, basis, _ = held.pop(c)
            received = n*bar.Open*(1-fee-tax)
            cash += received
            pnl.append(received-basis)
            exited.add(c)
        for c,n,atr in orders:
            bar = quote(c)
            if not bar or not bar.Volume > 0 or c in held or len(held) >= slots:
                missed += 1
                continue
            needed = n*bar.Open*(1+fee)
            if needed > cash and units and bond.Volume > 0:
                release = int(np.ceil((needed-cash)/(bond.Open*(1-fee))))
                if release <= units:
                    trim(release, bond.Open)
            if needed > cash:
                missed += 1
                continue
            cash -= needed
            held[c] = n, needed, bar.Open-2*atr
        if park and lag <= i < len(days)-1 and bond.Volume > 0 and not orders:
            n = int(cash/(bond.Open*(1+fee)))
            if n:
                units += n
                basis = n*bond.Open*(1+fee)
                parking_basis += basis
                cash -= basis
                turns += 1
        exits = []
        for c, (n, basis, stop) in held.items():
            bar = quote(c)
            if bar:
                last[c] = bar.Close
                if bar.Close < stop or bar.weak:
                    exits.append(c)
        if i == len(days)-1:
            if units:
                assert bond.Volume > 0
                trim(units, bond.Close)
            for c,(n,basis,_) in held.items():
                assert quote(c) and quote(c).Volume > 0
                received = n*last[c]*(1-fee-tax)
                pnl.append(received-basis)
                cash += received
            held.clear()
        equity = cash + sum(n*last[c] for c,(n,_,_) in held.items()) + (units*bond.Close if units else 0)
        profit = sum(pnl)+realized_park+sum(n*last[c]-basis for c,(n,basis,_) in held.items())
        profit += (units*bond.Close if units else 0)-parking_basis
        assert np.isfinite(equity) and cash >= 0 and abs(initial+profit-equity) < .01
        nav.append(equity)
        busy = {code for xs, os in queue.values() for code in xs}
        pending = {c for xs, os in queue.values() for c,_,_ in os}
        # Friday-only weekly policy, no holiday hindsight. Do not anticipate sale proceeds.
        candidates = signals[i] if not weekly or t.weekday() == 4 else []
        streak = 0 if candidates else streak+1
        no_signal += int(not candidates)
        maximum = max(streak, maximum)
        todo = []
        for c in candidates:
            if len(todo)+len(held)+len(pending) >= slots:
                break
            if c in held or c in pending or c in exited:
                continue
            bar = quote(c)
            if bar and bar.atr > 0:
                n = int(min(equity/slots/bar.Close, equity*.01/(2*bar.atr)))
                if n:
                    todo.append((c,n,bar.atr))
        queue[i+lag] = ([c for c in exits if c not in busy], todo)
    assert not held and not units and abs(cash-initial-sum(pnl)-realized_park)<.01
    curve = np.array(nav)
    return dict(trades=len(pnl), skipped=missed, parking_fills=turns,
                no_signal=no_signal, longest_gap=maximum,
                net_pct=round(100*(cash/initial-1),2),
                mdd_pct=round(100*(curve/np.maximum.accumulate(curve)-1).min(),2))


def bars(frames):
    out = {}
    for k,x in frames.items():
        weak = x.Close < x.ma20
        out[k] = {r.Index:r for r in x.assign(weak=weak & weak.shift(1)).itertuples()}
    return out


def main():
    f, days, stocks, regions, meta = prepare(Path(sys.argv[1]), QR/'data/daily_3y')
    tables = ranks(f, days, stocks, regions)
    data = bars(f)
    results = {}
    for key, table in tables.items():
        stock = key not in ('rs','simple')
        for weekly in ([False] if stock else [True,False]):
            for park in ([False] if stock else [False,True]):
                tag = f"{key}_{'fri' if weekly else 'daily'}_{'bond' if park else 'cash'}"
                results[tag] = {case: simulate(data,days,table,stock,weekly,park,cost,lag)
                                for case,cost,lag in [('base',1,1),('cost2',2,1),('delay',1,2)]}
    report = dict(status='EXPLORATORY_NON_PIT_ONLY', start=START,end=END,sessions=len(days),
                  script=sha(Path(__file__)), meta=meta, results=results)
    Path(sys.argv[2]).write_text(json.dumps(report,indent=2)+'\n',encoding='utf8')


if __name__ == '__main__':
    main()
