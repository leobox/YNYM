"""엣지 탐색기(T-063)용 야후 일봉 다년치 수신.

- 유니버스: data/vcp_snapshots/universe_*.csv 중 가장 최근 파일(실행 시점 상위 150 — 생존편향 있음)
- 종목당 1회 수신(range=3y, interval=1d), 종목 간 지연·유한 timeout·제한된 재시도
- 종목별 CSV(Open/High/Low/Close/AdjClose/Volume)는 data/daily_3y/ 에 저장(gitignore, 용량)
- 실행 manifest(수신 시각·행 수·해시·실패 종목)는 data/research/T-063/ 에 저장(추적)
- 실패를 0이나 빈 데이터로 위장하지 않는다. 주문/매수 API 없음.
"""
import re
import sys
import json
import time
import hashlib
import argparse
from concurrent.futures import ThreadPoolExecutor
import urllib.request
from pathlib import Path
from datetime import datetime, timezone, timedelta

import pandas as pd

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "quant-research"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from run_vcp_scanner import get_json, get_universe, get_universe_with_meta  # noqa: E402  (유한 timeout + 지수 backoff 재시도)
from scripts.close_window import closed_day, latest_session  # noqa: E402

SNAP_DIR = ROOT / "quant-research" / "data" / "vcp_snapshots"
DATA_DIR = ROOT / "quant-research" / "data"
OUT_DIR = DATA_DIR / "research" / "T-063"
CALL_DELAY_SEC = 0.05
# 기간에 못 미치는 신규 상장 종목은 제외하지 않고 행 수와 함께 기록만 한다(탐색기가 종목별 이력을 처리)
MIN_ROWS = {"3y": 700, "10y": 2000}
NAVER_ITEM_RE = re.compile(r'<item\s+data="(\d{8})\|([^|]+)\|([^|]+)\|([^|]+)\|([^|]+)\|([^"]+)"')


def fetch_naver_daily(code: str, count: int = 800, fetched_at: datetime | None = None, max_retries: int = 3) -> pd.DataFrame:
    url = f"https://fchart.stock.naver.com/sise.nhn?symbol={code}&timeframe=day&count={count}&requestType=0"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    raw = None
    last_err = None
    for attempt in range(max_retries):
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode("euc-kr", "ignore")
            break
        except Exception as exc:
            last_err = exc
            if attempt < max_retries - 1:
                time.sleep(0.5 * (2 ** attempt))
    if raw is None:
        raise RuntimeError(f"Naver 일봉 수신 실패 ({code}): {str(last_err)[:100]}")
    rows = []
    for ds, o_s, h_s, l_s, c_s, v_s in NAVER_ITEM_RE.findall(raw):
        dt = pd.Timestamp(datetime.strptime(ds, "%Y%m%d"))
        c = float(c_s)
        if c <= 0:
            continue
        o, h, l, v = float(o_s), float(h_s), float(l_s), float(v_s)
        if o <= 0 or h <= 0 or l <= 0:
            o = h = l = c
        if h < max(o, c):
            h = max(o, c)
        if l > min(o, c):
            l = min(o, c)
        rows.append({
            "Date": dt, "Open": o, "High": h, "Low": l,
            "Close": c, "AdjClose": c, "Volume": max(0.0, v),
        })
    if not rows:
        raise ValueError(f"Naver 일봉 없음 ({code})")
    df = pd.DataFrame(rows).drop_duplicates("Date", keep="last").set_index("Date").sort_index()
    if fetched_at is not None and len(df):
        fetched_kst = fetched_at.astimezone(KST)
        cutoff_date = (fetched_kst.date() if fetched_kst.hour >= 16
                       else (fetched_kst - timedelta(days=1)).date())
        df = df.loc[df.index.date <= cutoff_date]
    return df


def latest_universe() -> tuple[Path, pd.DataFrame]:
    files = sorted(SNAP_DIR.glob("universe_*.csv"))
    if not files:
        raise RuntimeError("universe_*.csv 없음 — run_vcp_scanner.py를 먼저 실행")
    path = files[-1]
    df = pd.read_csv(path, dtype={"code": str}, encoding="utf-8-sig")
    return path, df


