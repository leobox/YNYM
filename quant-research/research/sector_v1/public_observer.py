"""Public daily observation & README panel builder for T-145 v1.0 Sector RS (`RS20`) + KR Leaders (`C`).

Strictly adheres to `docs/tasks/T-145-spec-v1.md` (§§1-7, §9) and `quant-research/AGENTS.md`:
- Zero order/trading execution APIs.
- Pre-reviewed, 6-month frozen `KR` & `US` non-leveraged equity sector representative mapping
  (`v1.0-public-obs-2026H2`) with currency/FX-hedge matched regional benchmarks (`069500`, `360750`).
- Uninterrupted daily observation & `RS20` transition tracking even when regional `SMA120` regime is bearish.
- Weekly candidate tables (`B` representative sector ETFs & `C` domestic sector leading stocks, max 3 slots each)
  never pad with unqualified instruments (`0` candidates allowed) and separate confirmed week-end rebalance
  closes from mid-week observation previews.
- `C` evaluates per-sector top-5 20d median turnover common-stock constituents (no 5조원 market-cap ceiling)
  by `RS20` vs the sector's representative ETF (`> 0`), `Close > SMA60`, and `Close - SMA20 <= 2 * ATR20`,
  while marking `US` individual stocks as `NOT_IMPLEMENTED_OVERSEAS_CONSTITUENTS` (representative ETF only, §4).
- Explicit provenance banner stating public KRX price bars and current-date public ETF constituent snapshots
  lack verified total-return dividend reinvestment and historical survivorship-free PIT constituents
  (forward observation only, not profitability proof).
"""

from __future__ import annotations

from datetime import datetime
from html import escape
from pathlib import Path
import re
from typing import Mapping, Sequence
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from . import SPEC_TASK_ID, SPEC_VERSION
from .execution_e0 import compute_target_qty
from .journal_e1 import compute_e1_entry_check_band
from .models import (
    MIN_HISTORY_BARS,
    FrozenSectorMapping,
    RegionalBenchmarkSpec,
    SectorETFSpec,
    clean_and_validate_bars,
)
from .signals import (
    DailySignalSnapshot,
    SectorObservationRow,
    compute_rs20_series,
    compute_wilder_atr20,
    evaluate_daily_snapshot,
    pit_split_adjusted_ohlc,
    select_weekly_etf_candidates_b,
)

KST = ZoneInfo("Asia/Seoul")
DEFAULT_REFERENCE_CAPITAL_KRW = 30_000_000.0
PUBLIC_MAPPING_VERSION = "v1.0-public-obs-2026H2"
PUBLIC_MAPPING_FREEZE_DATE = "2026-11-06"
PUBLIC_MAPPING_VALID_FROM = "2026-11-06"
PUBLIC_MAPPING_VALID_UNTIL = "2027-05-07"
OBSERVATION_SCHEMA_VERSION = "1.3"
HIGH_WINRATE_MAX_STOCK_EXT_ATR = 0.8
V11_SLOT_RISK_BUDGET = 0.010
V11_MAX_SLOT_WEIGHT = 1.0 / 3.0

# Pension-eligible spot/bond defensive ETFs (zero futures, zero synthetic swap, zero leverage;
# exact account eligibility should still be verified with the brokerage).
PENSION_DEFENSIVE_ETFS: tuple[tuple[str, str, str], ...] = (
    ("153130", "KODEX 단기채권", "PARKING_SHORT_BOND"),
    ("114260", "KODEX 국고채3년", "KR_BOND_3Y"),
    ("148070", "KIWOOM 국고채10년", "KR_BOND_10Y"),
    ("329750", "TIGER 미국달러단기채권액티브", "US_USD_SHORT_BOND"),
    ("411060", "ACE KRX금현물", "KRX_GOLD_SPOT"),
)
PARKING_ETF_CODE = "153130"

SECTOR_V1_START = "<!-- SECTOR_V1:START -->"
SECTOR_V1_END = "<!-- SECTOR_V1:END -->"

# Standard KRX 6-char common stock code ending in '0' (supports alphanumeric codes like 0126Z0 while
# excluding preferred shares ending in 5/7/8/9/K/L/M, cash/futures codes, and foreign tickers).
_KRX_COMMON_CODE_RE = re.compile(r"^[0-9]{4}[0-9A-Z]0$")


def is_eligible_kr_common_constituent(
    code: str,
    name: str,
    excluded_etf_codes: set[str] | frozenset[str] = frozenset(),
) -> bool:
    """Return True if `(code, name)` is an eligible KRX common-stock constituent (not ETF/preferred/SPAC/REIT)."""
    clean_code = str(code or "").strip()
    clean_name = str(name or "").strip()
    if not clean_code or not clean_name:
        return False
    if not _KRX_COMMON_CODE_RE.fullmatch(clean_code):
        return False
    if clean_code in excluded_etf_codes:
        return False
    if "스팩" in clean_name or "리츠" in clean_name:
        return False
    return True


def build_frozen_public_sector_mapping() -> FrozenSectorMapping:
    """Return the pre-reviewed, 6-month frozen `KR` & `US` sector ETF mapping (§2)."""
    benchmarks = {
        "KR": RegionalBenchmarkSpec(
            region="KR",
            code="069500",
            name="KODEX 200",
            currency="KRW",
            fx_hedged=False,
        ),
        "US": RegionalBenchmarkSpec(
            region="US",
            code="360750",
            name="TIGER 미국S&P500",
            currency="KRW",
            fx_hedged=False,
        ),
    }

    raw_specs = (
        # KR domestic non-leveraged equity sectors (13 distinct sectors, KRW unhedged)
        ("396500", "TIGER 반도체TOP10", "KR", "반도체", "FnGuide 반도체TOP10"),
        ("305720", "KODEX 2차전지산업", "KR", "2차전지", "FnGuide 2차전지산업"),
        ("487240", "KODEX AI전력핵심설비", "KR", "전력설비", "iSelect AI전력핵심설비"),
        ("466920", "SOL 조선TOP3플러스", "KR", "조선", "FnGuide 조선TOP3플러스"),
        ("0080G0", "KODEX 방산TOP10", "KR", "방산", "iSelect 방산TOP10"),
        ("228790", "TIGER 화장품", "KR", "화장품/소비재", "Wise 화장품"),
        ("117700", "KODEX 건설", "KR", "건설", "KRX 건설"),
        ("466940", "TIGER 은행고배당플러스TOP10", "KR", "은행", "FnGuide 은행고배당플러스TOP10"),
        ("434730", "HANARO 원자력iSelect", "KR", "원자력", "iSelect 원자력"),
        ("364970", "TIGER 바이오TOP10", "KR", "바이오/헬스케어", "FnGuide 바이오TOP10"),
        ("445290", "KODEX 로봇액티브", "KR", "로봇/자동화", "KRX/FnGuide 로봇산업"),
        ("102970", "KODEX 증권", "KR", "증권", "KRX 증권"),
        ("091180", "KODEX 자동차", "KR", "자동차", "KRX 자동차"),
        # US non-leveraged equity sectors (7 pure-US sectors, KRW unhedged, no mixed-global/covered-call)
        ("381180", "TIGER 미국필라델피아반도체나스닥", "US", "반도체", "PHLX Semiconductor"),
        ("458730", "TIGER 미국배당다우존스", "US", "배당/가치주", "Dow Jones US Dividend 100"),
        ("381170", "TIGER 미국테크TOP10 INDXX", "US", "빅테크/플랫폼", "Indxx US Tech Top 10"),
        ("0173Y0", "KODEX 미국AI광통신네트워크", "US", "광통신/네트워크", "US AI Optical Network"),
        ("487230", "KODEX 미국AI전력핵심인프라", "US", "전력/인프라", "iSelect US AI Power Infra"),
        ("0183J0", "TIGER 미국우주테크", "US", "우주항공/방산", "US Space & Defense Tech"),
        ("0041D0", "KODEX 미국AI소프트웨어TOP10", "US", "AI소프트웨어", "US Enterprise AI Software"),
    )

    representatives: dict[tuple[str, str], SectorETFSpec] = {}
    for code, name, region, sector, underlying_index in raw_specs:
        representatives[(region, sector)] = SectorETFSpec(
            code=code,
            name=name,
            region=region,
            sector=sector,
            underlying_index=underlying_index,
            currency="KRW",
            fx_hedged=False,
            asset_class="EQUITY_SECTOR",
            mapping_reviewed=True,
        )

    mapping = FrozenSectorMapping(
        mapping_version=PUBLIC_MAPPING_VERSION,
        freeze_date=pd.Timestamp(PUBLIC_MAPPING_FREEZE_DATE),
        valid_from=pd.Timestamp(PUBLIC_MAPPING_VALID_FROM),
        valid_until=pd.Timestamp(PUBLIC_MAPPING_VALID_UNTIL),
        benchmarks=benchmarks,
        representatives=representatives,
        is_pit_verified=False,
    )
    mapping.validate_lock_period(require_six_month_lock=True)
    return mapping


def is_confirmed_weekly_rebalance_close(as_of: str | pd.Timestamp, fetched_at: datetime) -> bool:
    """Return True when `as_of` is the confirmed final completed trading bar of its ISO week (§3).

    - Any Friday completed bar (`weekday == 4`) is the regular KRX week-end close.
    - If Friday was a KRX holiday and the run executes after Friday 16:00 KST (or on Sat/Sun)
      within the same ISO year-week, the latest completed session of that week (`Thu`/`Wed`)
      is also confirmed as the week-end rebalance session.
    - Mid-week Mon-Thu runs observed before Friday 16:00 KST return `False` (`MIDWEEK_OBSERVATION_ONLY`).
    """
    as_of_ts = pd.Timestamp(as_of).normalize()
    if as_of_ts.weekday() == 4:
        return True
    now_kst = fetched_at.astimezone(KST)
    after_friday_close = (now_kst.weekday() == 4 and now_kst.hour >= 16) or (now_kst.weekday() >= 5)
    if not after_friday_close:
        return False
    as_iso = as_of_ts.isocalendar()
    now_iso = pd.Timestamp(now_kst.date()).isocalendar()
    return (int(as_iso.year), int(as_iso.week)) == (int(now_iso.year), int(now_iso.week))


def _gate_failure_reasons(row: SectorObservationRow) -> list[str]:
    reasons: list[str] = []
    if not row.region_coverage_ok:
        reasons.append("지역 커버리지 미달")
    if not row.regime_bullish:
        reasons.append("지역 레짐 차단(<SMA120)")
    if row.rs20 <= 0.0:
        reasons.append("RS20≤0")
    if row.rs20_improvement_5d <= 0.0:
        reasons.append("5일 개선≤0")
    if row.close <= row.sma60:
        reasons.append("SMA60 하회")
    if (row.close - row.sma20) > (2.0 * row.atr20):
        reasons.append("2ATR 이격 초과")
    return reasons


def _completed_traded_bars_up_to(df: pd.DataFrame, eval_ts: pd.Timestamp) -> pd.DataFrame:
    sliced = df.loc[:eval_ts]
    if sliced.empty:
        return sliced
    mask = sliced["Volume"].astype(float) > 0.0
    if "Halted" in sliced.columns:
        mask = mask & (~sliced["Halted"].astype(bool))
    return sliced.loc[mask]


