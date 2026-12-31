"""Daily append-only watch journal and close dashboard. Run from repository root."""
import argparse
import csv
from datetime import date, datetime
import json
from pathlib import Path
import subprocess
import sys

import pandas as pd

QR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(QR))
from research import weak_swing
from research.memory_watch import features, metrics, outcome
from scripts import watch_sources as source
from scripts.close_window import check_window
from scripts.next_session_brief import DATA, HISTORY, KST, read, receipt, load_effective_record
from scripts.watch_display import publish

ROOT = HISTORY/'T-205'


def write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(obj, ensure_ascii=False, allow_nan=False, sort_keys=True,
                              separators=(',', ':'))+'\n', encoding='utf8', newline='\n')
    tmp.replace(path)


def universe(day, stock, sector, previous, carry, cache):
    path = DATA/'vcp_snapshots'/Path(stock['evaluation_meta']['universe_file']).name
    with path.open(encoding='utf-8-sig') as fh:
        names = {x['code']:x['name'] for x in csv.DictReader(fh)}
    names.update({x['code']:x['name'] for k,v in sector['constituent_snapshot'].items()
                  if k.startswith('KR:') for x in v})
    if cache:
        names.update(read(cache/'liquid.json'))
    else:
        for market in ('KOSPI','KOSDAQ'):
            names.update(source.liquid(market, day))
    for c, name in carry.items():
        names.setdefault(c, name)
    for c, row in previous.items():
        names.setdefault(c, row['name'])
    return {c:n for c,n in names.items() if source.eligible(c,n)}


def memory(f, days, old):
    """Keep the first registration through renewals, even on missing quotes."""
    new = [days[i] for i in range(max(0,len(days)-60),len(days)) if f is not None and f.reg.iat[i]]
    if old and old['latest'] in days:
        # Do not let revised history overwrite an observed registration.
        new = [old['latest']] + [d for d in new if d > old['as_of']]
    if not new:
        return None
    first = old['first'] if old and new[0] == old['latest'] else new[0]
    latest = new[0]
    for d in new[1:]:
        if days.index(d)-days.index(latest) >= 60:
            first = d
        latest = d
    age = len(days)-1-days.index(latest)
    return dict(first=first, latest=latest, age=age, as_of=days[-1]) if age < 60 else None


def capture(day, stock, sector, previous, carry, cache=None):
    names = universe(day,stock,sector,previous,carry,cache)
    index, index_hash = source.fetch('069500',cache)
    if (str(index.index[-1].date()) != day or index.Volume.iat[-1] <= 0
            or len(index) < 320 or index.Close.iat[-1] != sector['result']['benchmarks']['KR']['close']):
        raise ValueError('benchmark date or close mismatch')
    days = index.index.strftime('%Y-%m-%d').tolist()
    prices = source.charts(names,cache)
    frames = {c:features(v[0],index.index) for c,v in prices.items() if v}
    bars = {c:f.iloc[-1][['Open','High','Low','Close']].astype(float).tolist()
            for c,f in frames.items() if pd.notna(f.Close.iat[-1])}
    if len(bars) < len(names)*.9:
        raise ValueError('insufficient coverage')
    returns = pd.DataFrame({c:f.Close.iloc[-62:-1].pct_change(fill_method=None)
                           for c,f in frames.items() if c in bars})
    correlations = returns.corr(min_periods=60)
    try:
        news = source.disclosures(day,names)
    except (source.requests.RequestException, ValueError, AttributeError, IndexError, TypeError, KeyError) as exc:
        print('::warning::DART unavailable', type(exc).__name__)
        news = None
    watch, signals = {}, []
    for c, name in sorted(names.items()):
        f, old = frames.get(c), previous.get(c)
        row = memory(f,days,old)
        if not row:
            continue
        filings = (news or {}).get(c,[])
        watch[c] = dict(row, name=name, filings=filings, peers=[], stage='시세 미확인')
        if c not in bars:
            continue
        last = f.iloc[-1]
        peers = correlations[c].drop(c)
        top = peers[peers > 0].nlargest(5)
        hot = [p for p in top.index if frames[p].spike.tail(5).any()]
        coherent = last.age == row['age'] and pd.notna(last.ratio)
        stage = ('등록' if not row['age'] else '이력 재확인' if not coherent
                 else '과열' if last.ratio >= 10 else '지지' if last.support
                 else '재돌파' if last.rebreak else '유지')
        watch[c].update(stage=stage, peers=hot, peer_count=len(top), close=float(last.Close),
                        ret=float(last.ret) if pd.notna(last.ret) else None,
                        ratio=float(last.ratio) if pd.notna(last.ratio) else None)
        if coherent and last.possible:
            if last.price:
                signals.append(dict(code=c,track=stage))
            if any(x['event'] for x in filings):
                signals.append(dict(code=c,track='장후'))
    return dict(as_of=day, created_at=datetime.now(KST).isoformat(timespec='seconds'),
                names=names, calendar=days, hashes={c:v[1] for c,v in prices.items() if v},
                source_commit=subprocess.check_output(['git','rev-parse','HEAD'], cwd=QR.parent, text=True).strip(),
                market_hash=index_hash, index=index.Close.tail(60).tolist(), bars=bars, watch=watch,
                missing=sorted(set(names)-bars.keys()), signals=signals, dart_ok=news is not None,
                expired=sorted(previous.keys()-watch.keys()))