def to_frame(item: dict, fetched_at: datetime | None = None) -> pd.DataFrame:
    quote = item["indicators"]["quote"][0]
    adj = item["indicators"].get("adjclose", [{}])[0].get("adjclose")
    if adj is None:
        raise ValueError("adjclose 없음")
    index = (pd.to_datetime(item["timestamp"], unit="s", utc=True)
             .tz_convert("Asia/Seoul").tz_localize(None).normalize())
    df = pd.DataFrame({"Open": quote["open"], "High": quote["high"], "Low": quote["low"],
                       "Close": quote["close"], "AdjClose": adj, "Volume": quote["volume"]}, index=index)
    df.index.name = "Date"
    # 장 마감(16:00 KST) 전이거나 자정 직후 야후가 붙이는 미확정·미래 날짜 봉을 먼저 제거한다.
    if fetched_at is not None and len(df):
        fetched_kst = fetched_at.astimezone(KST)
        cutoff_date = (fetched_kst.date() if fetched_kst.hour >= 16
                       else (fetched_kst - timedelta(days=1)).date())
        df = df.loc[df.index.date <= cutoff_date]
    # 자정(KST) 이후 야후는 아직 열리지 않은 새 거래일의 빈 봉(OHLC 전부 NaN)이나
    # 야간 정산 구간(00:00~03:41 KST) 중 Close 일부가 NaN인 미완성 봉을 끝에 붙인다.
    # 이 자리표시/미완성 끝 봉은 체결 완료 데이터가 아니므로 끝에서만 제거한다(중간 결측은 그대로 기록).
    req = df[["Open", "High", "Low", "Close", "Volume"]]
    while len(df) and req.iloc[-1].isna().any():
        df, req = df.iloc[:-1], req.iloc[:-1]
    return df


def include_unresolved(universe: pd.DataFrame, runs_dir: Path | None) -> tuple[pd.DataFrame, list[str]]:
    """Retain prices for earlier candidates that left today's ranking universe."""
    if runs_dir is None or not runs_dir.is_dir():
        return universe, []
    primary = set(universe["code"].astype(str))
    outcome_path = runs_dir.parent / "outcomes.json"
    resolved = set()
    if outcome_path.is_file():
        outcome_data = json.loads(outcome_path.read_text(encoding="utf-8"))
        resolved = {(row["signal_date"], row["strategy"], row["code"])
                    for row in outcome_data.get("resolved", [])}
    carryover = {}
    # Keep a price-only tail across quarterly universe changes. These codes are
    # appended after primary_codes is frozen and cannot enter the new ranking.
    watches = runs_dir.parent.parent / "T-198" / "stock"
    for path in sorted(watches.glob("????-??-??.json"))[-20:]:
        for group in json.loads(path.read_bytes())["groups"].values():
            for row in group:
                if row["code"] not in primary and row.get("market") in ("KOSPI", "KOSDAQ"):
                    carryover[row["code"]] = row["market"]
    run_paths = sorted(runs_dir.glob("????-??-??.json"))
    corr_dir = runs_dir / "corrections"
    if corr_dir.is_dir():
        run_paths.extend(sorted(corr_dir.glob("????-??-??.json")))
    for path in run_paths:
        record = json.loads(path.read_text(encoding="utf-8"))
        for strategy, block in record.get("strategies", {}).items():
            for pick in block.get("candidates", []):
                key = (record["as_of"], strategy, pick["code"])
                if key not in resolved and pick["code"] not in primary:
                    carryover[pick["code"]] = pick["market"]
    runs = sorted(runs_dir.glob("????-??-??.json"))
    shas = {json.loads(p.read_text(encoding="utf-8")).get("source", {}).get("manifest_sha256")
            for p in runs[-6:]} - {None}
    for path in sorted(OUT_DIR.glob("fetch_manifest_3y_*.json"), reverse=True):
        if not shas:
            break
        raw = path.read_bytes()
        hit = shas & {hashlib.sha256(raw).hexdigest(), hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()}
        if hit:
            shas -= hit
            ref = json.loads(path.read_text(encoding="utf-8"))
            for item in ref.get("files", []):
                if item["code"] in ref.get("primary_codes", []) and item["code"] not in primary:
                    carryover[item["code"]] = "KOSDAQ" if item["symbol"].endswith(".KQ") else "KOSPI"
    codes = sorted(carryover)
    if codes:
        extra = pd.DataFrame({"code": codes, "market": [carryover[code] for code in codes]})
        universe = pd.concat([universe, extra], ignore_index=True)
    return universe.drop_duplicates("code"), codes