def _evaluate_kr_constituent_on_date(
    *,
    code: str,
    name: str,
    eval_ts: pd.Timestamp,
    stock_df: pd.DataFrame,
    etf_tr_series: pd.Series,
    etf_sessions: pd.Index,
) -> dict | None:
    """Evaluate one `KR` common-stock constituent on `eval_ts` against its sector ETF (§4).

    Matches `signals._evaluate_single_stock_on_date` 100% on `turnover20`, `rs20`, `close`,
    `sma20`, `sma60`, and Wilder `atr20` using strictly completed bars `<= eval_ts`.
    """
    sliced = stock_df.loc[:eval_ts]
    if sliced.empty or sliced.index[-1] != eval_ts:
        return None
    if bool(sliced["Halted"].iloc[-1]) or float(sliced["Volume"].iloc[-1]) <= 0.0:
        return None

    completed = _completed_traded_bars_up_to(stock_df, eval_ts)
    if len(completed) < MIN_HISTORY_BARS:
        return None

    recent20 = completed.iloc[-20:]
    turnover20 = float(
        (recent20["Close"].astype(float) * recent20["Volume"].astype(float)).median()
    )
    if not np.isfinite(turnover20) or turnover20 <= 0.0:
        return None

    tr_aligned = completed["TotalReturnClose"].astype(float).reindex(etf_sessions)
    rs20_series = compute_rs20_series(tr_aligned, etf_tr_series, window=20)
    rs20_now = float(rs20_series.iloc[-1])
    if not np.isfinite(rs20_now):
        return None

    rs20_imp_5d: float | None = None
    if len(rs20_series) >= 6:
        prev5 = float(rs20_series.iloc[-6])
        if np.isfinite(prev5):
            rs20_imp_5d = float(rs20_now - prev5)

    adj = pit_split_adjusted_ohlc(completed)
    c_ser = adj["Close"]
    close_now = float(c_ser.iloc[-1])
    sma20_now = float(c_ser.iloc[-20:].mean())
    sma60_now = float(c_ser.iloc[-60:].mean())
    atr20_now = float(compute_wilder_atr20(adj, period=20).iloc[-1])
    if not np.isfinite([close_now, sma20_now, sma60_now, atr20_now]).all() or atr20_now <= 0.0:
        return None

    failures: list[str] = []
    if rs20_now <= 0.0:
        failures.append("섹터대비 RS20≤0")
    if close_now <= sma60_now:
        failures.append("SMA60 하회")
    if (close_now - sma20_now) > (2.0 * atr20_now):
        failures.append("2ATR 이격 초과")

    ext_atr20 = (close_now - sma20_now) / atr20_now
    is_non_overheated_08atr = bool(0.0 <= ext_atr20 <= HIGH_WINRATE_MAX_STOCK_EXT_ATR)
    is_pullback_5d = bool(rs20_imp_5d is not None and rs20_imp_5d <= 0.0)
    is_high_winrate_leader = bool(
        rs20_now > 0.0
        and close_now > sma60_now
        and is_non_overheated_08atr
        and is_pullback_5d
    )

    return {
        "code": code,
        "name": name,
        "turnover20": turnover20,
        "rs20_vs_sector": rs20_now,
        "rs20_vs_sector_imp_5d": rs20_imp_5d,
        "close": close_now,
        "sma20": sma20_now,
        "sma60": sma60_now,
        "atr20": atr20_now,
        "ext_atr20": ext_atr20,
        "is_above_sma20": bool(close_now >= sma20_now),
        "is_non_overheated_08atr": is_non_overheated_08atr,
        "is_pullback_5d": is_pullback_5d,
        "is_high_winrate_leader": is_high_winrate_leader,
        "is_stock_qualified": bool(
            rs20_now > 0.0
            and close_now > sma60_now
            and (close_now - sma20_now) <= (2.0 * atr20_now)
        ),
        "stock_gate_failures": failures,
    }


def _serialize_stock_candidate(
    member: Mapping[str, object],
    reference_capital: float = DEFAULT_REFERENCE_CAPITAL_KRW,
) -> dict:
    close_val = float(member["close"])
    sma20_val = float(member["sma20"])
    sma60_val = float(member["sma60"])
    atr20_val = float(member["atr20"])
    band = compute_e1_entry_check_band(
        signal_sma20=sma20_val,
        signal_close=close_val,
        signal_atr20=atr20_val,
    )
    ext_atr = (close_val - sma20_val) / atr20_val if atr20_val > 0 else 0.0
    imp_5d = member.get("rs20_vs_sector_imp_5d")
    is_pb_5d = bool(imp_5d is not None and float(imp_5d) <= 0.0)
    is_non_overheated = bool(0.0 <= ext_atr <= HIGH_WINRATE_MAX_STOCK_EXT_ATR)
    non_rs_failures = [
        f for f in list(member.get("stock_gate_failures") or []) if f != "섹터대비 RS20≤0"
    ]
    return {
        "code": str(member["code"]),
        "name": str(member["name"]),
        "close": round(close_val, 2),
        "sma20": round(sma20_val, 2),
        "sma60": round(sma60_val, 2),
        "atr20": round(atr20_val, 2),
        "ext_atr20": round(ext_atr, 4),
        "rs20_vs_sector": round(float(member["rs20_vs_sector"]), 6),
        "rs20_vs_sector_improvement_5d": (
            round(float(imp_5d), 6) if imp_5d is not None else None
        ),
        "turnover20_median_krw": round(float(member["turnover20"]), 2),
        "is_stock_qualified": bool(member["is_stock_qualified"]),
        "is_non_overheated_08atr": is_non_overheated,
        "is_pullback_5d": is_pb_5d,
        "is_high_winrate_leader": bool(
            bool(member["is_stock_qualified"]) and is_non_overheated and is_pb_5d
        ),
        "stock_gate_failures": non_rs_failures,
        "e1_check_lower_exclusive_sma20": band["lower_exclusive_sma20"],
        "e1_check_upper_inclusive": band["upper_inclusive_close_plus_half_atr"],
        "target_price_plus_10pct": round(close_val * 1.10, 2),
        "stop_price_minus_5pct": round(close_val * 0.95, 2),
        "reference_stop_close_minus_2atr": round(close_val - 2.0 * atr20_val, 2),
        "reference_qty_30m_krw": int(
            compute_target_qty(
                nav_t=reference_capital,
                signal_close=close_val,
                signal_atr20=atr20_val,
            )
        ),
    }


def _evaluate_sector_leader_pool(
    *,
    obs: SectorObservationRow,
    eval_ts: pd.Timestamp,
    cleaned_bars: Mapping[str, pd.DataFrame],
    sector_constituents: Mapping[tuple[str, str], Sequence[Mapping[str, str]]] | None,
    excluded_etf_codes: set[str],
    reference_capital: float = DEFAULT_REFERENCE_CAPITAL_KRW,
) -> tuple[dict, list[dict]]:
    """Return `(leader_observation_summary, qualifying_top5_candidates_for_c)` for one sector."""
    if obs.region != "KR":
        return (
            {
                "status": "NOT_APPLICABLE_OVERSEAS_ETF_ONLY",
                "reason": "해외 개별주 C 미실시 (§4 · 대표 ETF 전용)",
                "evaluated_constituent_count": 0,
                "top5_liquid_count": 0,
                "outperforming_top5_count": 0,
                "leader": None,
                "pullback_leader": None,
            },
            [],
        )

    if sector_constituents is None or (obs.region, obs.sector) not in sector_constituents:
        return (
            {
                "status": "NO_CONSTITUENT_SNAPSHOT",
                "reason": "국내 섹터 구성종목 스냅샷 미수신",
                "evaluated_constituent_count": 0,
                "top5_liquid_count": 0,
                "outperforming_top5_count": 0,
                "leader": None,
                "pullback_leader": None,
            },
            [],
        )

    raw_members = sector_constituents.get((obs.region, obs.sector)) or ()
    etf_df = cleaned_bars.get(obs.code)
    if etf_df is None:
        return (
            {
                "status": "SECTOR_ETF_BARS_MISSING",
                "reason": "섹터 대표 ETF 일봉 없음",
                "evaluated_constituent_count": 0,
                "top5_liquid_count": 0,
                "outperforming_top5_count": 0,
                "leader": None,
                "pullback_leader": None,
            },
            [],
        )

    # Same sector ETF reference series as `signals._select_weekly_stock_candidates_shared`
    etf_sliced = etf_df.loc[:eval_ts]
    etf_completed = (
        etf_sliced.loc[~etf_sliced["Halted"].astype(bool)]
        if "Halted" in etf_sliced.columns
        else etf_sliced
    )
    if etf_completed.empty:
        return (
            {
                "status": "SECTOR_ETF_BARS_MISSING",
                "reason": "섹터 대표 ETF 완료 일봉 없음",
                "evaluated_constituent_count": 0,
                "top5_liquid_count": 0,
                "outperforming_top5_count": 0,
                "leader": None,
                "pullback_leader": None,
            },
            [],
        )

    etf_tr = etf_completed["TotalReturnClose"].astype(float)
    etf_sessions = etf_completed.index

    seen_codes: set[str] = set()
    evaluated_members: list[dict] = []
    for item in raw_members:
        m_code = str(item.get("code", "")).strip()
        m_name = str(item.get("name", "")).strip()
        if not is_eligible_kr_common_constituent(m_code, m_name, excluded_etf_codes):
            continue
        if m_code in seen_codes:
            continue
        seen_codes.add(m_code)
        s_df = cleaned_bars.get(m_code)
        if s_df is None:
            continue
        info = _evaluate_kr_constituent_on_date(
            code=m_code,
            name=m_name,
            eval_ts=eval_ts,
            stock_df=s_df,
            etf_tr_series=etf_tr,
            etf_sessions=etf_sessions,
        )
        if info is not None:
            evaluated_members.append(info)

    if not evaluated_members:
        return (
            {
                "status": "INSUFFICIENT_CONSTITUENT_BARS",
                "reason": "유효 완료 일봉(120거래일+) 구성종목 없음",
                "evaluated_constituent_count": 0,
                "top5_liquid_count": 0,
                "outperforming_top5_count": 0,
                "leader": None,
                "pullback_leader": None,
            },
            [],
        )

    # Strict per-sector top 5 by 20d median turnover (tie-breaker: code ascending, §4 line 56)
    evaluated_members.sort(key=lambda m: (-m["turnover20"], m["code"]))
    top5_liquid = evaluated_members[:5]

    outperforming = [m for m in top5_liquid if m["rs20_vs_sector"] > 0.0]
    outperforming.sort(key=lambda m: (-m["rs20_vs_sector"], -m["turnover20"], m["code"]))

    qualifying = [m for m in outperforming if m["is_stock_qualified"]]
    pullback_pool = [m for m in qualifying if m["is_high_winrate_leader"]]

    if not outperforming:
        return (
            {
                "status": "NO_OUTPERFORMING_TOP5_STOCK",
                "reason": "거래대금 상위 5개 내 섹터 대표 대비 RS20>0 종목 없음",
                "evaluated_constituent_count": len(evaluated_members),
                "top5_liquid_count": len(top5_liquid),
                "outperforming_top5_count": 0,
                "leader": None,
                "pullback_leader": None,
            },
            [],
        )

    top1 = outperforming[0]
    non_rs_failures = [f for f in top1["stock_gate_failures"] if f != "섹터대비 RS20≤0"]
    leader_summary = {
        "status": "QUALIFIED_STOCK_GATE" if not non_rs_failures else "OUTPERFORMING_SECTOR_WATCH",
        "reason": "개별주 추세·비과열 통과" if not non_rs_failures else ", ".join(non_rs_failures),
        "evaluated_constituent_count": len(evaluated_members),
        "top5_liquid_count": len(top5_liquid),
        "outperforming_top5_count": len(outperforming),
        "leader": _serialize_stock_candidate(top1, reference_capital=reference_capital),
        "pullback_leader": (
            _serialize_stock_candidate(pullback_pool[0], reference_capital=reference_capital)
            if pullback_pool
            else None
        ),
    }
    return leader_summary, qualifying


