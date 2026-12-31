"""T-208 · The market-open instructions must agree with the sealed 5-day evaluator."""
from pathlib import Path
import sys

import pytest

QR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(QR))
from research.weak_swing import evaluate
from scripts.watch_display import missed_open, operating_lines, planned_session, swing_lines

PICK = dict(code='006260', name='LS', sector='전력설비', stock_rs=.114597,
            close=237500, floor=219400)
DAY = '2026-12-24'


@pytest.mark.parametrize('opening,low,row,word,result', [
    (240000, 238000, '237,500원 초과', '당일 취소', 'unfilled'),
    (240000, 237500, '237,500원 초과', '237,500원에 모의 매수', 237500),
    (237500, 232000, '219,400원 초과 ~ 237,500원 이하', '시가에 모의 매수', 237500),
    (235000, 215000, '219,400원 초과 ~ 237,500원 이하', '시가에 모의 매수', 235000),
    (219400, 216000, '219,400원 이하', '반등해도 진입하지 않음', 'gap_invalid'),
    (210000, 208000, '219,400원 이하', '당일 취소', 'gap_invalid'),
])
def test_each_instruction_matches_evaluator(opening, low, row, word, result):
    lines = swing_lines(PICK, DAY)
    assert sum(line.startswith('|') and row in line and word in line for line in lines) == 1
    bars = [(opening, 242000, low, 241000)] + [(235000, 242000, 215000, 241000)]*4
    actual = evaluate(PICK,bars)
    if isinstance(result, str):
        assert actual['status'] == result
    else:
        assert actual['status'] == 'completed'
        assert actual['entry'] == result and actual['sessions'] == 5


def test_date_estimates_are_display_only():
    assert planned_session(DAY) == '12월 28일(월)'
    assert planned_session(DAY,5) == '1월 5일(화)'
    assert planned_session('2026-12-30') == '1월 4일(월)'
    assert planned_session('2027-02-05') == '2월 10일(수)'
    assert planned_session('2027-12-30') is None
    assert planned_session('2027-12-27') is None
    assert planned_session('2028-01-04') is None


def test_price_instructions_come_from_current_candidate():
    pick = dict(PICK, close=15200, floor=13425.5, name='테스트',code='000100')
    text = '\n'.join(swing_lines(pick,'2028-01-04'))
    assert '전일 종가 15,200원' in text and '13,425.5원 이하' in text
    assert '237,500' not in text and '다음 거래일 시가' in text
    assert '10분' in text and '현재가' in text and '별도 손절 없음' in text
    assert '5거래일째' in text and '예정' not in text


def test_samsung_open_and_missed_price_are_separate():
    import json
    folder = QR/'data/research/T-207'
    def snapshot(day):
        return json.loads((folder/'runs'/f'2026-12-{day}.json').read_bytes())
    pick = snapshot(29)['signals'][0]
    text = '\n'.join(swing_lines(pick, '2026-12-29'))
    assert '1,397,350원 초과 ~ 1,465,000원 이하' in text
    assert '오늘 저가' in text and '따라 사는 신호는 없습니다' in text
    review = snapshot(30)
    assert evaluate(pick, [review['bars'][pick['code']]])['status'] == 'unfilled'
    row = dict(pick, day='2026-12-29', status='unfilled', published='2026-12-30T03:58:27+09:00')
    recap = '\n'.join(missed_open(review, [row]))
    assert '삼성바이오로직스 미체결' in recap and '15,000원' in recap
    assert '+7.22%' in recap and '5일 모의 성과에는 포함하지 않습니다' in recap
    for change in (dict(status='late'), dict(status='pending'), dict(day='2026-12-28'),
                   dict(published=None), dict(close=1480000)):
        assert not missed_open(review, [dict(row, **change)])
    assert not missed_open(review, [row, row])
    for invalid in (None, [0]*4, [1481000, 1612000, 1480000, float('nan')]):
        assert not missed_open(dict(review, bars={pick['code']:invalid}), [row])
    down = dict(review, bars={pick['code']:[1500000,1510000,1480000,1485000]})
    assert '-1.00%' in '\n'.join(missed_open(down,[row]))


def test_breakout_wait_and_etf_have_different_prices():
    stock = dict(strategies=dict(early_inception=dict(candidates=[PICK])))
    breakout = dict(PICK, prior_h20=220000)
    wait = dict(breakout, code='000100', name='관찰', close=200000)
    weekly = dict(code='123450',name='예시',sector='산업',signal_close=20000,
                  e1_check_lower_exclusive_sma20=19000,e1_check_upper_inclusive=20300)
    text = '\n'.join(operating_lines(stock,[breakout,wait],[weekly]))
    assert '전일 종가 237,500원' in text and '다음 시가에 모의 매수' in text
    assert '전일 종가 200,000원' in text and '시가 매수 없음' in text
    assert '전일 종가 20,000원' in text and '현재가를 한 번만' in text
    assert '19,000원 초과 ~ 20,300원 이하' in text
