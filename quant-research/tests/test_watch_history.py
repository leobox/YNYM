"""T-198 clock, idempotency, missing sessions, independent lanes and comparison."""
from pathlib import Path
import json
import sys
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from research import watch_history as wh
from scripts.next_session_brief import funds, overlap
from scripts.fetch_daily_history import include_unresolved


def test_turn_prefix_and_negative_controls():
    idx = pd.bdate_range('2025-01-02',periods=129)
    x = pd.DataFrame(dict(Close=[100]*96+[94]*23+[101,102,103,104,102,106,90,80,70,60],
                          Volume=[10_000_000]*123+[6_000_000,12_000_000]+[1]*4),index=idx)
    x['High'], x['Low'] = x.Close+1, x.Close-1
    def rank(frame):
        return wh.turns({'A':frame},idx[124],{'A':'alpha'})
    assert rank(x) and rank(x)==rank(x.iloc[:125])
    assert wh.turn_mask(wh.indicators(x)).iloc[124]
    x.loc[idx[125]:,'Close'] = 9999
    assert rank(x)==rank(x.iloc[:125])
    x.loc[idx[123],'Volume']=11_000_000
    assert not rank(x)
    x.loc[idx[123],'Volume']=6_000_000
    x.loc[idx[121],'High']=120
    assert not rank(x)


def test_returns_and_history(tmp_path):
    days = pd.bdate_range('2026-10-01',periods=21).strftime('%Y-%m-%d').tolist()
    for i,d in enumerate(days):
        picks = wh.slim([dict(code='111111',name='first',close=100+i)]) if i in (0,1,3) else []
        wh.seal(tmp_path,'stock',d,days[:i+1],{'일반':picks},{'111111':[100,100+i,1]},d,d+'T18:00:00+09:00')
    rows = wh.evaluate(wh.load(tmp_path,'stock',days[-1]))
    assert [r['state'] for r in rows]==['신규','유지','재등장']
    assert rows[-1]['first']==days[0] and rows[-1]['change_pct']==3
    assert rows[-1]['outcomes']['20']['status']=='대기'
    for h in wh.HORIZONS:
        o=rows[0]['outcomes'][str(h)]
        assert o['entry_day']==days[1] and o['exit_day']==days[h]
        assert o['net_pct']==pytest.approx(((1+h/100)*.99755/1.00065-1)*100,abs=1e-6)
    assert wh.evaluate(wh.load(tmp_path,'stock',days[2]))[0]['outcomes']['5']['status']=='대기'
    partial=wh.load(tmp_path,'stock',days[3])
    partial.pop(days[2])
    rows=wh.evaluate(partial)
    assert rows[2]['state']=='이력 공백'
    assert rows[1]['outcomes']['1']['status']=='시가 누락'


def test_seal_no_overwrite_and_carryover(tmp_path):
    folder=tmp_path/'T-198'
    runs=tmp_path/'T-110/runs'
    runs.mkdir(parents=True)
    d='2026-12-23'
    args=[folder,'stock',d,[d],{'일반':wh.slim([dict(code='000010',name='x',market='KOSPI',close=10)])},
          {'000010':[11,10,100]},'demo']
    a=wh.seal(*args,d+'T17:00:00+09:00')
    assert wh.seal(*args,d+'T19:00:00+09:00')==a and a['delay_minutes']==90
    args[5]['000010'][0]=12
    with pytest.raises(ValueError,match='WATCH_SEAL_CHANGED'):
        wh.seal(*args,d+'T20:00:00+09:00')
    frame=pd.DataFrame([dict(code='000020',market='KOSDAQ')])
    extra, carry=include_unresolved(frame,runs)
    assert carry==['000010'] and extra.code.to_list()==['000020','000010']
    assert frame.code.to_list()==['000020']


def test_no_fill_missing_and_late():
    dates=['2026-12-23','2026-12-24']
    bars={d:{'bars':{'A':[10,11,1]}} for d in dates}
    def run(h=1,stamp='2026-12-22T23:00:00+09:00'):
        return wh.maturity('2026-12-22',stamp,'A',dates,bars,h,True)
    assert run()['net_pct']==pytest.approx((1.1*.99935/1.00065-1)*100)
    assert run(stamp='2026-12-23T09:00:00+09:00')['status']=='개장 전 관찰 불가'
    bars[dates[1]]['bars']={}
    assert run(2)['status']=='종가 누락'
    bars[dates[0]]['bars']['A'][2]=0
    assert run()['status']=='미체결'


def test_overlap_and_momentum_without_rank_change():
    def row(i,ret):
        return dict(code=str(i),sector=str(i),name='ETF',region='KR',region_coverage_ok=True,
                    eval_date='D',regime_bullish=False,is_observed=True,rs20=.5/i,
                    ret60_total=ret,close=100,sma60=90)
    rec=dict(as_of='D',unlisted_frozen_codes=[],result=dict(weekly_rebalance_confirmed=False,
             observations=[row(1,-.2),row(2,.2),row(3,.3)]),
             constituent_snapshot={'KR:1':[dict(code='A'),dict(code='B')],'KR:2':[dict(code='A'),dict(code='B')]},
             constituent_weights={'1':dict(top10=[dict(code='A',weight_pct=20),dict(code='B',weight_pct=10)]),
                                  '2':dict(top10=[dict(code='A',weight_pct=10),dict(code='B',weight_pct=22)])})
    selected=funds(rec)
    assert [x['code'] for x in selected]==['1','2']
    assert '상대 방어' in selected[0]['detail'] and '동반 상승' in selected[1]['detail']
    assert '중복 20.00%' in overlap([],selected,rec)
    rec['constituent_weights']['2']['top10'].pop()
    assert '비중 미확인' in overlap([],selected,rec)