def _derive_high_winrate_recommendations(
    *,
    candidates_b: Sequence[Mapping[str, object]],
    observations: Sequence[Mapping[str, object]],
    benchmarks: Mapping[str, Mapping[str, object]],
    weekly_confirmed: bool,
) -> list[dict]:
    """Build the high-win-rate B+C hybrid recommendation list (max 3 slots).

    Rules verified in T-155/T-156:
    1) Sector must be in `weekly_candidates_b`, have `rs_transition_label == "강세 지속"` (10d continuous RS20>0),
       and hold `signal_close >= signal_sma20` (20-day line support).
    2) If `region == "KR"` and `KR` sub-regime is `"UP"` (`Close >= SMA120` & `SMA20` 5d rising) and the sector
       has a non-overheated 5-day pullback leader (`0 <= ext_atr20 <= 0.8` & `5d RS imp <= 0`), select `STOCK_C`.
    3) Otherwise (leader overheated `>0.8 ATR`, 5d spike, `SIDE` transition market, or `US` sector), route to
       the Representative Sector ETF (`ETF_B`) to avoid single-stock mean reversion and gap risk.
    """
    obs_by_key = {
        (str(r.get("region")), str(r.get("sector"))): r
        for r in observations
        if isinstance(r, Mapping)
    }
    used_codes: set[str] = set()
    recommendations: list[dict] = []

    for cand in candidates_b:
        if len(recommendations) >= 3:
            break
        reg = str(cand.get("region", ""))
        sec = str(cand.get("sector", ""))
        label = str(cand.get("rs_transition_label", ""))
        c_px = float(cand.get("signal_close", 0.0) or 0.0)
        sma20_px = float(cand.get("signal_sma20", 0.0) or 0.0)
        atr20_px = float(cand.get("signal_atr20", 0.0) or 0.0)
        if label != "강세 지속" or c_px < sma20_px or c_px <= 0.0:
            continue

        bm = benchmarks.get(reg, {}) if isinstance(benchmarks, Mapping) else {}
        sub_regime = str(bm.get("sub_regime") or ("UP" if bm.get("regime_bullish") else "DOWN"))
        obs_row = obs_by_key.get((reg, sec), {})
        l_obs = (
            obs_row.get("leader_observation")
            if isinstance(obs_row, Mapping) and isinstance(obs_row.get("leader_observation"), Mapping)
            else {}
        )

        # Check pullback_leader first, or fallback to leader if it satisfies high-winrate criteria
        pb_leader = l_obs.get("pullback_leader") if isinstance(l_obs, Mapping) else None
        raw_leader = l_obs.get("leader") if isinstance(l_obs, Mapping) else None
        chosen_stock: Mapping[str, object] | None = None
        if isinstance(pb_leader, Mapping) and pb_leader.get("code"):
            chosen_stock = pb_leader
        elif isinstance(raw_leader, Mapping) and raw_leader.get("code"):
            l_close = float(raw_leader.get("close", 0.0) or 0.0)
            l_sma20 = float(raw_leader.get("sma20", 0.0) or 0.0)
            l_atr20 = float(raw_leader.get("atr20", 0.0) or 0.0)
            l_ext = (l_close - l_sma20) / l_atr20 if l_atr20 > 0 else 999.0
            l_imp = raw_leader.get("rs20_vs_sector_improvement_5d")
            if (
                bool(raw_leader.get("is_stock_qualified"))
                and 0.0 <= l_ext <= HIGH_WINRATE_MAX_STOCK_EXT_ATR
                and l_imp is not None
                and float(l_imp) <= 0.0
            ):
                chosen_stock = raw_leader

        if (
            reg == "KR"
            and sub_regime == "UP"
            and chosen_stock is not None
            and str(chosen_stock.get("code")) not in used_codes
        ):
            s_code = str(chosen_stock["code"])
            used_codes.add(s_code)
            s_close = float(chosen_stock["close"])
            s_sma20 = float(chosen_stock["sma20"])
            s_atr20 = float(chosen_stock["atr20"])
            s_ext = (s_close - s_sma20) / s_atr20 if s_atr20 > 0 else 0.0
            recommendations.append(
                {
                    "slot": len(recommendations) + 1,
                    "action_type": "BUY_PULLBACK_LEADER_C",
                    "action_badge": "🎯 눌림대장주(C)",
                    "region": reg,
                    "sector": sec,
                    "code": s_code,
                    "name": str(chosen_stock["name"]),
                    "close": round(s_close, 2),
                    "sma20": round(s_sma20, 2),
                    "atr20": round(s_atr20, 2),
                    "ext_atr20": round(s_ext, 2),
                    "selection_reason": f"강세지속 섹터 · 대장주 눌림(이격 {s_ext:+.2f}ATR · 5일 숨고르기)",
                    "buy_band_lower_exclusive": float(chosen_stock["e1_check_lower_exclusive_sma20"]),
                    "buy_band_upper_inclusive": float(chosen_stock["e1_check_upper_inclusive"]),
                    "target_price_plus_10pct": round(s_close * 1.10, 2),
                    "stop_price_minus_5pct": round(s_close * 0.95, 2),
                    "stop_price_minus_2atr": float(chosen_stock["reference_stop_close_minus_2atr"]),
                    "reference_qty_30m_krw": int(chosen_stock["reference_qty_30m_krw"]),
                    "weekly_confirmed": bool(weekly_confirmed),
                }
            )
            continue

        etf_code = str(cand["code"])
        if etf_code in used_codes:
            continue
        used_codes.add(etf_code)
        etf_ext = (c_px - sma20_px) / atr20_px if atr20_px > 0 else 0.0
        if reg != "KR":
            route_reason = "강세지속 해외 섹터 · 대표 ETF(B) 전용"
        elif sub_regime != "UP":
            route_reason = "강세지속 섹터 · 혼조장(20일선 둔화)으로 대표 ETF(B) 방어 진입"
        elif isinstance(raw_leader, Mapping) and raw_leader.get("code"):
            r_close = float(raw_leader.get("close", 0.0) or 0.0)
            r_sma20 = float(raw_leader.get("sma20", 0.0) or 0.0)
            r_atr20 = float(raw_leader.get("atr20", 0.0) or 0.0)
            r_ext = (r_close - r_sma20) / r_atr20 if r_atr20 > 0 else 0.0
            route_reason = (
                f"강세지속 섹터 · 대장주({raw_leader.get('name')}) 단기과열/급등({r_ext:+.2f}ATR) → 대표 ETF(B) 대체"
            )
        else:
            route_reason = "강세지속 섹터 · 대표 섹터 ETF(B) 진입"

        recommendations.append(
            {
                "slot": len(recommendations) + 1,
                "action_type": "BUY_SECTOR_ETF_B",
                "action_badge": "🛡️ 대표ETF(B)",
                "region": reg,
                "sector": sec,
                "code": etf_code,
                "name": str(cand["name"]),
                "close": round(c_px, 2),
                "sma20": round(sma20_px, 2),
                "atr20": round(atr20_px, 2),
                "ext_atr20": round(etf_ext, 2),
                "selection_reason": route_reason,
                "buy_band_lower_exclusive": float(cand["e1_check_lower_exclusive_sma20"]),
                "buy_band_upper_inclusive": float(cand["e1_check_upper_inclusive"]),
                "target_price_plus_10pct": round(c_px * 1.10, 2),
                "stop_price_minus_5pct": round(c_px * 0.95, 2),
                "stop_price_minus_2atr": float(cand["reference_stop_close_minus_2atr"]),
                "reference_qty_30m_krw": int(cand["reference_qty_30m_krw"]),
                "weekly_confirmed": bool(weekly_confirmed),
            }
        )

    return recommendations


def evaluate_defensive_observation(
    *,
    cleaned_bars: Mapping[str, pd.DataFrame],
    eval_ts: pd.Timestamp,
    benchmarks: Mapping[str, Mapping[str, object]],
) -> dict:
    """Evaluate pension-eligible defensive ETFs strictly causally up to `eval_ts` (PIT >= 120 bars).

    T-189 operational rule:
    - Idle cash baseline (`PRACTICAL ADOPT`): `153130` (KODEX 단기채권) continuous parking.
    - Active defensive momentum (`DEF_TOP1`/`DEF_TOP2`): shadow observation only (`WITHHOLD` automatic promotion).
    """
    rows: list[dict] = []
    park_ret60: float | None = None

    for code, name, role in PENSION_DEFENSIVE_ETFS:
        df = cleaned_bars.get(code)
        if df is None or df.empty:
            rows.append(
                {
                    "code": code,
                    "name": name,
                    "role": role,
                    "eligible": False,
                    "reason": "DATA_MISSING",
                    "close": None,
                    "ret60_pct": None,
                    "excess_vs_parking_pct": None,
                    "bars_count": 0,
                }
            )
            continue
        comp = _completed_traded_bars_up_to(df, eval_ts)
        bars_n = len(comp)
        if bars_n < MIN_HISTORY_BARS or comp.index[-1] != eval_ts:
            rows.append(
                {
                    "code": code,
                    "name": name,
                    "role": role,
                    "eligible": False,
                    "reason": (
                        f"INSUFFICIENT_BARS({bars_n}<{MIN_HISTORY_BARS})"
                        if bars_n < MIN_HISTORY_BARS
                        else "STALE_DATE"
                    ),
                    "close": round(float(comp["Close"].iloc[-1]), 2) if bars_n > 0 else None,
                    "ret60_pct": None,
                    "excess_vs_parking_pct": None,
                    "bars_count": bars_n,
                }
            )
            continue
        adj = pit_split_adjusted_ohlc(comp)
        c_ser = adj["Close"].astype(float)
        c_now = float(c_ser.iloc[-1])
        c_60 = float(c_ser.iloc[-61]) if len(c_ser) >= 61 else float("nan")
        r60 = ((c_now / c_60) - 1.0) * 100.0 if (np.isfinite(c_60) and c_60 > 0.0) else float("nan")
        if code == PARKING_ETF_CODE and np.isfinite(r60):
            park_ret60 = r60
        rows.append(
            {
                "code": code,
                "name": name,
                "role": role,
                "eligible": bool(np.isfinite(r60)),
                "reason": "OK" if np.isfinite(r60) else "NON_FINITE_RET60",
                "close": round(c_now, 2),
                "ret60_pct": round(r60, 2) if np.isfinite(r60) else None,
                "excess_vs_parking_pct": None,
                "bars_count": bars_n,
            }
        )

    outperforming: list[dict] = []
    for row in rows:
        if row["eligible"] and row["ret60_pct"] is not None and park_ret60 is not None:
            ex = round(float(row["ret60_pct"]) - park_ret60, 2)
            row["excess_vs_parking_pct"] = ex
            if row["code"] != PARKING_ETF_CODE and ex > 0.0:
                outperforming.append(row)

    outperforming.sort(key=lambda r: (-float(r["ret60_pct"]), str(r["code"])))
    top1_code = outperforming[0]["code"] if outperforming else PARKING_ETF_CODE
    if len(outperforming) >= 2:
        top2_codes = [outperforming[0]["code"], outperforming[1]["code"]]
    elif len(outperforming) == 1:
        top2_codes = [outperforming[0]["code"], PARKING_ETF_CODE]
    else:
        top2_codes = [PARKING_ETF_CODE]

    kr_bull = bool((benchmarks.get("KR") or {}).get("regime_bullish", False))
    us_bull = bool((benchmarks.get("US") or {}).get("regime_bullish", False))
    both_bear = (not kr_bull) and (not us_bull)

    for row in rows:
        tags: list[str] = []
        if row["code"] == PARKING_ETF_CODE:
            tags.append("기본 상시파킹")
        if row["code"] == top1_code:
            tags.append("관찰 TOP1")
        if row["code"] in top2_codes:
            tags.append("관찰 TOP2")
        row["shadow_tags"] = tags

    return {
        "parking_code": PARKING_ETF_CODE,
        "parking_name": "KODEX 단기채권",
        "both_regions_bear": both_bear,
        "shadow_top1_code": top1_code,
        "shadow_top2_codes": top2_codes,
        "evaluated_count": sum(1 for r in rows if r["eligible"]),
        "requested_count": len(PENSION_DEFENSIVE_ETFS),
        "assets": rows,
    }


