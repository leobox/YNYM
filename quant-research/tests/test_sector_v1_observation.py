"""Offline unit tests for T-150 public Sector RS (`RS20`) observation & README panel."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd
import pytest

QUANT_RESEARCH_ROOT = Path(__file__).resolve().parents[1]
if str(QUANT_RESEARCH_ROOT) not in sys.path:
    sys.path.insert(0, str(QUANT_RESEARCH_ROOT))

from research.sector_v1.public_observer import (  # noqa: E402
    KST,
    SECTOR_V1_END,
    SECTOR_V1_START,
    build_frozen_public_sector_mapping,
    evaluate_public_sector_snapshot,
    is_confirmed_weekly_rebalance_close,
    render_sector_v1_panel,
    update_sector_v1_readme,
)
from scripts.run_sector_v1_observation import main as sector_obs_main  # noqa: E402


def _synthetic_ohlcv(dates: pd.DatetimeIndex, mult: float = 1.001, base: float = 10_000.0) -> pd.DataFrame:
    close = base * (mult ** np.arange(len(dates)))
    return pd.DataFrame(
        {
            "Open": close * 0.999,
            "High": close * 1.008,
            "Low": close * 0.992,
            "Close": close,
            "Volume": np.full(len(dates), 300_000.0, dtype=float),
        },
        index=dates,
    )


def test_frozen_public_sector_mapping_meets_six_month_lock_and_regional_minimums() -> None:
    mapping = build_frozen_public_sector_mapping()
    mapping.validate_lock_period(require_six_month_lock=True)
    assert set(mapping.benchmarks.keys()) == {"KR", "US"}
    kr_reps = [s for (reg, _), s in mapping.representatives.items() if reg == "KR"]
    us_reps = [s for (reg, _), s in mapping.representatives.items() if reg == "US"]
    assert len(kr_reps) >= 5
    assert len(us_reps) >= 5
    # Distinct ETF codes across the entire frozen mapping
    all_codes = [s.code for s in mapping.representatives.values()] + [
        b.code for b in mapping.benchmarks.values()
    ]
    assert len(all_codes) == len(set(all_codes))


def test_weekly_rebalance_cadence_friday_holiday_and_midweek_distinction() -> None:
    # Regular Friday completed bar -> confirmed even on Friday 16:35 KST or Saturday
    assert is_confirmed_weekly_rebalance_close(
        "2026-11-06", datetime(2026, 11, 6, 16, 35, tzinfo=KST)
    )
    assert is_confirmed_weekly_rebalance_close(
        "2026-11-06", datetime(2026, 11, 7, 20, 0, tzinfo=KST)
    )
    # Mid-week Wednesday completed bar observed Wednesday evening -> NOT confirmed
    assert not is_confirmed_weekly_rebalance_close(
        "2026-11-04", datetime(2026, 11, 4, 18, 0, tzinfo=KST)
    )
    # Thursday completed bar when Friday is a KRX holiday, checked Friday 17:00 KST -> confirmed!
    assert is_confirmed_weekly_rebalance_close(
        "2026-11-05", datetime(2026, 11, 6, 17, 0, tzinfo=KST)
    )


def test_bull_bear_regime_gating_e1_band_and_readme_marker_preservation(tmp_path: Path) -> None:
    mapping = build_frozen_public_sector_mapping()
    dates = pd.bdate_range("2025-11-03", "2026-11-06", freq="B")  # Ends on Friday 2026-11-06
    assert dates[-1].weekday() == 4

    frames: dict[str, pd.DataFrame] = {}
    # KR benchmark is bearish (< SMA120), US benchmark is bullish (>= SMA120)
    frames["069500"] = _synthetic_ohlcv(dates, mult=0.9985, base=35_000.0)
    frames["360750"] = _synthetic_ohlcv(dates, mult=1.0005, base=18_000.0)

    for idx, ((region, _sector), spec) in enumerate(sorted(mapping.representatives.items())):
        if region == "KR":
            # Make KR 반도체 strongly outperform KR benchmark with positive 5d RS acceleration,
            # YET blocked from weekly_candidates_b because KR benchmark < SMA120!
            df = _synthetic_ohlcv(dates, mult=1.0012 if spec.code == "396500" else 0.9980, base=15_000.0 + idx * 100.0)
            if spec.code == "396500":
                boost = np.ones(len(dates))
                boost[-10:] = np.linspace(1.001, 1.015, 10)
                for col in ("Open", "High", "Low", "Close"):
                    df[col] = df[col] * boost
            frames[spec.code] = df
        else:
            # Make US 반도체 & 빅테크 outperform US benchmark with accelerating last 5d RS
            df = _synthetic_ohlcv(dates, mult=1.0004, base=20_000.0 + idx * 100.0)
            if spec.code in ("381180", "381170"):
                boost = np.ones(len(dates))
                boost[-10:] = np.linspace(1.002, 1.022 if spec.code == "381180" else 1.016, 10)
                for col in ("Open", "High", "Low", "Close"):
                    df[col] = df[col] * boost
            frames[spec.code] = df

    fetched_at = datetime(2026, 11, 6, 17, 0, tzinfo=KST)
    res = evaluate_public_sector_snapshot(
        raw_frames=frames,
        as_of="2026-11-06",
        fetched_at=fetched_at,
        mapping=mapping,
    )
    assert res["weekly_rebalance_confirmed"] is True
    assert res["region_status"]["KR"] == "HALTED_BEAR_REGIME"
    assert res["region_status"]["US"] == "ACTIVE"

    # KR 반도체 (`396500`) is still recorded in daily observations despite KR bear regime (§7),
    # while weekly actionable candidates ONLY come from `US`!
    kr_semi = next(r for r in res["observations"] if r["code"] == "396500")
    assert kr_semi["is_observed"] is True
    assert "지역 레짐 차단(<SMA120)" in kr_semi["gate_failure_reasons"]
    cand_codes = [c["code"] for c in res["weekly_candidates_b"]]
    assert "396500" not in cand_codes
    assert cand_codes[0] == "381180"
    assert res["weekly_candidates_b"][0]["e1_check_upper_inclusive"] > res["weekly_candidates_b"][0]["e1_check_lower_exclusive_sma20"]

    record = {
        "spec_task_id": "T-145",
        "spec_version": "1.0",
        "mapping_version": mapping.mapping_version,
        "run_id": "test-run-001",
        "fetched_at": fetched_at.isoformat(timespec="seconds"),
        "requested_symbol_count": 22,
        "fresh_symbol_count": 22,
        "as_of": "2026-11-06",
        "status": "OK",
        "result": res,
    }
    snap_json = tmp_path / "snapshot.json"
    snap_json.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")

    readme = tmp_path / "README.md"
    original_stock = "<!-- DUAL_FORWARD:START -->\nSTOCK PANEL\n<!-- DUAL_FORWARD:END -->"
    original_etf = "<!-- ETF_OBSERVATION:START -->\nETF PANEL\n<!-- ETF_OBSERVATION:END -->"
    readme.write_text(f"{original_stock}\n\n{original_etf}\n", encoding="utf-8")

    rc = sector_obs_main(["--render-only", str(snap_json), "--readme", str(readme)])
    assert rc == 0

    updated = readme.read_text(encoding="utf-8")
    assert original_stock in updated
    assert original_etf in updated
    assert updated.count(SECTOR_V1_START) == 1
    assert updated.count(SECTOR_V1_END) == 1
    assert "TIGER 미국필라델피아반도체나스닥" in updated
    assert "분배금 재투자 총수익·과거 상폐 PIT 미검증" in updated

    # Re-rendering updates in place without duplicating markers
    update_sector_v1_readme(readme, render_sector_v1_panel({**record, "status": "STALE", "result": {}}))
    updated2 = readme.read_text(encoding="utf-8")
    assert updated2.count(SECTOR_V1_START) == 1
    assert "자료 확인 후 산출" in updated2
    assert original_stock in updated2
    assert original_etf in updated2


def test_etf_observation_cli_accepts_out_dir_alias(tmp_path: Path) -> None:
    from scripts.run_etf_observation import main as etf_main
    import sys as _sys

    snap = {
        "version": "etf_reference_v2",
        "run_id": "r1",
        "fetched_at": "2026-11-06T17:00:00+09:00",
        "selected_count": 100,
        "fresh_count": 100,
        "as_of": "2026-11-06",
        "status": "OK",
        "result": {
            "stages": {"breakout": [], "watch": []},
            "funnel": {"evaluated": 97, "trend_liquidity": 1, "nonextended": 1, "contraction": 0, "ignition": 0},
            "qualified_before_top5": {"breakout": 0, "watch": 0},
            "breadth_pct": 1.0,
            "breadth_denominator": 97,
        },
    }
    snap_path = tmp_path / "etf_snap.json"
    snap_path.write_text(json.dumps(snap), encoding="utf-8")
    readme_path = tmp_path / "README.md"
    readme_path.write_text("<!-- DUAL_FORWARD:START -->\nX\n<!-- DUAL_FORWARD:END -->\n", encoding="utf-8")

    old_argv = _sys.argv
    try:
        _sys.argv = [
            "run_etf_observation.py",
            "--out-dir",
            str(tmp_path / "etf_out"),
            "--render-only",
            str(snap_path),
            "--readme",
            str(readme_path),
        ]
        etf_main()
    finally:
        _sys.argv = old_argv

    assert "<!-- ETF_OBSERVATION:START -->" in readme_path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# T-151: KR sector leading stocks (`C`) shown under the section-2 sector table
# ---------------------------------------------------------------------------

_SEMI_ETF = "396500"
# (code, name, daily mult, volume): F has the strongest RS but the lowest turnover (rank 6)
_SEMI_STOCKS = (
    ("100010", "가종목", 1.0014, 900_000.0),
    ("100020", "나종목", 1.0018, 800_000.0),
    ("100030", "다종목", 1.0013, 700_000.0),
    ("100040", "라종목", 1.0010, 600_000.0),
    ("100050", "마종목", 1.0011, 500_000.0),
    ("100060", "바종목", 1.0030, 100_000.0),
)


def _boosted(dates: pd.DatetimeIndex, mult: float, base: float, volume: float | None = None) -> pd.DataFrame:
    df = _synthetic_ohlcv(dates, mult=mult, base=base)
    boost = np.ones(len(dates))
    boost[-10:] = np.linspace(1.001, 1.015, 10)
    for col in ("Open", "High", "Low", "Close"):
        df[col] = df[col] * boost
    if volume is not None:
        df["Volume"] = volume
    return df


def _leader_fixture(kr_bull: bool) -> tuple[dict, dict, pd.DatetimeIndex]:
    mapping = build_frozen_public_sector_mapping()
    dates = pd.bdate_range("2025-11-03", "2026-11-06", freq="B")
    frames: dict[str, pd.DataFrame] = {
        "069500": _synthetic_ohlcv(dates, mult=1.0005 if kr_bull else 0.9985, base=35_000.0),
        "360750": _synthetic_ohlcv(dates, mult=0.9990, base=18_000.0),
    }
    for idx, ((region, _sector), spec) in enumerate(sorted(mapping.representatives.items())):
        if spec.code == _SEMI_ETF:
            frames[spec.code] = _boosted(dates, mult=1.0012, base=15_000.0)
        else:
            frames[spec.code] = _synthetic_ohlcv(dates, mult=0.9980, base=15_000.0 + idx * 100.0)
    for code, _name, mult, vol in _SEMI_STOCKS:
        df = _boosted(dates, mult=mult, base=10_000.0, volume=vol)
        df["Halted"] = False
        frames[code] = df
    constituents = {
        ("KR", "반도체"): [{"code": c, "name": n} for c, n, _, _ in _SEMI_STOCKS]
        + [{"code": "005935", "name": "삼성전자우"}, {"code": _SEMI_ETF, "name": "ETF 자기참조"}]
    }
    return frames, constituents, dates


def _render_ok(res: dict) -> str:
    return render_sector_v1_panel(
        {"status": "OK", "as_of": "2026-11-06", "fetched_at": "2026-11-06T17:00:00+09:00", "result": res}
    )


def test_kr_leader_respects_top5_turnover_and_bull_regime_c_candidate() -> None:
    frames, constituents, _ = _leader_fixture(kr_bull=True)
    res = evaluate_public_sector_snapshot(
        raw_frames=frames,
        as_of="2026-11-06",
        fetched_at=datetime(2026, 11, 6, 17, 0, tzinfo=KST),
        sector_constituents=constituents,
    )
    assert res["region_status"]["KR"] == "ACTIVE"
    semi = next(r for r in res["observations"] if r["code"] == _SEMI_ETF)
    assert semi["is_entry_qualified"] is True, semi["gate_failure_reasons"]

    leader_obs = semi["leader_observation"]
    # Preferred share (005935) and ETF self-reference are excluded; rank-6 turnover stock (100060)
    # with the highest RS never enters the top-5 pool (§4).
    assert leader_obs["evaluated_constituent_count"] == 6
    assert leader_obs["top5_liquid_count"] == 5
    assert leader_obs["leader"]["code"] == "100020"
    assert leader_obs["leader"]["rs20_vs_sector"] > 0

    c_codes = [c["code"] for c in res["weekly_candidates_c"]]
    assert c_codes == ["100020"]
    c0 = res["weekly_candidates_c"][0]
    assert c0["e1_check_upper_inclusive"] > c0["e1_check_lower_exclusive_sma20"]
    assert c0["reference_qty_30m_krw"] >= 0

    panel = _render_ok(res)
    assert "#### 2) 대표 섹터 ETF 주간 후보" in panel
    assert "#### 2-1) 위 섹터의 대장주" in panel
    assert "나종목" in panel and "✅ 대장주 후보" in panel
    assert "바종목" not in panel
    assert "#### 3)" not in panel


def test_kr_bear_regime_blocks_c_but_previews_leader_of_observed_sector() -> None:
    frames, constituents, _ = _leader_fixture(kr_bull=False)
    res = evaluate_public_sector_snapshot(
        raw_frames=frames,
        as_of="2026-11-06",
        fetched_at=datetime(2026, 11, 6, 17, 0, tzinfo=KST),
        sector_constituents=constituents,
    )
    assert res["region_status"]["KR"] == "HALTED_BEAR_REGIME"
    assert res["weekly_candidates_b"] == []
    assert res["weekly_candidates_c"] == []
    semi = next(r for r in res["observations"] if r["code"] == _SEMI_ETF)
    assert semi["is_observed"] is True
    assert semi["leader_observation"]["leader"]["code"] == "100020"

    panel = _render_ok(res)
    assert "강세 관찰 상위 국내 섹터의 대장주 (미리보기 · 신규 매수 대상 아님)" in panel
    assert "나종목" in panel
    assert "✅ 대장주 후보" not in panel
    assert "#### 3)" not in panel
    # Preview rows never expose an E1 band or reference share count
    leader_line = next(line for line in panel.splitlines() if "나종목" in line)
    assert leader_line.rstrip().endswith("| - | - |")


def test_us_sector_leader_is_marked_etf_only() -> None:
    frames, constituents, _ = _leader_fixture(kr_bull=True)
    res = evaluate_public_sector_snapshot(
        raw_frames=frames,
        as_of="2026-11-06",
        fetched_at=datetime(2026, 11, 6, 17, 0, tzinfo=KST),
        sector_constituents=constituents,
    )
    us_rows = [r for r in res["observations"] if r["region"] == "US"]
    assert us_rows
    assert all(r["leader_observation"]["status"] == "NOT_APPLICABLE_OVERSEAS_ETF_ONLY" for r in us_rows)
    assert res["c_region_notes"]["US"] == "NOT_IMPLEMENTED_OVERSEAS_CONSTITUENTS"


def test_constituent_payload_parser_keeps_common_stocks_only() -> None:
    from research.sector_v1.public_observer import is_eligible_kr_common_constituent
    from scripts.run_sector_v1_observation import parse_constituent_payload

    payload = json.dumps(
        {
            "etfTop10MajorConstituentAssets": [
                {"itemCode": "005930", "itemName": "삼성전자"},
                {"itemCode": "005935", "itemName": "삼성전자우"},
                {"itemCode": "0126Z0", "itemName": "삼성에피스홀딩스"},
                {"itemCode": "069500", "itemName": "KODEX 200"},
                {"itemCode": "", "itemName": "원화예금"},
                {"itemCode": "KRD010010001", "itemName": "현금"},
                {"itemCode": "005930", "itemName": "삼성전자"},
            ]
        },
        ensure_ascii=False,
    ).encode("utf-8")
    rows = parse_constituent_payload(payload, {"069500"})
    assert [r["code"] for r in rows] == ["005930", "0126Z0"]
    assert not is_eligible_kr_common_constituent("123450", "OO스팩1호")
    with pytest.raises(ValueError):
        parse_constituent_payload(b"{}", set())


def test_high_winrate_hybrid_routing_and_action_summary_table() -> None:
    from research.sector_v1.public_observer import _derive_high_winrate_recommendations

    benchmarks = {
        "KR": {"regime_bullish": True, "sub_regime": "UP", "sma20_slope_5d_pct": 1.25},
        "US": {"regime_bullish": True, "sub_regime": "UP", "sma20_slope_5d_pct": 0.80},
    }
    candidates_b = [
        {
            "rank": 1,
            "region": "KR",
            "sector": "방산",
            "code": "0080G0",
            "name": "KODEX 방산TOP10",
            "signal_close": 15_000.0,
            "signal_sma20": 14_500.0,
            "signal_atr20": 400.0,
            "rs20": 0.12,
            "rs20_improvement_5d": 0.03,
            "rs_transition_label": "강세 지속",
            "e1_check_lower_exclusive_sma20": 14_500.0,
            "e1_check_upper_inclusive": 15_200.0,
            "reference_stop_close_minus_2atr": 14_200.0,
            "reference_qty_30m_krw": 180,
        },
        {
            "rank": 2,
            "region": "KR",
            "sector": "반도체",
            "code": "396500",
            "name": "TIGER 반도체TOP10",
            "signal_close": 16_000.0,
            "signal_sma20": 15_200.0,
            "signal_atr20": 500.0,
            "rs20": 0.10,
            "rs20_improvement_5d": 0.02,
            "rs_transition_label": "강세 지속",
            "e1_check_lower_exclusive_sma20": 15_200.0,
            "e1_check_upper_inclusive": 16_250.0,
            "reference_stop_close_minus_2atr": 15_000.0,
            "reference_qty_30m_krw": 150,
        },
        {
            "rank": 3,
            "region": "KR",
            "sector": "자동차",
            "code": "091180",
            "name": "KODEX 자동차",
            "signal_close": 20_000.0,
            "signal_sma20": 19_500.0,
            "signal_atr20": 400.0,
            "rs20": 0.05,
            "rs20_improvement_5d": 0.04,
            "rs_transition_label": "최근 상대강도 전환",
            "e1_check_lower_exclusive_sma20": 19_500.0,
            "e1_check_upper_inclusive": 20_200.0,
            "reference_stop_close_minus_2atr": 19_200.0,
            "reference_qty_30m_krw": 180,
        },
    ]
    observations = [
        {
            "region": "KR",
            "sector": "방산",
            "code": "0080G0",
            "name": "KODEX 방산TOP10",
            "rs20": 0.12,
            "leader_observation": {
                "status": "QUALIFIED_STOCK_GATE",
                "leader": {
                    "code": "272210",
                    "name": "한화시스템",
                    "close": 100_000.0,
                    "sma20": 98_000.0,
                    "sma60": 90_000.0,
                    "atr20": 4_000.0,  # ext_atr = +0.50 <= 0.8
                    "rs20_vs_sector": 0.08,
                    "rs20_vs_sector_improvement_5d": -0.02,  # 5d pullback <= 0
                    "is_stock_qualified": True,
                    "e1_check_lower_exclusive_sma20": 98_000.0,
                    "e1_check_upper_inclusive": 102_000.0,
                    "reference_stop_close_minus_2atr": 92_000.0,
                    "reference_qty_30m_krw": 18,
                    "stock_gate_failures": [],
                },
            },
        },
        {
            "region": "KR",
            "sector": "반도체",
            "code": "396500",
            "name": "TIGER 반도체TOP10",
            "rs20": 0.10,
            "leader_observation": {
                "status": "QUALIFIED_STOCK_GATE",
                "leader": {
                    "code": "042700",
                    "name": "한미반도체",
                    "close": 300_000.0,
                    "sma20": 270_000.0,
                    "sma60": 240_000.0,
                    "atr20": 20_000.0,  # ext_atr = +1.50 > 0.8 (overheated!)
                    "rs20_vs_sector": 0.15,
                    "rs20_vs_sector_improvement_5d": 0.06,
                    "is_stock_qualified": True,
                    "e1_check_lower_exclusive_sma20": 270_000.0,
                    "e1_check_upper_inclusive": 310_000.0,
                    "reference_stop_close_minus_2atr": 260_000.0,
                    "reference_qty_30m_krw": 3,
                    "stock_gate_failures": [],
                },
            },
        },
        {
            "region": "KR",
            "sector": "자동차",
            "code": "091180",
            "name": "KODEX 자동차",
            "rs20": 0.05,
            "leader_observation": {"status": "NO_OUTPERFORMING_TOP5_STOCK", "leader": None},
        },
    ]

    recs = _derive_high_winrate_recommendations(
        candidates_b=candidates_b,
        observations=observations,
        benchmarks=benchmarks,
        weekly_confirmed=True,
    )
    # Slot 1 (방산): 강세 지속 + non-overheated pullback leader -> BUY_PULLBACK_LEADER_C (272210)
    # Slot 2 (반도체): 강세 지속 + overheated leader (+1.50 ATR) -> BUY_SECTOR_ETF_B (396500)
    # Slot 3 (자동차): 최근 상대강도 전환 -> excluded from high-winrate recommendations!
    assert len(recs) == 2
    assert recs[0]["action_type"] == "BUY_PULLBACK_LEADER_C"
    assert recs[0]["code"] == "272210"
    assert recs[0]["target_price_plus_10pct"] == 110_000.0
    assert recs[0]["stop_price_minus_5pct"] == 95_000.0

    assert recs[1]["action_type"] == "BUY_SECTOR_ETF_B"
    assert recs[1]["code"] == "396500"
    assert "대표 ETF(B) 대체" in recs[1]["selection_reason"]

    # In SIDE regime (KODEX 200 SMA20 falling), even Slot 1 routes to ETF(B) for defense
    recs_side = _derive_high_winrate_recommendations(
        candidates_b=candidates_b,
        observations=observations,
        benchmarks={**benchmarks, "KR": {"regime_bullish": True, "sub_regime": "SIDE"}},
        weekly_confirmed=True,
    )
    assert len(recs_side) == 2
    assert recs_side[0]["action_type"] == "BUY_SECTOR_ETF_B"
    assert recs_side[0]["code"] == "0080G0"

    panel = _render_ok(
        {
            "weekly_rebalance_confirmed": True,
            "benchmarks": benchmarks,
            "weekly_candidates_b": candidates_b,
            "weekly_candidates_c": [],
            "observations": observations,
            "counts": {
                "evaluated_sectors": 20,
                "observed_improving_sectors": 3,
                "entry_qualified_before_regime": 3,
            },
        }
    )
    # P0 (T-188): unverified "고승률" execution table and "+10% TP" are removed from README panel
    assert "#### 📋 주간 섹터·대장주 규칙 요약 (`T-145 v1.0` 관찰 · 수익성 미확정)" in panel
    assert "한눈에 보는 주간 매수·매도 실행표" not in panel
    assert "고승률 적격" not in panel
    assert "익절+10%" not in panel
    assert "신호종가−2ATR" in panel
    assert "지역<SMA120" in panel
    assert "최근 상대강도 전환" in panel


def test_v11_b_drop_2atr_risk1pct_and_defensive_pit_observation() -> None:
    """T-190: v1.1 B_DROP_2ATR admits >2ATR strong leaders with Risk 1.0%/Cap 33% while keeping v1.0 frozen,
    and defensive_observation enforces PIT 120-bar gate + 153130 parking baseline."""
    def _make_bars(idx: pd.DatetimeIndex, close_arr: np.ndarray) -> pd.DataFrame:
        c = np.asarray(close_arr, dtype=float)
        return pd.DataFrame(
            {"Open": c * 0.999, "High": c * 1.005, "Low": c * 0.995, "Close": c, "Volume": np.full(len(c), 300_000.0)},
            index=idx,
        )

    mapping = build_frozen_public_sector_mapping()
    dates = pd.bdate_range("2026-04-01", periods=158)  # ends on Friday 2026-11-06
    as_of = dates[-1].strftime("%Y-%m-%d")

    raw_frames: dict[str, pd.DataFrame] = {}
    # Bullish KR & US benchmarks
    raw_frames["069500"] = _make_bars(dates, np.linspace(100.0, 120.0, len(dates)))
    raw_frames["360750"] = _make_bars(dates, np.linspace(100.0, 118.0, len(dates)))
    for (region, sector), spec in mapping.representatives.items():
        if spec.code == "396500":
            # Sharp recent surge: >SMA60, RS20>0, 5d imp>0, AND > SMA20 + 2*ATR20!
            base = np.linspace(100.0, 115.0, len(dates))
            base[-6:] = np.array([118.0, 122.0, 127.0, 134.0, 142.0, 152.0])
            raw_frames[spec.code] = _make_bars(dates, base)
        else:
            raw_frames[spec.code] = _make_bars(dates, np.linspace(100.0, 108.0, len(dates)))

    # Defensive ETFs: 153130 (+0.5%), 148070 (+4%), 411060 only 60 bars (MUST fail PIT 120-bar gate!)
    raw_frames["153130"] = _make_bars(dates, np.linspace(100_000.0, 101_000.0, len(dates)))
    raw_frames["114260"] = _make_bars(dates, np.linspace(100_000.0, 100_200.0, len(dates)))
    raw_frames["148070"] = _make_bars(dates, np.linspace(100_000.0, 108_000.0, len(dates)))
    raw_frames["329750"] = _make_bars(dates, np.linspace(10_000.0, 10_300.0, len(dates)))
    raw_frames["411060"] = _make_bars(dates[-60:], np.linspace(10_000.0, 20_000.0, 60))

    res = evaluate_public_sector_snapshot(
        raw_frames=raw_frames,
        as_of=as_of,
        fetched_at=datetime(2026, 11, 6, 17, 0, tzinfo=KST),
        mapping=mapping,
    )
    v10_codes = [c["code"] for c in res["weekly_candidates_b"]]
    v11_codes = [c["code"] for c in res["weekly_candidates_b_v11"]]
    assert "396500" not in v10_codes  # frozen v1.0 still enforces <= 2ATR cap
    assert "396500" in v11_codes      # v1.1 B_DROP_2ATR admits strong >2ATR leader

    v11_pick = next(c for c in res["weekly_candidates_b_v11"] if c["code"] == "396500")
    assert v11_pick["within_v10_2atr"] is False
    assert v11_pick["reference_qty_30m_krw"] >= v11_pick["reference_qty_30m_v10_05pct"]

    def_obs = res["defensive_observation"]
    assert def_obs["parking_code"] == "153130"
    assert def_obs["evaluated_count"] == 4  # 411060 blocked by PIT 120-bar gate!
    assert def_obs["shadow_top1_code"] == "148070"
    gold_row = next(a for a in def_obs["assets"] if a["code"] == "411060")
    assert gold_row["eligible"] is False
    assert "INSUFFICIENT_BARS" in gold_row["reason"]

    panel = render_sector_v1_panel(
        {
            "status": "OK",
            "as_of": as_of,
            "fetched_at": "2026-11-06T17:00:00+09:00",
            "requested_symbol_count": 22,
            "fresh_symbol_count": 22,
            "result": res,
        }
    )
    assert "T-189 v1.1" in panel
    assert "v1.1전용(>2ATR)" in panel
    assert "1.0% 위험·상한33% 참고" in panel
    assert "유휴현금 파킹 (`153130`)" in panel
    assert "기본 채택" not in panel
    assert "Sharpe `1.094`" not in panel
    assert "#### 3)" not in panel

    from research.sector_v1.public_observer import render_sector_simple_panel
    simple = render_sector_simple_panel(
        {
            "status": "OK",
            "as_of": as_of,
            "fetched_at": "2026-11-06T17:00:00+09:00",
            "requested_symbol_count": 22,
            "fresh_symbol_count": 22,
            "result": res,
        }
    )
    assert "### ③ ETF — 주간 섹터" in simple
    assert "396500" in simple
    assert "방어자산" not in simple
    assert "미리보기" not in simple
    assert "기본 채택" not in simple

    # Bear-blocked case (0 confirmed) shows compact 3-column notable watch sectors without buy/qty/stop
    simple_blocked = render_sector_simple_panel(
        {
            "status": "OK",
            "as_of": as_of,
            "fetched_at": "2026-11-06T17:00:00+09:00",
            "requested_symbol_count": 22,
            "fresh_symbol_count": 22,
            "result": {
                **res,
                "weekly_candidates_b": [],
                "weekly_candidates_b_v11": [],
                "weekly_candidates_c": [],
                "weekly_candidates_c_v11": [],
            },
        }
    )
    assert "확정 **0종목** · 상대강도 개선" in simple_blocked
    assert "| 주목 섹터 | RS20 (5일 변화) | 상태 |" in simple_blocked
    assert "시장 차단으로 제외된 관찰 종목이며 진입 후보가 아닙니다." in simple_blocked
    assert "확인 허용가" not in simple_blocked


def test_daily_leaders_use_only_qualified_same_day_rows_and_preserve_seal(tmp_path):
    from research.sector_v1.public_observer import render_sector_simple_panel
    from scripts.run_sector_v1_observation import _dashboard_panel

    day = "2026-12-11"
    rows = []
    quality = {}
    record = {
        "status": "OK", "as_of": day, "constituent_data_quality": quality,
        "result": {"observations": rows, "eval_date": day,
                   "region_status": {"KR": "HALTED_BEAR_REGIME"}},
    }

    def add(n, sector_rs=0.1, sector_close=90):
        code = f"{n:05d}0"
        quality[code] = {"last_date": day}
        leader = dict(code=code, name=f"종목{n}", close=120, sma60=105, sma20=110, atr20=5,
                      rs20_vs_sector=0.2, is_stock_qualified=True, stock_gate_failures=[])
        rows.append(dict(region="KR", code=f"9{len(rows):05d}", sector=f"섹터{n}", name="ETF",
                         region_coverage_ok=True, eval_date=day, is_observed=True,
                         rs20=sector_rs, close=sector_close, sma60=100,
                         leader_observation=dict(status="QUALIFIED_STOCK_GATE", leader=leader)))
        return leader

    add(1, 0.3)
    add(2, 0.01, 110)
    add(2, 0.4)
    add(3)["close"] = 120.01
    add(4)["is_stock_qualified"] = False
    add(5)["rs20_vs_sector"] = float("nan")
    add(6)
    quality["000060"]["last_date"] = "2026-12-10"
    add(7, 0.0)
    add(8)
    rows[-1]["region_coverage_ok"] = False
    add(9)["close"] = 105
    before = json.dumps(record)
    panel = render_sector_simple_panel(record)
    assert before == json.dumps(record)
    assert "국내 검토 종목 2개 · 시장 차단 중" in panel
    assert panel.index("종목2") < panel.index("종목1")
    assert panel.count("종목2") == 1 and "code=000020" in panel
    assert "ETF 주중 예비" in panel and "60일선 이하" in panel
    assert "확인 허용가" not in panel and "참고수량" not in panel
    assert "국내 검토 종목" not in render_sector_simple_panel(dict(record, status="STALE"))
    assert "국내 검토 종목" not in render_sector_simple_panel(dict(record, as_of="2026-12-10"))
    assert "국내 검토 종목" not in render_sector_simple_panel(record, stock_codes=["000010", "000020"])

    # Same-day breakout already visible in the sibling panel.
    runs = tmp_path / "T-110/runs"
    runs.mkdir(parents=True)
    seal = {"as_of": day, "strategies": {"early_inception": {"candidates": [{"code": "000020"}]}}}
    (runs / f"{day}.json").write_text(json.dumps(seal), encoding="utf-8")
    assert "종목2" not in _dashboard_panel(record, tmp_path / "T-150")
    (runs / f"{day}.json").write_text("{", encoding="utf-8")
    assert "종목2" in _dashboard_panel(record, tmp_path / "T-150")

    for i in range(10, 18):
        add(i)
    panel = render_sector_simple_panel(record)
    assert "국내 검토 종목 5개" in panel
    assert "종목12" in panel and "종목13" not in panel
    assert panel == render_sector_simple_panel(record)


