"""No network. Use sealed sessions and explicit negative controls."""
from copy import deepcopy
from datetime import datetime
from pathlib import Path
import sys

import pandas as pd
import pytest

QR = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(QR))
from research.weak_swing import decide, evaluate, rank_one
from scripts import close_watch as app
from scripts.compare_weekly_gates import rankings
from scripts.watch_display import pension_plan, render


@pytest.fixture
def records():
    def one(n):
        return app.read(app.HISTORY/f'T-{n}/runs/2026-12-24.json')
    return one(205), one(110), one(150)


def test_blocked_market_can_review_one_but_cannot_unlock_pension(records):
    b,s,e = records
    before = deepcopy(records)
    state, pick = decide(b,s,e)
    assert state == 'review' and pick['code']=='006260'
    assert pick['floor']==219400 and pick['close']==237500
    assert not pension_plan(e)[2] and records == before
    s['regime_evaluation']['blocked'] = False
    assert decide(b,s,e)==('inactive',None)
    s['regime_evaluation'].update(blocked=True, reason='NO_DATA')
    assert decide(b,s,e)==('inactive',None)


def test_rank_controls_and_no_replacement(records):
    b,s,e = records
    rows = e['result']['observations']
    top = next(x for x in rows if x['code']=='487240')
    second = next(x for x in rows if x['code']=='434730')
    second['leader_observation']['leader']['rs20_vs_sector_improvement_5d'] = .02
    b['bars']['006260'][3] += 1
    assert decide(b,s,e)==('unverified',None)
    b['bars']['006260'][3] -= 1
    rows.reverse()
    assert rank_one(e)['code']=='006260'
    top['leader_observation']['leader']['rs20_vs_sector_improvement_5d'] = 0
    assert rank_one(e)['code']==second['leader_observation']['leader']['code']
    second['is_entry_qualified'] = False
    assert decide(b,s,e)==('empty',None)
    e['result']['benchmarks']['KR']['coverage_ok'] = False
    assert decide(b,s,e)==('unverified',None)


def test_order_window_and_limit_lock():
    signal = dict(floor=95,close=100)
    assert evaluate(signal,[])['status']=='pending'
    assert evaluate(signal,[None])['status']=='missing'
    assert evaluate(signal,[(95,120,92,110)])['status']=='gap_invalid'
    assert evaluate(signal,[(105,108,101,106)])['status']=='unfilled'
    assert evaluate(signal,[(130,)*4])['status']=='limit_up'
    assert evaluate(signal,[(110,115,100,104)]*5)['entry']==100
    assert evaluate(signal,[(97,115,95,104)]*5)['entry']==97
    assert evaluate(signal,[(97,115,95,104)]*4+[(72,)*4])['status']=='carry'


def test_seal_reuse_late_and_completed_ledger(records,tmp_path,monkeypatch):
    b,s,e = records
    # The journal's own creation time also counts towards the publication deadline.
    class FixtureClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(b['created_at']).astimezone(tz)

    monkeypatch.setattr(app, 'datetime', FixtureClock)
    monkeypatch.setattr(app,'QR',tmp_path/'quant-research')
    folder = tmp_path/'T-207'
    monkeypatch.setattr(app,'commits',lambda p:{})
    sealed, stats = app.swing_journal(folder,b,s,e,{})
    first = folder/'runs/2026-12-24.json'
    raw = first.read_bytes()
    assert stats['signals']==1 and stats['n']==0
    assert sealed['signals'][0]['morning']['upper_inclusive'] == 242250
    assert sealed==app.swing_journal(folder,b,s,e,{})[0] and raw == first.read_bytes()
    text = render(tmp_path,b,app.read(app.ROOT/'outcomes.json'),s,e,(sealed,stats))
    front = text.split('<details>')[0]
    assert 'LS 조건부 검토' in front and '신규 편입 없음' in front and '219,400원' in front
    assert '신규 진입 없음' not in front and '이글루' in front
    files = [first]
    calendar = list(b['calendar'])
    for day in ['2026-12-28','2026-12-29','2026-12-30','2027-01-04','2027-01-05']:
        calendar.append(day)
        path = first.parent/(day+'.json')
        app.write(path,dict(calendar=calendar,bars={'006260':[235000,240000,230000,238000]},signals=[]))
        files.append(path)
    monkeypatch.setattr(app.subprocess,'check_output',lambda *a,**k:raw)
    stamps = {'2026-12-24':('sha',datetime.fromisoformat('2026-12-28T07:59:59+09:00'))}
    assert app.ledger(files[:-1],stamps,swing=True)['rows'][0]['status']=='pending'
    row = app.ledger(files,stamps,swing=True)['rows'][0]
    assert row['status']=='completed' and row['morning_status']=='missing_quote'
    stamps['2026-12-24'] = ('sha',datetime.fromisoformat('2026-12-28T08:00:00+09:00'))
    assert app.ledger(files,stamps,swing=True)['rows'][0]['status']=='late'


def test_etf_gate_changes_only_admission_and_is_prefix_safe():
    dates = pd.bdate_range('2026-03-02',periods=10)
    bench = pd.DataFrame(dict(Close=90.,ma120=100.,ret20=0.), index=dates)
    fund = pd.DataFrame(dict(Close=105.,ma120=100.,ma60=99.,Volume=100.,ret20=range(10)),index=dates)
    f = {'m':bench,'x':fund}
    def table(mode,cut=10):
        return rankings({k:v.iloc[:cut] for k,v in f.items()},{'x':'m'},dates[:cut],mode)[0]
    assert not table('region')[-1]
    assert table('own')[-1]==table('none')[-1]==['x']
    for mode in ['region','own','none']:
        assert table(mode,7) == table(mode)[:7]
    fund.loc[dates[-1],'ma120'] = 110.
    assert not table('own')[-1] and table('none')[-1]
    fund.loc[dates[-1],'ma60'] = 106.
    assert not table('none')[-1]