def evaluate_public_sector_snapshot(
    raw_frames: Mapping[str, pd.DataFrame],
    as_of: str,
    fetched_at: datetime,
    mapping: FrozenSectorMapping | None = None,
    reference_capital: float = DEFAULT_REFERENCE_CAPITAL_KRW,
    sector_constituents: Mapping[tuple[str, str], Sequence[Mapping[str, str]]] | None = None,
    extra_excluded_etf_codes: set[str] | None = None,
) -> dict:
    """Evaluate daily `RS20` observations, regional `SMA120` regime, weekly `B` ETFs, and `KR` `C` leaders."""
    eff_mapping = mapping if mapping is not None else build_frozen_public_sector_mapping()
    core_codes = {b.code for b in eff_mapping.benchmarks.values()} | {
        s.code for s in eff_mapping.representatives.values()
    }
    cleaned_bars: dict[str, pd.DataFrame] = {}
    for code, df in sorted(raw_frames.items()):
        if df is None or df.empty:
            continue
        if code in core_codes:
            cleaned_bars[code] = clean_and_validate_bars(df, code=code)
            continue
        try:
            # A malformed constituent series is skipped (never repaired/fabricated) without
            # blocking the sector ETF panel.
            cleaned_bars[code] = clean_and_validate_bars(df, code=code)
        except ValueError:
            continue

    excluded_etfs = (
        {b.code for b in eff_mapping.benchmarks.values()}
        | {s.code for s in eff_mapping.representatives.values()}
        | (set(extra_excluded_etf_codes) if extra_excluded_etf_codes is not None else set())
    )

    eval_ts = pd.Timestamp(as_of).normalize()
    snapshot: DailySignalSnapshot = evaluate_daily_snapshot(eval_ts, eff_mapping, cleaned_bars)
    weekly_confirmed = is_confirmed_weekly_rebalance_close(eval_ts, fetched_at)

    # Weekly `B` candidates (`T-145 v1.0` frozen: includes 2ATR distance cap, 0.5% risk / 25% cap)
    raw_candidates_b = select_weekly_etf_candidates_b(
        snapshot=snapshot,
        free_slots=3,
        excluded_sector_keys=set(),
        max_total_picks=3,
    )

    def _enrich_b_list(raw_list: Sequence[Mapping[str, object]], *, risk_budget: float, max_slot_weight: float) -> list[dict]:
        enriched: list[dict] = []
        for rank, cand in enumerate(raw_list, start=1):
            c_val = float(cand["signal_close"])
            s20_val = float(cand["signal_sma20"])
            a20_val = float(cand["signal_atr20"])
            band = compute_e1_entry_check_band(
                signal_sma20=s20_val,
                signal_close=c_val,
                signal_atr20=a20_val,
            )
            ref_qty = compute_target_qty(
                nav_t=reference_capital,
                signal_close=c_val,
                signal_atr20=a20_val,
                max_slot_weight=max_slot_weight,
                slot_risk_budget=risk_budget,
            )
            ref_qty_v10 = compute_target_qty(
                nav_t=reference_capital,
                signal_close=c_val,
                signal_atr20=a20_val,
            )
            stop_ref = c_val - 2.0 * a20_val
            ext_atr = (c_val - s20_val) / a20_val if a20_val > 0 else 0.0
            is_hw_sector = bool(
                str(cand["rs_transition_label"]) == "강세 지속" and c_val >= s20_val
            )
            enriched.append(
                {
                    "rank": rank,
                    **cand,
                    "ext_atr20": round(ext_atr, 4),
                    "within_v10_2atr": bool((c_val - s20_val) <= 2.0 * a20_val),
                    "is_above_sma20": bool(c_val >= s20_val),
                    "is_high_winrate_sector": is_hw_sector,
                    "e1_check_lower_exclusive_sma20": band["lower_exclusive_sma20"],
                    "e1_check_upper_inclusive": band["upper_inclusive_close_plus_half_atr"],
                    "target_price_plus_10pct": round(c_val * 1.10, 2),
                    "stop_price_minus_5pct": round(c_val * 0.95, 2),
                    "reference_stop_close_minus_2atr": round(stop_ref, 2),
                    "reference_qty_30m_krw": int(ref_qty),
                    "reference_qty_30m_v10_05pct": int(ref_qty_v10),
                    "weekly_action_status": (
                        "WEEKEND_CANDIDATE_CONFIRMED"
                        if weekly_confirmed
                        else "MIDWEEK_PREVIEW_WAIT_FOR_WEEKEND_CLOSE"
                    ),
                }
            )
        return enriched

    enriched_candidates_b = _enrich_b_list(raw_candidates_b, risk_budget=0.005, max_slot_weight=0.25)

    # Weekly `B v1.1` candidates (`T-189 B_DROP_2ATR`: removes 2ATR distance cap, keeps SMA120 & SMA60 & RS20>0 & 5d>0,
    # sizes with Risk 1.0% / Cap 33.3%)
    v11_eligible_obs = [
        obs
        for obs in snapshot.observations
        if obs.region_coverage_ok
        and obs.regime_bullish
        and obs.rs20 > 0.0
        and obs.rs20_improvement_5d > 0.0
        and obs.close > obs.sma60
    ]
    v11_eligible_obs.sort(key=lambda r: (-r.rs20, r.code))
    raw_candidates_b_v11 = [
        {
            "code": obs.code,
            "name": obs.name,
            "region": obs.region,
            "sector": obs.sector,
            "instrument_kind": "EQUITY_ETF",
            "score": float(obs.rs20),
            "rs20": float(obs.rs20),
            "rs20_improvement_5d": float(obs.rs20_improvement_5d),
            "rs_transition_label": obs.rs_transition_label,
            "signal_close": float(obs.close),
            "signal_sma20": float(obs.sma20),
            "signal_sma60": float(obs.sma60),
            "signal_atr20": float(obs.atr20),
        }
        for obs in v11_eligible_obs[:3]
    ]
    enriched_candidates_b_v11 = _enrich_b_list(
        raw_candidates_b_v11,
        risk_budget=V11_SLOT_RISK_BUDGET,
        max_slot_weight=V11_MAX_SLOT_WEIGHT,
    )

    # Evaluate per-sector leader pools for ALL observed sectors (including Bear Regime sectors, §7)
    leader_by_sector_key: dict[tuple[str, str], dict] = {}
    qualifying_c_by_sector_key: dict[tuple[str, str], list[dict]] = {}
    for obs in snapshot.observations:
        l_summary, qual_list = _evaluate_sector_leader_pool(
            obs=obs,
            eval_ts=eval_ts,
            cleaned_bars=cleaned_bars,
            sector_constituents=sector_constituents,
            excluded_etf_codes=excluded_etfs,
            reference_capital=reference_capital,
        )
        leader_by_sector_key[(obs.region, obs.sector)] = l_summary
        qualifying_c_by_sector_key[(obs.region, obs.sector)] = qual_list

    # Weekly `C` candidates (Domestic Leading Stocks in Selected Qualified `KR` Sectors, max 3 slots, §4)
    c_region_notes: dict[str, str] = {"US": "NOT_IMPLEMENTED_OVERSEAS_CONSTITUENTS"}
    if sector_constituents is None:
        c_region_notes["KR"] = "NOT_PROVIDED_CONSTITUENT_SNAPSHOT"
    else:
        c_region_notes["KR"] = "CONTEMPORANEOUS_PUBLIC_ETF_CONSTITUENTS_NOT_HISTORICAL_PIT"

    def _build_candidates_c(
        sector_obs_pool: Sequence[SectorObservationRow],
        *,
        risk_budget: float,
        max_slot_weight: float,
    ) -> list[dict]:
        out_c: list[dict] = []
        used_stock_codes: set[str] = set()
        for obs in sector_obs_pool[:3]:
            if len(out_c) >= 3:
                break
            qual_members = qualifying_c_by_sector_key.get((obs.region, obs.sector), [])
            winner = next((m for m in qual_members if m["code"] not in used_stock_codes), None)
            if winner is None:
                continue
            used_stock_codes.add(winner["code"])
            w_close = float(winner["close"])
            w_sma20 = float(winner["sma20"])
            w_atr20 = float(winner["atr20"])
            band = compute_e1_entry_check_band(
                signal_sma20=w_sma20,
                signal_close=w_close,
                signal_atr20=w_atr20,
            )
            ref_qty = compute_target_qty(
                nav_t=reference_capital,
                signal_close=w_close,
                signal_atr20=w_atr20,
                max_slot_weight=max_slot_weight,
                slot_risk_budget=risk_budget,
            )
            stop_ref = w_close - 2.0 * w_atr20
            w_ext = (w_close - w_sma20) / w_atr20 if w_atr20 > 0 else 0.0
            out_c.append(
                {
                    "rank": len(out_c) + 1,
                    "code": winner["code"],
                    "name": winner["name"],
                    "region": obs.region,
                    "sector": obs.sector,
                    "sector_etf_code": obs.code,
                    "sector_etf_name": obs.name,
                    "sector_rs20": round(float(obs.rs20), 6),
                    "sector_rs_transition_label": obs.rs_transition_label,
                    "signal_close": round(w_close, 2),
                    "signal_sma20": round(w_sma20, 2),
                    "signal_sma60": round(float(winner["sma60"]), 2),
                    "signal_atr20": round(w_atr20, 2),
                    "ext_atr20": round(w_ext, 4),
                    "is_non_overheated_08atr": bool(winner.get("is_non_overheated_08atr", False)),
                    "is_pullback_5d": bool(winner.get("is_pullback_5d", False)),
                    "is_high_winrate_leader": bool(winner.get("is_high_winrate_leader", False)),
                    "score": round(float(winner["rs20_vs_sector"]), 6),
                    "rs20_vs_sector": round(float(winner["rs20_vs_sector"]), 6),
                    "rs20_vs_sector_improvement_5d": (
                        round(float(winner["rs20_vs_sector_imp_5d"]), 6)
                        if winner["rs20_vs_sector_imp_5d"] is not None
                        else None
                    ),
                    "turnover20": round(float(winner["turnover20"]), 2),
                    "e1_check_lower_exclusive_sma20": band["lower_exclusive_sma20"],
                    "e1_check_upper_inclusive": band["upper_inclusive_close_plus_half_atr"],
                    "target_price_plus_10pct": round(w_close * 1.10, 2),
                    "stop_price_minus_5pct": round(w_close * 0.95, 2),
                    "reference_stop_close_minus_2atr": round(stop_ref, 2),
                    "reference_qty_30m_krw": int(ref_qty),
                    "weekly_action_status": (
                        "WEEKEND_CANDIDATE_CONFIRMED"
                        if weekly_confirmed
                        else "MIDWEEK_PREVIEW_WAIT_FOR_WEEKEND_CLOSE"
                    ),
                }
            )
        return out_c

    eligible_kr_sector_obs = [
        obs
        for obs in snapshot.observations
        if obs.region == "KR"
        and obs.region_coverage_ok
        and obs.regime_bullish
        and obs.is_entry_qualified
        and sector_constituents is not None
        and (obs.region, obs.sector) in sector_constituents
    ]
    eligible_kr_sector_obs.sort(key=lambda r: (-r.rs20, r.code))
    enriched_candidates_c = _build_candidates_c(eligible_kr_sector_obs, risk_budget=0.005, max_slot_weight=0.25)

    eligible_kr_sector_obs_v11 = [
        obs
        for obs in v11_eligible_obs
        if obs.region == "KR"
        and sector_constituents is not None
        and (obs.region, obs.sector) in sector_constituents
    ]
    eligible_kr_sector_obs_v11.sort(key=lambda r: (-r.rs20, r.code))
    enriched_candidates_c_v11 = _build_candidates_c(
        eligible_kr_sector_obs_v11,
        risk_budget=V11_SLOT_RISK_BUDGET,
        max_slot_weight=V11_MAX_SLOT_WEIGHT,
    )

    obs_sorted = sorted(
        snapshot.observations,
        key=lambda r: (
            -int(r.is_entry_qualified and r.regime_bullish and r.region_coverage_ok),
            -int(r.is_observed),
            -r.rs20,
            r.code,
        ),
    )
    observations_serialized = [
        {
            "eval_date": r.eval_date,
            "region": r.region,
            "sector": r.sector,
            "code": r.code,
            "name": r.name,
            "close": round(r.close, 2),
            "sma20": round(r.sma20, 2),
            "sma60": round(r.sma60, 2),
            "atr20": round(r.atr20, 2),
            "ext_atr20": round((r.close - r.sma20) / r.atr20, 4) if r.atr20 > 0 else 0.0,
            "rs20": round(r.rs20, 6),
            "rs20_improvement_5d": round(r.rs20_improvement_5d, 6),
            "ret60_total": round(r.ret60_total, 6),
            "is_observed": bool(r.is_observed),
            "is_entry_qualified": bool(r.is_entry_qualified),
            "is_high_winrate_sector": bool(
                r.is_entry_qualified and r.rs_transition_label == "강세 지속" and r.close >= r.sma20
            ),
            "rs_transition_label": r.rs_transition_label,
            "regime_bullish": bool(r.regime_bullish),
            "region_coverage_ok": bool(r.region_coverage_ok),
            "gate_failure_reasons": _gate_failure_reasons(r),
            "leader_observation": leader_by_sector_key[(r.region, r.sector)],
        }
        for r in obs_sorted
    ]

    benchmarks_out: dict[str, dict] = {}
    for region, bspec in sorted(eff_mapping.benchmarks.items()):
        bmeta = dict(snapshot.benchmark_metrics.get(region, {}))
        bmeta["benchmark_code"] = bspec.code
        bmeta["benchmark_name"] = bspec.name
        bmeta["region_status"] = snapshot.region_status.get(region, "UNKNOWN")
        b_df = cleaned_bars.get(bspec.code)
        if b_df is not None:
            b_comp = _completed_traded_bars_up_to(b_df, eval_ts)
            if len(b_comp) >= 25:
                b_adj = pit_split_adjusted_ohlc(b_comp)
                b_c = b_adj["Close"]
                sma20_now = float(b_c.iloc[-20:].mean())
                sma20_prev5 = float(b_c.iloc[-25:-5].mean())
                slope_pct = (sma20_now / sma20_prev5 - 1.0) * 100.0 if sma20_prev5 > 0 else 0.0
                b_bull = bool(bmeta.get("regime_bullish", False))
                if b_bull and sma20_now > sma20_prev5:
                    sub_reg = "UP"
                elif (not b_bull) and sma20_now < sma20_prev5:
                    sub_reg = "DOWN"
                else:
                    sub_reg = "SIDE"
                bmeta["sma20"] = round(sma20_now, 2)
                bmeta["sma20_prev5"] = round(sma20_prev5, 2)
                bmeta["sma20_slope_5d_pct"] = round(slope_pct, 4)
                bmeta["sub_regime"] = sub_reg
        benchmarks_out[region] = bmeta

    high_winrate_recommendations = _derive_high_winrate_recommendations(
        candidates_b=enriched_candidates_b,
        observations=observations_serialized,
        benchmarks=benchmarks_out,
        weekly_confirmed=weekly_confirmed,
    )

    kr_obs = [r for r in observations_serialized if r["region"] == "KR"]
    kr_with_leader = sum(
        1 for r in kr_obs if r["leader_observation"].get("leader") is not None
    )
    kr_with_stock_qualified_leader = sum(
        1
        for r in kr_obs
        if r["leader_observation"].get("status") == "QUALIFIED_STOCK_GATE"
    )

    defensive_observation = evaluate_defensive_observation(
        cleaned_bars=cleaned_bars,
        eval_ts=eval_ts,
        benchmarks=benchmarks_out,
    )

    return {
        "spec_task_id": SPEC_TASK_ID,
        "spec_version": SPEC_VERSION,
        "v11_research_task_id": "T-189",
        "observation_schema_version": OBSERVATION_SCHEMA_VERSION,
        "mapping_version": eff_mapping.mapping_version,
        "mapping_valid_from": eff_mapping.valid_from.strftime("%Y-%m-%d"),
        "mapping_valid_until": eff_mapping.valid_until.strftime("%Y-%m-%d"),
        "eval_date": snapshot.eval_date,
        "weekly_rebalance_confirmed": bool(weekly_confirmed),
        "weekly_selection_mode": (
            "WEEKEND_REBALANCE_CONFIRMED" if weekly_confirmed else "MIDWEEK_OBSERVATION_ONLY"
        ),
        "reference_capital_krw": float(reference_capital),
        "region_status": dict(snapshot.region_status),
        "benchmarks": benchmarks_out,
        "weekly_candidates_b": enriched_candidates_b,
        "weekly_candidates_b_v11": enriched_candidates_b_v11,
        "weekly_candidates_c": enriched_candidates_c,
        "weekly_candidates_c_v11": enriched_candidates_c_v11,
        "defensive_observation": defensive_observation,
        "high_winrate_recommendations": high_winrate_recommendations,
        "c_region_notes": c_region_notes,
        "observations": observations_serialized,
        "blocked_representatives": list(snapshot.blocked_representatives),
        "counts": {
            "scheduled_sectors": len(eff_mapping.representatives),
            "evaluated_sectors": len(observations_serialized),
            "observed_improving_sectors": sum(1 for r in observations_serialized if r["is_observed"]),
            "entry_qualified_before_regime": sum(
                1 for r in observations_serialized if r["is_entry_qualified"]
            ),
            "v11_qualified_before_regime": sum(
                1 for r in observations_serialized if r["is_observed"] and float(r["close"]) > float(r["sma60"])
            ),
            "weekly_actionable_candidates": len(enriched_candidates_b) if weekly_confirmed else 0,
            "weekly_preview_candidates": len(enriched_candidates_b),
            "weekly_actionable_candidates_b_v11": len(enriched_candidates_b_v11) if weekly_confirmed else 0,
            "weekly_preview_candidates_b_v11": len(enriched_candidates_b_v11),
            "kr_sectors_evaluated": len(kr_obs),
            "kr_sectors_with_outperforming_leader": kr_with_leader,
            "kr_sectors_with_stock_gate_leader": kr_with_stock_qualified_leader,
            "weekly_actionable_candidates_c": len(enriched_candidates_c) if weekly_confirmed else 0,
            "weekly_preview_candidates_c": len(enriched_candidates_c),
            "weekly_actionable_candidates_c_v11": len(enriched_candidates_c_v11) if weekly_confirmed else 0,
            "weekly_preview_candidates_c_v11": len(enriched_candidates_c_v11),
            "high_winrate_actionable_candidates": (
                len(high_winrate_recommendations) if weekly_confirmed else 0
            ),
            "high_winrate_preview_candidates": len(high_winrate_recommendations),
        },
    }


