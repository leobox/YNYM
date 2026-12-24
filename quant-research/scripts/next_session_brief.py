"""Compose two independent shortlists from this run's validated observations."""
import argparse
import csv
from datetime import date, datetime
from hashlib import sha256
from html import escape
from itertools import combinations
import json
from pathlib import Path
import re
import sys
from zoneinfo import ZoneInfo

QR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(QR))
from research.etf_observer import EXCLUDED, PENSION_INELIGIBLE
from research.next_session import trend_watch
from research import watch_history as journal
import pandas as pd
from scripts.run_early_inception_forward import load_data, load_effective_record

START, END = '<!-- NEXT_SESSION:START -->', '<!-- NEXT_SESSION:END -->'
DATA = QR / 'data'
HISTORY = DATA / 'research'
KST = ZoneInfo('Asia/Seoul')


def read(path):
    return json.loads(path.read_bytes())


def receipt(path, allowed):
    obj = read(path)
    if obj.get('status') not in allowed:
        raise ValueError('STATUS_UNAVAILABLE')
    day = date.fromisoformat(obj['as_of'])
    now = datetime.now(KST)
    if not 0 <= (now.date()-day).days <= 3 or (day == now.date() and now.hour < 16):
        raise ValueError('SESSION_OUT_OF_RANGE')
    return day.isoformat()


def validated_trends(stock, data, runs):
    day = stock['as_of']
    source = stock['source']['price_sha256']
    meta = stock['evaluation_meta']
    codes = sorted(meta['fresh_codes'])
    key = sha256(json.dumps([day, codes, source, 'trend_v2'], sort_keys=True).encode()).hexdigest()
    path = runs / (day+'.json')
    if path.exists():
        saved = read(path)
        if saved['input_sha256'] != key:
            raise ValueError('STOCK_SEAL_CHANGED')
        return saved['trends']
    directory = data/'daily_3y'
    frames, _, _ = load_data(directory)
    for code in codes:
        name = code+'.csv'
        raw = (directory/name).read_bytes()
        if source[name] not in {sha256(raw).hexdigest(), sha256(raw.replace(b'\r\n', b'\n')).hexdigest()}:
            raise ValueError('DAILY_HASH_MISMATCH')
    with (data/'vcp_snapshots'/Path(meta['universe_file']).name).open(encoding='utf-8-sig') as fh:
        names = {r['code']:r['name'] for r in csv.DictReader(fh)}
    rows = trend_watch({c:frames[c] for c in codes}, names, day)
    saved = dict(as_of=day, input_sha256=key, rule='trend_v2', trends=rows,
                 created_at=datetime.now(KST).isoformat(timespec='seconds'))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(saved, ensure_ascii=False, indent=2, allow_nan=False)+'\n', encoding='utf8')
    tmp.replace(path)
    return rows


def stocks(stock, trends):
    result = {}
    blocked = stock['regime_evaluation']['blocked']
    for kind, tag in [('early_inception','돌파'), ('early_contraction','수축')]:
        rows = (stock['blocked_observations'][kind] if blocked
                else stock['strategies'][kind]['candidates'])
        for x in rows:
            state = '시장 차단' if blocked else ('조건 충족' if tag == '돌파' else '돌파 대기')
            result.setdefault(x['code'], dict(x, label=tag+' · '+state,
                              detail=f"직전 고점 {x['prior_h20']:,.0f}"))
    for x in trends:
        result.setdefault(x['code'], dict(x, label='추세 연구 · '+('시장 차단' if blocked else '관찰'),
                          detail=f"20일 {x['ret20']:+.1%} · 20일선 {x['ma20']:,.0f}"))
    return list(result.values())[:3]


