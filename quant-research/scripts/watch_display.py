"""Small GitHub-native daily summary, plus a searchable full watch page."""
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


def pension(sector, picks):
    result = sector['result']
    confirmed = result['weekly_rebalance_confirmed']
    weekly = result['weekly_candidates_b_v11'] if confirmed else []
    title = '주간 확정' if confirmed else '주간 선정 대기'
    lines = [f'## 연금계좌 · {title}', '']
    if weekly:
        screen = sector.get('pension_screen_codes')
        lines += ['주간 확정 목록 중 연금 필터 통과분은 ' +
                  (' · '.join(link(x['code'],x['name']) for x in weekly
                              if screen and x['code'] in screen) or '없음 또는 미확인'), '']
    else:
        lines += [('주간 조건 충족 없음' if confirmed else '주중 순위로 교체하지 않습니다.') +
                  ' 아래는 상대강도 관찰용입니다.', '']
    etfs = funds(sector)
    if not etfs:
        return lines+['관찰 조건을 충족한 ETF가 없습니다.']
    lines += ['| ETF | 시장 · 상태 | 20일 상대강도 |','|:---|:---|---:|']
    for x in etfs:
        heat = ' · 2ATR 초과' if (x.get('ext_atr20') or 0) > 2 else ''
        lines.append(f"| {link(x['code'],x['name'])} | {safe(x['label'])}{heat} | {x['rs20']:+.1%} |")
    domestic = [x for x in etfs if x['region']=='KR']
    if domestic:
        lines += ['', '화면 내 국내 종목과 ETF 상위 구성 비교 · '+overlap(picks,domestic,sector)]
    if len(domestic) != len(etfs):
        lines += ['', '해외 기초지수 ETF는 국내 구성 비교에서 제외합니다.']
    return lines


def render(root,b,results,stock,sector):
    (root/'close.svg').write_text(header(b),encoding='utf8')
    items = ranked(b)
    new = [(c,r) for c,r in items if r['age']==0]
    focus = [(c,r) for c,r in items if r['stage'] in ('지지','재돌파') or r['filings']]
    fresh = [(c,r) for c,r in new if not r['filings']]
    event = [x for x in b['signals'] if x['track']=='장후']
    ready = len(b['signals'])-len(event)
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
    market = []
    for region,label in [('KR','한국'),('US','미국')]:
        bench = sector['result']['benchmarks'][region]
        if bench['coverage_ok'] and bench.get('sma120') and bench.get('close'):
            market.append(f"{label} **{'허용' if bench['regime_bullish'] else '차단'}** "
                          f"({bench['close']/bench['sma120']-1:+.1%})")
        else:
            market.append(label+' 미확인')
    lines = [f"![마감 노트 {b['as_of']} · KODEX 200 최근 60거래일]({BASE}/close.svg)",'',
             f"**{b['as_of']} 종가** · {b['created_at'][5:16].replace('T',' ')} KST 기록 · {coverage}",'',
             ' / '.join(market)+' · 지역 지수 120일선 대비','',
             f"[전체 관심목록 {len(items)}종목]({BASE}/watch.md)　 [검증 결과](docs/tasks/T-205.md)　 "
             "[수집 상태](https://github.com/leobox/YNYM/actions/workflows/early-inception-forward.yml)",'',
             '## 일반계좌 · '+('신규 진입 차단' if stock['regime_evaluation']['blocked'] else '기존 시장 조건 통과'),'',
             f"**등록·갱신 {len(new)}**　 **지지·재돌파 {ready}**　 **장후 공시 경로 {len(event) if b['dart_ok'] else '미확인'}**",'',
             '> 관찰 전용입니다. 2021~25년 지지·재돌파의 비용 후 5일 승률은 43.28%로 추천 기준에 미달했습니다.','']
    focus = focus[:5]
    fresh = fresh[:min(3,5-len(focus))]
    shown = focus+fresh
    if focus:
        lines += ['### 지지·재돌파 또는 관련 공시','',*watch_table(b,focus[:5]),'']
    else:
        lines += ['지지·재돌파가 없습니다.','']
    if fresh:
        lines += ['### 새로 등록하거나 갱신한 종목','',*watch_table(b,fresh[:3]),'']
    lines += ['등록 당일·대금 10배 이상은 추격 제외. 장후 실적·계약 원공시는 호재 여부를 직접 확인하세요.','']
    if not stock['regime_evaluation']['blocked']:
        legacy = stocks(stock,[])
        lines += ['기존 전략 · '+(' / '.join(link(x['code'],x['name'])+' '+x['label'] for x in legacy) or '없음'),'']
    lines += pension(sector,[dict(r,code=c) for c,r in shown])
    lines += ['','<details><summary>공개 후 5거래일 성과와 체결 가정</summary>','',
              '| 경로 | 신호 / 완료 | 승률 · 평균 순손익 |','|:---|---:|---:|']
    for tag in ('지지','재돌파','장후'):
        m = results['stats'][tag]
        perf = f"{m['win']:.1%} · {m['mean']:+.2%}" if m['n'] else '미판정'
        lines.append(f"| {tag} | {m['signals']} / {m['n']} | {perf} |")
    lines += ['', '다음 거래일 08시 전 커밋만 평가합니다. 가격 경로는 전일 종가 이하, 장후 공시 경로는 다음 시가 갭 +8% 이하를 가정합니다. '
              '5거래일째 종가 기준이며 미체결은 대체하지 않습니다. 실제 계좌와 연결하지 않습니다.','',
              f'[건별 결과]({BASE}/outcomes.json) · [산정 기준](docs/tasks/T-205-protocol.md)','','</details>']
    return '\n'.join(lines)


def publish(path,root,b,results,stock,sector):
    src = path.read_text(encoding='utf-8-sig')
    if src.count(START)!=1 or src.count(END)!=1 or src.index(START)>src.index(END):
        raise ValueError('CLOSE_WATCH markers')
    body = (render(root,b,results,stock,sector) if b else
            '## 마감 노트 · 갱신 보류\n\n당일 자료 검증에 실패했습니다. 아래 기록의 기준일을 확인하세요.')
    path.write_text(src.split(START)[0]+START+'\n'+body+'\n'+END+src.split(END)[1], encoding='utf8')