def _safe_md(text: object) -> str:
    return (
        escape(str(text))
        .replace("|", "&#124;")
        .replace("\n", " ")
        .replace("[", "&#91;")
        .replace("]", "&#93;")
    )


def render_sector_v1_panel(record: Mapping[str, object]) -> str:
    """Render Markdown panel for `<!-- SECTOR_V1:START --> ... <!-- SECTOR_V1:END -->`."""
    status = str(record.get("status", "ERROR"))
    status_labels = {
        "OK": "정상 확인",
        "PARTIAL": "일부 조회 실패 · 수신된 항목만 평가",
        "STALE": "기준 일봉 지연 · 신규 후보 보류",
        "INSUFFICIENT_COVERAGE": "동일 날짜 수신율 미달 · 신규 후보 보류",
        "ERROR": "조회 오류 · 신규 후보 보류",
    }
    as_of = record.get("as_of") or "미확인"
    fetched_at = record.get("fetched_at") or "미확인"
    total_req = int(record.get("requested_symbol_count", 0) or 0)
    fresh_cnt = int(record.get("fresh_symbol_count", 0) or 0)
    const_req = int(record.get("requested_constituent_stock_count", 0) or 0)
    const_ok = int(record.get("fetched_constituent_stock_count", 0) or 0)
    result = record.get("result") if isinstance(record.get("result"), Mapping) else {}

    weekly_confirmed = bool(result.get("weekly_rebalance_confirmed", False))
    cadence_label = (
        "🟢 주간 정기 선발 마감일 확정 (다음 거래일 1회 수동 확인 대상)"
        if weekly_confirmed
        else "🕒 주중 관찰일 (정기 신규 편입은 주간 마지막 거래일 마감 1회만 확정)"
    )

    const_meta_str = (
        f" · 국내 구성종목 일봉 `{const_ok}/{const_req}`개 수신" if const_req > 0 else ""
    )

    lines = [
        f"### 🧭 섹터 상대강도(RS20) · 국내 대장주 관찰 및 주간 후보 ({SPEC_TASK_ID} v{SPEC_VERSION})",
        "",
        f"> 갱신: `{fetched_at}` · 기준 완료 일봉: `{as_of}` · 실행 상태: {status_labels.get(status, status)} (ETF `{total_req}`개 중 `{fresh_cnt}`개 최신 확인{const_meta_str}) · 매핑: `{PUBLIC_MAPPING_VERSION}` (`{PUBLIC_MAPPING_VALID_FROM}~{PUBLIC_MAPPING_VALID_UNTIL}` 6개월 고정)",
        "",
        f"> **편입 주기:** {cadence_label} · **데이터 한계 고지:** 공개 KRX 원가격 일봉 및 조회일 공개 ETF 상위 구성종목 스냅샷 기반 전진 관찰용 패널입니다(분배금 재투자 총수익·과거 상폐 PIT 미검증, 해외 개별주 미실시, 전략 수익성 미확정, 자동 주문 없음).",
        "",
    ]

    errors = record.get("errors")
    if isinstance(errors, list) and errors:
        lines.append(
            f"> 조회 실패 `{len(errors)}`건 · 실패 시세를 0이나 과거 가격으로 대체하지 않았습니다."
        )
        lines.append("")

    if status not in ("OK", "PARTIAL") or not result:
        lines += [
            "| 구분 | 상태 | 비고 |",
            "|:---|:---|:---|",
            "| 섹터 상대강도 패널 | 자료 확인 후 산출 | 완료 일봉 수신율 또는 최신성 기준 미충족으로 후보 산출을 보류합니다. |",
            "",
        ]
        return "\n".join(lines)

    benchmarks = result.get("benchmarks", {}) if isinstance(result.get("benchmarks"), Mapping) else {}
    has_v11 = isinstance(result.get("weekly_candidates_b_v11"), list)
    candidates_b_v10 = list(result.get("weekly_candidates_b", []))
    candidates_b = list(result.get("weekly_candidates_b_v11", [])) if has_v11 else candidates_b_v10
    candidates_c = (
        list(result.get("weekly_candidates_c_v11", []))
        if isinstance(result.get("weekly_candidates_c_v11"), list)
        else list(result.get("weekly_candidates_c", []))
    )
    defensive_obs = (
        result.get("defensive_observation")
        if isinstance(result.get("defensive_observation"), Mapping)
        else None
    )
    observations = list(result.get("observations", []))

    # 0. Honest T-189 v1.1 + T-145 v1.0 Rule Summary
    kr_status = str((benchmarks.get("KR") or {}).get("region_status", "UNKNOWN"))
    us_status = str((benchmarks.get("US") or {}).get("region_status", "UNKNOWN"))
    active_regions = [r for r, st in (("KR", kr_status), ("US", us_status)) if st == "ACTIVE"]
    ver_label = "`T-189 v1.1` 관찰 · `T-145 v1.0` 동결 호환" if has_v11 else "`T-145 v1.0` 관찰"
    lines += [
        f"#### 📋 주간 섹터·대장주 규칙 요약 ({ver_label} · 수익성 미확정)",
        "",
    ]
    if candidates_b and weekly_confirmed:
        lines.append(
            f"> **🟢 [주간 관찰 후보: 대표 ETF `{len(candidates_b)}`건 (`v1.0` 기준 `{len(candidates_b_v10)}`건) · 국내 대장주 `{len(candidates_c)}`건]** "
            f"활성 지역(`{', '.join(active_regions) or '없음'}`)에서 `v1.1 B_DROP_2ATR`(`RS20>0`, `5일 개선>0`, `>SMA60`, `2ATR` 제한 해제) 자격을 충족한 참고 후보입니다. "
            "**과거 검증 통계 기준(§9 Random p95/MBB CI) 미충족·관찰 단계이므로 확정 수익 보장이 아닙니다.**"
        )
    elif candidates_b and not weekly_confirmed:
        lines.append(
            f"> **🕒 [주중 예비 관찰: 대표 ETF `{len(candidates_b)}`건 (`v1.0` 기준 `{len(candidates_b_v10)}`건) · 국내 대장주 `{len(candidates_c)}`건]** "
            "주간 정기 편입 판정은 주간 마지막 거래일 마감 1회만 확정합니다."
        )
    else:
        lines.append(
            "> **🛑 [이번 주 신규 편입 후보 없음 (`0`건 · 유휴현금 `153130` 단기채 파킹 유지)]** "
            "지역 레짐 차단(`종가 < SMA120`) 또는 섹터 진입 자격 충족 대상이 없습니다. "
            "**기존 보유 포지션이 있다면 최초 진입 시점의 규칙 버전을 그대로 유지하며, 본 표의 기준을 과거 보유에 소급 통합하지 않습니다.**"
        )
    lines += [
        "",
        "- **📌 운용 기준 안내 (`T-189 v1.1` 코어 + `T-145 §3·§6·§7` 청산):** "
        "① **신규 자격 (`B_DROP_2ATR`)**: 지역 벤치마크 `종가 ≥ SMA120` + `RS20>0` + `5일 개선>0` + `종가>SMA60` (주간 마감 1회 확정 · `2ATR` 과열 상한 해제) · "
        "② **비중·유휴현금**: 슬롯당 **1.0% 위험예산(상한 33%, 최대 3슬롯)**, 미투입 현금은 **`153130 KODEX 단기채권` 상시 파킹** · "
        "③ **E1 확인 참고 범위**: 다음 거래일 1회 확인 시 `전일 SMA20 초과 ~ 전일 종가 + 0.5×ATR20 이하` · "
        "④ **청산 기준 (§7)**: 완료 종가 기준 `2일 연속 < SMA20`, `진입가 − 2×진입 전 ATR20` 하회, 또는 `해당 지역 벤치마크 종가 < SMA120` 중 하나 충족 시 익일 시가/다음 확인 시점 청산 *(고정 +10% 익절·-5% 손절 규칙 없음)*.",
        "",
    ]

    # 1. Regional Regime Table (SMA120 + SMA20 5d slope UP/SIDE/DOWN)
    lines += [
        "#### 1) 지역별 시장 레짐 (`종가 ≥ SMA120` 신규 진입 허용 · 약세장에도 관찰 지속)",
        "",
        "| 지역 | 광범위 주식 벤치마크 | 완료일 종가 | SMA120 (이격) | 섹터 대표 수신 | 지역 신규 편입 판정 |",
        "|:---|:---|---:|---:|---:|:---|",
    ]
    for region in ("KR", "US"):
        bm = benchmarks.get(region, {}) if isinstance(benchmarks, Mapping) else {}
        bcode = _safe_md(bm.get("benchmark_code", "-"))
        bname = _safe_md(bm.get("benchmark_name", region))
        r_status = str(bm.get("region_status", "UNKNOWN"))
        b_close = bm.get("close")
        b_sma120 = bm.get("sma120")
        sub_reg = str(bm.get("sub_regime", ""))
        slope_5d = bm.get("sma20_slope_5d_pct")
        sched_n = int(bm.get("scheduled_representatives", 0) or 0)
        valid_n = int(bm.get("valid_representatives", 0) or 0)
        if isinstance(b_close, (int, float)) and isinstance(b_sma120, (int, float)) and b_sma120 > 0:
            gap_pct = (float(b_close) / float(b_sma120) - 1.0) * 100.0
            close_str = f"{float(b_close):,.0f}원"
            sma_str = f"{float(b_sma120):,.0f}원 ({gap_pct:+.2f}%)"
        else:
            close_str = "-"
            sma_str = "-"

        slope_note = (
            f" · 20일선 5일 `{float(slope_5d):+.2f}%`"
            if isinstance(slope_5d, (int, float))
            else ""
        )
        if r_status == "ACTIVE":
            if sub_reg == "SIDE":
                verdict_str = (
                    f"🟢 신규 편입 허용 (`종가 ≥ SMA120` · `혼조·전환(SIDE)`{slope_note})"
                )
            else:
                verdict_str = (
                    f"🟢 신규 편입 허용 (`종가 ≥ SMA120` · `상승(UP)`{slope_note})"
                )
        elif r_status == "HALTED_BEAR_REGIME":
            verdict_str = f"🔴 현금 유지 · 신규 차단 (`종가 < SMA120`{slope_note}, 관찰 지속)"
        else:
            verdict_str = f"⚪ 신규 선발 보류 (`{r_status}`)"

        lines.append(
            f"| `{region}` | [{bname}](https://finance.naver.com/item/main.naver?code={bcode}) (`{bcode}`) | "
            f"{close_str} | {sma_str} | `{valid_n}/{sched_n}` | {verdict_str} |"
        )
    lines.append("")

    # 2. Weekly Sector ETF Candidates (`B v1.1`: B_DROP_2ATR + Risk 1.0%/Cap 33%) & E1 Manual Check Band
    counts = result.get("counts", {}) if isinstance(result.get("counts"), Mapping) else {}
    obs_cnt = int(counts.get("observed_improving_sectors", 0) or 0)
    qual_cnt = int(counts.get("entry_qualified_before_regime", 0) or 0)
    v11_qual_cnt = int(counts.get("v11_qualified_before_regime", qual_cnt) or 0)
    eval_cnt = int(counts.get("evaluated_sectors", 0) or 0)

    cand_title_suffix = (
        "주간 확정 후보" if weekly_confirmed else "주중 예비 후보 (주말 마감 전 신규 매수 보류)"
    )
    gate_line = (
        f"> **섹터 게이트 요약 (`{eval_cnt}`개 섹터 평가):** 관찰 강세(`RS20>0` & `5일 개선>0`) `{obs_cnt}`개 → "
        f"`v1.1` 추세 자격(`>SMA60`) `{v11_qual_cnt}`개 (`v1.0 ≤2ATR` `{qual_cnt}`개) → 지역 레짐(`≥SMA120`) 통과 상위 최대 3개 **`{len(candidates_b)}`건**"
        if has_v11
        else f"> **섹터 게이트 요약 (`{eval_cnt}`개 섹터 평가):** 관찰 강세(`RS20>0` & `5일 개선>0`) `{obs_cnt}`개 → 추세·비과열 자격(`>SMA60` & `≤SMA20+2ATR20`) `{qual_cnt}`개 → 지역 레짐(`≥SMA120`) 통과 상위 최대 3개 **`{len(candidates_b)}`건**"
    )
    lines += [
        f"#### 2) 대표 섹터 ETF 주간 후보 (`B` {'v1.1 코어' if has_v11 else ''}, 최대 3슬롯) — {cand_title_suffix}",
        "",
        gate_line,
        "",
        "| 순위 | 지역·섹터 | 대표 ETF | 완료일 종가 | RS20 (5일 변화 · 상태) | E1 다음 거래일 1회 확인 허용가 | 이탈 참고선 (`T-145 §7`) / 3,000만원 참고수량 |",
        "|---:|:---|:---|---:|:---|:---|:---|",
    ]

    if candidates_b:
        for cand in candidates_b:
            rk = int(cand["rank"])
            reg = _safe_md(cand["region"])
            sec = _safe_md(cand["sector"])
            code = _safe_md(cand["code"])
            name = _safe_md(cand["name"])
            c_px = float(cand["signal_close"])
            rs20_pct = float(cand["rs20"]) * 100.0
            imp_pct = float(cand["rs20_improvement_5d"]) * 100.0
            raw_label = str(cand["rs_transition_label"])
            label = _safe_md(raw_label)
            low_ex = float(cand["e1_check_lower_exclusive_sma20"])
            high_in = float(cand["e1_check_upper_inclusive"])
            stop_px = float(cand["reference_stop_close_minus_2atr"])
            sma20_px = float(cand["signal_sma20"])
            ref_qty = int(cand["reference_qty_30m_krw"])
            mode_tag = "" if weekly_confirmed else " *(주중 예비)*"
            sma20_note = " · `SMA20 하회 참고`" if c_px < sma20_px else ""
            v10_tag = ""
            if has_v11 and cand.get("within_v10_2atr") is False:
                v10_tag = " · `v1.1전용(>2ATR)`"
            risk_label = "1.0% 위험·상한33% 참고" if has_v11 else "0.5% 위험예산 참고"
            qty_str = f"`{ref_qty:,}주` ({risk_label})" if ref_qty > 0 else "`0주 (미진입)`"
            lines.append(
                f"| {rk} | `{reg}` · **{sec}**{mode_tag} | "
                f"[{name}](https://finance.naver.com/item/main.naver?code={code}) (`{code}`) | "
                f"{c_px:,.0f}원 | **{rs20_pct:+.2f}%** ({imp_pct:+.2f}%p · `{label}`{sma20_note}{v10_tag}) | "
                f"`{low_ex:,.0f}원 초과 ~ {high_in:,.0f}원 이하` | "
                f"2일<SMA20(`{sma20_px:,.0f}원`) · 신호종가−2ATR(`{stop_px:,.0f}원` 참고) · 지역<SMA120 · {qty_str} |"
            )
    else:
        lines.append("| - | 조건 충족 섹터 없음 (억지 대체 편입 금지 · `153130` 단기채 파킹 유지) | - | - | - | - | - |")
    lines.append("")

    # 2-1. Leading stocks of the sectors in section 2 (`C`: top-5 turnover, highest RS20 vs sector ETF)
    obs_by_key = {
        (str(r.get("region")), str(r.get("sector"))): r for r in observations if isinstance(r, Mapping)
    }
    c_by_key = {(str(c.get("region")), str(c.get("sector"))): c for c in candidates_c}

    leader_rows: list[tuple[Mapping[str, object], bool]] = []  # (observation row, is_preview)
    if candidates_b:
        seen_keys: set[tuple[str, str]] = set()
        for cand in candidates_b:
            key = (str(cand["region"]), str(cand["sector"]))
            if key in obs_by_key and key not in seen_keys:
                seen_keys.add(key)
                leader_rows.append((obs_by_key[key], False))
        # `C` ranks KR sectors only, so a KR sector outside `B` slots can still hold a `C` pick (§4)
        for cand in candidates_c:
            key = (str(cand["region"]), str(cand["sector"]))
            if key in obs_by_key and key not in seen_keys:
                seen_keys.add(key)
                leader_rows.append((obs_by_key[key], False))
        lines += [
            "#### 2-1) 위 섹터의 대장주 (`C` · 실시간 ETF 구성종목 중 거래대금 상위 5개 → 섹터 대비 RS20 1위 · 일반주 위성 Forward 관찰)",
            "",
            "> **일반주 위성 트랙 고지 (`T-189` 감사 반영):** 과거 백테스트의 비-PIT 구성종목 편향을 배제하기 위해 **당일 실제 조회된 ETF 구성종목 기반 실시간 전진 관찰(소액 위성)** 전용으로 운영합니다.",
            "",
        ]
    else:
        preview_pool = [
            r
            for r in observations
            if str(r.get("region")) == "KR" and bool(r.get("is_observed"))
        ]
        preview_pool.sort(key=lambda r: (-float(r.get("rs20", 0.0)), str(r.get("code", ""))))
        leader_rows = [(r, True) for r in preview_pool[:3]]
        lines += [
            "#### 2-1) 강세 관찰 상위 국내 섹터의 대장주 (미리보기 · 신규 매수 대상 아님)",
            "",
            "> 2번 후보가 `0`건이므로, 관찰 강세(`RS20>0` & `5일 개선>0`) 국내 섹터 중 RS20 상위 최대 3개의 대장주를 미리 보여줍니다. 지역 레짐·섹터 자격·개별주 자격이 모두 충족되기 전에는 확인 허용가와 수량을 산출하지 않습니다.",
            "",
        ]

    lines += [
        "| 섹터 (섹터 RS20) | 대장주 | 완료일 종가 | 섹터 대비 RS20 | 판정 | E1 다음 거래일 1회 확인 허용가 | 이탈 기준선 / 3,000만원 참고수량 |",
        "|:---|:---|---:|---:|:---|:---|:---|",
    ]
    if not leader_rows:
        lines.append("| - | 표시할 섹터 없음 (관찰 강세 국내 섹터 없음) | - | - | - | - | - |")
    for row, is_preview in leader_rows:
        reg = str(row.get("region", ""))
        sec = _safe_md(row.get("sector", ""))
        sec_rs_pct = float(row.get("rs20", 0.0)) * 100.0
        sec_cell = f"`{_safe_md(reg)}` · **{sec}** ({sec_rs_pct:+.2f}%)"
        if reg != "KR":
            lines.append(
                f"| {sec_cell} | 해외 개별주 미실시 (사양 §4 · 대표 ETF로 대응) | - | - | - | - | - |"
            )
            continue
        l_obs = row.get("leader_observation") if isinstance(row.get("leader_observation"), Mapping) else {}
        leader = l_obs.get("leader") if isinstance(l_obs, Mapping) else None
        if not isinstance(leader, Mapping) or not leader.get("code"):
            st = str(l_obs.get("status", "")) if isinstance(l_obs, Mapping) else ""
            reason = (
                "거래대금 상위 5개 중 섹터 대비 우위 종목 없음"
                if st == "NO_OUTPERFORMING_TOP5_STOCK"
                else "구성종목 시세 확인 보류"
            )
            lines.append(f"| {sec_cell} | {reason} | - | - | - | - | - |")
            continue

        l_code = _safe_md(leader["code"])
        l_name = _safe_md(leader["name"])
        l_close = float(leader["close"])
        l_sma20 = float(leader.get("sma20", 0.0) or 0.0)
        l_atr20 = float(leader.get("atr20", 0.0) or 0.0)
        l_ext = (l_close - l_sma20) / l_atr20 if l_atr20 > 0 else 0.0
        l_imp = leader.get("rs20_vs_sector_improvement_5d")
        l_imp_str = f" · 5일 {float(l_imp)*100.0:+.1f}%p" if l_imp is not None else ""
        l_rs_pct = float(leader["rs20_vs_sector"]) * 100.0
        stock_cell = f"[{l_name}](https://finance.naver.com/item/main.naver?code={l_code}) (`{l_code}`)"
        c_pick = c_by_key.get((reg, str(row.get("sector", ""))))

        if c_pick is not None and not is_preview:
            # Actionable `C` pick (KR regime + sector qualification + stock trend/non-overheat gates)
            stock_cell = (
                f"[{_safe_md(c_pick['name'])}](https://finance.naver.com/item/main.naver?code={_safe_md(c_pick['code'])}) "
                f"(`{_safe_md(c_pick['code'])}`)"
            )
            c_close = float(c_pick["signal_close"])
            c_sma20 = float(c_pick["signal_sma20"])
            c_atr20 = float(c_pick["signal_atr20"])
            c_ext = (c_close - c_sma20) / c_atr20 if c_atr20 > 0 else 0.0
            low_ex = float(c_pick["e1_check_lower_exclusive_sma20"])
            high_in = float(c_pick["e1_check_upper_inclusive"])
            stop_px = float(c_pick["reference_stop_close_minus_2atr"])
            sma20_px = float(c_pick["signal_sma20"])
            ref_qty = int(c_pick["reference_qty_30m_krw"])
            c_risk_label = "1.0% 위험·상한33% 참고" if has_v11 else "0.5% 위험예산 참고"
            qty_str = f"`{ref_qty:,}주` ({c_risk_label})" if ref_qty > 0 else "`0주 (미진입)`"
            verdict = (
                "✅ 대장주 후보"
                + ("" if weekly_confirmed else " *(주중 예비)*")
                + f" · 이격 `{c_ext:+.2f}ATR`"
            )
            lines.append(
                f"| {sec_cell} | {stock_cell} | {c_close:,.0f}원 | "
                f"**{float(c_pick['rs20_vs_sector']) * 100.0:+.2f}%** | {verdict} | "
                f"`{low_ex:,.0f}원 초과 ~ {high_in:,.0f}원 이하` | "
                f"2일<SMA20(`{sma20_px:,.0f}원`) · 신호종가−2ATR(`{stop_px:,.0f}원` 참고) · 지역<SMA120 · {qty_str} |"
            )
            continue

        fails = [_safe_md(x) for x in (leader.get("stock_gate_failures") or [])]
        ext_tag = f"이격 `{l_ext:+.2f}ATR`{l_imp_str}"
        if is_preview:
            region_blocked = "지역 레짐 차단(<SMA120)" in list(row.get("gate_failure_reasons") or [])
            block_note = "레짐 차단" if region_blocked else "섹터 자격 미달"
            if bool(leader.get("is_stock_qualified", False)):
                verdict = f"👀 개별 추세 통과 ({ext_tag}) · `{block_note}`"
            else:
                verdict = f"👀 관찰 ({ext_tag}) · `{', '.join(fails) or block_note}`"
        elif bool(leader.get("is_stock_qualified", False)):
            verdict = f"👀 관찰 (`중복 종목 제외` · {ext_tag})"
        else:
            verdict = f"👀 관찰 ({ext_tag}) · `{', '.join(fails) or '개별주 자격 미달'}`"
        lines.append(
            f"| {sec_cell} | {stock_cell} | {l_close:,.0f}원 | **{l_rs_pct:+.2f}%** | {verdict} | - | - |"
        )

    if defensive_obs and isinstance(defensive_obs.get("assets"), list) and int(defensive_obs.get("evaluated_count", 0) or 0) > 0:
        d_assets = defensive_obs["assets"]
        d_both_bear = bool(defensive_obs.get("both_regions_bear", False))
        d_top1 = str(defensive_obs.get("shadow_top1_code") or PARKING_ETF_CODE)
        d_top2 = list(defensive_obs.get("shadow_top2_codes") or [PARKING_ETF_CODE])
        bear_badge = (
            "🔴 양시장(KR·US) 동시 `< SMA120` — 주식 신규 중단 · **유휴현금 `153130` 상시 파킹 구간**"
            if d_both_bear
            else "🟢 일부/전 지역 활성 — **미투입 잔여현금 `153130` 상시 파킹 권장**"
        )
        lines += [
            "",
            "#### 🛡️ 유휴현금 파킹 (`153130`) · 방어자산 5종 모멘텀 관찰 (`T-189/T-191` · 연구·관찰 전용)",
            "",
            f"> {bear_badge} · **관찰 전용 (운영 승격 보류):** `153130 KODEX 단기채권` 및 방어자산 5종 모멘텀(`DEF_TOP1/TOP2`)은 단일 통합 원장 회계 및 통계적 우위 미확정으로 **참고 관찰 전용**입니다 (연금저축 적격 추정 · 최종 편입 가능 여부는 증권사 확인 필요).",
            "",
            "| 방어 ETF (연금 적격 추정) | 역할 | 완료일 종가 | 60일 수익률 | 단기채 대비 초과 | 관찰 상태 (`TOP1`: `" + _safe_md(d_top1) + "` · `TOP2`: `" + _safe_md(", ".join(d_top2)) + "`) |",
            "|:---|:---|---:|---:|---:|:---|",
        ]
        for da in d_assets:
            dc = _safe_md(da.get("code", "-"))
            dn = _safe_md(da.get("name", "-"))
            drole = _safe_md(da.get("role", "-"))
            d_close = da.get("close")
            d_r60 = da.get("ret60_pct")
            d_ex = da.get("excess_vs_parking_pct")
            tags = [str(t) for t in (da.get("shadow_tags") or [])]
            if not da.get("eligible"):
                c_str = f"{float(d_close):,.0f}원" if isinstance(d_close, (int, float)) else "-"
                r_str = "-"
                ex_str = "-"
                st_str = f"⚪ 보류 (`{_safe_md(da.get('reason', 'UNAVAILABLE'))}`)"
            else:
                c_str = f"{float(d_close):,.0f}원"
                r_str = f"{float(d_r60):+.2f}%"
                if isinstance(d_ex, (int, float)):
                    ex_val = 0.0 if abs(float(d_ex)) < 0.005 else float(d_ex)
                    ex_str = f"{ex_val:+.2f}%p" if ex_val != 0.0 else "0.00%p"
                else:
                    ex_str = "0.00%p"
                st_str = " · ".join(f"`{_safe_md(t)}`" for t in tags) if tags else "관찰"
            lines.append(
                f"| [{dn}](https://finance.naver.com/item/main.naver?code={dc}) (`{dc}`) | `{drole}` | {c_str} | {r_str} | {ex_str} | {st_str} |"
            )

    blocked = list(result.get("blocked_representatives", []))
    if blocked:
        lines.append("")
        blocked_desc = ", ".join(
            f"`{b.get('region')}:{b.get('sector')}({b.get('code')})={b.get('reason')}`"
            for b in blocked
        )
        lines.append(f"> 비적격·결측 대표 자동 대체 금지 보존: {blocked_desc}")

    lines.append("")
    return "\n".join(lines)


