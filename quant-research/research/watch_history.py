"""Daily watch history. No selection feedback from future results."""
from datetime import datetime, time
from hashlib import sha256
import json
from pathlib import Path
from math import isfinite
from statistics import mean
from zoneinfo import ZoneInfo

from research.next_session import indicators

KST = ZoneInfo('Asia/Seoul')
HORIZONS = (1, 5, 10, 20)
GROUPS = ('일반', 'ETF', '수축', '초기 전환')


def turn_mask(bars):
    """Input is OHLCV + indicators. Each condition uses t or earlier."""
    c, v, m = bars.Close, bars.Volume, bars.ma20
    amount = c * v
    crossed = (c > m) & (c.shift() <= m.shift()) & (m <= bars.ma60)
    return (c.shift(124).notna() & (amount.rolling(20).median() >= 500_000_000)
            & (c > m) & (c <= bars.ma60 * 1.18) & (m > m.shift(5))
            & (crossed.rolling(10).max() == 1)
            & (c.shift() < c.shift(2)) & (v.shift() < v.shift(2)) & (v.shift() > 0)
            & (amount >= amount.shift().rolling(20).median())
            & (c > bars.High.shift().rolling(5).max())
            & (c <= 1.065*c.shift()) & (c <= 1.14*c.shift(5)))


def turns(universe, day, names):
    found = []
    for code, frame in universe.items():
        if day not in frame.index:
            continue
        hist = indicators(frame.loc[:day].tail(125))
        if turn_mask(hist).iloc[-1]:
            found.append(dict(code=code, name=names[code], close=float(hist.Close.iloc[-1]),
                              liquidity=float((hist.Close*hist.Volume).tail(20).median())))
    return sorted(found, key=lambda x: (-x['liquidity'], x['code']))[:3]


def slim(rows, markets=None):
    return [dict(code=r['code'], name=r['name'], close=float(r['close']),
                 signal=r.get('label',''), market=(markets or {}).get(r['code'], r.get('market')))
            for r in rows]


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2,
                              allow_nan=False)+'\n', encoding='utf8')
    tmp.replace(path)


def stamp(day, prepared_at):
    close = datetime.combine(datetime.fromisoformat(day).date(), time(15,30), KST)
    return int((datetime.fromisoformat(prepared_at)-close).total_seconds()//60)


def seal(folder, lane, day, calendar, groups, bars, source_id, prepared_at, recovered=False):
    """One immutable file per account-day. Prices are open, close, volume."""
    if calendar != sorted(set(calendar)) or not calendar or calendar[-1] != day:
        raise ValueError('BAD_SESSION_CALENDAR')
    if set(groups) - set(GROUPS):
        raise ValueError('INVALID_GROUP')
    for group, rows in groups.items():
        if len({r['code'] for r in rows}) != len(rows):
            raise ValueError('DUPLICATE_PICK')
        for row in rows:
            if row['code'] not in bars or abs(bars[row['code']][1]-row['close']) > .01:
                raise ValueError('WATCH_CLOSE_MISMATCH')
    payload = dict(as_of=day, source_id=source_id, groups=groups, bars=bars,
                   calendar=calendar[-30:], prepared_at=prepared_at, recovered=recovered,
                   delay_minutes=stamp(day, prepared_at), version=1)
    path = folder/lane/(day+'.json')
    if path.exists():
        existing = json.loads(path.read_bytes())
        if any(existing[k] != payload[k] for k in ('source_id','groups','as_of','calendar','bars')):
            raise ValueError('WATCH_SEAL_CHANGED')
        return existing
    write_json(path, payload)
    return payload


def load(folder, lane, until):
    result = {}
    for path in sorted((folder/lane).glob('????-??-??.json')):
        if path.stem <= until:
            row = json.loads(path.read_bytes())
            if path.stem != row['as_of']:
                raise ValueError('WATCH_DATE_MISMATCH')
            result[path.stem] = row
    return result


def maturity(signal_day, captured, code, dates, records, horizon, etf):
    """Use exactly the next exchange session, never the next available symbol price."""
    if not dates:
        return dict(status='대기')
    start = dates[0]
    if datetime.fromisoformat(captured) >= datetime.combine(datetime.fromisoformat(start).date(), time(9), KST):
        return dict(status='개장 전 관찰 불가')
    first = records.get(start, {}).get('bars', {}).get(code)
    if not first:
        return dict(status='시가 누락')
    if first[2] == 0:
        return dict(status='미체결')
    if len(dates) < horizon:
        return dict(status='대기')
    end = dates[horizon-1]
    last = records.get(end, {}).get('bars', {}).get(code)
    if not last or last[2] == 0:
        return dict(status='종가 누락')
    if (start <= signal_day or not all(isfinite(x) and x > 0 for x in first+last)):
        return dict(status='시세 오류')
    ratio = last[1]/first[0]
    net = ratio*(1-.00065-(0 if etf else .0018))/(1+.00065)-1
    return dict(status='완료', entry_day=start, entry=first[0], exit_day=end,
                exit=last[1], net_pct=round(net*100, 6))


def evaluate(records):
    calendar = sorted({d for rec in records.values() for d in rec['calendar']})
    seen, results = {}, []
    for day, rec in sorted(records.items()):
        i = calendar.index(day)
        for group, rows in rec['groups'].items():
            for row in rows:
                code = row['code']
                prior = seen.get((group, code))
                if prior is None:
                    first, close, state = day, row['close'], '신규'
                else:
                    first, close, last = prior
                    state = '유지' if last == calendar[i-1] else (
                        '재등장' if all(group in records.get(d,{}).get('groups',{})
                                       for d in calendar[calendar.index(last)+1:i]) else '이력 공백')
                seen[group,code] = first, close, day
                stats = {str(n): maturity(day, rec['prepared_at'], code, calendar[i+1:],
                                          records, n, group=='ETF') for n in HORIZONS}
                results.append(dict(**row, day=day, group=group, first=first, first_close=close,
                                    change_pct=round(100*(row['close']/close-1), 4),
                                    state=state, outcomes=stats))
    return results


def summary(rows):
    lines = ['| 관찰 기준 | 1일 | 5일 | 10일 | 20일 |',
             '|:---|---:|---:|---:|---:|']
    for group in GROUPS:
        for first_only in (False, True):
            selected = [r for r in rows if r['group']==group and (not first_only or r['state']=='신규')]
            cells = []
            for h in HORIZONS:
                values = [r['outcomes'][str(h)]['net_pct'] for r in selected
                          if r['outcomes'][str(h)]['status']=='완료']
                cells.append(f'{mean(values):+.2f}% ({len(values)})' if values else '—')
            name = group + (' 최초' if first_only else ' 전체')
            lines.append('| '+name+' | '+' | '.join(cells)+' |')
    return lines


def update(folder, until):
    records = {k:load(folder,k,until) for k in ('stock','etf')}
    rows = [x for data in records.values() for x in evaluate(data)]
    result = dict(as_of=until, rows=rows, fees=dict(side=.00065, stock_exit_extra=.0018),
                  rule='next_open_close_v1', script_sha256=sha256(Path(__file__).read_bytes().replace(b'\r\n', b'\n')).hexdigest())
    write_json(folder/'outcomes.json', result)
    return rows, records
