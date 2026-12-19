"""Offline workflow and time-boundary regressions for T-196."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pandas as pd
import pytest

QR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(QR))
from research.next_session import trend_watch
from scripts.next_session_brief import (stocks, funds, overlap, render, publish,
                                        receipt, START, END)
from scripts.run_sector_v1_observation import constituent_weights
from scripts.compare_next_session import simulate

DAY = '2026-12-18'


def test_weights_keep_unknowns_and_do_not_use_performance_date():
    data = {'itemCode':'123456', 'navPerformanceReferenceDate':DAY,
            'etfTop10MajorConstituentAssets':[dict(itemCode='001111',etfWeight=x)
                                               for x in ['20.65%',None,'101%','NaN%','-1%','1.23']]}
    payload = json.dumps(data).encode()
    got = constituent_weights(payload,'123456','ts')
    assert got['holdings_as_of'] is None and got['received_at']=='ts'
    assert [r['weight_pct'] for r in got['top10']] == [20.65,None,None,None,None,None]
    with pytest.raises(ValueError):
        constituent_weights(payload,'654321','ts')


def test_prefix_trend_and_negative_controls():
    days = pd.bdate_range('2025-01-01',periods=130)
    c = pd.Series(range(2000,2130),index=days)
    x = pd.DataFrame(dict(Close=c,High=c+10,Low=c-10,Volume=1_000_000))
    def run(x):
        return trend_watch({'000001':x},{'000001':'A'},days[124])
    before = run(x.iloc[:125])
    assert before and not run(x.iloc[:124])
    x.loc[days[125]:,'Close'] *= 100
    assert run(x) == before
    x.loc[days[124],'Volume'] = 0
    assert not run(x)
    x.loc[days[124],'Volume'] = 1_000_000
    x.loc[days[124],'Close'] *= 2
    assert not run(x)


def test_stock_priority_cap_and_blocks():
    r = dict(code='000001',prior_h20=110)
    blocked = dict(early_inception=[r],early_contraction=[r,dict(r,code='000002')])
    s = dict(regime_evaluation={'blocked':True},blocked_observations=blocked)
    t = [dict(code=c,ret20=.1,ma20=100) for c in ['000003','000004']]
    result = stocks(s,t)
    assert [x['code'] for x in result]==['000001','000002','000003']
    assert all('차단' in x['label'] for x in result)
    s['regime_evaluation']['blocked'] = False
    s['strategies'] = {k:dict(candidates=[]) for k in blocked}
    assert stocks(s,[]) == []


def test_fund_priority_screen_and_overlap():
    base = dict(region='KR',name='fund',region_coverage_ok=True,is_observed=True,
                regime_bullish=True,close=20,sma60=15,eval_date=DAY)
    rows = [dict(base,sector=str(i),code=f'{i:06}',rs20=i/10) for i in range(1,5)]
    e = dict(as_of=DAY,unlisted_frozen_codes=[],pension_screen_codes=[x['code'] for x in rows[:3]],
             result=dict(observations=rows,benchmarks={},weekly_rebalance_confirmed=True,
                         weekly_candidates_b_v11=[dict(code='000001',rank=1)]),
             constituent_snapshot={'KR:1':[dict(code='005930')],'KR:3':[dict(code='005930')]},
             constituent_weights={'000001':dict(top10=[dict(code='005930',weight_pct=10)])})
    found = funds(e)
    assert [x['code'] for x in found]==['000001','000003']
    picks = [dict(name='test',code='005930',close=10,detail='',label='')]
    msg = overlap(picks,found,e)
    assert '10.00%' in msg and '공통 1종목' in msg and '비중 미제공' in msg
    assert '공통 1종목' not in render('2026-12-17',picks,DAY,found,e)
    e['result']['weekly_rebalance_confirmed']=False
    rows[2]['regime_bullish']=False
    assert funds(e)[0]['code']=='000002'
    e['pension_screen_codes']=[]
    with pytest.raises(ValueError):
        funds(e)


def test_failure_removes_stale_candidates(tmp_path):
    path=tmp_path/'README.md'
    path.write_text('start'+START+'stale'+END+'end')
    body = render(None,None,None,None,None)
    publish(path,body)
    publish(path,body)
    assert path.read_text(encoding='utf8')=='start'+START+'\n'+body+'\n'+END+'end'
    assert '후보 없음' not in body
    for state in ['SKIPPED','ERROR','OK']:
        path.write_text(json.dumps(dict(as_of='2000-01-01',status=state)))
        with pytest.raises(ValueError):
            receipt(path, {'OK'})


def test_next_open_nonfill_cost_and_budget():
    days=pd.bdate_range('2025-01-06',periods=4)
    def bar(px):
        return SimpleNamespace(Open=px,Close=px,Volume=10,weak=False,atr=1)
    data={'A':dict(zip(days,map(bar,[10,20,30,40])))}
    def run(**kw):
        return simulate(data,days,[['A'],[],[],[]],**kw)
    assert run()['net_pct'] > run(lag=2)['net_pct'] > 0
    assert run()['net_pct'] > run(cost=2)['net_pct']
    data['A'][days[1]].Volume=0
    assert run()['trades']==0
    data['A'][days[1]]=bar(1000)
    assert run()['trades']==0
    data['A'][days[1]]=bar(20)
    data['153130']={d:bar(100) for d in days}
    assert run(park=True)['parking_fills']>0