def _stock_review_lines(record: Mapping, excluded: set[str]) -> list[str]:
    """Read-only shortlist from same-session KR constituent observations, independent of weekly C."""
    result = record["result"]
    day = record.get("as_of")
    quality = record.get("constituent_data_quality") or {}
    if not day or result.get("eval_date") != day or not quality:
        return []
    ranked = []
    for row in result.get("observations", []):
        if (row.get("region") != "KR" or row.get("eval_date") != day
                or row.get("region_coverage_ok") is not True):
            continue
        pool = row.get("leader_observation") or {}
        leader = pool.get("leader") or {}
        code = str(leader.get("code") or "")
        if (pool.get("status") != "QUALIFIED_STOCK_GATE"
                or leader.get("is_stock_qualified") is not True or leader.get("stock_gate_failures")
                or not is_eligible_kr_common_constituent(code, leader.get("name"))
                or (quality.get(code) or {}).get("last_date") != day):
            continue
        try:
            sector_rs, sector_close, sector_ma = (float(row[k]) for k in ("rs20", "close", "sma60"))
            rs, close, ma, sma20, atr = (
                float(leader[k]) for k in ("rs20_vs_sector", "close", "sma60", "sma20", "atr20")
            )
        except (KeyError, TypeError, ValueError):
            continue
        if (not np.isfinite([sector_rs, sector_close, sector_ma, rs, close, ma, sma20, atr]).all()
                or min(sector_rs, sector_close, sector_ma, rs, ma, sma20, atr) <= 0
                or close <= ma or close > sma20 + 2 * atr):
            continue
        # The stock screen only requires a benchmark-beating sector. Show the
        # stricter weekly ETF conditions separately, even when the market is blocked.
        missing = []
        if not row.get("is_observed"):
            missing.append("RS 개선 대기")
        if sector_close <= sector_ma:
            missing.append("60일선 이하")
        key = (len(missing), -sector_rs, code, row["code"])
        ranked.append((key, row, leader, close, rs, " · ".join(missing) or "기술 충족"))

    lines = []
    seen = set(excluded)
    for _, row, leader, close, rs, reason in sorted(ranked, key=lambda item: item[0]):
        code = leader["code"]
        if code in seen:
            continue
        seen.add(code)
        name = _safe_md(leader["name"])
        lines.append(
            f"| [{name}](https://finance.naver.com/item/main.naver?code={code}) (`{code}`) "
            f"| {close:,.0f}원 | {_safe_md(row['sector'])} · **{rs:+.2%}** | {reason} |"
        )
        if len(lines) == 5:
            break
    if not lines:
        return []
    label = "관찰 전용" if (result.get("region_status") or {}).get("KR") == "ACTIVE" else "시장 차단 중"
    return [
        f"**🔎 국내 검토 종목 {len(lines)}개 · {label}** · 확정 신호와 별도",
        "",
        "| 종목 | 종가 | 섹터 대비 RS20 | 섹터 ETF 상태 |",
        "|:---|---:|:---|:---|",
        *lines,
        "",
        "> KODEX 200보다 강한 섹터에서 거래대금 상위 5개 중 RS20 1위를 골랐습니다. 종가는 60일선 위, 20일선 + 2ATR 이하입니다. 섹터 미충족 조건이 적고 섹터 RS20이 높은 순입니다.",
        "",
    ]


