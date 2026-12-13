"""Seal Mode 2 and Early Inception daily observations and resolve older signals.

Research-only virtual observations. This module has no broker or order access.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "quant-research"))

from research.early_inception_engine import (  # noqa: E402
    compute_early_contraction_rankings,
    compute_early_inception_rankings,
    simulate_trade_with_weakening_exit,
)
from scripts.pure_quant_portfolio_manager import (  # noqa: E402
    calculate_market_breadth, compute_factor_rankings,
)

KST = ZoneInfo("Asia/Seoul")
DEFAULT_DATA = ROOT / "quant-research/data/daily_3y"
DEFAULT_RUNS = ROOT / "quant-research/data/research/T-110/runs"
STRATEGIES = ("early_inception", "early_contraction")
TOP_N = 5
PANEL_START = "<!-- DUAL_FORWARD:START -->"
PANEL_END = "<!-- DUAL_FORWARD:END -->"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _canonical(value: dict) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def load_effective_record(run_dir: Path, day: str) -> dict | None:
    """Load non-destructive correction if present, otherwise the sealed record."""
    corr_path = run_dir / "corrections" / f"{day}.json"
    if corr_path.is_file():
        return json.loads(corr_path.read_text(encoding="utf-8"))
    sealed_path = run_dir / f"{day}.json"
    if sealed_path.is_file():
        return json.loads(sealed_path.read_text(encoding="utf-8"))
    return None


def load_data(directory: Path) -> tuple[dict[str, pd.DataFrame], dict[str, str], dict[str, int]]:
    universe, hashes = {}, {}
    rejected = {"missing_ohlcv": 0, "invalid_ohlcv": 0}
    for path in sorted(directory.glob("*.csv")):
        hashes[path.name] = _sha(path)
        frame = pd.read_csv(path, parse_dates=["Date"], index_col="Date").sort_index()
        if frame.index.has_duplicates:
            raise ValueError(f"DUPLICATE_DATES:{path.name}")
        required = frame[["Open", "High", "Low", "Close", "Volume"]]
        missing = required.isna().any(axis=1) | ~np.isfinite(required).all(axis=1)
        invalid = ((required[["Open", "High", "Low", "Close"]] <= 0).any(axis=1)
                   | (required["Volume"] < 0)
                   | (required["High"] < required[["Open", "Low", "Close"]].max(axis=1))
                   | (required["Low"] > required[["Open", "High", "Close"]].min(axis=1)))
        rejected["missing_ohlcv"] += int(missing.sum())
        rejected["invalid_ohlcv"] += int((invalid & ~missing).sum())
        frame = frame.loc[~(missing | invalid)].copy()
        if len(frame) >= 125:
            universe[path.stem] = frame
    if not universe:
        raise ValueError("NO_VALID_STOCKS")
    return universe, hashes, rejected


def inspect(data_dir: Path, manifest_path: Path, now: datetime | None = None) -> dict:
    """Validate an explicit source snapshot before computing any signal."""
    now = now or datetime.now(KST)
    if now.tzinfo is None:
        raise ValueError("now must have a timezone")
    if not manifest_path.is_file():
        raise ValueError("SOURCE_MANIFEST_MISSING")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (
        manifest.get("universe_fallback")
        or manifest.get("universe_status") == "FALLBACK_STALE_SNAPSHOT"
        or (isinstance(manifest.get("universe_audit"), dict) and manifest["universe_audit"].get("complete") is False)
    ):
        raise ValueError("UNIVERSE_FALLBACK_OR_PARTIAL")
    fetched_at = datetime.fromisoformat(manifest["fetched_at"])
    if fetched_at.tzinfo is None or fetched_at > now + timedelta(minutes=5):
        raise ValueError("INVALID_FETCH_TIME")
    failed_list = manifest.get("failed") or []
    succeeded_cnt = int(manifest.get("succeeded") or 0)
    if failed_list and (succeeded_cnt < 10 or len(failed_list) / max(1, succeeded_cnt + len(failed_list)) > 0.05):
        raise ValueError("SOURCE_FETCH_PARTIAL")
    files = manifest.get("files", [])
    if not files or len(files) != manifest.get("succeeded"):
        raise ValueError("SOURCE_FILE_COUNT_MISMATCH")
    universe, hashes, rejected = load_data(data_dir)
    for item in files:
        filename = f'{item["code"]}.csv'
        if hashes.get(filename) != item.get("sha256"):
            raise ValueError(f"SOURCE_HASH_MISMATCH:{filename}")
    if len(hashes) != len(files):
        raise ValueError("UNDECLARED_SOURCE_FILES")
    primary_codes = manifest.get("primary_codes") or [item["code"] for item in files]
    if not primary_codes or not set(primary_codes).issubset({path.removesuffix('.csv') for path in hashes}):
        raise ValueError("PRIMARY_UNIVERSE_INCOMPLETE")
    if manifest.get("task") == "T-063" and len(primary_codes) < 140:
        raise ValueError("PRIMARY_UNIVERSE_TOO_SMALL")
    eligible_primary = [code for code in primary_codes if code in universe]
    if not eligible_primary:
        raise ValueError("NO_VALID_STOCKS")
    if manifest.get("task") == "T-063" and len(eligible_primary) < 100:
        raise ValueError("PRIMARY_UNIVERSE_TOO_SMALL")
    symbol_by_code = {item["code"]: item["symbol"] for item in files}
    name_by_code = {}
    if manifest.get("universe_file"):
        universe_path = ROOT / "quant-research/data/vcp_snapshots" / manifest["universe_file"]
        if not universe_path.is_file():
            raise ValueError("UNIVERSE_SNAPSHOT_MISSING")
        expected_hash = manifest.get("universe_sha256")
        raw_univ = universe_path.read_bytes()
        univ_shas = {hashlib.sha256(raw_univ).hexdigest(),
                     hashlib.sha256(raw_univ.replace(b"\r\n", b"\n")).hexdigest()}
        if expected_hash and expected_hash not in univ_shas:
            raise ValueError("UNIVERSE_HASH_MISMATCH")
        names = pd.read_csv(universe_path, dtype={"code": str}, encoding="utf-8-sig")
        name_by_code = dict(zip(names["code"], names["name"]))
    last_dates = {code: frame.index[-1].date() for code, frame in universe.items()}
    if not last_dates:
        raise ValueError("NO_VALID_STOCKS")
    primary_dates = [last_dates[code] for code in eligible_primary if code in last_dates]
    as_of = max(set(primary_dates), key=lambda d: (primary_dates.count(d), d))
    fresh_codes = [code for code in eligible_primary if last_dates.get(code) == as_of]
    if len(fresh_codes) / len(eligible_primary) < 0.90:
        raise ValueError("INSUFFICIENT_SAME_DAY_COVERAGE")
    today = now.astimezone(KST).date()
    if as_of > today or (today - as_of).days > 3:
        raise ValueError("PRICE_SNAPSHOT_STALE_OR_FUTURE")
    fetched_kst = fetched_at.astimezone(KST)
    if fetched_kst.date() == as_of and fetched_kst.hour < 16:
        raise ValueError("SAME_DAY_CLOSE_UNVERIFIED")
    manifest_dates = [pd.Timestamp(item["last"]).date() for item in files if item["code"] in eligible_primary]
    manifest_last = (max(set(manifest_dates), key=lambda d: (manifest_dates.count(d), d))
                     if manifest_dates else max(pd.Timestamp(item["last"]).date() for item in files))
    if manifest_last != as_of:
        raise ValueError("MANIFEST_DATE_MISMATCH")
    excluded_primary = sorted(code for code in primary_codes if code not in set(fresh_codes))
    def _load_bench(meta_key: str) -> tuple[pd.DataFrame | None, str | None]:
        b_meta = manifest.get(meta_key)
        if not (isinstance(b_meta, dict) and b_meta.get("file")):
            return None, None
        b_path = data_dir / str(b_meta["file"])
        if not b_path.is_file():
            raise ValueError(f"BENCHMARK_FILE_MISSING:{meta_key}")
        actual_sha = _sha(b_path)
        if b_meta.get("sha256") and actual_sha != b_meta["sha256"]:
            raise ValueError(f"BENCHMARK_HASH_MISMATCH:{meta_key}")
        b_df = pd.read_csv(b_path, parse_dates=["Date"], index_col="Date").sort_index()
        if b_df.index.has_duplicates:
            raise ValueError(f"DUPLICATE_DATES:{meta_key}")
        b_req = b_df[["Open", "High", "Low", "Close", "Volume"]]
        b_bad = (
            b_req.isna().any(axis=1)
            | ~np.isfinite(b_req).all(axis=1)
            | (b_req[["Open", "High", "Low", "Close"]] <= 0).any(axis=1)
            | (b_req["Volume"] < 0)
        )
        b_df = b_df.loc[~b_bad].copy()
        if len(b_df) >= 120:
            return b_df, actual_sha
        return None, None

    benchmark_frame, benchmark_sha256 = _load_bench("benchmark_069500")
    benchmark_us_frame, benchmark_us_sha256 = _load_bench("benchmark_360750")

    return {"as_of": as_of.isoformat(), "fresh_codes": fresh_codes,
            "universe": universe, "hashes": hashes, "rejected": rejected,
            "fetched_at": fetched_at.isoformat(), "primary_codes": primary_codes,
            "carryover_codes": list(manifest.get("carryover_codes") or []),
            "excluded_primary_codes": excluded_primary,
            "universe_file": manifest.get("universe_file"),
            "universe_status": manifest.get("universe_status", "FIXED_SNAPSHOT"),
            "universe_cadence": manifest.get("universe_cadence", "daily"),
            "universe_quarter": manifest.get("universe_quarter"),
            "universe_audit": manifest.get("universe_audit"),
            "provider_counts": manifest.get("provider_counts"),
            "source_label": manifest.get("source"),
            "benchmark_069500": benchmark_frame,
            "benchmark_069500_sha256": benchmark_sha256,
            "benchmark_360750": benchmark_us_frame,
            "benchmark_360750_sha256": benchmark_us_sha256,
            "symbol_by_code": symbol_by_code, "name_by_code": name_by_code}


def compute_benchmark_sma120_regime(
    bench_df: pd.DataFrame | None,
    as_of: pd.Timestamp | str,
    *,
    code: str = "069500",
    name: str = "KODEX 200",
) -> dict | None:
    """Compute strictly causal benchmark Close vs SMA120 regime and 1-session gap delta up to `as_of`."""
    if bench_df is None or bench_df.empty:
        return None
    eval_ts = pd.Timestamp(as_of)
    sliced = bench_df.loc[:eval_ts]
    if len(sliced) < 120 or sliced.index[-1] != eval_ts:
        return None
    closes = sliced["Close"].astype(float)
    close_now = float(closes.iloc[-1])
    sma120 = float(closes.iloc[-120:].mean())
    if not (np.isfinite(close_now) and np.isfinite(sma120) and sma120 > 0.0):
        return None
    gap_pct = (close_now / sma120 - 1.0) * 100.0
    gap_delta_pp: float | None = None
    if len(closes) >= 121:
        close_prev = float(closes.iloc[-2])
        sma120_prev = float(closes.iloc[-121:-1].mean())
        if np.isfinite(close_prev) and np.isfinite(sma120_prev) and sma120_prev > 0.0:
            gap_prev = (close_prev / sma120_prev - 1.0) * 100.0
            gap_delta_pp = round(gap_pct - gap_prev, 2)
    return {
        "code": code,
        "name": name,
        "as_of": eval_ts.date().isoformat(),
        "close": round(close_now, 2),
        "sma120": round(sma120, 2),
        "gap_pct": round(gap_pct, 2),
        "gap_delta_pp": gap_delta_pp,
        "bullish": bool(close_now >= sma120),
    }


def compute_kodex200_regime(
    bench_df: pd.DataFrame | None,
    as_of: pd.Timestamp | str,
) -> dict | None:
    return compute_benchmark_sma120_regime(bench_df, as_of, code="069500", name="KODEX 200")


def _compute_stock_atr20_and_risk1pct_qty(
    frame: pd.DataFrame | None,
    as_of: pd.Timestamp,
    close_px: float,
    reference_capital: float = 30_000_000.0,
) -> tuple[float | None, int]:
    """Compute strictly causal 20-day ATR and 1.0% risk budget integer qty (capped at 1/3 NAV)."""
    if frame is None or frame.empty or close_px <= 0.0:
        return None, 0
    hist = frame.loc[:as_of]
    if len(hist) < 21:
        return None, 0
    h = hist["High"].astype(float)
    l = hist["Low"].astype(float)
    c = hist["Close"].astype(float)
    prev_c = c.shift(1)
    tr = pd.concat([(h - l), (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
    atr20 = float(tr.iloc[-20:].mean())
    if not np.isfinite(atr20) or atr20 <= 0.0:
        return None, 0
    q_risk = int(math.floor((reference_capital * 0.010) / (2.0 * atr20)))
    q_cap = int(math.floor((reference_capital / 3.0) / close_px))
    return round(atr20, 2), max(0, min(q_risk, q_cap))


def build_record(finding: dict, manifest_path: Path) -> dict:
    as_of = pd.Timestamp(finding["as_of"])
    universe = {code: finding["universe"][code] for code in finding["fresh_codes"]}
    # Match calculate_market_breadth's aligned 60-row window. One symbol with a
    # stray session must not leave almost the entire universe out of its denominator.
    closes = pd.DataFrame({code: frame["Close"] for code, frame in universe.items()}).sort_index()
    eligible = closes.rolling(60, min_periods=60).mean().notna() & closes.notna()
    breadth_count = int(eligible.loc[as_of].sum())
    if breadth_count / len(universe) < 0.90:
        raise ValueError("MARKET_BREADTH_COVERAGE_INSUFFICIENT")
    b_series = calculate_market_breadth(universe)
    breadth = float(b_series.loc[as_of])
    if not np.isfinite(breadth):
        raise ValueError("MARKET_BREADTH_UNAVAILABLE")
    b_hist = b_series.loc[:as_of].dropna().iloc[-4:]
    regime_rollover = (
        (len(b_hist) >= 4 and (breadth - float(b_hist.max())) <= -3.5)
        or (len(b_hist) >= 3 and float(b_hist.iloc[-1]) < float(b_hist.iloc[-2]) < float(b_hist.iloc[-3]))
    )
    kodex200_regime = compute_kodex200_regime(finding.get("benchmark_069500"), as_of)
    if kodex200_regime is not None:
        # T-189 v2 primary stock regime: single clean benchmark gate (KODEX 200 >= SMA120)
        regime_mode = "KODEX200_SMA120"
        regime_blocked = not bool(kodex200_regime["bullish"])
        block_reason = "KODEX200_BELOW_SMA120" if regime_blocked else None
        schema_version = 3
    else:
        # Backward-compatible legacy breadth+rollover regime when benchmark_069500 is absent
        regime_mode = "BREADTH_40_ROLLOVER"
        regime_blocked = bool(breadth < 40.0 or regime_rollover)
        block_reason = "BREADTH_BELOW_40" if breadth < 40.0 else ("REGIME_ROLLOVER" if regime_rollover else None)
        schema_version = 2
    same_univ_recent_4d = [
        {"date": pd.Timestamp(ts).date().isoformat(), "breadth_pct": round(float(val), 2)}
        for ts, val in b_hist.items()
        if np.isfinite(float(val))
    ]
    strategies = {}
    blocked_lists: dict[str, list[dict]] = {}
    raw_counts = {}
    for key, ranker, score_name in (
        ("early_inception", compute_early_inception_rankings, "inception_score"),
        ("early_contraction", compute_early_contraction_rankings, "contraction_score"),
    ):
        raw_ranks = ranker(universe, as_of)
        raw_counts[key] = 0 if raw_ranks.empty else int(len(raw_ranks))
        ranks = raw_ranks if not regime_blocked else pd.DataFrame()
        candidates = [] if ranks.empty else ranks.head(TOP_N).to_dict(orient="records")
        candidates = json.loads(pd.DataFrame(candidates).to_json(orient="records")) if candidates else []
        for pick in candidates:
            symbol = finding["symbol_by_code"][pick["code"]]
            pick["market"] = "KOSDAQ" if symbol.endswith(".KQ") else "KOSPI"
            pick["name"] = finding["name_by_code"].get(pick["code"], pick["code"])
            if regime_mode == "KODEX200_SMA120":
                atr20_val, qty_r1 = _compute_stock_atr20_and_risk1pct_qty(
                    universe.get(pick["code"]), as_of, float(pick.get("close") or 0.0)
                )
                pick["atr20"] = atr20_val
                pick["ref_qty_30m_risk1pct"] = int(qty_r1)
                pick["emergency_stop_7pct"] = round(float(pick.get("close") or 0.0) * 0.93, 2)
        strategies[key] = {"score_field": score_name, "candidates": candidates}

        if regime_blocked:
            obs_items = [] if raw_ranks.empty else raw_ranks.head(TOP_N).to_dict(orient="records")
            obs_items = json.loads(pd.DataFrame(obs_items).to_json(orient="records")) if obs_items else []
            cleaned_obs = []
            for item in obs_items:
                clean_item = {
                    k: v for k, v in item.items()
                    if k not in {"pullback_buy_1", "pullback_buy_2", "stop_price_5pct"}
                }
                symbol = finding["symbol_by_code"].get(clean_item["code"], "")
                clean_item["market"] = "KOSDAQ" if symbol.endswith(".KQ") else "KOSPI"
                clean_item["name"] = finding["name_by_code"].get(clean_item["code"], clean_item["code"])
                cleaned_obs.append(clean_item)
            blocked_lists[key] = cleaned_obs
    gate_funnel = compute_gate_funnel(
        universe,
        as_of,
        market_breadth_pct=(None if regime_mode == "KODEX200_SMA120" else breadth),
        regime_blocked=regime_blocked,
    )
    source = {
        "manifest_sha256": _sha(manifest_path),
        "price_sha256": finding["hashes"],
        "engine_sha256": _sha(ROOT / "quant-research/research/early_inception_engine.py"),
        "runner_sha256": _sha(Path(__file__)),
        "mode2_sha256": _sha(ROOT / "quant-research/scripts/pure_quant_portfolio_manager.py"),
    }
    if finding.get("benchmark_069500_sha256"):
        source["benchmark_069500_sha256"] = finding["benchmark_069500_sha256"]
    record = {"schema_version": schema_version, "strategies": strategies,
              "as_of": finding["as_of"], "fetched_at": finding["fetched_at"],
              "source": source, "universe_count": len(finding["primary_codes"]),
              "fresh_count": len(universe), "rejected_rows": finding["rejected"],
              "market_breadth_pct": breadth,
              "regime_evaluation": {
                  "regime_mode": regime_mode,
                  "blocked": regime_blocked,
                  "reason": block_reason,
                  "kodex200": kodex200_regime,
                  "breadth_pct": round(breadth, 4),
                  "breadth_denominator": breadth_count,
                  "rollover_triggered": bool(regime_rollover),
                  "same_universe_recent_4d": same_univ_recent_4d,
              },
              "gate_funnel": gate_funnel,
              "evaluation_meta": {
                  "engine_version": "stock_satellite_v2" if regime_mode == "KODEX200_SMA120" else "early_inception_v2",
                  "execution_mode": "NEXT_OPEN_RISK1PCT" if regime_mode == "KODEX200_SMA120" else "LEGACY_PULLBACK_REF",
                  "ledger_execution_rule": "next_session_open_weakening_exit_v2",
                  "cost_model": {"buy_fee": 0.00015, "sell_fee": 0.00015, "sell_tax": 0.0018, "slippage": 0.0005},
                  "universe_cadence": finding.get("universe_cadence", "daily"),
                  "universe_quarter": finding.get("universe_quarter"),
                  "universe_status": finding.get("universe_status", "FIXED_SNAPSHOT"),
                  "universe_file": finding.get("universe_file"),
                  "provider_counts": finding.get("provider_counts"),
                  "primary_codes": list(finding["primary_codes"]),
                  "fresh_codes": list(finding["fresh_codes"]),
                  "carryover_codes": list(finding.get("carryover_codes") or []),
                  "excluded_primary_codes": list(finding.get("excluded_primary_codes") or []),
                  "technical_pass_counts": raw_counts,
              },
              "note": "완료 일봉 관찰·진단 기록. 원장은 다음 봉 시가 가상 진입 기준이며 실제 주문·확정 매수 추천이 아님."}
    if regime_blocked:
        record["blocked_observations"] = {
            "reason": block_reason,
            "early_inception": blocked_lists.get("early_inception", []),
            "early_contraction": blocked_lists.get("early_contraction", []),
        }
    record["run_id"] = hashlib.sha256(_canonical(record)).hexdigest()[:20]
    return record


def capture(data_dir: Path, manifest_path: Path, run_dir: Path,
            now: datetime | None = None) -> dict:
    finding = inspect(data_dir, manifest_path, now=now)
    record = build_record(finding, manifest_path)
    run_dir.mkdir(parents=True, exist_ok=True)
    target = run_dir / f'{record["as_of"]}.json'
    def same_decision(prior: dict) -> bool:
        return (prior.get("schema_version") == record["schema_version"]
                and prior.get("as_of") == record["as_of"]
                and prior.get("source", {}).get("price_sha256") == record["source"]["price_sha256"]
                and prior.get("source", {}).get("engine_sha256") == record["source"]["engine_sha256"]
                and prior.get("source", {}).get("runner_sha256") == record["source"]["runner_sha256"]
                and prior.get("source", {}).get("mode2_sha256") == record["source"]["mode2_sha256"]
                and prior.get("strategies") == record["strategies"]
                and prior.get("blocked_observations") == record.get("blocked_observations"))
    if target.exists():
        prior = json.loads(target.read_text(encoding="utf-8"))
        if not same_decision(prior):
            raise ValueError("SIGNAL_DATE_ALREADY_SEALED_WITH_DIFFERENT_INPUT")
        return {"path": str(target), "reused": True, "record": prior, "finding": finding}
    # Write a complete temporary file, then install it only if the day is free.
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=run_dir,
                                         prefix=".early-", delete=False) as stream:
            temp_name = stream.name
            json.dump(record, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temp_name, target)
    except FileExistsError:
        prior = json.loads(target.read_text(encoding="utf-8"))
        if not same_decision(prior):
            raise ValueError("SIGNAL_DATE_ALREADY_SEALED_WITH_DIFFERENT_INPUT")
        return {"path": str(target), "reused": True, "record": prior, "finding": finding}
    finally:
        if temp_name is not None:
            Path(temp_name).unlink(missing_ok=True)
    return {"path": str(target), "reused": False, "record": record, "finding": finding}


BACKFILL_LOOKBACK_SESSIONS = 5
MANIFEST_DIR = ROOT / "quant-research/data/research/T-063"


def manifest_by_sha(sha: str) -> dict | None:
    for path in sorted(MANIFEST_DIR.glob("fetch_manifest_3y_*.json"), reverse=True):
        raw = path.read_bytes()
        if sha in {hashlib.sha256(raw).hexdigest(), hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()}:
            return json.loads(path.read_text(encoding="utf-8"))
    return None


def backfill_missing(finding: dict, manifest_path: Path, run_dir: Path,
                     lookback: int = BACKFILL_LOOKBACK_SESSIONS) -> list[str]:
    """Seal recent sessions that the schedule missed, using only bars up to that session.

    Every frame is truncated at the missed session before ranking, so no later bar can
    influence the decision. The record is flagged with ``backfill`` so it is never mistaken
    for a same-evening observation. Existing records are never overwritten.
    """
    existing = {path.stem for path in run_dir.glob("????-??-??.json")}
    if not existing:
        return []
    first, as_of = min(existing), finding["as_of"]
    full = finding["universe"]
    eligible_primary = [code for code in finding["primary_codes"] if code in full]
    if not eligible_primary:
        return []
    counts: dict[str, int] = {}
    for code in eligible_primary:
        for stamp in full[code].index:
            key = stamp.date().isoformat()
            counts[key] = counts.get(key, 0) + 1
    sessions = sorted(day for day, n in counts.items()
                      if first < day < as_of and n / len(eligible_primary) >= 0.90)[-lookback:]
    sealed = []
    for day in sessions:
        if day in existing:
            continue
        # Rankings are cross-sectional: reuse the universe of the last sealed day before the gap.
        reference = max(d for d in existing if d < day)
        ref_record = load_effective_record(run_dir, reference)
        if ref_record is None:
            continue
        ref_manifest = manifest_by_sha(ref_record["source"]["manifest_sha256"])
        primary = (ref_manifest or {}).get("primary_codes") or finding["primary_codes"]
        cut = pd.Timestamp(day)
        universe = {code: frame.loc[:cut] for code, frame in full.items()}
        universe = {code: frame for code, frame in universe.items() if len(frame) >= 125}
        eligible_ref = [code for code in primary if code in universe]
        if not eligible_ref:
            continue
        fresh = [code for code in eligible_ref
                 if universe[code].index[-1] == cut]
        if len(fresh) / len(eligible_ref) < 0.90:
            continue
        bench_cut = (
            finding["benchmark_069500"].loc[:cut]
            if isinstance(finding.get("benchmark_069500"), pd.DataFrame)
            else None
        )
        past = dict(
            finding,
            as_of=day,
            universe=universe,
            fresh_codes=fresh,
            primary_codes=primary,
            benchmark_069500=bench_cut,
        )
        record = build_record(past, manifest_path)
        record.pop("run_id")
        record["backfill"] = {
            "recovered_from_as_of": as_of,
            "universe_reference_date": reference,
            "universe_reference_found": ref_manifest is not None,
            "note": "스케줄 누락 복구. 해당 거래일까지의 봉만 잘라 계산. 종목군은 직전 봉인일 기준, 수신 시각은 사후(수정주가 소급 반영 가능).",
        }
        record["run_id"] = hashlib.sha256(_canonical(record)).hexdigest()[:20]
        target = run_dir / f"{day}.json"
        try:
            with target.open("x", encoding="utf-8") as stream:
                json.dump(record, stream, ensure_ascii=False, indent=2, allow_nan=False)
                stream.write("\n")
        except FileExistsError:
            continue
        sealed.append(day)
    return sealed


def _simulate_mode2(frame: pd.DataFrame, signal_day: pd.Timestamp) -> dict:
    """Independent 20-session Mode 2 virtual trade with a -15% airbag."""
    index = frame.index.get_loc(signal_day)
    future = frame.iloc[index + 1:index + 21]
    entry = float(future.iloc[0]["Open"])
    if entry <= 0 or float(future.iloc[0]["Volume"]) <= 0:
        return {"status": "NO_ENTRY_VOLUME"}
    stop = entry * 0.85
    exit_price = float(future.iloc[-1]["Close"])
    exit_date = future.index[-1]
    reason = "MAX_HORIZON"
    held = 20
    for i, (day, bar) in enumerate(future.iterrows(), 1):
        if float(bar["Open"]) <= stop:
            exit_price, exit_date, reason, held = float(bar["Open"]), day, "AIRBAG_STOP_LOSS", i
            break
        if float(bar["Low"]) <= stop:
            exit_price, exit_date, reason, held = stop, day, "AIRBAG_STOP_LOSS", i
            break
    cost = entry * 1.001 * 1.00015
    proceeds = exit_price * 0.999 * (1 - 0.00015 - 0.002)
    net_return = (proceeds / cost - 1) * 100
    return {"status": "COMPLETED", "entry_date": str(future.index[0].date()),
            "entry_price": entry, "exit_date": str(exit_date.date()),
            "exit_price": exit_price, "exit_reason": reason, "holding_days": held,
            "net_return_pct": net_return, "win": bool(net_return > 0)}


def resolve(run_dir: Path, universe: dict[str, pd.DataFrame], as_of: str,
            prior_outcomes: dict | None = None) -> dict:
    """Evaluate sealed independent signals only after their full 20-session horizon.

    Already-resolved outcomes saved in `outcomes.json` are preserved immutably even if
    a symbol later rotates out of the daily universe, preventing resolved trades from
    reverting to pending.
    """
    if prior_outcomes is None:
        prior_path = run_dir.parent / "outcomes.json"
        if prior_path.is_file():
            try:
                prior_outcomes = json.loads(prior_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                prior_outcomes = None

    preserved_by_key: dict[tuple[str, str, str], dict] = {}
    if isinstance(prior_outcomes, dict):
        for row in prior_outcomes.get("resolved") or []:
            if not isinstance(row, dict):
                continue
            if row.get("status") not in {"COMPLETED", "NO_ENTRY_VOLUME"}:
                continue
            key = (str(row.get("signal_date", "")), str(row.get("strategy", "")), str(row.get("code", "")))
            if all(key) and key not in preserved_by_key:
                preserved_by_key[key] = dict(row)

    outcomes = []
    seen_keys: set[tuple[str, str, str]] = set()
    pending = 0
    valid_strategy_sets = (
        set(STRATEGIES),
        {"early_inception_3d", "early_inception"},
        {"mode2", "early_inception"},
    )
    for path in sorted(run_dir.glob("????-??-??.json")):
        saved = load_effective_record(run_dir, path.stem)
        if saved is None:
            continue
        if set(saved.get("strategies", {})) not in valid_strategy_sets:
            raise ValueError(f"WRONG_STRATEGIES:{path.name}")
        signal_day = pd.Timestamp(saved["as_of"])
        for strategy, block in saved["strategies"].items():
            for pick in block["candidates"]:
                code = pick["code"]
                key = (saved["as_of"], strategy, code)
                seen_keys.add(key)
                if key in preserved_by_key:
                    outcomes.append(preserved_by_key[key])
                    continue
                frame = universe.get(code)
                if frame is None or signal_day not in frame.index:
                    pending += 1
                    continue
                signal_index = frame.index.get_loc(signal_day)
                future = frame.iloc[signal_index + 1:]
                if len(future) < 20 or future.index[19] > pd.Timestamp(as_of):
                    pending += 1
                    continue
                if strategy == "mode2":
                    result = _simulate_mode2(frame.loc[:pd.Timestamp(as_of)], signal_day)
                    rule_version = "mode2_next_open_v1"
                else:
                    result = simulate_trade_with_weakening_exit(frame.loc[:pd.Timestamp(as_of)], signal_day)
                    rule_version = f"{strategy}_next_open_v2"
                # The engine's excursion fields can include the exit day's full high/low
                # after an opening-price exit. Only retain fields observable at the fill.
                visible = {key_name: result.get(key_name) for key_name in
                           ("status", "entry_date", "entry_price", "exit_date", "exit_price",
                            "exit_reason", "holding_days", "net_return_pct", "win")}
                outcomes.append({"signal_date": saved["as_of"], "strategy": strategy,
                                 "code": code, "run_id": saved["run_id"],
                                 "rule_version": rule_version, **visible})
    # Retain any legacy resolved entries whose run file was archived/superseded without duplication
    for key, row in preserved_by_key.items():
        if key not in seen_keys:
            outcomes.append(row)
    outcomes.sort(key=lambda r: (str(r.get("signal_date", "")), str(r.get("strategy", "")), str(r.get("code", ""))))
    return {"as_of": as_of, "resolved": outcomes, "pending_count": pending,
            "note": "독립 가상 신호 결과(익일 시가 체결 원장 · 기존 확정 건 불변 보존). 화면 눌림 지정가·실제 체결 성과와 별개."}


def update_readme_panel(path: Path, panel: str) -> None:
    """Replace only the dedicated dashboard panel; preserve other agents' text."""
    source = path.read_text(encoding="utf-8")
    if source.count(PANEL_START) != 1 or source.count(PANEL_END) != 1:
        raise ValueError("README_PANEL_MARKERS_MISSING_OR_DUPLICATED")
    start = source.index(PANEL_START) + len(PANEL_START)
    end = source.index(PANEL_END)
    if start > end:
        raise ValueError("README_PANEL_MARKERS_REVERSED")
    updated = source[:start] + "\n" + panel.strip() + "\n" + source[end:]
    path.write_text(updated, encoding="utf-8")