def funds(sector):
    result = sector['result']
    weekly = {r['code']:r['rank'] for r in result['weekly_candidates_b_v11']} if result['weekly_rebalance_confirmed'] else {}
    screen = sector.get('pension_screen_codes')
    if screen == []:
        raise ValueError('PENSION_SCREEN_UNAVAILABLE')
    items = []
    for x in result['observations']:
        c = x['code']
        if (c in sector['unlisted_frozen_codes'] or x['eval_date'] != sector['as_of']
                or not x['region_coverage_ok'] or not x['is_observed'] or not x['close'] > x['sma60']
                or (screen is not None and c not in screen)
                or EXCLUDED.search(x['name']) or PENSION_INELIGIBLE.search(x['name'])):
            continue
        state = ('시장 차단' if not x['regime_bullish'] else '주간 조건 충족' if c in weekly
                 else '주간 미선정' if result['weekly_rebalance_confirmed'] else '주중 관찰')
        absolute = x.get('ret60_total')
        strength = '60일 미확인'
        if absolute is not None and pd.notna(absolute):
            strength = f"60일 {absolute:+.1%} · " + ('동반 상승' if absolute > 0 else '상대 방어' if absolute < 0 else '보합')
        items.append(dict(x, label=x['sector']+' · '+state, detail=f"RS20 {x['rs20']:+.1%} · {strength}"))
    return sorted(items, key=lambda x: (not x['regime_bullish'], weekly.get(x['code'], 999),
                                       -x['rs20'], x['code']))[:2]


def safe(s):
    return escape(str(s)).replace('|','&#124;').replace('[','&#91;').replace(']','&#93;').replace('\n',' ')


def overlap(picks, etfs, sector):
    messages, baskets = [], []
    for etf in etfs:
        key = etf['region']+':'+etf['sector']
        members = sector['constituent_snapshot'].get(key, [])
        if not members:
            messages.append(safe(etf['sector'])+' 구성 미확인')
            continue
        codes = {x['code'] for x in members}
        weights = sector.get('constituent_weights', {}).get(etf['code'], {}).get('top10', [])
        pct = {r['code']:r.get('weight_pct') for r in weights}
        baskets.append((safe(etf['sector']), codes, pct))
        for x in picks:
            if x['code'] in codes:
                w = next((a['weight_pct'] for a in weights if a['code']==x['code']), None)
                messages.append(f"⚠️ {safe(x['name'])} ∈ {safe(etf['sector'])}" +
                                (f" ({w:.2f}%)" if w is not None else ' (비중 미제공)'))
    for (a, left, wa), (b, right, wb) in combinations(baskets, 2):
        common = left & right
        if common:
            detail = '비중 미확인'
            if all(w.get(c) is not None for w in (wa,wb) for c in common):
                total_a, total_b = (sum(w[c] for c in common) for w in (wa,wb))
                shared = sum(min(wa[c],wb[c]) for c in common)
                detail = f'각각 {total_a:.2f}%·{total_b:.2f}%, 중복 {shared:.2f}%'
            messages.append(f'⚠️ {a}·{b} 공통 {len(common)}종목 ({detail})')
    return ' · '.join(messages) or '확인된 상위 구성 내 중복 없음'


def table(lines, title, day, rows):
    lines.extend(['', f'### {title}'+(f' · {day} 종가' if day else ''), ''])
    if rows is None:
        lines.append('⚠️ 자료 확인 보류 · 이번 실행의 후보를 제공할 수 없습니다.')
    elif not rows:
        lines.append('조건에 맞는 후보 없음')
    else:
        lines.extend(['| 종목 | 종가 | 상태 | 근거 |','|:---|---:|:---|:---|'])
        for x in rows:
            c = x['code']
            if not re.fullmatch('[0-9A-Z]{6}', c):
                raise ValueError('BAD_CODE')
            link = f"[{safe(x['name'])}](https://finance.naver.com/item/main.naver?code={c})"
            history = '<br>'+safe(x['history']) if 'history' in x else ''
            category = ' · 인프라펀드' if c == '088980' else ''
            lines.append(f"| {link} `{c}`{category}{history} | {x['close']:,.0f} | {safe(x['label'])} | {safe(x['detail'])} |")