def commits(folder):
    """Bind the first Git addition time to its original bytes, never a replacement."""
    if not folder.exists():
        return {}
    log = subprocess.check_output(['git','log','--format=@%H %ct','--diff-filter=A',
                                   '--name-only','--',folder.relative_to(QR.parent).as_posix()],
                                  cwd=QR.parent,text=True)
    stamps = {}
    for line in log.splitlines():
        if line.startswith('@'):
            commit, when = line[1:].split()
        elif line.endswith('.json'):
            stamps[Path(line).stem] = (commit,datetime.fromtimestamp(int(when),KST))
    return stamps


def ledger(files, stamps, *, swing=False):
    books = {p.stem:read(p) for p in files}
    days = sorted({d for b in books.values() for d in b['calendar']})
    rows = []
    for path in files:
        day = path.stem
        book = books[day]
        after = days[days.index(day)+1:]
        published = None
        if book['signals'] and day in stamps:
            commit, stamp = stamps[day]
            data = subprocess.check_output(['git','show',commit+':'+path.relative_to(QR.parent).as_posix()],
                                           cwd=QR.parent)
            if json.loads(data) != book:
                raise ValueError('changed seal '+day)
            published = max(stamp,datetime.fromisoformat(book['created_at']))
        for s in book['signals']:
            c = s['code']
            result = dict(status='pending')
            if after:
                deadline = datetime.fromisoformat(after[0]+'T08:00:00+09:00')
                if not published or published >= deadline:
                    result = dict(status='late' if published else 'unverified')
                else:
                    bars = [books.get(d,{}).get('bars',{}).get(c) for d in after]
                    result = (weak_swing.evaluate(s,bars) if swing else
                              outcome(book['bars'][c][3], bars, s['track']=='장후'))
                    if swing and 'morning' in s:
                        # A daily bar gives us the open, never the user's first quote.
                        opening = bars[0][0] if bars[0] else None
                        result['morning_status'] = weak_swing.morning_decision(s, opening)
            rows.append(dict(s,day=day,name=book['names'][c],
                             published=published.isoformat() if published else None, **result))
    return dict(rows=rows, stats={t:metrics([x for x in rows if x['track']==t])
                                  for t in (['약세장 단기'] if swing else ['지지','재돌파','장후'])})


def swing_journal(folder, book, stock, sector, carry):
    """Independent review ledger. The T-205 run is never edited or backfilled."""
    day = book['as_of']
    target = folder/'runs'/(day+'.json')
    files = sorted(target.parent.glob('*.json'))
    if files and files[-1].stem > day:
        raise ValueError('stale swing session')
    if not target.exists():
        state, pick = weak_swing.decide(book,stock,sector)
        codes = set(carry)
        if pick:
            # Preserve the reference execution model. Never rewrite earlier signals.
            pick = dict(pick, morning=weak_swing.morning_band(pick))
            codes.add(pick['code'])
        write(target, dict(as_of=day, state=state, signals=[pick] if pick else [],
                           names={c:book['names'][c] for c in codes if c in book['names']},
                           bars={c:book['bars'][c] for c in codes if c in book['bars']},
                           hashes={c:book['hashes'][c] for c in codes if c in book['hashes']},
                           created_at=datetime.now(KST).isoformat(timespec='seconds'),
                           sources=[stock['run_id'],sector['run_id'],book['created_at']],
                           calendar=book['calendar']))
        files.append(target)
    sealed = read(target)
    if sealed['sources'] != [stock['run_id'],sector['run_id'],book['created_at']]:
        raise ValueError('inconsistent swing inputs')
    results = ledger(files,commits(target.parent),swing=True)
    write(folder/'outcomes.json',results)
    return sealed, results['stats']['약세장 단기']


def run(stock_path, etf_path, cache=None):
    day = receipt(stock_path,{'CAPTURED','BACKFILLED','REUSED'})
    if day != receipt(etf_path,{'OK'}):
        raise ValueError('session mismatch')
    check_window(datetime.now(KST), date.fromisoformat(day))
    sector = read(HISTORY/'T-150/runs'/(day+'.json'))
    stock = load_effective_record(HISTORY/'T-110/runs', day)
    if sector['status'] != 'OK' or day != sector['as_of'] or stock['as_of'] != day:
        raise ValueError('seal mismatch')
    path = ROOT/'runs'/(day+'.json')
    files = sorted(path.parent.glob('*.json'))
    if files and files[-1].stem > day:
        raise ValueError('stale session')
    swing_folder = ROOT.parent/'T-207'
    journal = swing_folder/'outcomes.json'
    prior = read(journal)['rows'] if journal.exists() else []
    swing_carry = {x['code']:x['name'] for x in prior if x['status'] in ('pending','carry')}
    if not path.exists():
        previous = read(files[-1])['watch'] if files else {}
        rows = read(ROOT/'outcomes.json')['rows'] if files else []
        carry = {x['code']:x['name'] for x in rows if x['status'] in ('pending','carry')}
        book = capture(day,stock,sector,previous,{**carry,**swing_carry},cache)
        write(path,book)
        files.append(path)
    else:
        book = read(path)
    results = ledger(files,commits(path.parent))
    write(ROOT/'outcomes.json',results)
    swing = swing_journal(swing_folder,book,stock,sector,swing_carry)
    publish(QR.parent/'README.md',ROOT,book,results,stock,sector,swing=swing,
            swing_rows=read(journal)['rows'])
    print(day,len(book['bars']),len(book['watch']),len(book['signals']),book['dart_ok'])


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('stock',type=Path)
    ap.add_argument('etf',type=Path)
    args = ap.parse_args()
    try:
        run(args.stock,args.etf)
    except Exception:
        publish(QR.parent/'README.md',ROOT,None,None,None,None)
        raise