def consecutive_observation_days(record: dict, run_dir: Path,
                                 universe: dict[str, pd.DataFrame]) -> dict[tuple[str, str], int]:
    """Count consecutive completed market sessions in the same strategy's sealed top picks."""
    as_of = pd.Timestamp(record["as_of"]).date()
    sessions = sorted({stamp.date() for frame in universe.values()
                       for stamp in frame.index if stamp.date() <= as_of}, reverse=True)
    previous = [day for day in sessions if day < as_of]
    cache: dict[str, dict | None] = {}
    counts = {}
    for strategy, block in record["strategies"].items():
        for pick in block["candidates"]:
            code = pick["code"]
            days = 1
            for day in previous:
                key = day.isoformat()
                if key not in cache:
                    cache[key] = load_effective_record(run_dir, key)
                prior = cache[key]
                if prior is None or not any(item["code"] == code for item in
                                         prior.get("strategies", {}).get(strategy, {}).get("candidates", [])):
                    break
                days += 1
            counts[(strategy, code)] = days
    return counts


def compute_regime_context(
    record: dict,
    run_dir: Path | None = None,
    universe: dict[str, pd.DataFrame] | None = None,
    window: int = 5,
) -> dict | None:
    """Summarize recent market breadth trajectory up to record['as_of'] (zero lookahead)."""
    if "as_of" not in record or "market_breadth_pct" not in record:
        return None
    as_of_str = str(record["as_of"])
    current_breadth = float(record["market_breadth_pct"])
    if not np.isfinite(current_breadth):
        return None

    by_day: dict[str, float] = {as_of_str: current_breadth}
    if run_dir is not None and run_dir.is_dir():
        for path in sorted(run_dir.glob("????-??-??.json")):
            day = path.stem
            if day <= as_of_str:
                eff = load_effective_record(run_dir, day)
                if eff is not None and isinstance(eff.get("market_breadth_pct"), (int, float)):
                    val = float(eff["market_breadth_pct"])
                    if np.isfinite(val):
                        by_day[day] = val

    if len(by_day) < window and universe:
        try:
            series = calculate_market_breadth(universe).loc[:pd.Timestamp(as_of_str)].dropna()
            for ts, val in series.tail(window).items():
                day_key = pd.Timestamp(ts).date().isoformat()
                if day_key <= as_of_str and day_key not in by_day and np.isfinite(float(val)):
                    by_day[day_key] = float(val)
        except Exception:
            pass

    by_day[as_of_str] = current_breadth
    history = [(d, round(v, 1)) for d, v in sorted(by_day.items())[-window:]]
    if len(history) < 2:
        return None

    cur_rounded = history[-1][1]
    start_val = history[0][1]
    peak_val = max(val for _, val in history)
    delta_window = round(cur_rounded - start_val, 1)
    drawdown_from_peak = round(cur_rounded - peak_val, 1)

    consecutive_drops = 0
    for idx in range(len(history) - 1, 0, -1):
        if history[idx][1] < history[idx - 1][1]:
            consecutive_drops += 1
        else:
            break

    sealed_reg = record.get("regime_evaluation") if isinstance(record.get("regime_evaluation"), dict) else {}
    sealed_blk = record.get("blocked_observations") if isinstance(record.get("blocked_observations"), dict) else {}
    block_reason = sealed_reg.get("reason") or sealed_blk.get("reason")
    sealed_blocked = bool(sealed_reg.get("blocked") or sealed_blk)

    if current_breadth < 40.0 or block_reason == "BREADTH_BELOW_40":
        status = "HALTED"
        badge = "🔴 레짐 차단 (40% 미만)"
    elif sealed_blocked or block_reason == "REGIME_ROLLOVER":
        status = "HALTED"
        badge = "🔴 레짐 차단 (단기 급락 롤오버)"
    elif drawdown_from_peak <= -5.0 or delta_window <= -5.0 or consecutive_drops >= 3:
        status = "WEAKENING"
        badge = "🟡 레짐 둔화 주의"
    else:
        status = "STABLE"
        badge = "🟢 레짐 안정/확장"

    return {
        "status": status,
        "badge": badge,
        "block_reason": block_reason,
        "history": [{"date": d, "breadth_pct": v} for d, v in history],
        "delta_pct": delta_window,
        "drawdown_from_peak_pct": drawdown_from_peak,
        "consecutive_drops": consecutive_drops,
    }


