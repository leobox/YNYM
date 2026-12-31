"""T-207. One conditional, independent 5-session observation during a KR market block."""
from decimal import Decimal
from math import isfinite

from research.memory_watch import outcome
from research.sector_v1.public_observer import is_eligible_kr_common_constituent


def positive(value):
    return isinstance(value, (float, int)) and isfinite(value) and value > 0


def morning_band(signal):
    """T-221. Freeze the one-check bounds from the preceding close only."""
    floor, close = signal.get('floor'), signal.get('close')
    if (not all(type(x) in (int, float) and positive(x) for x in (floor, close))
            or floor >= close):
        raise ValueError('invalid morning reference prices')
    cap = float(Decimal(str(close)) * Decimal('1.02'))
    if not isfinite(cap):
        raise ValueError('invalid morning cap')
    return dict(rule='morning_once_v1', lower_exclusive=floor, upper_inclusive=cap)


def morning_decision(signal, opening, first_quote=None):
    """Evaluate one observation. An open by itself cannot establish a fill."""
    band = morning_band(signal)
    if 'morning' in signal and signal['morning'] != band:
        raise ValueError('inconsistent morning rule')
    for price, missing, outside in ((opening, 'missing_open', 'skip_open'),
                                    (first_quote, 'missing_quote', 'skip_quote')):
        if type(price) not in (int, float) or not positive(price):
            return missing
        if not band['lower_exclusive'] < price <= band['upper_inclusive']:
            return outside
    return 'review'


def rank_one(sector):
    """Rank only from same-session T-150 facts. Execution data can veto, never rerank."""
    result = sector['result']
    bench = result['benchmarks']['KR']
    day = sector['as_of']
    if (sector['status'] != 'OK' or bench.get('coverage_ok') is not True
            or bench.get('regime_bullish') is not False or not positive(bench.get('close'))
            or not positive(bench.get('sma120')) or bench['close'] >= bench['sma120']):
        return None
    choices = []
    for x in result['observations']:
        if (x['region'] != 'KR' or x['eval_date'] != day or not x['region_coverage_ok']
                or not x['is_entry_qualified'] or not x['is_observed']
                or x['code'] in sector.get('unlisted_frozen_codes', [])
                or not positive(x['rs20'])):
            continue
        leader = (x.get('leader_observation') or {}).get('leader')
        if not leader or not leader.get('is_stock_qualified'):
            continue
        c = leader['code']
        if (c.startswith('9') or c == '088980'
                or not is_eligible_kr_common_constituent(c, leader['name'])
                or not positive(leader.get('rs20_vs_sector_improvement_5d'))
                or not all(positive(leader.get(k)) for k in ['close','sma20','sma60','atr20','rs20_vs_sector'])
                or leader['close'] <= max(leader['sma20'],leader['sma60'])
                or leader['close'] > leader['sma20'] + 2*leader['atr20']):
            continue
        choices.append(dict(code=c, name=leader['name'], sector=x['sector'], etf=x['code'],
                            sector_rs=x['rs20'], stock_rs=leader['rs20_vs_sector'],
                            improvement=leader['rs20_vs_sector_improvement_5d'],
                            floor=leader['sma20'], close=leader['close'], track='약세장 단기'))
    return min(choices,key=lambda x:(-x['sector_rs'],x['code'],x['etf']),default=None)


def decide(book, stock, sector):
    day = book['as_of']
    regime = stock['regime_evaluation']
    if not regime['blocked'] or regime.get('reason') != 'KODEX200_BELOW_SMA120':
        return 'inactive', None
    proxy = regime.get('kodex200', {})
    bench = sector['result']['benchmarks']['KR']
    if (sector['as_of'] != day or stock['as_of'] != day or proxy.get('as_of') != day
            or proxy.get('code') != '069500' or not positive(proxy.get('close'))
            or proxy['close'] != bench.get('close') or sector['status'] != 'OK'
            or not bench.get('coverage_ok') or bench.get('regime_bullish') is not False
            or not positive(bench.get('sma120')) or bench['close'] >= bench['sma120']):
        return 'unverified', None
    pick = rank_one(sector)
    if not pick:
        return 'empty', None
    c = pick['code']
    bar = book['bars'].get(c)
    quality = sector.get('constituent_data_quality',{}).get(c,{})
    if (not bar or bar[3] != pick['close'] or not book['hashes'].get(c)
            or not book['names'].get(c) or quality.get('last_date') != day):
        return 'unverified', None
    return 'review', pick


def evaluate(signal, bars):
    if bars and bars[0] and bars[0][0] <= signal['floor']:
        return dict(status='gap_invalid')
    return outcome(signal['close'], bars)
