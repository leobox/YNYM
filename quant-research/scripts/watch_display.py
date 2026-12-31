"""Small GitHub-native daily summary, plus a searchable full watch page."""
from datetime import date, timedelta
import json
from math import isfinite

from research.etf_observer import EXCLUDED, PENSION_INELIGIBLE
from research.weak_swing import morning_band, morning_decision
from scripts.next_session_brief import funds, overlap, safe, stocks

BASE = 'quant-research/data/research/T-205'
START = '<!-- CLOSE_WATCH:START -->'
END = '<!-- CLOSE_WATCH:END -->'


def header(b):
    values = b['index']
    lo, hi = min(values), max(values)
    line = ' '.join(f'{518+i*250/(len(values)-1):.1f},{130-62*(v-lo)/(hi-lo or 1):.1f}'
                    for i,v in enumerate(values))
    y = line.rsplit(',',1)[1]
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 808 176" width="808" height="176">
<title>{b['as_of']} 마감 노트 · KODEX 200 최근 60거래일</title>
<rect width="808" height="176" rx="18" fill="#0c2035"/>
<g font-family="Arial, Malgun Gothic, sans-serif" fill="#f6fbff">
<rect x="32" y="30" width="10" height="10" rx="5" fill="#61e1bd"/>
<text x="53" y="41" font-size="16" fill="#7cead1" letter-spacing="3">CLOSE NOTES</text>
<text x="30" y="102" font-weight="bold" font-size="44">마감 노트</text>
<text x="33" y="143" font-size="21" fill="#bdd1e6">{b['as_of']}   /   KOREA</text>
<text x="518" y="40" font-size="17" fill="#bdd1e6">KODEX 200 · 60일</text>
<text x="770" y="40" text-anchor="end" font-size="20">{values[-1]:,.0f}</text>
<path d="M518 66H768 M518 99H768 M518 132H768" stroke="#254057"/>
<polyline points="{line}" stroke="#68e6c4" stroke-linejoin="round" stroke-width="3" fill="none"/>
<circle cx="768" cy="{y}" r="5" fill="#68e6c4"/>
</g></svg>
"""


def link(code, name):
    return f'[{safe(name)}](https://finance.naver.com/item/main.naver?code={code})'


def dart(row):
    return ' · '.join(f"[{a['time']} {safe(a['title'])}](https://dart.fss.or.kr/dsaf001/main.do?rcpNo={a['receipt']})"
                      for a in row['filings'])


def ranked(b):
    def key(item):
        code, row = item
        return (row['stage'] not in ('지지','재돌파'), not bool(row['filings']),
                row['stage'] != '등록', -len(row['peers']), row['age'], code)
    return sorted(b['watch'].items(), key=key)


def watch_table(b, items, full=False):
    if not items:
        return ['해당 종목 없음']
    lines = ['| 종목 · 종가 | 단계 · 대금 | 동료 · 공시 |','|:---|:---|:---|']
    for c, r in items:
        quote = '—' if 'close' not in r else f"{r['close']:,.0f}원"
        if r.get('ret') is not None:
            quote += f" ({r['ret']:+.1%})"
        ratio = f"{r['ratio']:.1f}배" if r.get('ratio') is not None else '—'
        when = f"{r['age']+1}/60일"
        if full:
            when += f"<br>최초 {r['first']}<br>최근 {r['latest']}"
        peers = ' · '.join(safe(b['names'][p]) for p in r['peers']) or ('없음' if r.get('peer_count') else '미확인')
        lines.append(f"| {link(c,r['name'])} \x60{c}\x60<br>{quote} | **{r['stage']}** · {ratio}<br>{when} | "
                     f"{peers}" + ('<br>'+dart(r) if r['filings'] else '') + ' |')
    return lines


def won(price):
    return f'{price:,.2f}'.rstrip('0').rstrip('.')+'원'


def support_wait(root, book, code, row):
    """Only display an intact registration from the last three sealed sessions."""
    age = row['age']
    if age not in (0, 1, 2) or row['stage'] not in ('등록', '유지', '과열'):
        return None
    days = book['calendar'][-age-1:]
    if len(days) != age+1 or days[0] != row['latest'] or days[-1] != book['as_of']:
        return None
    history = []
    for day in days[:-1]:
        path = root/'runs'/(day+'.json')
        if not path.exists():
            return None
        earlier = json.loads(path.read_bytes())
        if earlier['as_of'] != day:
            return None
        history.append(earlier)
    history.append(book)
    anchor = history[0]['watch'].get(code)
    if not anchor or anchor['age'] != 0 or anchor.get('ret') is None:
        return None
    bars = [h['bars'].get(code) for h in history]
    if not all(bars):
        return None
    op, high, low, close = bars[0]
    prev = close/(1+anchor['ret'])
    midpoint = (op+close)/2
    if (close-op)/prev < .03 or any(bar[2] < midpoint for bar in bars[1:]):
        return None
    return midpoint, high-low, 3-age


def stock_plan(stock):
    regime = stock['regime_evaluation']
    if regime['blocked']:
        reason = ('KODEX 200이 120일선 아래' if regime.get('reason') == 'KODEX200_BELOW_SMA120'
                  else '시장 조건 미충족')
        return '🔴 신규 진입 없음', reason, []
    picks = stocks(stock, [])
    breakouts = {x['code'] for x in stock['strategies']['early_inception']['candidates']}
    if breakouts:
        return '🟢 진입 검토', '20일 고점 돌파', picks
    if picks:
        return '🟡 돌파 대기', '고점 돌파 전', picks
    return '🔴 신규 진입 없음', '돌파 후보 없음', []


def pension_plan(sector):
    result = sector['result']
    markets = result['benchmarks']
    allowed = {region for region, x in markets.items()
               if x['coverage_ok'] and x.get('close') and x.get('sma120')
               and x['regime_bullish'] and x['close'] >= x['sma120']}
    if not all(markets.get(k, {}).get('coverage_ok') and markets[k].get('close')
               and markets[k].get('sma120') and isinstance(markets[k].get('regime_bullish'), bool)
               for k in ('KR','US')) and not allowed:
        return '⚪ 판단 보류', '시장 자료 미확인', []
    if not allowed:
        return '🔴 신규 편입 없음', '한·미 모두 120일선 아래', []
    screen = sector.get('pension_screen_codes')
    if not screen:
        return '⚪ 판단 보류', '연금 적격 여부 미확인', []
    if not result['weekly_rebalance_confirmed']:
        return '🟡 주간 선정 대기', '주중 교체 없음', []
    eligible = {x['code'] for x in result['observations']
                if x['region'] in allowed and x['region_coverage_ok'] and x['regime_bullish']
                and x['eval_date'] == sector['as_of'] and x['code'] in screen
                and x['code'] not in sector['unlisted_frozen_codes']
                and not EXCLUDED.search(x['name']) and not PENSION_INELIGIBLE.search(x['name'])}
    picks = [x for x in result['weekly_candidates_b_v11']
             if x['code'] in eligible and x['region'] in allowed
             and x['reference_qty_30m_krw'] > 0
             and x['e1_check_lower_exclusive_sma20'] < x['e1_check_upper_inclusive']]
    if picks:
        return '🟢 편입 검토', '주간 선정 · 가격 확인 필요', picks
    return '🔴 신규 편입 없음', '주간 적격 후보 없음', []


def operating_lines(stock, picks, weekly):
    lines = []
    breakout = {x['code'] for x in stock['strategies']['early_inception']['candidates']}
    for x in picks:
        name = link(x['code'],x['name'])
        level = won(x['prior_h20'])
        lines += [f"**{name} · 전일 종가 {won(x['close'])}**", '']
        if x['code'] in breakout:
            lines += [f"🟢 **다음 시가에 모의 매수** · 20일 고점 {level} 돌파. 전일 종가는 참고값입니다.", '',
                      "**개장 후 처음 봤다면** 시가 진입 시점은 지났습니다. 현재가로 새로 진입하는 조건은 없습니다.", '',
                      "모의 보유는 최장 20거래일입니다. 진입가 대비 −7% 비상 손절과 추세 이탈 등 기존 청산 규칙을 적용합니다.", '']
        else:
            lines += [f"🟡 **시가 매수 없음** · 다음 종가가 20일 고점 {level}을 넘는지 확인합니다.", '']
    for x in weekly:
        lo = won(x['e1_check_lower_exclusive_sma20'])
        hi = won(x['e1_check_upper_inclusive'])
        close = x.get('signal_close', x.get('close'))
        ref = f"전일 종가 {won(close)}" if close else "전일 종가 미확인"
        lines += [f"**{link(x['code'],x['name'])} · {ref}** · 주간 {safe(x['sector'])} 선정", '',
                  f"🟢 다음 거래일에 **현재가를 한 번만** 확인합니다. **{lo} 초과 ~ {hi} 이하**면 편입 검토, "
                  "범위 밖이면 그날은 종료합니다. 다시 들어와도 재검토하지 않습니다.", '']
    if weekly:
        lines += ['ETF는 고정 만기 없이 20일선 이틀 연속 하회, 진입가 대비 2ATR 하락 또는 지역 시장 조건 이탈을 확인합니다.', '']
    return lines

def monitoring(root, b, items, excluded):
    """Research never populates either account's operating candidates."""
    notes, watching = [], []
    signals = {}
    for signal in b['signals']:
        signals.setdefault(signal['code'], []).append(signal['track'])
    for code, row in sorted(items, key=lambda item: item[0] not in signals):
        if code in excluded or code not in b['bars']:
            continue
        name = link(code,row['name'])
        tracks = signals.get(code, [])
        if tracks:
            why = []
            for track in tracks:
                if track == '장후':
                    events = [x for x in row['filings'] if x['event']]
                    if events and b['dart_ok']:
                        why.append('장후 공시 '+dart(dict(filings=events))+' · 호재 여부 미확인')
                else:
                    why.append('3일 지지 확인' if track == '지지' else '수축 후 10일 고점 재돌파')
            if not why:
                continue
            note = f"**{name}** · 전일 종가 {won(row['close'])} · " + ' / '.join(why) + '. 5거래일 가상 성과만 기록합니다.'
        else:
            wait = support_wait(root,b,code,row)
            if not wait:
                continue
            mid, width, left = wait
            cause = (f"등록일 {row['ret']:+.1%} · 거래대금 {row['ratio']:.1f}배" if row['age']==0
                     else f"등록 후 {row['age']}거래일 지지")
            note = (f"**{name}** · 전일 종가 {won(row['close'])} · {cause}<br>"
                    f"남은 **{left}거래일** 중 저가가 한 번이라도 **{won(mid)} 미만**이면 지지 확인은 무효입니다. "
                    f"등록 후 3일째는 고가와 저가 차이도 {won(width)} 미만이어야 합니다.")
        notes += [note, '']
        watching.append(dict(row,code=code))
        if len(watching) == 3:
            break
    return notes, watching