def compute_gate_funnel(
    universe: dict[str, pd.DataFrame] | None,
    eval_date: pd.Timestamp | str,
    market_breadth_pct: float | None = None,
    regime_blocked: bool | None = None,
    min_med_amt: float = 500_000_000.0,
    max_mom60_5: float = 0.25,
    max_range_ratio: float = 0.22,
    max_contraction_ratio: float = 0.75,
    min_vol_ratio: float = 1.20,
    max_breakout_ext_pct: float = 3.0,
    max_ret_5: float = 0.14,
    max_ret_1: float = 0.065,
    max_vol_spike_1d: float = 4.5,
    max_upper_wick_ratio: float = 0.35,
) -> dict | None:
    """Count stocks surviving each sequential Early Inception gate up to eval_date close."""
    if not universe:
        return None
    eval_ts = pd.Timestamp(eval_date)
    eligible = 0
    trend_liquidity = 0
    not_overextended = 0
    contraction = 0
    breakout_20d = 0
    final_basic = 0

    for df in universe.values():
        if eval_ts not in df.index:
            continue
        hist = df.loc[:eval_ts]
        if len(hist) < 125:
            continue
        c = hist["Close"]
        h = hist["High"]
        l = hist["Low"]
        o = hist["Open"] if "Open" in hist.columns else c
        v = hist["Volume"]
        amt = c * v

        current_c = float(c.iloc[-1])
        current_o = float(o.iloc[-1])
        current_h = float(h.iloc[-1])
        current_l = float(l.iloc[-1])
        if current_c <= 0:
            continue
        eligible += 1

        sma10 = float(c.rolling(10).mean().iloc[-1])
        sma20_series = c.rolling(20).mean()
        sma20 = float(sma20_series.iloc[-1])
        sma20_prev5 = float(sma20_series.iloc[-6]) if len(sma20_series) >= 6 else sma20
        sma60 = float(c.rolling(60).mean().iloc[-1])
        if not (current_c > sma10 >= sma20 and current_c > sma60 and sma20 >= sma60 * 0.99 and sma20 >= sma20_prev5):
            continue
        med_amt = float(amt.rolling(20).median().iloc[-1])
        if not np.isfinite(med_amt) or med_amt < min_med_amt:
            continue
        trend_liquidity += 1

        c_t5 = float(c.iloc[-5])
        c_t60 = float(c.iloc[-60])
        if c_t60 <= 0:
            continue
        mom60_5 = (c_t5 - c_t60) / c_t60
        ratio_to_sma60 = current_c / sma60 if sma60 > 0 else 999.0
        ret_5 = (current_c - float(c.iloc[-6])) / float(c.iloc[-6]) if len(c) >= 6 else 0.0
        ret_1 = (current_c - float(c.iloc[-2])) / float(c.iloc[-2]) if len(c) >= 2 else 0.0
        if mom60_5 < 0.0 or mom60_5 > max_mom60_5 or ratio_to_sma60 > 1.16 or ret_5 > max_ret_5 or ret_1 > max_ret_1:
            continue
        not_overextended += 1

        prior_h20 = float(h.iloc[-21:-1].max()) if len(h) >= 21 else float(h.iloc[:-1].max())
        prior_l20 = float(l.iloc[-21:-1].min()) if len(l) >= 21 else float(l.iloc[:-1].min())
        prior_h60 = float(h.iloc[-61:-1].max()) if len(h) >= 61 else float(h.iloc[:-1].max())
        prior_l60 = float(l.iloc[-61:-1].min()) if len(l) >= 61 else float(l.iloc[:-1].min())
        if prior_h20 <= 0 or prior_l20 <= 0 or prior_h60 <= 0 or prior_l60 <= 0:
            continue
        range_20 = prior_h20 - prior_l20
        range_60 = prior_h60 - prior_l60
        range_width_ratio = range_20 / current_c
        contraction_ratio = range_20 / range_60 if range_60 > 0 else 1.0
        effective_max_contraction = max(max_contraction_ratio, 0.85) if range_width_ratio <= 0.12 else max_contraction_ratio
        if range_width_ratio > max_range_ratio or contraction_ratio > effective_max_contraction:
            continue
        contraction += 1

        breakout_ext_pct = (current_c / prior_h20 - 1.0) * 100.0 if prior_h20 > 0 else 0.0
        bar_range = current_h - current_l
        upper_wick_ratio = (current_h - max(current_c, current_o)) / bar_range if bar_range > 0 else 0.0
        if current_c < prior_h20 or breakout_ext_pct > max_breakout_ext_pct or current_c < current_o or upper_wick_ratio > max_upper_wick_ratio:
            continue
        breakout_20d += 1

        prior_vol = float(v.iloc[-25:-5].median()) if len(v) >= 25 else float(v.iloc[:-5].median())
        recent_vol = float(v.iloc[-5:].median())
        vol_ratio = recent_vol / prior_vol if prior_vol > 0 else 0.0
        vol_spike_1d = float(v.iloc[-1]) / prior_vol if prior_vol > 0 else 0.0
        if (vol_ratio < min_vol_ratio and vol_spike_1d < 1.35) or vol_spike_1d > max_vol_spike_1d:
            continue

        hl = (h.iloc[-20:] - l.iloc[-20:]).replace(0, np.nan)
        mf_mult = ((c.iloc[-20:] - l.iloc[-20:]) - (h.iloc[-20:] - c.iloc[-20:])) / hl
        mf_vol = mf_mult * v.iloc[-20:]
        sum_vol = float(v.iloc[-20:].sum())
        cmf20 = float(mf_vol.sum() / sum_vol) if sum_vol > 0 else -1.0
        if cmf20 < 0.02:
            continue
        final_basic += 1

    if eligible == 0:
        return None
    ranks_contraction = compute_early_contraction_rankings(universe, eval_ts)
    technical_contraction = 0 if ranks_contraction.empty else int(len(ranks_contraction))
    technical_basic = final_basic
    is_halted = bool(
        regime_blocked is True
        or (market_breadth_pct is not None and float(market_breadth_pct) < 40.0)
    )
    if is_halted:
        final_basic = 0
        final_contraction = 0
    else:
        final_contraction = technical_contraction
    return {
        "eligible": eligible,
        "trend_liquidity": trend_liquidity,
        "not_overextended": not_overextended,
        "contraction": contraction,
        "breakout_20d": breakout_20d,
        "technical_basic": technical_basic,
        "technical_contraction": technical_contraction,
        "final_basic": final_basic,
        "final_contraction": final_contraction,
        "regime_blocked": is_halted,
    }


