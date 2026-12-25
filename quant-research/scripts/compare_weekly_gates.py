"""Offline T-207. Reuse the T-196 ledger, varying only the ETF entry gate."""
import json
from pathlib import Path
import sys

import pandas as pd

QR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(QR))
from scripts.compare_next_session import (bars, build_frozen_public_sector_mapping,
                                          indicators, sha, simulate)
from scripts.replay_memory_watch import PINS


def rankings(f, regions, days, mode):
    values, exceptions = {}, {}
    for code, index in regions.items():
        fund, market = f[code], f[index]
        rs = (1+fund.ret20.reindex(market.index))/(1+market.ret20)-1
        ok = ((fund.Close > fund.ma60) & (fund.Volume > 0) & fund.ma120.notna()
              & market.ma120.notna() & (rs > 0) & (rs > rs.shift(5)))
        if mode == 'region':
            ok &= market.Close >= market.ma120
        elif mode == 'own':
            ok &= fund.Close >= fund.ma120
        elif mode != 'none':
            raise ValueError(mode)
        values[code] = rs.where(ok)
        exceptions[code] = ok & (market.Close < market.ma120)
    fridays = days[days.weekday == 4]
    scores = pd.DataFrame(values).reindex(days)
    table = [sorted(row.dropna().index, key=lambda c: (-row[c], c))
             for _,row in scores.iterrows()]
    return table, dict(fridays=len(fridays), any_pick=int(scores.loc[fridays].notna().any(axis=1).sum()),
                       weak_pick=int(pd.DataFrame(exceptions).reindex(fridays).eq(True).any(axis=1).sum()))


def run(source):
    if sha(source) != PINS['daily.pkl']:
        raise ValueError('input hash')
    raw = pd.read_pickle(source)
    mapping = build_frozen_public_sector_mapping()
    regions = {x.code:mapping.benchmarks[k[0]].code for k,x in mapping.representatives.items()}
    frames = {k:indicators(raw[k].sort_index().loc[:'2026-12-11'])
              for k in set(regions) | set(regions.values())}
    data = bars(frames)
    report = dict(status='EXPLORATORY_NON_PIT_ONLY', source=sha(source), mapping=regions)
    for start,end in [('2021-01-04','2025-12-31'),('2026-01-01','2026-12-11')]:
        days = frames['069500'].loc[start:end].index
        for mode in ['region','own','none']:
            table, counts = rankings(frames,regions,days,mode)
            report[start+'/'+mode] = dict(counts, **{
                case:simulate(data,days,table,weekly=True,cost=cost,lag=lag)
                for case,cost,lag in [('base',1,1),('double',2,1),('delay',1,2)]})
    return report


if __name__ == '__main__':
    result = run(Path(sys.argv[1]))
    Path(sys.argv[2]).write_text(json.dumps(result,indent=2,allow_nan=False)+'\n',encoding='utf8')