def detail(sector, picks, weekly):
    result = sector['result']
    lines = []
    for region,label in [('KR','한국'),('US','미국')]:
        x = result['benchmarks'][region]
        if x['coverage_ok'] and x.get('sma120') and x.get('close'):
            lines += [f"- {label} · {safe(x['benchmark_name'])} {won(x['close'])} / "
                      f"120일선 {won(x['sma120'])} ({x['close']/x['sma120']-1:+.1%})"]
        else:
            lines += [f'- {label} · 자료 미확인']
    etfs = funds(sector) if sector.get('pension_screen_codes') else []
    if etfs:
        lines += ['', '상대강도 순위는 편입 신호가 아닙니다. 20일 상대강도는 지수와의 차이이고 60일 등락은 ETF 자체 수익률입니다.', '',
                  '| ETF | 20일 상대강도 | 60일 등락 |','|:---|---:|---:|']
        for x in etfs:
            absolute = '미확인' if x.get('ret60_total') is None else f"{x['ret60_total']:+.1%}"
            lines.append(f"| {link(x['code'],x['name'])} · {safe(x['label'])} | {x['rs20']:+.1%} | {absolute} |")
    domestic = [x for x in weekly or etfs if x['region']=='KR']
    if domestic:
        label = '주간 검토' if weekly else '상대강도 관찰'
        lines += ['', f'{label} ETF 국내 상위 구성 비교 · '+overlap(picks,domestic,sector)]
    return lines


