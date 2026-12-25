from datetime import datetime
from pathlib import Path
import sys

import pandas as pd
import pytest

QR = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(QR))
from research.memory_watch import features, outcome, metrics
from scripts import close_watch as app
from scripts import watch_sources as sources
from scripts import watch_display as display


def bars():
    return pd.DataFrame(dict(Open=100.,High=101.,Low=99.,Close=100.,Volume=10_000_000.),
                        index=pd.bdate_range('2022-01-01',periods=340))


def test_support_prefix_and_renewal():
    x = bars()
    x.iloc[252] = (100,110,99,108,50_000_000)
    x.iloc[253:256] = (106,108,104,105,10_000_000)
    cut = features(x.iloc[:256],x.index[:256])
    assert cut.reg.iat[252] and cut.support.iat[-1]
    assert not cut.possible.iat[252]
    x.iloc[256:] *= 10
    pd.testing.assert_frame_equal(cut,features(x,x.index).iloc[:256])
    x.iloc[254,2] = 103
    assert not features(x,x.index).support.iat[255]
    x.iloc[255,4] *= 10
    assert not features(x,x.index).possible.iat[255]


def test_rebreak_has_both_width_and_amount_checks():
    x = bars()
    x.iloc[252] = (100,118,96,106,50_000_000)
    x.iloc[253:265] = (106,108,105,107,10_000_000)
    x.iloc[265] = (108,115,106,113,30_000_000)
    assert features(x,x.index).rebreak.iat[265]
    x.iloc[265,4] *= .2
    assert not features(x,x.index).price.iat[265]
    x.iloc[265,4] *= 5
    x.iloc[264,2] = 93
    assert not features(x,x.index).price.iat[265]


def test_trade_days_and_persisted_memory():
    x = bars()
    x.iloc[245,4] = 0
    x.iloc[252:254,4] *= 6
    f = features(x,x.index)
    assert not f.reg.iat[252] and f.reg.iat[253]
    d = x.index.strftime('%Y-%m-%d').tolist()
    old = app.memory(f.iloc[:254],d[:254],None)
    assert app.memory(None,d[:313],old)['age']==59
    assert app.memory(None,d[:314],old) is None
    x.iloc[311,4] *= 6
    renewed = app.memory(features(x,x.index),d,old)
    assert renewed['latest']==d[311] and renewed['first']==d[253]


def test_two_routes_limits_cost_and_carry():
    ordinary = (108,111,100,109)
    assert outcome(100,[ordinary]*5)['entry']==100
    assert outcome(100,[ordinary]*5,True)['entry']==108
    assert outcome(100,[(109,111,100,110)],True)['status']=='unfilled'
    assert outcome(100,[(101,102,101,102)])['status']=='unfilled'
    assert outcome(100,[(129,)*4])['status']=='limit_up'
    assert outcome(100,[None])['status']=='missing'
    assert outcome(100,[ordinary]*3)['status']=='pending'
    crash = [ordinary]*4+[(77,)*4]
    assert outcome(100,crash)['status']=='carry'
    r = outcome(100,crash+[(65,70,60,67)])
    assert r['sessions']==6 and r['net']==pytest.approx(65*.99755/100.065-1)
    assert r['double'] < r['net'] < 0
    assert 'win' not in metrics([])


def test_disclosures_and_corrections(monkeypatch):
    def row(i,t,title):
        return (f'<tr><td>{t}</td><td><a>일반 주</a></td><td><a href="?rcpNo=2026122400000{i}">'
                f'{title}</a></td><td></td><td>2026.12.24</td></tr>')
    html = ('<span class="pageInfo">[1/1] [총 3건]</span><table class="tbList"><tr></tr>'
            +row(1,'16:01','[기재정정]단일판매ㆍ공급계약체결')+row(2,'15:30','잠정실적')
            +row(3,'16:50','연결재무제표기준영업(잠정)실적')+'</table>')
    monkeypatch.setattr(sources,'get',lambda *a,**k:type('R',(),dict(content=html.encode())))
    assert [r['event'] for r in sources.disclosures('2026-12-24',{'a':'일반주'})['a']]==[False,False,True]
    assert not sources.disclosures('2026-12-24',{'a':'일반주','b':'일반주'})
    assert not sources.eligible('950160','외국주')


def test_no_quote_no_signal_and_stale_view(tmp_path):
    assert display.watch_table({},[])==['해당 종목 없음']
    r = dict(stage='시세 미확인',peers=[],name='A',age=1,filings=[])
    assert '미확인' in display.watch_table({},[('000000',r)])[-1]
    path = tmp_path/'README.md'
    path.write_text(display.START+'stale'+display.END+'legacy')
    display.publish(path,tmp_path,None,None,None,None)
    assert 'stale' not in path.read_text(encoding='utf8') and 'legacy' in path.read_text(encoding='utf8')


def test_late_or_missing_publication_not_scored(tmp_path,monkeypatch):
    monkeypatch.setattr(app,'QR',tmp_path/'quant-research')
    days = ['2026-12-23','2026-12-24']
    p = tmp_path/(days[0]+'.json')
    app.write(p,dict(calendar=days,signals=[dict(code='a',track='장후')],names={'a':'A'},
                     created_at=days[0]+'T20:30:00+09:00',bars={'a':[100]*4}))
    monkeypatch.setattr(app.subprocess,'check_output',lambda *a,**k:p.read_bytes())
    assert app.ledger([p],{})['rows'][0]['status']=='unverified'
    stamps = {days[0]:('sha',datetime.fromisoformat(days[1]+'T08:00:00+09:00'))}
    assert app.ledger([p],stamps)['rows'][0]['status']=='late'
    stamps[days[0]] = ('sha',datetime.fromisoformat(days[1]+'T07:59:00+09:00'))
    assert app.ledger([p],stamps)['rows'][0]['status']=='missing'