def compute_action_directive(
    record: dict,
    regime_context: dict | None = None,
) -> dict[str, str]:
    """Translate sealed operational breadth, regime trend, and candidate counts into a deterministic manual action guide."""
    raw_breadth = record.get("market_breadth_pct")
    try:
        breadth = float(raw_breadth)
    except (TypeError, ValueError):
        breadth = float("nan")

    if not np.isfinite(breadth):
        return {
            "code": "DATA_INVALID",
            "headline": "⚠️ [판단 보류 · 매수 중단] 시장 폭 수치가 유효하지 않습니다. 신규 매수를 멈추고 데이터 상태를 먼저 확인하세요.",
            "new_buy": "전면 보류 (0원) — 정상 완료 일봉과 시장 폭이 확인될 때까지 신규 진입하지 마세요.",
            "holding": "기존 보유분은 종가 기준 SMA10·SMA20 추세선 이탈 및 장중 비상 에어백(-7%) 기준을 수동 점검하세요.",
            "cash_plan": "대기 자금 현금·파킹 유지.",
        }

    strategies = record.get("strategies") or {}
    n_breakout = len((strategies.get("early_inception") or {}).get("candidates") or [])
    n_contraction = len((strategies.get("early_contraction") or {}).get("candidates") or [])
    sealed_reg = record.get("regime_evaluation") if isinstance(record.get("regime_evaluation"), dict) else {}
    sealed_blk = record.get("blocked_observations") if isinstance(record.get("blocked_observations"), dict) else {}
    regime_mode = str(sealed_reg.get("regime_mode") or "BREADTH_40_ROLLOVER")
    kodex200 = sealed_reg.get("kodex200") if isinstance(sealed_reg.get("kodex200"), dict) else None
    is_v2_mode = regime_mode == "KODEX200_SMA120" and kodex200 is not None
    block_reason = sealed_reg.get("reason") or sealed_blk.get("reason")

    if is_v2_mode:
        is_record_blocked = bool(sealed_reg.get("blocked") or (not kodex200.get("bullish")))
        regime_status = "HALTED" if is_record_blocked else "STABLE"
    else:
        is_record_blocked = bool(breadth < 40.0 or sealed_reg.get("blocked") or sealed_blk)
        regime_status = (
            "HALTED"
            if is_record_blocked
            else (
                regime_context.get("status")
                if isinstance(regime_context, dict) and regime_context.get("status")
                else "STABLE"
            )
        )

    if is_record_blocked or regime_status == "HALTED":
        if is_v2_mode:
            k_close = float(kodex200.get("close") or 0.0)
            k_sma = float(kodex200.get("sma120") or 0.0)
            k_gap = float(kodex200.get("gap_pct") or 0.0)
            reason_desc = f"KODEX 200({k_close:,.0f}원) < SMA120({k_sma:,.0f}원, {k_gap:+.2f}%) 하락 레짐 차단 구간입니다."
            cash_txt = "대기 자금 100% `153130 KODEX 단기채권` 상시 파킹 또는 현금 유지 (KODEX 200 SMA120 회복 전까지 관망)."
        else:
            reason_desc = (
                "시장 폭 40% 미만 약세 차단 구간입니다."
                if (breadth < 40.0 or block_reason == "BREADTH_BELOW_40")
                else "시장 폭 단기 급락(롤오버) 차단 구간입니다."
            )
            cash_txt = "대기 자금 100% 현금 또는 파킹형 ETF(CD금리·머니마켓) 유지 (레짐 차단 해제 전까지 관망)."
        return {
            "code": "HALTED_CASH",
            "headline": "🛑 [신규 매수 중단 · 기존 보유는 최초 신호의 청산 기준 적용] 신규 진입은 멈추고, 기존 보유분만 최초 청산 기준 이탈 시 현금화하세요.",
            "new_buy": f"신규 진입 차단 (0원) — {reason_desc} 기준을 낮춘 억지 매수나 물타기를 금지합니다.",
            "holding": "기존 보유는 최초 신호의 청산 기준 적용 — 레짐 차단만으로 추세 유지 보유분을 임의 매도하지 말고, 종가가 SMA10·SMA20 추세선 아래로 마감하면 다음 날 시초가 현금화, 장중 비상 에어백(-7%) 도달 시 즉시 현금화하세요.",
            "cash_plan": cash_txt,
        }

    if regime_status == "WEAKENING":
        if n_breakout == 0 and n_contraction == 0:
            return {
                "code": "WEAKENING_NO_SIGNAL_CASH",
                "headline": "🛑 [관망 · 현금 유지] 레짐이 꺾이고 돌파 후보도 0건입니다. 지금은 사지 말고 현금(파킹)을 지키세요.",
                "new_buy": "매수 금지 (0원) — 변동성 수축 베이스가 무너진 휴식기입니다. 빈칸을 채우려 임의로 종목을 고르지 마세요.",
                "holding": "기존 보유분만 관리 — 종가가 SMA10·SMA20을 이탈하거나 수익권(+6% 이상)에서 본전(+1%) 보장 고점 대비 -5% 밀리면 다음 시초가에 현금화하세요 (장중 비상 에어백 -7%).",
                "cash_plan": "유휴 자금 100% 현금·파킹 유지 (레짐 둔화 진정 및 신규 돌파 확정 출현 대기).",
            }
        return {
            "code": "WEAKENING_DEFENSIVE",
            "headline": "⚠️ [신규 매수 보류 · 방어 우선] 시장 폭이 급락(둔화) 중입니다. 신규 진입은 쉬거나 평소 비중의 절반 이하로만 제한하세요.",
            "new_buy": "원칙적 관망 권고 — 둔화 구간의 소수 돌파는 손절 빈도가 높습니다. 진입하더라도 1슬롯 비중을 절반(계좌의 1/6 이하)으로 줄이고, 평가일 종가 추격 대신 표의 ‘익일 눌림 매수가 (1차/2차)’ 지정가 체결만 수용하세요.",
            "holding": "장중 단순 노이즈(-5%)에 흔들리지 말고 종가 기준 추세선(SMA10·SMA20) 이탈 시 다음 시초가 현금화, 장중 비상 에어백(-7%) 도달 시 즉시 현금화하세요 (추가 물타기 금지).",
            "cash_plan": "현금·파킹 비중 70~100% 방어 유지.",
        }

    if n_breakout == 0 and n_contraction == 0:
        return {
            "code": "STABLE_WAIT_CASH",
            "headline": "⏸️ [현금 대기] 시장은 안정적이나 오늘 조건을 통과한 종목이 없습니다. 현금을 쥐고 다음 신호를 기다리세요.",
            "new_buy": "대기 (0원) — 조건 충족 후보가 나올 때까지 쉬는 것도 전략의 일부입니다.",
            "holding": "기존 보유분은 종가 기준 SMA10·SMA20 이탈 시 익일 시초가 현금화, 수익권(+6% 이상) 도달 후에는 본전(+1%) 보장 고점 대비 -5% 트레일링 기준에 따라 관리하세요.",
            "cash_plan": "현금·파킹 대기 (신규 돌파 출현 시 투입 준비).",
        }

    if n_breakout == 0 and n_contraction > 0:
        if is_v2_mode:
            return {
                "code": "STABLE_WATCH_PIVOT",
                "headline": "👀 [길목 대기 · 고점 돌파 확인 후 익일 시초가 진입] 미리 선취매하지 말고, 20일 기준고점 돌파 마감 후 대응하세요.",
                "new_buy": f"선취매 보류 — 오늘 ‘20일 돌파 확정’ 후보가 0건입니다(수축 대기 {n_contraction}건). 20일 기준고점 돌파 마감 확인 후 익일 시초가(`NEXT_OPEN`) + 1% 위험예산(상한 33%)으로 위성 진입하세요.",
                "holding": "기존 보유분은 종가 기준 SMA10·SMA20 추세선 이탈 전까지 보유하고, 이탈 마감 시 다음 시초가에 현금화하세요 (장중 비상 에어백 -7%).",
                "cash_plan": "돌파 확인 전까지 `153130` 단기채 파킹/현금 대기.",
            }
        return {
            "code": "STABLE_WATCH_PIVOT",
            "headline": "👀 [길목 대기 · 고점 돌파 확인 후 매수] 미리 선취매하지 말고, 20일 기준고점을 실제로 넘을 때 진입하세요.",
            "new_buy": f"선취매 보류 — 오늘 ‘20일 돌파 확정’ 후보가 0건입니다(수축 대기 {n_contraction}건). 20일 기준고점 돌파 마감 확인 후 다음 날 눌림목 지정가로 대응하세요.",
            "holding": "기존 보유분은 종가 기준 SMA10·SMA20 추세선 이탈 전까지 보유하고, 이탈 마감 시 다음 시초가에 현금화하세요.",
            "cash_plan": "돌파 확인 전까지 현금·파킹 대기.",
        }

    if is_v2_mode:
        return {
            "code": "STABLE_BUY_READY",
            "headline": "✅ [일반주 위성 진입 가능 · 익일 시초가(NEXT_OPEN)] KODEX 200 ≥ SMA120 + ‘20일 돌파 확정’ 신호가 켜졌습니다.",
            "new_buy": f"‘20일 돌파 확정’ 상위 후보({n_breakout}건) 대상 **익일 시초가(`NEXT_OPEN`)** + **1.0% 위험예산(상한 33%, 최대 3슬롯)** 소액 위성 진입 (`T-189` 검증: 눌림목 지정가는 역선택 열위로 폐기, 원장 `outcomes.json`과 100% 일치). 강세 섹터 대장주(`Strategy C`)는 아래 `SECTOR_V1` 패널과 병행 관찰하세요.",
            "holding": "① 종가 기준 추세선(수익 +3% 이상 시 SMA10, 초기 진입 시 SMA20 및 -3%) 이탈 시 익일 시초가 청산, ② 장중 비상 에어백(-7%) 도달 시 즉시 손절, ③ 수익권(+6% 이상) 안착 후 본전(+1%) 보장 고점 대비 -5% 트레일링 적용.",
            "cash_plan": "미투입 대기 자금은 `153130 KODEX 단기채권` 상시 파킹 유지 (중복 물타기 금지).",
        }

    return {
        "code": "STABLE_BUY_READY",
        "headline": "✅ [이제 분할 매수 가능] 레짐 안정 + ‘20일 돌파 확정’ 신호가 켜졌습니다. 종가 추격을 피하고 익일 눌림목 지정가로 분할 진입하세요.",
        "new_buy": f"‘20일 돌파 확정’ 상위 후보({n_breakout}건) 대상 최대 3슬롯(종목당 계좌의 1/3 이내) 분할 진입 — 일봉 돌파 종목은 익일 장중 차익매물로 눌렸다가 반등하는 경우가 많으므로 평가일 종가나 갭상승 시초가를 추격하지 마세요. 표의 ‘익일 눌림 매수가 (1차: 돌파폭 절반·-1% / 2차: 20일 기준고점·-2%)’에 분할 지정가를 걸어 저점 체결만 수용하세요.",
        "holding": "장중 -5% 노이즈 손절 대신 ① 종가 기준 추세선(수익 +3% 이상 시 SMA10, 초기 진입 시 SMA20 및 -3%) 이탈 시 익일 시초가 청산, ② 장중 비상 에어백(-7%) 도달 시 즉시 손절, ③ 수익권(+6% 이상) 안착 후에는 본전(+1%) 보장 고점 대비 -5% 트레일링으로 수익을 확정하세요.",
        "cash_plan": "3슬롯 외 잔여 자금은 현금·파킹 유지 (동일 종목 중복 물타기 금지).",
    }