# Display estimates only. Sources and coverage in docs/tasks/T-208.md.
# Settlement and evaluation always use the observed trading calendar.
_CLOSED = frozenset("""
2026-12-25 2026-12-31 2027-01-01 2027-02-08 2027-02-09 2027-03-01
2027-05-03 2027-05-05 2027-05-13 2027-07-19 2027-08-16 2027-09-14
2027-09-15 2027-09-16 2027-10-04 2027-10-11 2027-12-27 2027-12-31
""".split())


def planned_session(as_of, offset=1):
    day = date.fromisoformat(as_of)
    if day < date(2026, 12, 24) or day.weekday() >= 5 or as_of in _CLOSED:
        return None
    for _ in range(offset):
        day += timedelta(days=1)
        while day.weekday() >= 5 or day.isoformat() in _CLOSED:
            day += timedelta(days=1)
    if day.year > 2027:
        return None
    return f"{day.month}월 {day.day}일({'월화수목금'[day.weekday()]})"


def swing_lines(pick, as_of):
    name = link(pick['code'],pick['name'])
    band = morning_band(pick)
    if pick.get('morning', band) != band:
        raise ValueError('inconsistent morning rule')
    floor, cap = won(band['lower_exclusive']), won(band['upper_inclusive'])
    expiry = planned_session(as_of, 5)
    session = planned_session(as_of)
    target = session or "다음 거래일"
    on = f" · {expiry} 예정" if expiry else ''
    return [
        f"### {name} · {target} 오전 한 번", '',
        f"**{floor} 초과 ~ {cap} 이하**", '',
        "증권 앱에서 개장 후 처음 볼 때 **오늘 시가와 지금 현재가**를 함께 확인하세요.", '',
        "- **둘 다 범위 안** → 지금 확인한 가격으로만 진입 검토",
        "- **하나라도 범위 밖** → 오늘은 건너뛰기. 나중에 돌아와도 재확인하지 않습니다.",
        "- 가격이 불분명하거나 오전을 놓쳤으면 건너뜁니다.", '',
        f"하한은 전일 20일선, 상한은 전일 종가 {won(pick['close'])}보다 2% 높은 가격입니다. "
        "장중 저가는 확인할 필요가 없습니다.", '',
        f"연구 기준 · **별도 손절 없음** · 진입일 포함 5거래일째 종가로 평가{on}", '',
        f"> 약세장 단기 관찰 · {safe(pick['sector'])} ETF 대비 20일 상대강도 {pick['stock_rs']:+.1%} · 최근 5일 개선", ''
    ]