def render(stock_day, picks, fund_day, etfs, sector, warning='', tracking=None):
    lines = ['## 다음 거래일 검토 목록', '', '> 관찰 전용 · 시장 차단 시 신규 진입 보류 · 보유 계좌 미연결']
    if tracking:
        lines.extend(['', tracking[0]])
    if etfs is not None:
        markets = sector['result']['benchmarks']
        states = [name + (' 🟢 허용' if markets[k]['regime_bullish'] else ' 🔴 차단')
                  for k, name in [('KR','한국'),('US','미국')] if k in markets and markets[k]['coverage_ok']]
        if states:
            lines += ['', f"**{fund_day} 시장** · " + ' · '.join(states) + ' · 지역 지수 120일선 기준']
    table(lines, '일반계좌 · 최대 3종목', stock_day, picks)
    if picks is not None:
        lines.extend(['', warning or '> 돌파 → 수축 → 추세 순. 추세 연구는 급등 제한을 적용한 20일 상승률 순이며 돌파 신호가 아닙니다.'])
    table(lines, '연금계좌 · ETF 최대 2종목', fund_day, etfs)
    if etfs is not None:
        check = '상품명 기준 추정' if 'pension_screen_codes' not in sector else '상품명·분류 기준 추정'
        lines.extend(['',f'> 주간 선정 우선 · 매일 상대강도 관찰 · 연금 편입은 {check}이며 증권사별로 다릅니다.'])
    msg = '양쪽 후보와 기준일 일치 여부 확인 필요'
    if picks is not None and etfs is not None and stock_day == fund_day:
        msg = overlap(picks, etfs, sector) if etfs else '비교할 ETF 없음'
    lines.extend(['', '**후보 중복** · '+msg, '', '상위 구성 중 공통 종목별 작은 편입 비중의 합입니다. 실제 계좌 비중은 반영하지 않습니다.'])
    if tracking:
        lines.extend(tracking[1])
    return '\n'.join(lines)


def publish(path, body):
    src = path.read_text(encoding='utf-8-sig')
    if src.count(START)!=1 or src.count(END)!=1 or src.index(START)>src.index(END):
        raise ValueError('BRIEF_MARKERS')
    path.write_text(src.split(START)[0]+START+'\n'+body+'\n'+END+src.split(END)[1], encoding='utf8')


def stock_snapshot(folder, stock, picks, directory, now):
    day = stock['as_of']
    meta = stock['evaluation_meta']
    codes = meta['fresh_codes']
    frames, _, _ = load_data(directory)
    calendar_path = directory/'benchmarks/069500.csv'
    raw = calendar_path.read_bytes()
    if stock['source']['benchmark_069500_sha256'] not in {
            sha256(raw).hexdigest(), sha256(raw.replace(b'\r\n', b'\n')).hexdigest()}:
        raise ValueError('BENCHMARK_HASH_MISMATCH')
    calendar = pd.read_csv(calendar_path, usecols=['Date']).Date.tolist()
    with (DATA/'vcp_snapshots'/Path(meta['universe_file']).name).open(encoding='utf-8-sig') as fh:
        universe = {r['code']:r for r in csv.DictReader(fh)}
    names = {c:r['name'] for c,r in universe.items()}
    markets = {c:r['market'] for c,r in universe.items()}
    for c in frames:
        raw = (directory/(c+'.csv')).read_bytes()
        if stock['source']['price_sha256'].get(c+'.csv') not in {
                sha256(raw).hexdigest(), sha256(raw.replace(b'\r\n', b'\n')).hexdigest()}:
            raise ValueError('STOCK_INPUT_CHANGED')
    comparison = journal.turns({c:frames[c] for c in codes}, day, names)
    tight = (stock['blocked_observations']['early_contraction'] if stock['regime_evaluation']['blocked']
             else stock['strategies']['early_contraction']['candidates'])
    groups = {'일반':journal.slim(picks, markets), '수축':journal.slim(tight[:3], markets),
              '초기 전환':journal.slim(comparison, markets)}
    bars = {c:[float(df.at[pd.Timestamp(day),col]) for col in ('Open','Close','Volume')]
            for c,df in frames.items() if pd.Timestamp(day) in df.index}
    return journal.seal(folder,'stock',day,[d for d in calendar if d<=day],groups,bars,stock['run_id'],now)