def render_sector_simple_panel(record: Mapping[str, object], *, stock_codes: Sequence[str] = ()) -> str:
    """Render compact directional `③ ETF — 주간 섹터` README panel (with excluded notable watch sectors when 0 confirmed)."""
    status = str(record.get("status", "ERROR"))
    status_labels = {
        "OK": "정상",
        "PARTIAL": "일부 조회 실패",
        "STALE": "기준 일봉 지연 · 보류",
        "INSUFFICIENT_COVERAGE": "수신율 미달 · 보류",
        "ERROR": "조회 오류 · 보류",
    }
    as_of = record.get("as_of") or "미확인"
    fetched_at = record.get("fetched_at") or "미확인"
    total_req = int(record.get("requested_symbol_count", 0) or 0)
    fresh_cnt = int(record.get("fresh_symbol_count", 0) or 0)
    const_req = int(record.get("requested_constituent_stock_count", 0) or 0)
    const_ok = int(record.get("fetched_constituent_stock_count", 0) or 0)
    result = record.get("result") if isinstance(record.get("result"), Mapping) else {}
    weekly_confirmed = bool(result.get("weekly_rebalance_confirmed", False))
    cadence = "주간 확정" if weekly_confirmed else "주중 관찰"
    const_str = f" · 구성종목 `{const_ok}/{const_req}`" if const_req > 0 else ""

    lines = [
        f"### ③ ETF — 주간 섹터 · 국내 주도주 ({cadence} · 관찰 전용)",
        "",
        f"> 갱신: `{fetched_at}` · 기준 완료 일봉: `{as_of}` · 상태: {status_labels.get(status, status)} (ETF `{fresh_cnt}/{total_req}`{const_str}) · 분배금 재투자 총수익·과거 상폐 PIT 미검증 · 수익성 미확정 · 자동 주문 없음",
        "",
    ]

    if status not in ("OK", "PARTIAL") or not result:
        lines += [
            "| 구분 | 상태 | 비고 |",
            "|:---|:---|:---|",
            "| ETF 패널 | 자료 확인 후 산출 | 완료 일봉 수신율 또는 최신성 기준 미충족으로 보류합니다. |",
            "",
        ]
        return "\n".join(lines)

    has_v11 = isinstance(result.get("weekly_candidates_b_v11"), list)
    candidates_b = list(result.get("weekly_candidates_b_v11", [])) if has_v11 else list(result.get("weekly_candidates_b", []))
    candidates_c = (
        list(result.get("weekly_candidates_c_v11", []))
        if isinstance(result.get("weekly_candidates_c_v11"), list)
        else list(result.get("weekly_candidates_c", []))
    )
    observations = list(result.get("observations", []))
    excluded = set(stock_codes) | {str(c["code"]) for c in candidates_c}
    lines.extend(_stock_review_lines(record, excluded))
    counts = result.get("counts", {}) if isinstance(result.get("counts"), Mapping) else {}
    eval_cnt = int(counts.get("evaluated_sectors", len(observations)) or len(observations))
    obs_cnt = int(counts.get("observed_improving_sectors", sum(1 for r in observations if r.get("is_observed"))) or 0)

    # Identify tech-qualified sectors (`RS20>0`, `5d imp>0`, `>SMA60`) and newly transitioning sectors
    tech_watch = [
        r for r in observations
        if isinstance(r, Mapping)
        and bool(r.get("is_observed"))
        and float(r.get("close", 0.0) or 0.0) > float(r.get("sma60", 0.0) or 0.0)
    ]
    tech_watch.sort(key=lambda r: (-float(r.get("rs20", 0.0) or 0.0), str(r.get("code", ""))))

    new_turning = [
        r for r in observations
        if isinstance(r, Mapping)
        and bool(r.get("is_observed"))
        and str(r.get("rs_transition_label", "")) == "최근 상대강도 전환"
    ]
    new_turning.sort(key=lambda r: (-float(r.get("rs20", 0.0) or 0.0), str(r.get("code", ""))))

    new_names = [f"`{_safe_md(r.get('sector', ''))}`" for r in new_turning[:3]]
    new_suffix = (
        f" ({', '.join(new_names)}{' 등' if len(new_turning) > 3 else ''})"
        if new_names
        else ""
    )
    count_label = "확정" if weekly_confirmed else "주중 예비"
    lines.append(
        f"> ETF {count_label} **{len(candidates_b)}종목** · 상대강도 개선 **{obs_cnt}/{eval_cnt}개** · "
        f"기술 충족 **{len(tech_watch)}개** · 신규 강세 전환 **{len(new_turning)}개**{new_suffix}"
    )

    if candidates_b:
        lines += [
            "",
            "| 순위 | 지역·섹터 | 대표 ETF | 종가 | RS20 (5일) | 확인 허용가 (`E1`) | 청산 참고 (`2일<SMA20` / `-2ATR` / `지역<SMA120`) · 참고수량 |",
            "|---:|:---|:---|---:|:---|:---|:---|",
        ]
        for cand in candidates_b:
            rk = int(cand["rank"])
            reg = _safe_md(cand["region"])
            sec = _safe_md(cand["sector"])
            code = _safe_md(cand["code"])
            name = _safe_md(cand["name"])
            c_px = float(cand["signal_close"])
            rs20_pct = float(cand["rs20"]) * 100.0
            imp_pct = float(cand["rs20_improvement_5d"]) * 100.0
            low_ex = float(cand["e1_check_lower_exclusive_sma20"])
            high_in = float(cand["e1_check_upper_inclusive"])
            sma20_px = float(cand["signal_sma20"])
            stop_px = float(cand["reference_stop_close_minus_2atr"])
            ref_qty = int(cand["reference_qty_30m_krw"])
            v10_tag = " · `>2ATR`" if (has_v11 and cand.get("within_v10_2atr") is False) else ""
            qty_str = f"`{ref_qty:,}주` (3,000만원)" if ref_qty > 0 else "`0주`"
            lines.append(
                f"| {rk} | `{reg}` · **{sec}** | "
                f"[{name}](https://finance.naver.com/item/main.naver?code={code}) (`{code}`) | "
                f"{c_px:,.0f}원 | **{rs20_pct:+.2f}%** ({imp_pct:+.1f}%p{v10_tag}) | "
                f"`{low_ex:,.0f}~{high_in:,.0f}원` | "
                f"SMA20 `{sma20_px:,.0f}원` · -2ATR `{stop_px:,.0f}원` · {qty_str} |"
            )

        if candidates_c:
            lines += [
                "",
                "#### 국내 섹터 대장주 (`C` · 실시간 구성종목 관찰)",
                "",
                "| 순위 | 섹터 | 대장주 | 종가 | 섹터대비 RS20 | 확인 허용가 (`E1`) | 청산 참고 · 참고수량 |",
                "|---:|:---|:---|---:|---:|:---|:---|",
            ]
            for c_pick in candidates_c:
                rk = int(c_pick["rank"])
                sec = _safe_md(c_pick["sector"])
                c_code = _safe_md(c_pick["code"])
                c_name = _safe_md(c_pick["name"])
                c_close = float(c_pick["signal_close"])
                c_rs = float(c_pick["rs20_vs_sector"]) * 100.0
                low_ex = float(c_pick["e1_check_lower_exclusive_sma20"])
                high_in = float(c_pick["e1_check_upper_inclusive"])
                sma20_px = float(c_pick["signal_sma20"])
                stop_px = float(c_pick["reference_stop_close_minus_2atr"])
                ref_qty = int(c_pick["reference_qty_30m_krw"])
                qty_str = f"`{ref_qty:,}주`" if ref_qty > 0 else "`0주`"
                lines.append(
                    f"| {rk} | **{sec}** | [{c_name}](https://finance.naver.com/item/main.naver?code={c_code}) (`{c_code}`) | "
                    f"{c_close:,.0f}원 | **{c_rs:+.2f}%** | `{low_ex:,.0f}~{high_in:,.0f}원` | "
                    f"SMA20 `{sma20_px:,.0f}원` · -2ATR `{stop_px:,.0f}원` · {qty_str} |"
                )
    elif tech_watch:
        # Compact 3-column watch table for tech-qualified sectors excluded by regime (zero buy/qty/stop!)
        lines += [
            "",
            "| 주목 섹터 | RS20 (5일 변화) | 상태 |",
            "|:---|---:|:---|",
        ]
        for row in tech_watch[:5]:
            reg = _safe_md(row.get("region", ""))
            sec = _safe_md(row.get("sector", ""))
            rs_p = float(row.get("rs20", 0.0) or 0.0) * 100.0
            imp_p = float(row.get("rs20_improvement_5d", 0.0) or 0.0) * 100.0
            lbl = _safe_md(row.get("rs_transition_label") or "관찰")
            icon = "🆕" if str(row.get("rs_transition_label", "")) == "최근 상대강도 전환" else "🟡"
            etf = _safe_md(row["name"])
            link = f"[{etf}](https://finance.naver.com/item/main.naver?code={_safe_md(row['code'])})"
            lines.append(f"| `{reg}` · **{sec}** · {link} | {rs_p:+.2f}% (`{imp_p:+.1f}%p`) | {icon} {lbl} (`>SMA60`) |")
        lines += [
            "",
            "> *시장 차단으로 제외된 관찰 종목이며 진입 후보가 아닙니다.*",
        ]

    lines.append("")
    return "\n".join(lines)