def _describe_bar_state_up_to(
    frame: pd.DataFrame | None,
    as_of_ts: pd.Timestamp,
    universe_median_ret20: float | None,
) -> dict | None:
    """Summarize strictly completed daily bar metrics up to as_of_ts (zero lookahead)."""
    if frame is None or frame.empty or as_of_ts not in frame.index:
        return None
    hist = frame.loc[:as_of_ts]
    if hist.empty:
        return None
    c = hist["Close"].astype(float)
    h = hist["High"].astype(float)
    l = hist["Low"].astype(float)
    close_now = float(c.iloc[-1])
    if not np.isfinite(close_now) or close_now <= 0.0:
        return None

    ret20: float | None = None
    if len(c) >= 21 and float(c.iloc[-21]) > 0.0:
        val = float(c.iloc[-1] / c.iloc[-21] - 1.0)
        if np.isfinite(val):
            ret20 = val

    rel20: float | None = None
    if ret20 is not None and universe_median_ret20 is not None and np.isfinite(universe_median_ret20):
        rel20 = float(ret20 - universe_median_ret20)

    if rel20 is None or ret20 is None:
        rs_label = "상대강도 미산출"
    elif rel20 > 0.0 and ret20 >= 0.0:
        rs_label = f"상대강도 우위(20일 {ret20:+.1%} · 중앙대비 {rel20 * 100.0:+.1f}%p)"
    elif rel20 > 0.0 and ret20 < 0.0:
        rs_label = f"상대강도 우위·절대하락(20일 {ret20:+.1%} · 중앙대비 {rel20 * 100.0:+.1f}%p)"
    else:
        rs_label = f"상대강도 열위(20일 {ret20:+.1%} · 중앙대비 {rel20 * 100.0:+.1f}%p)"

    contraction_label = "수축 미산출"
    if len(hist) >= 61:
        prior_h20 = float(h.iloc[-21:-1].max())
        prior_l20 = float(l.iloc[-21:-1].min())
        prior_h60 = float(h.iloc[-61:-1].max())
        prior_l60 = float(l.iloc[-61:-1].min())
        r20 = prior_h20 - prior_l20
        r60 = prior_h60 - prior_l60
        if prior_h20 > 0.0 and r60 > 0.0 and r20 >= 0.0:
            width = r20 / close_now
            c_ratio = r20 / r60
            eff_max = 0.85 if width <= 0.12 else 0.75
            if width <= 0.25 and c_ratio <= eff_max:
                contraction_label = f"수축 충족(수축비 {c_ratio:.2f})"
            else:
                contraction_label = f"수축 미충족(수축비 {c_ratio:.2f})"

    sma10 = float(c.rolling(10).mean().iloc[-1]) if len(c) >= 10 else float("nan")
    sma20 = float(c.rolling(20).mean().iloc[-1]) if len(c) >= 20 else float("nan")
    return {
        "close": close_now,
        "ret20": ret20,
        "rel20": rel20,
        "rs_label": rs_label,
        "contraction_label": contraction_label,
        "sma10": sma10,
        "sma20": sma20,
        "hist": hist,
    }