def track(folder, stock, picks, sector, etfs, now, directory):
    captures = []
    for lane, data, items, key in [('stock',stock,picks,'일반'), ('etf',sector,etfs,'ETF')]:
        if items is None:
            continue
        day = data['as_of']
        path = folder/lane/(day+'.json')
        if path.exists():
            rec = read(path)
            if rec['source_id'] != data['run_id'] or (
                    [(x['code'],x['close']) for x in rec['groups'][key]] !=
                    [(x['code'],x['close']) for x in items]):
                raise ValueError('WATCH_SEAL_CHANGED')
        elif lane=='stock':
            rec = stock_snapshot(folder,stock,picks,directory,now)
        else:
            rec = journal.seal(folder,lane,day,data['session_dates'],{'ETF':journal.slim(items)},
                               data['followup_bars'],data['run_id'],now)
        captures.append(rec)
    if not captures:
        return None
    latest = max(rec['as_of'] for rec in captures)
    if any(path.stem > latest for lane in ('stock','etf') for path in (folder/lane).glob('*.json')):
        raise ValueError('STALE_WATCH_RUN')
    rows, records = journal.update(folder, latest)
    for group, items, src in [('일반',picks,stock),('ETF',etfs,sector)]:
        for item in items or []:
            r = next(x for x in rows if x['group']==group and x['day']==src['as_of'] and x['code']==item['code'])
            note = r['state']+' · '+r['first'][5:].replace('-','/')
            if r['day'] != r['first']:
                note += f" · {r['change_pct']:+.1f}%"
            item['history'] = note
    rec = max(captures, key=lambda r:(r['as_of'],r['prepared_at']))
    delay = rec['delay_minutes']
    when = datetime.fromisoformat(rec['prepared_at']).astimezone(KST).strftime('%m/%d %H:%M')
    timing = f"목록 최초 기록 {when} KST · 15시 30분 기준 +{delay//60}시간 {delay%60}분 · 종목 아래는 최초 표시일과 이후 등락"
    lines = ['', '<details>', '<summary>수축·초기 전환 비교와 기간별 성과</summary>', '']
    today = records['stock'].get(latest,{}).get('groups',{}) if picks is not None else {}
    for label in ('수축','초기 전환'):
        names = ' · '.join(safe(x['name']) for x in today.get(label,[]))
        lines.append(f"- **{label}**  "+(names or ('포착 없음' if label in today else '자료 없음')))
    lines.extend(['', '시장 제한 전 연구 후보입니다. 위 일반계좌 순위에는 초기 전환을 반영하지 않습니다.',
                  '', *journal.summary(rows), '',
                  '2026년 12월 18일부터 표시된 후보와 이후 별도 연구 목록의 가상 결과입니다. 다음 거래일 시가부터 각 거래일 종가까지 비용 후 평균(완료 건수)이며 —는 완료 표본 없음입니다.',
                  '', '전체에는 반복 표시가 포함됩니다. 최초는 각 목록에서 종목별 첫 표시만 셉니다. 편도 0.065%, 일반주 매도 추가 0.18%를 가정했습니다.',
                  '', '[기간별 원장](quant-research/data/research/T-198/outcomes.json) · [산정 기준](docs/tasks/T-198.md)', '', '</details>'])
    return timing, lines


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('stock', type=Path)
    ap.add_argument('sector', type=Path)
    ap.add_argument('--readme', type=Path, default=QR.parent/'README.md')
    args = ap.parse_args()
    stock_day = fund_day = picks = etfs = sector = None
    stock = None
    warning = ''
    errors = (OSError, KeyError, ValueError, TypeError, IndexError)
    try:
        stock_day = receipt(args.stock, {'CAPTURED','BACKFILLED','REUSED'})
        stock = load_effective_record(HISTORY/'T-110/runs', stock_day)
        if stock['as_of'] != stock_day:
            raise ValueError('STOCK_DATE')
        try:
            trends = validated_trends(stock, DATA, HISTORY/'T-196/runs_v2')
        except errors as e:
            print('Trend unavailable:', e, file=sys.stderr)
            warning, trends = '> ⚠️ 추세 자료 확인 보류 · 돌파와 수축만 표시합니다.', []
        picks = stocks(stock, trends)
    except errors as e:
        print('Stock unavailable:', e, file=sys.stderr)
    try:
        fund_day = receipt(args.sector, {'OK'})
        sector = read(HISTORY/'T-150/runs'/(fund_day+'.json'))
        if sector['as_of'] != fund_day or sector['status'] != 'OK':
            raise ValueError('SECTOR_DATE_OR_STATUS')
        etfs = funds(sector)
    except errors as e:
        print('ETF unavailable:', e, file=sys.stderr)
    try:
        tracking = track(HISTORY/'T-198',stock,picks if not warning else None,sector,etfs,
                         datetime.now(KST).isoformat(timespec='seconds'),DATA/'daily_3y')
    except errors as exc:
        print('Watch history unavailable:', exc, file=sys.stderr)
        warning = warning or '이력 확인 보류'
        tracking = ('⚠️ 최초 포착 및 성과 집계 보류', [])
    publish(args.readme, render(stock_day, picks, fund_day, etfs, sector, warning, tracking))
    return 2 if picks is None or etfs is None or stock_day != fund_day or warning else 0


if __name__ == '__main__':
    raise SystemExit(main())
