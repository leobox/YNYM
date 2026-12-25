"""T-206 · exercise the decision panel without changing any forward books."""
from copy import deepcopy
import json
from pathlib import Path
import sys

import pytest

QR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(QR))
from scripts import watch_display as view

DAY = '2026-12-24'
HISTORY = QR/'data/research'


def read(path):
    return json.loads(path.read_bytes())


@pytest.fixture
def records():
    def book(t):
        return read(HISTORY/f'T-{t}/runs/{DAY}.json')
    return book(205), book(110), book(150)


def test_first_screen_and_no_seal_mutation(records, tmp_path):
    b, s, e = records
    before = deepcopy(records)
    results = read(HISTORY/'T-205/outcomes.json')
    page = tmp_path/'README.md'
    page.write_text(view.START+view.END+'legacy')
    view.publish(page,tmp_path,b,results,s,e)
    first = page.read_bytes()
    view.publish(page,tmp_path,b,results,s,e)
    assert first == page.read_bytes() and records == before
    front, details = first.decode().split('<details>',1)
    assert '신규 진입 없음' in front and '신규 편입 없음' in front
    assert '이글루' in front and '12,270원' in front and '3,690원' in front
    assert 'SK디스커버리' not in front and 'AI전력핵심설비' not in front
    assert 'SK디스커버리' in (tmp_path/'watch.md').read_text(encoding='utf8')
    assert 'AI전력핵심설비' in details and '-23.5%' in details and '46.52%' in details
    assert 'legacy' in details


def test_wait_only_while_support_intact(records,tmp_path):
    b, _, _ = records
    c = '067920'
    folder = tmp_path/'runs'
    folder.mkdir()
    row = b['watch'][c]
    assert view.support_wait(tmp_path,b,c,row) == (12270,3690,3)
    for age, day in enumerate(['2026-12-28','2026-12-29','2026-12-30'],1):
        (folder/(b['as_of']+'.json')).write_text(json.dumps(b))
        b['as_of'] = day
        b['calendar'].append(day)
        row.update(age=age,stage='유지')
        b['bars'][c][2] = 12270
        waiting = view.support_wait(tmp_path,b,c,row)
        if age == 3:
            assert waiting is None
        else:
            assert waiting[-1] == 3-age
            b['bars'][c][2] = 12269
            assert view.support_wait(tmp_path,b,c,row) is None
            b['bars'][c][2] = 12270
    row.update(age=2,latest='2026-12-28')
    (folder/'2026-12-29.json').unlink()
    assert view.support_wait(tmp_path,b,c,row) is None


def test_new_registration_needs_body_not_only_turnover(records, tmp_path):
    b, _, _ = records
    b['bars']['067920'][0] = 13000
    assert view.monitoring(tmp_path,b,view.ranked(b),set()) == ([],[])


def test_event_does_not_override_market_filter(records, tmp_path):
    b,s,e = records
    b['signals'] = [dict(code='006120',track='장후')]
    filing = b['watch']['006120']['filings'][0]
    filing.update(title='잠정실적',event=True)
    b['dart_ok'] = True
    notes,_ = view.monitoring(tmp_path,b,view.ranked(b),set())
    text = '\n'.join(notes)
    assert '잠정실적' in text and '기재정정' not in text and '가상' in text
    assert view.stock_plan(s)[2] == [] and view.pension_plan(e)[2] == []
    b['dart_ok'] = False
    assert '잠정실적' not in str(view.monitoring(tmp_path,b,view.ranked(b),set()))


def test_stocks_wait_vs_breakout(records):
    _,s,_ = records
    pick = s['blocked_observations']['early_contraction'][1]
    s['regime_evaluation']['blocked'] = False
    assert view.stock_plan(s)[0].startswith('🔴')
    s['strategies']['early_contraction']['candidates'] = [pick]
    assert view.stock_plan(s)[0].startswith('🟡')
    s['strategies']['early_inception']['candidates'] = [pick]
    action,_,picks = view.stock_plan(s)
    assert action.startswith('🟢') and len(picks)==1
    assert '다음 시가' in str(view.operating_lines(s,picks,[]))
    s['regime_evaluation']['blocked'] = True
    assert not view.stock_plan(s)[2]


def test_etf_gate_is_regional_weekly_and_screened(records):
    _,s,e = records
    result = e['result']
    x = next(x for x in result['observations'] if x['code']=='487240')
    cand = dict(x, e1_check_lower_exclusive_sma20=26500, e1_check_upper_inclusive=28000,
                reference_qty_30m_krw=12)
    result['weekly_candidates_b_v11'] = [cand]
    result['benchmarks']['US'].update(regime_bullish=True,close=30000)
    assert '주간 선정 대기' in view.pension_plan(e)[0]
    result['weekly_rebalance_confirmed'] = True
    assert not view.pension_plan(e)[2]
    result['benchmarks']['KR'].update(regime_bullish=True,close=100000)
    x['regime_bullish'] = True
    picks = view.pension_plan(e)[2]
    assert picks == [cand]
    text = str(view.operating_lines(s,[],picks))
    assert '26,500원 초과' in text and '28,000원 이하' in text
    cand['reference_qty_30m_krw'] = 0
    assert not view.pension_plan(e)[2]
    cand['reference_qty_30m_krw'] = 12
    e['pension_screen_codes'].remove('487240')
    assert not view.pension_plan(e)[2]
    e['pension_screen_codes'] = []
    assert '보류' in view.pension_plan(e)[0]
