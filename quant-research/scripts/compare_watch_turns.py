"""T-198 diagnostic only. Replay T-197 raw cache, never publish as forward results."""
import json
from pathlib import Path
from hashlib import sha256
from datetime import datetime
from statistics import mean, median
import sys
import pandas as pd

QR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(QR))
from research.early_inception_engine import compute_early_contraction_rankings
from research.etf_observer import parse_daily
from research.watch_history import KST, HORIZONS, turn_mask, indicators, maturity


def main(cache, dest):
    manifest = json.loads((cache/'manifest.json').read_bytes())
    def load(code):
        key = f'ohlcv/{code}.xml'
        data = (cache/key).read_bytes()
        if sha256(data).hexdigest() != manifest['hashes'][key]:
            raise ValueError(key)
        return parse_daily(data,code,datetime.fromisoformat(manifest['finished_kst']))[0]
    fixed = QR/'data/research/T-110/runs/2026-12-23.json'
    codes = json.loads(fixed.read_bytes())['evaluation_meta']['fresh_codes']
    frames = {code:load(code) for code in codes}
    calendar = load('069500').loc['2026-11-06':'2026-12-24'].index
    dates = calendar.strftime('%Y-%m-%d').tolist()
    mask, amounts, near, records = {}, {}, {}, {}
    for code, df in frames.items():
        mask[code] = turn_mask(indicators(df))
        amounts[code] = (df.Volume*df.Close).rolling(20).median()
        high = df.High.shift().rolling(20).max()
        near[code] = (df.Close >= .97*high) & (df.Close < high)
    for day in dates:
        records[day] = {'bars': {code: df.loc[day,['Open','Close','Volume']].tolist()
                        for code, df in frames.items() if pd.Timestamp(day) in df.index}}
    rows = []
    for i,t in enumerate(calendar[:-1]):
        sub = {c:frames[c].loc[:t] for c in codes if near[c].get(t,False)}
        contraction = compute_early_contraction_rankings(sub,t)
        turning = sorted((c for c in codes if mask[c].get(t,False)),
                         key=lambda c:(-amounts[c].at[t], c))
        for kind, picks in [('수축', [] if contraction.empty else list(contraction.code)), ('초기 전환',turning)]:
            for code in picks[:3]:
                outcomes = {str(h): maturity(dates[i],dates[i]+'T16:00:00+09:00',
                            code,dates[i+1:],records,h,False) for h in HORIZONS}
                rows.append(dict(day=dates[i],code=code,kind=kind,outcomes=outcomes))
    for kind in ('수축','초기 전환'):
        subset = [x for x in rows if x['kind']==kind]
        print(kind,len(subset),len({r['day'] for r in subset}),len({r['code'] for r in subset}))
        for h in HORIZONS:
            values = [r['outcomes'][str(h)]['net_pct'] for r in subset
                      if r['outcomes'][str(h)]['status']=='완료']
            print(h,len(values),round(mean(values),3) if values else None,
                  round(median(values),3) if values else None)
    data = dict(status='EXPLORATORY_NON_PIT_ONLY', sessions=dates, universe=sha256(fixed.read_bytes()).hexdigest(),
                manifest=sha256((cache/'manifest.json').read_bytes()).hexdigest(),rows=rows)
    Path(dest).write_text(json.dumps(data, ensure_ascii=False,indent=2)+'\n',encoding='utf8')


if __name__=='__main__':
    main(Path(sys.argv[1]),sys.argv[2])