def missed_open(review, rows):
    """Compare only the immediately preceding published, unfilled signal with its session."""
    days = review.get('calendar', [])
    if len(days) < 2 or days[-1] != review['as_of']:
        return []
    prior = [r for r in rows if r['day'] == days[-2]]
    if len(prior) != 1 or prior[0]['status'] != 'unfilled' or not prior[0].get('published'):
        return []
    row = prior[0]
    bar = review['bars'].get(row['code'])
    cap = row['close']
    if not bar or len(bar) != 4 or not all(
            isinstance(x, (int, float)) and isfinite(x) and x > 0 for x in (*bar, cap)):
        return []
    opening, high, low, close = bar
    if not cap < low <= min(opening, close) <= max(opening, close) <= high:
        return []
    gate = morning_decision(row, opening)
    note = ("시가부터 범위를 벗어나 당일 제외입니다." if gate == 'skip_open'
            else "시가는 범위 안이지만 오전 확인 가격이 없어 진입 여부는 알 수 없습니다.")
    label = '오전 1회 기준' if 'morning' in row else '오전 1회 기준 적용 예시'
    return [
        f"### {days[-1]} 마감 복기 · {safe(row['name'])} 미체결 (기존 모의 규칙)", '',
        f"당일 저가 {won(low)}이 기존 모의 매수 상한 {won(cap)}보다 **{won(low-cap)} 높았습니다.**", '',
        f"**{label}** · 상한 {won(morning_band(row)['upper_inclusive'])}. {note}", '',
        f"시가 {won(opening)} → 종가 {won(close)} · **{close/opening-1:+.2%}** "
        "(비용 전). 시가에 샀다고 가정한 당일 등락률입니다. 5일 모의 성과에는 포함하지 않습니다.", ''
    ]


