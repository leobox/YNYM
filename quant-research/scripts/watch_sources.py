"""Read-only public snapshots. Daily chart cache is for local reproductions only."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import re
from time import sleep

from bs4 import BeautifulSoup
import pandas as pd
import requests
from research.sector_v1.public_observer import is_eligible_kr_common_constituent


def get(url, **params):
    for attempt in range(3):
        try:
            r = requests.get(url, params=params, timeout=12)
            r.raise_for_status()
            return r
        except requests.RequestException:
            if attempt == 2:
                raise
            sleep(1 + attempt)


def eligible(c, name):
    return (not c.startswith('9') and c != '088980'
            and is_eligible_kr_common_constituent(c, name))


def liquid(market, day):
    names = {}
    page = 1
    while True:
        part = get('https://m.stock.naver.com/api/stocks/marketValue/'+market,
                   page=page, pageSize=100).json()
        if part['page'] != page or not part['stocks'] or page > 50:
            raise ValueError('invalid market page')
        for r in part['stocks']:
            code, name = r['itemCode'], r['stockName']
            if (r['stockEndType'] == 'stock' and eligible(code, name)
                    and (r.get('localTradedAt') or '')[:10] == day):
                amount = r.get('accumulatedTradingValueRaw') or str(r['accumulatedTradingValue']).replace(',', '')
                if str(amount).isdigit():
                    names[code] = (int(amount), name)
        if page * part['pageSize'] >= part['totalCount']:
            break
        page += 1
    if len(names) < 150:
        raise ValueError('incomplete market')
    return {c: names[c][1] for c in sorted(names, key=lambda c: (-names[c][0], c))[:150]}


def fetch(c, cache=None):
    path = cache / (c+'.xml') if cache else None
    raw = path.read_bytes() if path and path.exists() else get(
        'https://fchart.stock.naver.com/sise.nhn', symbol=c, timeframe='day',
        count=400, requestType=0).content
    bars = [r.split('|') for r in re.findall(r'<item data="([0-9|]+)"', raw.decode('cp949', 'replace'))]
    if not bars or f'symbol="{c}"'.encode() not in raw:
        raise ValueError('empty or mismatched chart')
    df = pd.DataFrame(bars, columns=['day','Open','High','Low','Close','Volume'])
    df.index = pd.to_datetime(df.pop('day'), format='%Y%m%d')
    if not df.index.is_monotonic_increasing or not df.index.is_unique:
        raise ValueError('invalid calendar')
    if path and not path.exists():
        path.write_bytes(raw)
    return df.astype(float), sha256(raw).hexdigest()


def charts(names, cache=None):
    def one(code):
        try:
            return code, fetch(code, cache)
        except (ValueError, requests.RequestException):
            return code, None
    with ThreadPoolExecutor(4) as pool:
        return dict(pool.map(one, sorted(names)))


def normalize(name):
    return re.sub(r'\s+', '', name).casefold()


def disclosures(day, names):
    mapping = {}
    for code, name in names.items():
        mapping.setdefault(normalize(name), []).append(code)
    rows, seen = {}, []
    page = 1
    stamp = day.replace('-', '.')
    while True:
        raw = get('https://dart.fss.or.kr/dsac001/mainAll.do', selectDate=stamp, currentPage=page)
        soup = BeautifulSoup(raw.content, 'html.parser', from_encoding='utf-8')
        info = soup.select_one('.pageInfo')
        m = re.search(r'\[(\d+)/(\d+)\].*?총\s*([\d,]+)건', info.get_text(strip=True) if info else '')
        if not m or int(m[1]) != page or page > 100:
            raise ValueError('incomplete DART page')
        for tr in soup.select('table.tbList tr')[1:]:
            cells = tr.select('td')
            if len(cells) < 5:
                raise ValueError('DART day')
            link = cells[2].select_one('a')
            num = re.search(r'rcpNo=(\d{14})', link['href'])[1]
            seen.append(num)
            if cells[4].get_text(strip=True) != stamp:
                continue
            name = cells[1].select_one('a').get_text(strip=True)
            codes = mapping.get(normalize(name), [])
            title = ' '.join(link.get_text(' ', strip=True).split())
            time = cells[0].get_text(strip=True)
            if len(codes) != 1 or not re.search('잠정|단일판매|공급계약|타법인주식', title):
                continue
            if not re.fullmatch(r'[0-2][0-9]:[0-5][0-9]', time):
                raise ValueError('DART timestamp')
            event = (time > '15:30' and bool(re.search('잠정.*실적|공급계약체결', title))
                     and not re.search('정정|첨부|취소|해지|철회|변경', title))
            rows.setdefault(codes[0], []).append(dict(time=time, title=title, receipt=num, event=event))
        if page == int(m[2]):
            if not any(n.startswith(day.replace('-', '')) for n in seen) or len(seen) != int(m[3].replace(',', '')):
                raise ValueError('incomplete DART list')
            return rows
        page += 1
