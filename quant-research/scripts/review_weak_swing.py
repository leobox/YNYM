"""T-207 retrospective diagnostics, no remote data and no live seals written."""
from datetime import datetime
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys

QR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(QR))
from research.weak_swing import evaluate, rank_one
from research.memory_watch import metrics, outcome
from scripts.close_watch import HISTORY, KST, commits, read, source

LAST = '2026-12-24'


def run(cache):
    master = read(HISTORY/'T-205/runs'/(LAST+'.json'))
    days = master['calendar']
    inputs = {}

    @lru_cache(None)
    def prices(c):
        raw = cache/(c+'.xml')
        digest = sha256(raw.read_bytes()).hexdigest()
        expected = master['market_hash'] if c == '069500' else master['hashes'][c]
        if digest != expected:
            raise ValueError('chart mismatch '+c)
        inputs[c] = digest
        frame = source.fetch(c, cache)[0]
        return {str(i.date()):[r.Open,r.High,r.Low,r.Close] for i,r in frame.iterrows()
                if r.Volume > 0 and 0 < r.Low <= min(r.Open,r.Close) <= max(r.Open,r.Close) <= r.High}

    if sorted(prices('069500')) != days:
        raise ValueError('calendar mismatch')
    result = dict(status='RETROSPECTIVE_ONLY', inputs=inputs, sessions={}, rows=[])
    for t, start in [(110,'2026-12-14'),(150,'2026-11-06')]:
        folder = HISTORY/f'T-{t}/runs'
        stamps = commits(folder)
        for day in [d for d in days if start <= d <= LAST]:
            path = folder/(day+'.json')
            data = read(path)
            sha, stamp = stamps[day]
            original = json.loads(subprocess.check_output(
                ['git','show',sha+':'+path.relative_to(QR.parent).as_posix()],cwd=QR.parent))
            after = days[days.index(day)+1:]
            fetched = datetime.fromisoformat(data['fetched_at']).astimezone(KST)
            issues = []
            if data != original:
                issues.append('changed')
            if fetched < datetime.fromisoformat(day+'T20:00:00+09:00'):
                issues.append('early')
            if after and max(fetched,stamp) >= datetime.fromisoformat(after[0]+'T08:00:00+09:00'):
                issues.append('late')
            if t == 110:
                assert data['regime_evaluation']['reason']=='KODEX200_BELOW_SMA120'
                picks = []
                for category in ('early_inception','early_contraction'):
                    candidates = data['blocked_observations'][category]
                    assert len(candidates) == data['evaluation_meta']['technical_pass_counts'][category]
                    picks.extend(dict(x,track=category) for x in candidates)
            else:
                assert data['result']['benchmarks']['KR']['regime_bullish'] is False
                pick = rank_one(data)
                picks = [pick] if pick else []
            result['sessions'][f'{t}/{day}'] = dict(n=len(picks),issues=issues)
            for x in picks:
                c = x['code']
                flags = list(issues)
                if c not in master['hashes']:
                    flags.append('no_chart')
                    status = dict(status='missing')
                else:
                    series = prices(c)
                    if series.get(day,[None])[-1] != x['close']:
                        flags.append('price_mismatch')
                    future = [series.get(d) for d in after]
                    status = evaluate(x,future) if t==150 else outcome(x['close'],future)
                result['rows'].append(dict(day=day,code=c,name=x['name'],track=x['track'],
                                           issues=flags, **status))
    result['usable'] = {tag:metrics([r for r in result['rows'] if r['track']==tag and not r['issues']])
                        for tag in ('early_inception','early_contraction','약세장 단기')}
    return result


if __name__ == '__main__':
    report = run(Path(sys.argv[1]))
    Path(sys.argv[2]).write_text(json.dumps(report, ensure_ascii=False,indent=2,allow_nan=False)+'\n',
                                 encoding='utf8')