def compute_regime_observations(
    record: dict,
    run_dir: Path | None = None,
    full_universe: dict[str, pd.DataFrame] | None = None,
    eval_universe: dict[str, pd.DataFrame] | None = None,
    regime_context: dict | None = None,
    max_horizon: int = 20,
) -> dict | None:
    """Build read-only bear-regime observation rows strictly up to record['as_of'].

    Separates:
      1) `차단 전 포착 추적`: Stocks captured before the halt within `max_horizon` sessions,
         showing initial capture date/close, path to `as_of` close, relative strength,
         contraction state, and original exit-rule status (no buy/stop/qty recommendations).
      2) `차단 중 첫 포착`: Stocks passing all technical gates on `as_of` except the market
         regime gate, explicitly labeled `레짐 때문에 제외` (never enters `outcomes.json`).
    """
    if "as_of" not in record or "market_breadth_pct" not in record:
        return None
    try:
        breadth = float(record["market_breadth_pct"])
    except (TypeError, ValueError):
        return None
    if not np.isfinite(breadth):
        return None

    sealed_reg = record.get("regime_evaluation") if isinstance(record.get("regime_evaluation"), dict) else {}
    regime_mode = str(sealed_reg.get("regime_mode") or "BREADTH_40_ROLLOVER")
    kodex200 = sealed_reg.get("kodex200") if isinstance(sealed_reg.get("kodex200"), dict) else None
    has_sealed_blocked = isinstance(record.get("blocked_observations"), dict)
    if regime_mode == "KODEX200_SMA120" and kodex200 is not None:
        is_blocked = bool(sealed_reg.get("blocked") or (not kodex200.get("bullish")) or has_sealed_blocked)
    else:
        regime_status = (
            regime_context.get("status")
            if isinstance(regime_context, dict) and regime_context.get("status")
            else ("HALTED" if breadth < 40.0 else "STABLE")
        )
        is_blocked = bool(breadth < 40.0 or regime_status == "HALTED" or has_sealed_blocked)
    strats_now = record.get("strategies") or {}
    today_breakouts = (strats_now.get("early_inception") or {}).get("candidates") or []
    today_contractions = (strats_now.get("early_contraction") or {}).get("candidates") or []
    today_breakout_codes = {str(p.get("code", "")).strip() for p in today_breakouts if p.get("code")}
    if not is_blocked and run_dir is None and (today_breakouts or not today_contractions):
        return None

    as_of_str = str(record["as_of"])
    as_of_ts = pd.Timestamp(as_of_str)
    price_book = full_universe or eval_universe or {}
    primary_book = eval_universe or full_universe or {}

    ret20_vals: list[float] = []
    for df in primary_book.values():
        if df is None or df.empty or as_of_ts not in df.index:
            continue
        sliced = df.loc[:as_of_ts]
        if len(sliced) >= 21 and float(sliced["Close"].iloc[-21]) > 0.0:
            r20 = float(sliced["Close"].iloc[-1] / sliced["Close"].iloc[-21] - 1.0)
            if np.isfinite(r20):
                ret20_vals.append(r20)
    med_ret20 = float(np.median(ret20_vals)) if ret20_vals else None

    # Session calendar <= as_of for 20-session window filtering
    calendar_days: set[str] = {as_of_str}
    for df in price_book.values():
        if df is not None and not df.empty:
            for ts in df.loc[:as_of_ts].index[-35:]:
                calendar_days.add(pd.Timestamp(ts).date().isoformat())

    prior_records: list[tuple[str, dict]] = []
    if run_dir is not None and run_dir.is_dir():
        for path in sorted(run_dir.glob("????-??-??.json")):
            day = path.stem
            if day < as_of_str:
                eff = load_effective_record(run_dir, day)
                if eff is not None:
                    prior_records.append((day, eff))
                    calendar_days.add(day)

    ordered_sessions = sorted(d for d in calendar_days if d <= as_of_str)
    session_pos = {d: i for i, d in enumerate(ordered_sessions)}
    as_of_pos = session_pos[as_of_str]

    # 1. Pre-halt captured stocks within max_horizon sessions
    tracked_by_code: dict[str, dict] = {}
    for day, eff in prior_records:
        if day in session_pos and (as_of_pos - session_pos[day]) > max_horizon:
            continue
        strats = eff.get("strategies") or {}
        for strat_key, strat_label in (
            ("early_inception", "돌파확정"),
            ("early_contraction", "수축임박"),
        ):
            cands = (strats.get(strat_key) or {}).get("candidates") or []
            for pick in cands:
                code = str(pick.get("code", "")).strip()
                if not code or code in today_breakout_codes:
                    continue
                if code not in tracked_by_code:
                    tracked_by_code[code] = {
                        "code": code,
                        "name": str(pick.get("name", code)),
                        "first_date": day,
                        "first_close": float(pick.get("close", 0.0) or 0.0),
                        "origin_label": strat_label,
                    }

    exit_reason_labels = {
        "STOP_LOSS": "비상손절(-7%)",
        "SMA10_WEAKENING": "추세선이탈",
        "PEAK_TRAILING_STOP": "고점트레일링",
    }
    pre_halt_rows: list[dict] = []
    for code, info in tracked_by_code.items():
        first_date = info["first_date"]
        first_close = info["first_close"]
        frame = price_book.get(code)
        bar_state = _describe_bar_state_up_to(frame, as_of_ts, med_ret20)
        if bar_state is not None:
            hist = bar_state["hist"]
            elapsed = int((hist.index > pd.Timestamp(first_date)).sum())
            if elapsed > max_horizon:
                continue
            cur_close = bar_state["close"]
            chg_pct = (cur_close / first_close - 1.0) * 100.0 if first_close > 0 else 0.0
            path_str = f"{cur_close:,.0f}원 ({chg_pct:+.1f}% · {elapsed}거래일 경과)"

            sim = simulate_trade_with_weakening_exit(hist, pd.Timestamp(first_date), max_horizon=max_horizon)
            if sim.get("status") == "COMPLETED" and sim.get("exit_reason") != "MAX_HORIZON":
                r_lbl = exit_reason_labels.get(str(sim["exit_reason"]), str(sim["exit_reason"]))
                exit_note = f"청산기준 도달({str(sim['exit_date'])[5:]} {r_lbl})"
            elif sim.get("status") == "COMPLETED" and elapsed >= max_horizon:
                exit_note = f"20일 관찰만료({str(sim['exit_date'])[5:]})"
            elif sim.get("status") == "INSUFFICIENT_FUTURE_BARS" and elapsed == 1:
                f_bars = hist.loc[hist.index > pd.Timestamp(first_date)]
                d1_open = float(f_bars.iloc[0]["Open"])
                d1_low = float(f_bars.iloc[0]["Low"])
                if d1_open > 0.0 and d1_low <= d1_open * 0.93:
                    exit_note = f"청산기준 도달({str(f_bars.index[0].date())[5:]} 비상손절(-7%))"
                else:
                    exit_note = "최초신호 추세 관찰(1일차)"
            else:
                s20 = bar_state["sma20"]
                if np.isfinite(s20) and cur_close < s20:
                    exit_note = "SMA20 하회(청산전 점검)"
                else:
                    exit_note = "최초신호 추세 유지"
            status_str = f"{bar_state['rs_label']} · {bar_state['contraction_label']} · `{exit_note}`"
        else:
            path_str = "시세 미수신 (일봉 조회 시 갱신)"
            status_str = f"원 신호: `{info['origin_label']}` · 시세 확인 대기"

        track_prefix = "차단 전 포착 추적" if is_blocked else "이전 포착 추적"
        pre_halt_rows.append(
            {
                "category": f"{track_prefix} (`{info['origin_label']}`)",
                "code": code,
                "name": info["name"],
                "first_capture_str": (
                    f"`{first_date}` ({first_close:,.0f}원)" if first_close > 0 else f"`{first_date}`"
                ),
                "current_path_str": path_str,
                "status_str": status_str,
            }
        )

    # 2. Newly qualified during regime block (or pre-breakout contraction watch when confirmed breakouts == 0)
    blocked_src: list[tuple[str, dict, str, str]] = []
    if is_blocked:
        sealed_obs = record.get("blocked_observations")
        if isinstance(sealed_obs, dict):
            for item in sealed_obs.get("early_inception") or []:
                blocked_src.append(("차단 중 첫 포착", item, "20일돌파 충족", "**`레짐 때문에 제외`**"))
            for item in sealed_obs.get("early_contraction") or []:
                blocked_src.append(("차단 중 첫 포착", item, "20일수축 충족", "**`레짐 때문에 제외`**"))
        elif primary_book:
            inc_df = compute_early_inception_rankings(primary_book, as_of_ts)
            if not inc_df.empty:
                for item in inc_df.head(TOP_N).to_dict(orient="records"):
                    blocked_src.append(("차단 중 첫 포착", item, "20일돌파 충족", "**`레짐 때문에 제외`**"))
            con_df = compute_early_contraction_rankings(primary_book, as_of_ts)
            if not con_df.empty:
                for item in con_df.head(TOP_N).to_dict(orient="records"):
                    blocked_src.append(("차단 중 첫 포착", item, "20일수축 충족", "**`레짐 때문에 제외`**"))
    elif not today_breakouts and today_contractions:
        for item in today_contractions:
            blocked_src.append(("수축 관찰 (미돌파)", item, "20일수축 충족", "**`20일 고점 미돌파로 제외`**"))

    # Find earliest blocked capture within current contiguous blocked streak
    current_streak_first: dict[str, tuple[str, float, str]] = {}
    if is_blocked:
        for day, eff in reversed(prior_records):
            eff_strats = eff.get("strategies") or {}
            had_active = any((eff_strats.get(k) or {}).get("candidates") for k in ("early_inception", "early_contraction"))
            eff_b = eff.get("market_breadth_pct")
            eff_blocked_obs = eff.get("blocked_observations")
            if had_active or (isinstance(eff_b, (int, float)) and float(eff_b) >= 40.0 and not isinstance(eff_blocked_obs, dict)):
                break
            if isinstance(eff_blocked_obs, dict):
                for k_name in ("early_inception", "early_contraction"):
                    for b_item in eff_blocked_obs.get(k_name) or []:
                        b_code = str(b_item.get("code", "")).strip()
                        if b_code:
                            current_streak_first[b_code] = (
                                day,
                                float(b_item.get("close", 0.0) or 0.0),
                                str(b_item.get("name", b_code)),
                            )

    seen_blocked: set[str] = set(tracked_by_code.keys()) | set(today_breakout_codes)
    blocked_rows: list[dict] = []
    for row_cat, item, cond_label, excl_label in blocked_src:
        code = str(item.get("code", "")).strip()
        if not code or code in seen_blocked:
            continue
        seen_blocked.add(code)
        cur_close = float(item.get("close", 0.0) or 0.0)
        name = str(item.get("name", code))
        if code in current_streak_first:
            f_day, f_close, f_name = current_streak_first[code]
            if name == code and f_name:
                name = f_name
            chg = (cur_close / f_close - 1.0) * 100.0 if f_close > 0 else 0.0
            first_str = f"`{f_day}` ({f_close:,.0f}원)" if f_close > 0 else f"`{f_day}`"
            path_str = f"{cur_close:,.0f}원 ({chg:+.1f}%)"
        else:
            first_str = f"`{as_of_str}` ({cur_close:,.0f}원)" if cur_close > 0 else f"`{as_of_str}`"
            path_str = f"{cur_close:,.0f}원 (당일 첫 포착)"

        b_frame = primary_book[code] if code in primary_book else price_book.get(code)
        bar_state = _describe_bar_state_up_to(b_frame, as_of_ts, med_ret20)
        if bar_state is not None:
            rs_part = bar_state["rs_label"]
            con_part = bar_state["contraction_label"]
        else:
            c_ratio = item.get("contraction_ratio")
            rs_part = "상대강도 미산출"
            con_part = f"수축 충족(수축비 {float(c_ratio):.2f})" if isinstance(c_ratio, (int, float)) else cond_label

        blocked_rows.append(
            {
                "category": row_cat,
                "code": code,
                "name": name,
                "first_capture_str": first_str,
                "current_path_str": path_str,
                "status_str": f"{rs_part} · {con_part} · {cond_label} · {excl_label}",
            }
        )

    if not is_blocked and not pre_halt_rows and not blocked_rows:
        return None

    return {
        "is_blocked": is_blocked,
        "should_render": True,
        "pre_halt_rows": pre_halt_rows,
        "blocked_rows": blocked_rows,
    }