def update_sector_v1_readme(path: Path, panel: str) -> None:
    """Atomically update ONLY `<!-- SECTOR_V1:START --> ... <!-- SECTOR_V1:END -->` in `README.md`."""
    readme_path = Path(path)
    text = readme_path.read_text(encoding="utf-8")
    block = f"{SECTOR_V1_START}\n{panel.rstrip()}\n{SECTOR_V1_END}"

    if text.count(SECTOR_V1_START) == 1 and text.count(SECTOR_V1_END) == 1:
        a = text.index(SECTOR_V1_START)
        b = text.index(SECTOR_V1_END, a) + len(SECTOR_V1_END)
        new_text = text[:a] + block + text[b:]
    elif SECTOR_V1_START in text or SECTOR_V1_END in text:
        raise ValueError("MALFORMED_SECTOR_V1_MARKERS")
    elif "<!-- ETF_OBSERVATION:END -->" in text:
        anchor = "<!-- ETF_OBSERVATION:END -->"
        pos = text.index(anchor) + len(anchor)
        new_text = text[:pos] + "\n\n" + block + "\n" + text[pos:].lstrip("\r\n")
    elif "<!-- DUAL_FORWARD:END -->" in text:
        anchor = "<!-- DUAL_FORWARD:END -->"
        pos = text.index(anchor) + len(anchor)
        new_text = text[:pos] + "\n\n" + block + "\n" + text[pos:].lstrip("\r\n")
    else:
        new_text = text.rstrip() + "\n\n" + block + "\n"

    if readme_path.read_text(encoding="utf-8") != text:
        raise RuntimeError("README_CHANGED_DURING_SECTOR_V1_UPDATE")

    temp = readme_path.with_name(readme_path.name + ".sector_v1.tmp")
    temp.write_text(new_text, encoding="utf-8")
    temp.replace(readme_path)