def render(root,b,results,stock,sector,swing=None,swing_rows=()):
    (root/'close.svg').write_text(header(b),encoding='utf8')
    items = ranked(b)
    coverage = f"일봉 {len(b['bars'])}/{len(b['names'])} · DART " + ('목록 대조' if b['dart_ok'] else '**미확인**')
    facts = [f"# 관심목록 · {b['as_of']}",'',coverage,'',
             '등록일을 첫날로 계산합니다. 초기 등록일은 일봉에서 복원한 값이며 과거에 공개한 신호가 아닙니다. '
             '재등록하면 최근일부터 60거래일을 다시 셉니다. 대금 배수는 종가×거래량을 직전 20봉 중앙값과 비교한 값입니다.','',
             '동료는 직전 60일 수익률의 양의 상관 상위 5개 중 최근 5일 이상대금이 발생한 종목입니다. '
             'DART는 당일 회사명 일치 공시 일부만 표시하며 정정·취득은 참고용입니다.','',
             *watch_table(b,items,True),'','만료 · '+(', '.join(b['expired']) or '없음'),
             '', '시세 미확인 · '+(', '.join(b['missing']) or '없음'),'',
             '[당일 기록](runs/'+b['as_of']+'.json) · [가상 성과](outcomes.json) · [처음으로](../../../../README.md)']
    (root/'watch.md').write_text('\n'.join(facts)+'\n',encoding='utf8')

    general, reason, picks = stock_plan(stock)
    pension, why, weekly = pension_plan(sector)
    extra = []
    if swing:
        review, stats = swing
        if review['as_of'] != b['as_of']:
            raise ValueError('review session mismatch')
        if review['state'] == 'review':
            extra = review['signals']
            general = '🟡 '+safe(extra[0]['name'])+' 조건부 검토'
            reason = safe(extra[0]['sector'])+' 주도주 · 약세장'
        elif review['state'] == 'unverified':
            general, reason = '⚪ 단기 판단 보류', '시장 또는 시세 불일치'
        elif review['state'] == 'empty':
            reason = '약세장 · 단기 조건 미달'
    notes, watching = monitoring(root, b, items, {x['code'] for x in picks+extra})
    session = planned_session(b['as_of'])
    title = f"다음 거래일 · {session} 예정" if session else "다음 거래일 판단"
    lines = [f"## {title}　{b['as_of']} 종가 기준", '',
             '| 계좌 | 다음 거래일 | 이유 |','|:---|:---|:---|',
             f'| 일반 | **{general}** | {reason} |',
             f'| 연금 ETF | **{pension}** | {why} |','']
    if general.startswith('🔴') and pension.startswith('🔴'):
        lines += ['**오전 확인 끝** · 두 계좌 모두 신규 진입 신호가 없습니다. 관심종목은 관찰용입니다.', '']
        if swing and review['state'] == 'empty':
            lines += ['약세장 단기 후보가 있는 날에는 오전에 한 번, 시가와 현재가가 모두 전일 20일선 초과 ~ 전일 종가 +2% 이하인지 봅니다.', '']
    if extra:
        lines += swing_lines(extra[0], b['as_of'])
    lines += operating_lines(stock, picks, weekly)
    if pension.startswith('🔴') and not weekly:
        lines += ['연금은 해당 지역 지수가 120일선 이상이고 주간 선정까지 통과할 때 다시 검토합니다.', '']
    if swing:
        lines += missed_open(review, swing_rows)
    if notes:
        lines += ['### 🟡 관심종목 · 매수 없이 관찰', '', *notes]
    if b['missing'] or not b['dart_ok']:
        lines += [f"⚠️ 관찰 자료 일부 미확인 · {coverage}", '']
    lines += [f"[관심목록 {len(items)}종목과 공시]({BASE}/watch.md) · "
              "[오전에 한 번 보는 방법](docs/tasks/T-208.md) · [수집 상태](https://github.com/leobox/YNYM/actions/workflows/early-inception-forward.yml)", '',
              '<details><summary>시장 지수 · ETF 순위와 중복 · 수집 시각</summary>', '',
              f"![마감 노트 {b['as_of']} · KODEX 200 최근 60거래일]({BASE}/close.svg)",'',
              f"{b['created_at'][:16].replace('T',' ')} KST 기록 · {coverage}",'',
              *detail(sector,picks+extra+watching,weekly),'','</details>']
    lines += ['','<details><summary>공개 후 5거래일 성과와 체결 가정</summary>','',
              '약세장에도 기록하는 연구입니다. 2021~25년 지지·재돌파의 비용 후 5일 승률은 43.28%로 추천 기준에 미달했습니다. [연구 결과](docs/tasks/T-205.md)', '',
              '| 경로 | 신호 / 완료 | 승률 · 평균 순손익 |','|:---|---:|---:|']
    tracks = dict(results['stats'])
    if swing:
        tracks['약세장 단기'] = stats
    for tag in ('지지','재돌파','장후','약세장 단기'):
        if tag not in tracks:
            continue
        m = tracks[tag]
        perf = f"{m['win']:.1%} · {m['mean']:+.2%}" if m['n'] else '미판정'
        label = '약세장 단기 (기존 상한)' if tag == '약세장 단기' else tag
        lines.append(f"| {label} | {m['signals']} / {m['n']} | {perf} |")
    if swing:
        lines += ['', '약세장 단기 원장은 전일 종가를 상한으로 둔 비교용입니다. 오전 1회 확인 가격은 자동 수집하지 않으며 위 성과에 포함하지 않습니다.']
    lines += ['', '다음 거래일 08시 전 커밋만 평가합니다. 가격 경로는 전일 종가 이하, 장후 공시 경로는 다음 시가 갭 +8% 이하를 가정합니다. '
              '5거래일째 종가 기준이며 미체결은 대체하지 않습니다. 실제 계좌와 연결하지 않습니다.','',
              f'[약세장 단기 원장](quant-research/data/research/T-207/outcomes.json) · [기존 건별 결과]({BASE}/outcomes.json) · [산정 기준](docs/tasks/T-205-protocol.md)','','</details>']
    return '\n'.join(lines)


def publish(path,root,b,results,stock,sector,swing=None,swing_rows=()):
    src = path.read_text(encoding='utf-8-sig')
    if src.count(START)!=1 or src.count(END)!=1 or src.index(START)>src.index(END):
        raise ValueError('CLOSE_WATCH markers')
    body = (render(root,b,results,stock,sector,swing,swing_rows) if b else
            '## ⚪ 일반·연금 판단 보류\n\n자료 검증에 실패했습니다. 아래 이전 기록을 다음 거래일 판단에 사용하지 마세요.')
    path.write_text(src.split(START)[0]+START+'\n'+body+'\n'+END+src.split(END)[1], encoding='utf8')
