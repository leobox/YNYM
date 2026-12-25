"""One offline T-205 run on pinned T186 inputs, no parameter search."""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
import re
import sys

import pandas as pd

QR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(QR))
from research.memory_watch import features, outcome, metrics
from research.sector_v1.public_observer import is_eligible_kr_common_constituent

PINS = {'daily.pkl':'8be752a0c00361a28e8b9b4aac4b22310140ade53733f3f14c5f0e2079db2947',
        'manifest.json':'379cde809559afb8ead96bd3d7311949b7f4d6fcb87287abed74352fe611370c'}


def load(path):
    for file, digest in PINS.items():
        if sha256((path/file).read_bytes()).hexdigest() != digest:
            raise ValueError(file)
    for item in json.loads((path/'manifest.json').read_bytes()):
        if sha256((path/'raw'/item['file']).read_bytes()).hexdigest() != item['sha256']:
            raise ValueError(item['file'])
    data = pd.read_pickle(path/'daily.pkl')
    etfs = {x['itemcode'] for x in json.loads((path/'raw/etfs.json').read_text(
        encoding='euc-kr'))['result']['etfItemList']}
    stocks = {}
    for c, frame in data.items():
        if c in etfs or c.startswith('9') or c == '088980':
            continue
        xml = (path/'raw'/(c+'.xml')).read_bytes()[:210].decode('cp949')
        name = re.search(r'name="([^"]+)"', xml)[1]
        if is_eligible_kr_common_constituent(c, name, etfs):
            stocks[c] = frame
    if len(stocks) != 563:
        raise ValueError(len(stocks))
    return stocks, data['069500'].Close.loc[:'2026-12-11']


def replay(path, audit):
    stocks, market = load(path)
    weak = market < market.rolling(120).mean()
    counts, trades = defaultdict(Counter), defaultdict(list)
    keys = ['reg', 'support', 'rebreak', 'price']
    for code, df in stocks.items():
        full = features(df, market.index)
        for era, f in [('2021-25',full.loc['2021-01-04':'2025']),('2026',full.loc['2026':])]:
            for h, pct in [(20,30),(60,50),(120,100)]:
                future = f.Close.shift(-h).rolling(h).max()
                ok = future.notna() & f.peak.notna()
                big = ok & (future >= (1+pct/100)*f.Close)
                for key in keys:
                    matched = ok & f[key]
                    counts[era,key,h].update(total=int(ok.sum()), big=int(big.sum()),
                                             matched=int(matched.sum()), hit=int((big & matched).sum()))
            bars = [None if pd.isna(b[0]) else b for b in
                    f[['Open','High','Low','Close']].itertuples(index=False,name=None)]
            for i in (f.reg | f.price).to_numpy().nonzero()[0]:
                dt = f.index[i]
                signal = 'reg' if f.reg.iat[i] else 'support' if f.support.iat[i] else 'rebreak'
                row = dict(day=str(dt.date()), code=code, weak=bool(weak.at[dt]), signal=signal,
                           **outcome(bars[i][3], bars[i+1:]))
                trades[era,signal].append(row)
                if signal != 'reg':
                    trades[era,'price'].append(row)
    reverse, forward = {}, {}
    for (era,key,h), c in sorted(counts.items()):
        reverse[f'{era}/{key}/{h}'] = dict(c, base=c['big']/c['total'] if c['total'] else None,
            recall=c['hit']/c['big'] if c['big'] else None,
            miss=1-c['hit']/c['matched'] if c['matched'] else None)
    audit.mkdir(exist_ok=True, parents=True)
    for era in ['2021-25','2026']:
        for key in keys:
            rows = trades[era,key]
            pd.DataFrame(rows).to_csv(audit/f'{era}-{key}.csv',index=False)
            for scope in ['all','weak']:
                forward[f'{era}/{key}/{scope}'] = metrics([x for x in rows if scope=='all' or x['weak']])
    return dict(status='EXPLORATORY_NON_PIT_ONLY', pins=PINS, universe=len(stocks),
                reverse=reverse, forward=forward)


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('cache', type=Path)
    ap.add_argument('audit', type=Path)
    args = ap.parse_args()
    result = replay(args.cache,args.audit)
    (args.audit/'T-205-results.json').write_text(json.dumps(result, indent=2, allow_nan=False)+'\n')