def render_panel(
    record: dict,
    observed_days: dict[tuple[str, str], int],
    regime_context: dict | None = None,
    gate_funnel: dict | None = None,
    regime_observations: dict | None = None,
    live_kodex200_regime: dict | None = None,
) -> str:
    """Render a sealed decision with Market Regime, Today's Action Summary, and 20d Confirmed Breakout table."""
    strategies = record["strategies"]
    breadth = record["market_breadth_pct"]
    sealed_reg = record.get("regime_evaluation") if isinstance(record.get("regime_evaluation"), dict) else {}
    sealed_blk = record.get("blocked_observations") if isinstance(record.get("blocked_observations"), dict) else {}
    regime_mode = str(sealed_reg.get("regime_mode") or "BREADTH_40_ROLLOVER")
    kodex200 = sealed_reg.get("kodex200") if isinstance(sealed_reg.get("kodex200"), dict) else None
    is_v2_mode = regime_mode == "KODEX200_SMA120" and kodex200 is not None
    block_reason = sealed_reg.get("reason") or sealed_blk.get("reason")
    if is_v2_mode:
        is_record_blocked = bool(sealed_reg.get("blocked") or (not kodex200.get("bullish")))
        lamp = "🔴 후보 선별 중단 (KODEX 200 < SMA120)" if is_record_blocked else "🟢 관찰 가능 (KODEX 200 ≥ SMA120)"
    else:
        is_record_blocked = bool(breadth < 40.0 or sealed_reg.get("blocked") or sealed_blk)
        if breadth < 40.0:
            lamp = "🔴 후보 선별 중단"
        elif is_record_blocked:
            lamp = "🔴 후보 선별 중단 (레짐 롤오버)"
        else:
            lamp = "🟢 관찰 가능"
    fetched_kst = datetime.fromisoformat(record["fetched_at"]).astimezone(KST)
    fetched_label = fetched_kst.strftime("%Y-%m-%d %H:%M KST")
    directive = compute_action_directive(record, regime_context=regime_context)
    eval_meta = record.get("evaluation_meta") if isinstance(record.get("evaluation_meta"), dict) else {}
    univ_note = ""
    if eval_meta.get("universe_status"):
        u_file = eval_meta.get("universe_file") or "스냅샷"
        u_q = eval_meta.get("universe_quarter")
        q_tag = f"/{u_q}" if u_q else ""
        univ_note = f" · 종목군 `{eval_meta['universe_status']}{q_tag}` (`{u_file}`)"

    if is_v2_mode:
        k_close = float(kodex200["close"])
        k_sma = float(kodex200["sma120"])
        k_gap = float(kodex200["gap_pct"])
        header_line = (
            f'> {lamp} · **KODEX 200** `{k_close:,.0f}원` vs SMA120 `{k_sma:,.0f}원` (**{k_gap:+.2f}%**) · '
            f'참고 시장 폭(SMA60) **{breadth:.1f}%** · 기준 완료 일봉 `{record["as_of"]}`{univ_note}'
        )
    else:
        header_line = f'> {lamp} · 시장 폭(SMA60) **{breadth:.1f}%** · 기준 완료 일봉 `{record["as_of"]}`{univ_note}'

    lines = ["### 🌐 시장 상황", "", header_line]
    if (not is_v2_mode) and isinstance(live_kodex200_regime, dict) and live_kodex200_regime.get("close"):
        lk_close = float(live_kodex200_regime["close"])
        lk_sma = float(live_kodex200_regime["sma120"])
        lk_gap = float(live_kodex200_regime["gap_pct"])
        lk_icon = "🟢" if live_kodex200_regime.get("bullish") else "🔴"
        lines.extend([
            "",
            f'> {lk_icon} **일반주 `v2` 단일 레짐 전환 적용 (`T-189`):** 다음 거래일 봉인부터 `KODEX 200 ≥ SMA120` + 분기 고정 종목군 + `NEXT_OPEN` 기준 적용 '
            f'(기준일 KODEX 200 `{lk_close:,.0f}원` vs SMA120 `{lk_sma:,.0f}원`, **{lk_gap:+.2f}%**)',
        ])
    if regime_context and len(regime_context.get("history", [])) >= 2:
        hist_items = regime_context["history"]
        trail = " → ".join(f'{item["breadth_pct"]:.1f}% (`{item["date"][5:]}`)' for item in hist_items)
        span = len(hist_items) - 1
        delta = regime_context["delta_pct"]
        dd = regime_context["drawdown_from_peak_pct"]
        prefix_badge = "ℹ️ 참고 폭 추이" if is_v2_mode else regime_context["badge"]
        lines.extend([
            "",
            f'> {prefix_badge} · **최근 {len(hist_items)}거래일 추이:** {trail} '
            f'({span}일 변화 **{delta:+.1f}%p**, 고점 대비 **{dd:+.1f}%p**)',
        ])
    if gate_funnel and gate_funnel.get("eligible", 0) > 0:
        tech_b = gate_funnel.get("technical_basic")
        tech_note = (
            f" · 기술통과 `{tech_b}`건(레짐차단 제외)"
            if isinstance(tech_b, int) and tech_b > gate_funnel["final_basic"]
            else ""
        )
        lines.extend([
            "",
            f'> **게이트별 생존 (`{gate_funnel["eligible"]}`종목 평가):** '
            f'추세·대금 `{gate_funnel["trend_liquidity"]}` → '
            f'비과열 `{gate_funnel["not_overextended"]}` → '
            f'20일 수축 `{gate_funnel["contraction"]}` → '
            f'**최종 통과: 돌파 확정 `{gate_funnel["final_basic"]}`건 (고점돌파 `{gate_funnel["breakout_20d"]}`)**{tech_note}',
        ])
    disclosure_line = (
        "- **일반주 위성·전진 관찰 고지 (`T-189 v2`):** 이 패널은 **소액 위성·전진 관찰 트랙**(분기 고정 150 · `KODEX 200 SMA120` · `NEXT_OPEN` · 1% 위험예산)이며 자동 주문·수익성 확정 안내가 아닙니다. 전진 원장(`outcomes.json`)과 100% 동일한 `익일 시초가`·장중 `-7%` 비상 손절·추세 이탈 기준으로 집계하며, 실전 60거래 축적 후 재판정합니다. *(강세 섹터 대장주 `Strategy C`는 아래 `SECTOR_V1` 패널과 연동)*"
        if is_v2_mode
        else "- **관찰·평가 기준 고지 (P1 재검증 대상):** 이 패널은 완료 일봉 기반 규칙 관찰용이며 자동 주문·수익성 확정 안내가 아닙니다. 표의 `익일 눌림 매수가`와 `-5% 참조선`은 참고 기준이며, 전진 원장(`outcomes.json`)은 익일 시가 진입·장중 `-7%` 비상 손절·추세 이탈 기준으로 별도 집계합니다."
    )
    lines.extend([
        "",
        "### 🎯 오늘의 대응 지침 (규칙 기반 요약)", "",
        f'> **{directive["headline"]}**',
        "",
        f'- **신규 매수:** {directive["new_buy"]}',
        disclosure_line,
        f'- **보유 종목 (현금화 기준):** {directive["holding"]}',
        f'- **대기 자금:** {directive["cash_plan"]}',
        "",
    ])

    has_legacy_mode2 = (
        "mode2" in strategies
        and strategies["mode2"].get("score_field") == "composite_score"
    )
    if has_legacy_mode2:
        display_blocks = [
            ("mode2", "모드 2 · 과거 봉인 기록", strategies["mode2"]),
            ("early_inception", "상승 초입 · 20일 돌파 확정",
             strategies.get("early_inception", {"score_field": "inception_score", "candidates": []})),
        ]
    else:
        display_blocks = [
            ("early_inception", "상승 초입 · 20일 돌파 확정" + (" (`v2` 위성 · NEXT_OPEN)" if is_v2_mode else ""),
             strategies.get("early_inception", {"score_field": "inception_score", "candidates": []})),
        ]

    for strategy, title, block in display_blocks:
        if is_v2_mode and strategy != "mode2":
            table_hdr = "| 순위 | 종목 | 연속 포착 | 평가일 종가 | 익일 시초가 진입 · 1% 위험 참고수량 | 20일 기준고점 (돌파이격) | 비상 손절(-7%) / 추세선 | 수치 근거 |"
        else:
            table_hdr = "| 순위 | 종목 | 연속 포착 | 평가일 종가 (추격금지) | 익일 눌림 매수가 (1차 / 2차) | 20일 기준고점 (돌파이격) | 참조 손절 / 추세선 | 수치 근거 |"
        lines.extend([
            f"### {title}", "",
            f'> 갱신: `{fetched_label}` · 기준 완료 일봉: `{record["as_of"]}`', "",
            table_hdr,
            "|---:|:---|---:|---:|:---|:---|:---|:---|",
        ])
        for rank, pick in enumerate(block["candidates"], 1):
            name = str(pick["name"]).replace("|", "/").replace("\n", " ")
            if pick.get("prior_h20"):
                ext_pct = pick.get("breakout_ext_pct", (pick["close"] / pick["prior_h20"] - 1.0) * 100.0)
                pivot_col = f'{pick["prior_h20"]:,.0f}원 ({ext_pct:+.1f}%)'
            else:
                pivot_col = "-"

            if is_v2_mode and strategy != "mode2":
                qty_r1 = int(pick.get("ref_qty_30m_risk1pct") or 0)
                entry_col = (
                    f"**익일 시초가** · `{qty_r1:,}주` (3,000만원·1%위험/상한33%)"
                    if qty_r1 > 0
                    else "**익일 시초가** (수량 미산출)"
                )
                stop_7 = pick.get("emergency_stop_7pct") or (pick["close"] * 0.93)
                if pick.get("sma10"):
                    ref_col = f'-7% {stop_7:,.0f}원 · SMA10 {pick["sma10"]:,.0f}원'
                else:
                    ref_col = f'-7% {stop_7:,.0f}원'
            else:
                if pick.get("prior_h20"):
                    pb1 = pick.get("pullback_buy_1") or min((pick["close"] + pick["prior_h20"]) / 2.0, pick["close"] * 0.99)
                    pb2 = pick.get("pullback_buy_2") or min(pick["prior_h20"], pick["close"] * 0.98)
                    entry_col = f"**{pb1:,.0f}원** / {pb2:,.0f}원"
                else:
                    entry_col = "-"
                stop_5 = pick.get("stop_price_5pct") or (pick["close"] * 0.95)
                if pick.get("sma10"):
                    ref_col = f'-5% {stop_5:,.0f}원 · SMA10 {pick["sma10"]:,.0f}원'
                else:
                    ref_col = f'-5% {stop_5:,.0f}원'

            if strategy == "mode2":
                reason = (f'60일 모멘텀 {pick["mom60_5"]:+.1%} · '
                          f'위험조정 모멘텀 {pick["risk_adj_mom"]:.2f} · CMF20 {pick["cmf20"]:+.2f}')
            else:
                volume = (f'5일 {pick["vol_ratio"]:.2f}x (당일 {pick["vol_spike_1d"]:.2f}x)'
                          if pick["vol_ratio"] >= 1.2
                          else f'당일 {pick["vol_spike_1d"]:.2f}x (5일 {pick["vol_ratio"]:.2f}x)')
                if "contraction_ratio" in pick:
                    reason = (f'수축비 {pick["contraction_ratio"]:.2f} '
                              f'(변동폭 {pick["range_width_ratio"]:.1%}) · '
                              f'{volume} · CMF20 {pick["cmf20"]:+.2f}')
                else:
                    reason = (f'20일 변동폭 {pick["range_width_ratio"]:.1%} · '
                              f'{volume} · CMF20 {pick["cmf20"]:+.2f}')
            days = observed_days.get((strategy, pick["code"]), 1)
            lines.append(
                f'| {rank} | {name} (`{pick["code"]}`) | {days}거래일째 | {pick["close"]:,.0f}원 | '
                f'{entry_col} | {pivot_col} | {ref_col} | {reason} |'
            )
        if not block["candidates"]:
            lines.append("| - | 조건 충족 없음 | - | - | - | - | - | - |")
        lines.append("")

    eff_obs = (
        regime_observations
        if regime_observations is not None
        else compute_regime_observations(record, regime_context=regime_context)
    )
    if eff_obs and (eff_obs.get("is_blocked") or eff_obs.get("should_render")):
        obs_rows = list(eff_obs.get("pre_halt_rows") or []) + list(eff_obs.get("blocked_rows") or [])
        obs_heading = (
            "#### 🔍 약세장 관찰 기록 (매수 추천 아님 · 경로 확인 전용)"
            if eff_obs.get("is_blocked")
            else "#### 🔍 포착 추적 및 수축 관찰 기록 (매수 추천 아님 · 경로 확인 전용)"
        )
        lines.extend([
            obs_heading,
            "",
            "> 매수가·수량·손절선을 제시하지 않는 순수 관찰 기록입니다. **차단 전/이전 포착 추적**은 최근 20거래일 내 정상 신호의 이후 경로이며, **차단 중 첫 포착 / 수축 관찰**은 기술적 조건을 통과했으나 **레짐 또는 고점 미돌파로 제외**된 종목입니다.",
            "",
            "| 구분 | 종목 | 최초 포착일 (당시 종가) | 기준일 종가 (포착 대비 경로) | 상대강도 · 수축 · 상태 |",
            "|:---|:---|:---|:---|:---|",
        ])
        for row in obs_rows:
            r_name = str(row.get("name", row.get("code", ""))).replace("|", "/").replace("\n", " ")
            r_code = str(row.get("code", ""))
            lines.append(
                f"| {row['category']} | {r_name} (`{r_code}`) | "
                f"{row['first_capture_str']} | {row['current_path_str']} | {row['status_str']} |"
            )
        if not obs_rows:
            lines.append("| - | 관찰 대상 없음 | - | - | - |")
        lines.append("")
    return "\n".join(lines)


def _fmt_delta_pp(val: float | None) -> str:
    if val is None or not np.isfinite(val):
        return ""
    if abs(val) < 0.005:
        return " (`보합 0.00%p`)"
    arrow = "▲" if val > 0.0 else "▼"
    return f" (`{arrow} {val:+.2f}%p`)"


def _fmt_delta_1dp(val: float | None) -> str:
    if val is None or not np.isfinite(val):
        return ""
    if abs(val) < 0.05:
        return " (`보합 0.0%p`)"
    arrow = "▲" if val > 0.0 else "▼"
    return f" (`{arrow} {val:+.1f}%p`)"