def quarterly_universe_path(dt: datetime) -> tuple[str, Path]:
    local = dt.astimezone(KST)
    session = latest_session(local) if local.hour < 16 or closed_day(local.date()) else local.date()
    quarter = f"{session.year}Q{(session.month - 1) // 3 + 1}"
    return quarter, SNAP_DIR / f"universe_quarterly_{quarter}.csv"


def is_valid_quarterly_snapshot(path: Path) -> tuple[bool, pd.DataFrame | None]:
    if not path.is_file():
        return False, None
    try:
        df = pd.read_csv(path, dtype={"code": str}, encoding="utf-8-sig")
    except Exception:
        return False, None
    if len(df) < 140 or not {"code", "name", "market"}.issubset(df.columns):
        return False, None
    markets = set(df["market"].astype(str))
    if not {"KOSPI", "KOSDAQ"}.issubset(markets):
        return False, None
    return True, df


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--range", default="3y", choices=sorted(MIN_ROWS), help="수신 기간(원본은 data/daily_<range>/)")
    ap.add_argument("--universe", type=Path, help="재현 가능한 고정 종목군 CSV (미지정 시 최신 스냅샷)")
    ap.add_argument("--refresh-universe", action="store_true", help="현재 거래대금 상위 감시 종목군을 다시 조회")
    ap.add_argument(
        "--universe-cadence",
        default="daily",
        choices=("daily", "quarterly"),
        help="유니버스 갱신 주기 (quarterly: 분기 1회 고정 스냅샷 universe_quarterly_YYYYQn.csv 재사용)",
    )
    ap.add_argument("--carryover-runs", type=Path, help="이전 전진 신호의 종목을 후속 평가까지 추가 수신")
    ap.add_argument("--workers", type=int, default=1, choices=range(1,5))
    args = ap.parse_args()
    if args.universe and args.refresh_universe:
        ap.error("--universe and --refresh-universe cannot be combined")
    period = args.range
    RAW_DIR = DATA_DIR / f"daily_{period}"
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    fetched_at = datetime.now(KST)
    universe_fallback = None
    universe_audit = None
    universe_status = "FIXED_SNAPSHOT"
    universe_quarter = None
    if args.universe:
        universe_path = args.universe.resolve()
        universe = pd.read_csv(universe_path, dtype={"code": str}, encoding="utf-8-sig")
    elif args.universe_cadence == "quarterly":
        SNAP_DIR.mkdir(parents=True, exist_ok=True)
        universe_quarter, q_path = quarterly_universe_path(fetched_at)
        ok_q, q_df = is_valid_quarterly_snapshot(q_path)
        if ok_q and q_df is not None:
            universe_path = q_path
            universe = q_df
            universe_status = "QUARTERLY_LOCKED"
            universe_audit = {
                "complete": True,
                "cadence": "quarterly",
                "quarter": universe_quarter,
                "reused": True,
                "selected_count": int(len(universe)),
            }
        else:
            try:
                # T-191 §7: rank quarterly top-150 by 60-day median trading value (`med_amt60`)
                # using a wider 220-stock common-stock candidate pool (`stockEndType == 'stock'`).
                records, raw_audit = get_universe_with_meta(limit=220)
                scored_rows = []
                for rec in records:
                    med60 = None
                    try:
                        b80 = fetch_naver_daily(str(rec["code"]), count=80, fetched_at=fetched_at)
                        if len(b80) >= 20:
                            amt_s = b80["Close"].astype(float) * b80["Volume"].astype(float)
                            win = amt_s.iloc[-60:] if len(amt_s) >= 60 else amt_s
                            med_val = float(win.median())
                            if pd.notna(med_val) and med_val > 0.0:
                                med60 = med_val
                    except Exception:
                        med60 = None
                    scored_rows.append({**rec, "med_amt60": med60})
                    time.sleep(0.02)
                df_q = pd.DataFrame(scored_rows)
                df_q["_rank_val"] = df_q["med_amt60"].fillna(df_q["amount"].fillna(0.0))
                df_q = (
                    df_q.sort_values(["_rank_val", "code"], ascending=[False, True])
                    .drop(columns=["_rank_val"])
                    .head(150)
                    .reset_index(drop=True)
                )
                universe = df_q
                universe.to_csv(q_path, index=False, encoding="utf-8-sig")
                universe_path = q_path
                universe_status = "QUARTERLY_REFRESHED"
                universe_audit = {
                    **raw_audit,
                    "cadence": "quarterly",
                    "quarter": universe_quarter,
                    "rank_metric": "med_amt60",
                    "selected_count": int(len(universe)),
                    "reused": False,
                }
            except Exception as e:
                universe_path, universe = latest_universe()
                universe_fallback = {"reason": str(e)[:200], "used": universe_path.name}
                universe_audit = {
                    "complete": False,
                    "fallback": True,
                    "cadence": "quarterly",
                    "quarter": universe_quarter,
                    "reason": str(e)[:200],
                    "used": universe_path.name,
                }
                universe_status = "FALLBACK_STALE_SNAPSHOT"
                print(f"경고: 분기 종목군 갱신 실패 → 직전 스냅샷 {universe_path.name} 폴백(자료 보류 대상) ({e})", flush=True)
    elif args.refresh_universe:
        SNAP_DIR.mkdir(parents=True, exist_ok=True)
        stamp = fetched_at.strftime("%Y%m%d_%H%M%S")
        try:
            records, universe_audit = get_universe_with_meta()
            universe = pd.DataFrame(records)
            universe_path = SNAP_DIR / f"universe_{stamp}.csv"
            universe.to_csv(universe_path, index=False, encoding="utf-8-sig")
            universe_status = "FRESH_COMPLETE"
        except Exception as e:
            # 당일 종목군 전체 조회 실패 또는 부분 수신 시 예비 스냅샷으로 폴백하되,
            # 하위 판정기가 이를 정상 완료 판정으로 봉인하지 않도록 상태를 명시 기록한다.
            universe_path, universe = latest_universe()
            universe_fallback = {"reason": str(e)[:200], "used": universe_path.name}
            universe_audit = {"complete": False, "fallback": True, "reason": str(e)[:200], "used": universe_path.name}
            universe_status = "FALLBACK_STALE_SNAPSHOT"
            print(f"경고: 종목군 갱신 실패 → 직전 스냅샷 {universe_path.name} 폴백(자료 보류 대상) ({e})", flush=True)
    else:
        universe_path, universe = latest_universe()
    primary_codes = universe["code"].astype(str).tolist()
    universe, carryover_codes = include_unresolved(universe, args.carryover_runs)
    files, failed = [], []
    provider_counts = {"naver": 0, "yahoo": 0}

    def receive(row):
        code, market = row.code, row.market
        symbol = code + (".KQ" if market == "KOSDAQ" else ".KS")
        try:
            count_rows = 2500 if period == "10y" else 800
            provider = "naver"
            try:
                df = fetch_naver_daily(code, count=count_rows, fetched_at=fetched_at)
            except Exception:
                provider = "yahoo"
                payload = get_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
                                   {"range": period, "interval": "1d"}, timeout=10)["chart"]
                if not payload.get("result"):
                    raise ValueError("result 없음")
                df = to_frame(payload["result"][0], fetched_at=fetched_at)
            if df.empty:
                raise ValueError("유효 일봉 없음")
            path = RAW_DIR / f"{code}.csv"
            df.to_csv(path)
            return {"code": code, "symbol": symbol, "provider": provider, "rows": int(len(df)),
                    "first": str(df.index.min().date()), "last": str(df.index.max().date()),
                    "null_close": int(df["Close"].isna().sum()),
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        except Exception as e:
            return {"code": code, "symbol": symbol, "error": str(e)[:120]}
        finally:
            time.sleep(CALL_DELAY_SEC)

    if universe["code"].duplicated().any():
        raise ValueError("DUPLICATE_UNIVERSE_CODE")
    # map preserves the original manifest order; only the main thread mutates shared counts.
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for i, item in enumerate(pool.map(receive, universe.itertuples(index=False)), 1):
            if "error" in item:
                failed.append(item)
            else:
                files.append(item)
                provider_counts[item["provider"]] += 1
            if i % 25 == 0:
                print(f"{i}/{len(universe)} 수신 (성공 {len(files)}, 실패 {len(failed)})", flush=True)

    # 재시도 또는 유니버스 변동 시 이전 시도의 잔여 CSV가 남아 UNDECLARED_SOURCE_FILES를 유발하지 않도록 정리
    valid_stems = {f["code"] for f in files}
    for stale_csv in RAW_DIR.glob("*.csv"):
        if stale_csv.stem not in valid_stems:
            stale_csv.unlink(missing_ok=True)

    # 단일 시장 레짐 기준선: KR KODEX 200 (069500) + US TIGER 미국S&P500 (360750) 일봉을 benchmarks/에 봉인 수신
    bench_metas: dict[str, dict | None] = {"069500": None, "360750": None}
    bench_dir = RAW_DIR / "benchmarks"
    bench_dir.mkdir(parents=True, exist_ok=True)
    b_count = 2500 if period == "10y" else 800
    for b_code, b_name in (("069500", "KODEX 200"), ("360750", "TIGER 미국S&P500")):
        try:
            b_provider = "naver"
            try:
                b_df = fetch_naver_daily(b_code, count=b_count, fetched_at=fetched_at)
            except Exception:
                b_provider = "yahoo"
                b_payload = get_json(
                    f"https://query1.finance.yahoo.com/v8/finance/chart/{b_code}.KS",
                    {"range": period, "interval": "1d"},
                    timeout=10,
                )["chart"]
                if not b_payload.get("result"):
                    raise ValueError(f"{b_code} result 없음")
                b_df = to_frame(b_payload["result"][0], fetched_at=fetched_at)
            if not b_df.empty:
                b_path = bench_dir / f"{b_code}.csv"
                b_df.to_csv(b_path)
                bench_metas[b_code] = {
                    "code": b_code,
                    "name": b_name,
                    "file": f"benchmarks/{b_code}.csv",
                    "provider": b_provider,
                    "rows": int(len(b_df)),
                    "first": str(b_df.index.min().date()),
                    "last": str(b_df.index.max().date()),
                    "sha256": hashlib.sha256(b_path.read_bytes()).hexdigest(),
                }
        except Exception as exc:
            print(f"경고: 벤치마크 {b_code}({b_name}) 수신 실패 ({exc})", flush=True)

    manifest = {
        "task": "T-063",
        "fetched_at": fetched_at.isoformat(),
        "source": f"Naver fchart 일봉 우선 (실패 시 Yahoo Finance chart API 폴백, range={period} interval=1d)",
        "provider_counts": provider_counts,
        "universe_cadence": args.universe_cadence,
        "universe_quarter": universe_quarter,
        "universe_status": universe_status,
        "universe_audit": universe_audit,
        "universe_file": universe_path.name,
        "universe_sha256": hashlib.sha256(universe_path.read_bytes()).hexdigest(),
        "universe_fallback": universe_fallback,
        "benchmark_069500": bench_metas["069500"],
        "benchmark_360750": bench_metas["360750"],
        "primary_codes": primary_codes,
        "carryover_codes": carryover_codes,
        "universe_note": (
            f"분기 고정 상위 150 ({universe_quarter}) — 생존편향, 상폐 종목 누락"
            if args.universe_cadence == "quarterly"
            else "실행 시점 상위 150 — 생존편향, 상폐 종목 누락"
        ),
        "price_note": "Naver 원가격 일봉 우선(AdjClose=Close), Yahoo 폴백 시 AdjClose 포함. 배당 재투자 총수익 미보정",
        "requested": int(len(universe)),
        "succeeded": len(files),
        "failed": failed,
        "short_history": [f["code"] for f in files if f["rows"] < MIN_ROWS[period]],
        "files": files,
    }
    out = OUT_DIR / f"fetch_manifest_{period}_{fetched_at.strftime('%Y%m%d_%H%M')}.json"
    out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"완료: 요청 {len(universe)}, 성공 {len(files)}, 실패 {len(failed)}, 이력 짧은 종목 {len(manifest['short_history'])}")
    print(f"manifest: {out}")
    return 0 if files else 1


if __name__ == "__main__":
    sys.exit(main())