def render_simple_panel(
    record: dict,
    observed_days: dict[tuple[str, str], int],
    *,
    regime_context: dict | None = None,
    gate_funnel: dict | None = None,
    live_kodex200_regime: dict | None = None,
    live_us_regime: dict | None = None,
) -> str:
    """Render compact directional README panel: `① 시장 상태` + `② 일반주 — 20일 돌파`."""
    strategies = record["strategies"]
    breadth = float(record["market_breadth_pct"])
    sealed_reg = record.get("regime_evaluation") if isinstance(record.get("regime_evaluation"), dict) else {}
    sealed_blk = record.get("blocked_observations") if isinstance(record.get("blocked_observations"), dict) else {}
    eval_meta = record.get("evaluation_meta") if isinstance(record.get("evaluation_meta"), dict) else {}

    # Prefer benchmark dict that includes `gap_delta_pp` when available
    sealed_k200 = sealed_reg.get("kodex200") if isinstance(sealed_reg.get("kodex200"), dict) else None
    if sealed_k200 is not None and sealed_k200.get("gap_delta_pp") is not None:
        kr_reg = sealed_k200
    elif isinstance(live_kodex200_regime, dict) and live_kodex200_regime.get("close"):
        kr_reg = live_kodex200_regime
    else:
        kr_reg = sealed_k200
    us_reg = live_us_regime if isinstance(live_us_regime, dict) else None

    if isinstance(kr_reg, dict) and kr_reg.get("close"):
        kr_blocked = not bool(kr_reg.get("bullish"))
    else:
        kr_blocked = bool(breadth < 40.0 or sealed_reg.get("blocked") or sealed_blk)

    # Strictly causal 1-session market breadth delta (same-universe preferred, fallback to regime_context history)
    breadth_delta_pp: float | None = None
    same_4d = sealed_reg.get("same_universe_recent_4d")
    if isinstance(same_4d, list) and len(same_4d) >= 2:
        try:
            breadth_delta_pp = round(float(same_4d[-1]["breadth_pct"]) - float(same_4d[-2]["breadth_pct"]), 1)
        except (KeyError, TypeError, ValueError):
            breadth_delta_pp = None
    if breadth_delta_pp is None and isinstance(regime_context, dict):
        hist = regime_context.get("history")
        if isinstance(hist, list) and len(hist) >= 2:
            try:
                breadth_delta_pp = round(float(hist[-1]["breadth_pct"]) - float(hist[-2]["breadth_pct"]), 1)
            except (KeyError, TypeError, ValueError):
                breadth_delta_pp = None

    fetched_kst = datetime.fromisoformat(record["fetched_at"]).astimezone(KST)
    fetched_label = fetched_kst.strftime("%Y-%m-%d %H:%M KST")

    lines = [
        f'### ① 시장 상태 (`{record["as_of"]}` 완료 일봉 · 관찰 전용 · 자동 주문 없음)',
        "",
        "| 시장 | 현재가 | SMA120 이격 (전일 대비) | 상태 |",
        "|:---|---:|---:|:---|",
    ]
    if isinstance(kr_reg, dict) and kr_reg.get("close"):
        k_c, k_g = float(kr_reg["close"]), float(kr_reg["gap_pct"])
        k_d = _fmt_delta_pp(kr_reg.get("gap_delta_pp"))
        k_v = "🟢 상승" if kr_reg.get("bullish") else "🔴 하락"
        lines.append(
            f"| 🇰🇷 한국 ([`069500`](https://finance.naver.com/item/main.naver?code=069500)) | "
            f"{k_c:,.0f}원 | {k_g:+.2f}%{k_d} | {k_v} |"
        )
    else:
        k_v = "🔴 하락" if kr_blocked else "🟢 상승"
        lines.append(f"| 🇰🇷 한국 (시장 폭) | {breadth:.1f}% | 40.0% 기준 | {k_v} |")

    if isinstance(us_reg, dict) and us_reg.get("close"):
        u_c, u_g = float(us_reg["close"]), float(us_reg["gap_pct"])
        u_d = _fmt_delta_pp(us_reg.get("gap_delta_pp"))
        u_v = "🟢 상승" if us_reg.get("bullish") else "🔴 하락"
        lines.append(
            f"| 🇺🇸 미국 ([`360750`](https://finance.naver.com/item/main.naver?code=360750)) | "
            f"{u_c:,.0f}원 | {u_g:+.2f}%{u_d} | {u_v} |"
        )

    us_blocked = (not bool(us_reg.get("bullish"))) if isinstance(us_reg, dict) else kr_blocked
    if kr_blocked and us_blocked:
        status_summary = "🔴 **양시장 신규 진입 차단** *(기존 보유분만 최초 청산 기준 적용)*"
    elif kr_blocked:
        status_summary = "🟡 **국내 차단 · 미국 ETF만 관찰 가능**"
    elif us_blocked:
        status_summary = "🟡 **국내 관찰 가능 · 미국 ETF 차단**"
    else:
        status_summary = "🟢 **양시장 신규 관찰 가능** *(수익성 미확정 · 위험예산 참고)*"

    b_delta_str = _fmt_delta_1dp(breadth_delta_pp)
    lines.extend([
        "",
        f"> 시장 폭 **{breadth:.1f}%**{b_delta_str} · {status_summary}",
        "",
        "### ② 일반주 — 20일 돌파 (`분기 고정 150` · 익일 시초가)",
        "",
        f'> 갱신: `{fetched_label}` · 기준 완료 일봉: `{record["as_of"]}`',
        "",
    ])

    cands = list((strategies.get("early_inception") or {}).get("candidates") or [])
    con_cands = list((strategies.get("early_contraction") or {}).get("candidates") or [])
    tech_counts = eval_meta.get("technical_pass_counts") if isinstance(eval_meta.get("technical_pass_counts"), dict) else None
    if tech_counts is not None:
        tech_breakout = int(tech_counts.get("early_inception", 0) or 0)
        tech_contraction = int(tech_counts.get("early_contraction", 0) or 0)
    elif isinstance(gate_funnel, dict) and gate_funnel.get("technical_basic") is not None:
        tech_breakout = int(gate_funnel.get("technical_basic", 0) or 0)
        tech_contraction = int(gate_funnel.get("technical_contraction", 0) or 0)
    elif sealed_blk:
        tech_breakout = len(sealed_blk.get("early_inception") or [])
        tech_contraction = len(sealed_blk.get("early_contraction") or [])
    else:
        tech_breakout = len(cands)
        tech_contraction = len(con_cands)

    lines.append(
        f"> 확정 **{len(cands)}종목** · 기술적 돌파 충족 **{tech_breakout}종목** · 돌파 직전 수축 **{tech_contraction}종목**"
    )

    if cands:
        lines.extend([
            "",
            "| 순위 | 종목 | 연속 | 종가 | 익일 시초가 · 참고수량 (3,000만원) | 20일 고점 | 비상손절(-7%) / SMA10 |",
            "|---:|:---|---:|---:|:---|---:|:---|",
        ])
        for rank, pick in enumerate(cands, 1):
            name = str(pick["name"]).replace("|", "/").replace("\n", " ")
            days = observed_days.get(("early_inception", pick["code"]), 1)
            c_px = float(pick["close"])
            qty_r1 = int(pick.get("ref_qty_30m_risk1pct") or 0)
            entry_col = f"**익일 시초가** · `{qty_r1:,}주` (1%위험)" if qty_r1 > 0 else "**익일 시초가**"
            pivot_col = f'{float(pick["prior_h20"]):,.0f}원' if pick.get("prior_h20") else "-"
            stop_7 = float(pick.get("emergency_stop_7pct") or (c_px * 0.93))
            sma10_str = f' / SMA10 {float(pick["sma10"]):,.0f}원' if pick.get("sma10") else ""
            lines.append(
                f'| {rank} | {name} (`{pick["code"]}`) | {days}일 | {c_px:,.0f}원 | '
                f'{entry_col} | {pivot_col} | -7% {stop_7:,.0f}원{sma10_str} |'
            )

    # Use only the sealed day's ranked rows. A contraction has not broken out yet.
    watches = []
    shown = {p["code"] for p in cands}
    groups = (
        ("기술적 돌파 충족", sealed_blk.get("early_inception") or []),
        ("수축 · 돌파 전", (sealed_blk.get("early_contraction") or []) if sealed_blk else con_cands),
    )
    for label, items in groups:
        for item in items:
            code = str(item.get("code") or "")
            price = item.get("close")
            if (code in shown or not re.fullmatch(r"[0-9A-Z]{6}", code)
                    or not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0):
                continue
            shown.add(code)
            name = str(item.get("name") or code).replace("|", "/").replace("\n", " ")
            link = f"[{name}](https://finance.naver.com/item/main.naver?code={code})"
            high = item.get("prior_h20")
            pivot = f" · 20일 고점 {high:,.0f}원" if isinstance(high, (int, float)) and math.isfinite(high) and high > 0 else ""
            watches.append(f"| {link} (`{code}`) | {price:,.0f}원 | 🟡 {label}{pivot} |")
    if watches:
        note = "시장 차단으로 제외된 관찰 종목" if sealed_blk or kr_blocked else "돌파 전 수축 관찰 종목"
        lines.extend([
            "",
            "| 주목 종목 | 종가 | 상태 |",
            "|:---|---:|:---|",
            *watches[:TOP_N],
            "",
            f"> *{note}이며 진입 후보가 아닙니다.*",
        ])

    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--runs", type=Path, default=DEFAULT_RUNS)
    parser.add_argument("--readme", type=Path, help="메인 README의 DUAL_FORWARD 패널 갱신")
    args = parser.parse_args()
    try:
        result = capture(args.data, args.manifest, args.runs)
    except ValueError as exc:
        if str(exc) in {"PRICE_SNAPSHOT_STALE_OR_FUTURE", "SAME_DAY_CLOSE_UNVERIFIED",
                        "MARKET_BREADTH_COVERAGE_INSUFFICIENT", "INSUFFICIENT_SAME_DAY_COVERAGE",
                        "UNIVERSE_FALLBACK_OR_PARTIAL"}:
            print(json.dumps({"status": "SKIPPED", "reason": str(exc)}, ensure_ascii=False))
            return 0
        if str(exc) != "SIGNAL_DATE_ALREADY_SEALED_WITH_DIFFERENT_INPUT":
            raise
        # The sealed record stays untouched; the fresh snapshot is used only for gap recovery.
        finding = inspect(args.data, args.manifest)
        prior = load_effective_record(args.runs, finding["as_of"])
        result = {"reused": True, "record": prior, "finding": finding}
    finding = result["finding"]
    backfilled = backfill_missing(finding, args.manifest, args.runs)
    outcomes = resolve(args.runs, finding["universe"], finding["as_of"])
    out_path = args.runs.parent / "outcomes.json"
    out_path.write_text(json.dumps(outcomes, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                        encoding="utf-8")
    record = (load_effective_record(args.runs, finding["as_of"]) or result["record"]) if result["reused"] else result["record"]
    counts = {key: len(block["candidates"]) for key, block in record["strategies"].items()}
    observed_days = consecutive_observation_days(record, args.runs, finding["universe"])
    fresh_codes = finding.get("fresh_codes") or list(finding["universe"])
    eval_universe = {code: finding["universe"][code] for code in fresh_codes if code in finding["universe"]}
    regime_context = compute_regime_context(record, args.runs, eval_universe)
    sealed_funnel = record.get("gate_funnel") if isinstance(record.get("gate_funnel"), dict) else None
    sealed_blocked = bool(
        isinstance(record.get("blocked_observations"), dict)
        or (isinstance(record.get("regime_evaluation"), dict) and record["regime_evaluation"].get("blocked"))
    )
    same_input_hashes = (
        not result["reused"]
        or (record.get("source") or {}).get("price_sha256") == finding.get("hashes")
    )
    gate_funnel = (
        sealed_funnel
        if sealed_funnel is not None
        else (
            compute_gate_funnel(
                eval_universe,
                record["as_of"],
                market_breadth_pct=record.get("market_breadth_pct"),
                regime_blocked=sealed_blocked,
            )
            if same_input_hashes
            else None
        )
    )
    regime_observations = compute_regime_observations(
        record,
        run_dir=args.runs,
        full_universe=finding["universe"],
        eval_universe=eval_universe,
        regime_context=regime_context,
    )
    live_kodex200 = compute_kodex200_regime(finding.get("benchmark_069500"), record["as_of"])
    live_us = compute_benchmark_sma120_regime(
        finding.get("benchmark_360750"),
        record["as_of"],
        code="360750",
        name="TIGER 미국S&P500",
    )
    panel = render_simple_panel(
        record,
        observed_days,
        regime_context=regime_context,
        gate_funnel=gate_funnel,
        live_kodex200_regime=live_kodex200,
        live_us_regime=live_us,
    )
    (args.runs.parent / "latest.md").write_text(panel, encoding="utf-8")
    if args.readme:
        update_readme_panel(args.readme, panel)
    status = "CAPTURED" if not result["reused"] else ("BACKFILLED" if backfilled else "REUSED")
    print(json.dumps({"as_of": finding["as_of"], "signal_count": counts,
                      "status": status, "backfilled": backfilled,
                      "reused": result["reused"], "resolved": len(outcomes["resolved"]),
                      "pending": outcomes["pending_count"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

