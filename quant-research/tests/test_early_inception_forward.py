"""Source freshness and immutable forward decisions for the research observer."""

import hashlib
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from scripts.run_early_inception_forward import (
    build_record, capture, consecutive_observation_days, inspect, resolve,
    update_readme_panel,
)
import scripts.run_early_inception_forward as forward
from scripts.fetch_daily_history import include_unresolved


@pytest.fixture
def source(tmp_path):
    data = tmp_path / "daily"
    data.mkdir()
    days = pd.bdate_range("2026-04-01", periods=130)
    close = np.full(len(days), 10000.0)
    frame = pd.DataFrame({"Date": days, "Open": close, "High": close * 1.01,
                          "Low": close * .99, "Close": close,
                          "Volume": np.full(len(days), 100000.0)})
    path = data / "000001.csv"
    frame.to_csv(path, index=False)
    now = datetime.combine(days[-1].date(), datetime.min.time(), ZoneInfo("Asia/Seoul"))
    now = now.replace(hour=18)
    manifest = {"fetched_at": now.isoformat(), "succeeded": 1, "failed": [],
                "primary_codes": ["000001"],
                "files": [{"code": "000001", "symbol": "000001.KS", "last": str(days[-1].date()),
                           "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}]}
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return data, manifest_path, now, tmp_path / "runs"


def test_capture_reuses_frozen_signal_on_same_prices_and_new_fetch_time(source):
    data, manifest_path, now, runs = source
    first = capture(data, manifest_path, runs, now=now)
    assert set(first["record"]["strategies"]) == {"early_inception", "early_contraction"}
    assert all(not block["candidates"] for block in first["record"]["strategies"].values())
    original = (runs / f'{first["record"]["as_of"]}.json').read_bytes()
    manifest = json.loads(manifest_path.read_text())
    manifest["fetched_at"] = (now + timedelta(hours=1)).isoformat()
    manifest_path.write_text(json.dumps(manifest))
    second = capture(data, manifest_path, runs, now=now + timedelta(hours=1))
    assert second["reused"] is True
    assert (runs / f'{first["record"]["as_of"]}.json').read_bytes() == original


def test_stale_or_changed_source_cannot_create_signal(source):
    data, manifest_path, now, runs = source
    with pytest.raises(ValueError, match="PRICE_SNAPSHOT_STALE_OR_FUTURE"):
        capture(data, manifest_path, runs, now=now + timedelta(days=5))
    path = data / "000001.csv"
    path.write_text(path.read_text() + "\n")
    with pytest.raises(ValueError, match="SOURCE_HASH_MISMATCH"):
        capture(data, manifest_path, runs, now=now)
    assert not runs.exists()


def test_before_close_and_partial_fetch_are_rejected(source):
    data, manifest_path, now, _ = source
    manifest = json.loads(manifest_path.read_text())
    manifest["fetched_at"] = now.replace(hour=15).isoformat()
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="SAME_DAY_CLOSE_UNVERIFIED"):
        inspect(data, manifest_path, now=now)
    manifest["failed"] = [{"code": "000002"}]
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="SOURCE_FETCH_PARTIAL"):
        inspect(data, manifest_path, now=now)


def test_partial_market_universe_does_not_look_like_a_complete_scan(source):
    data, manifest_path, now, _ = source
    manifest = json.loads(manifest_path.read_text())
    manifest["task"] = "T-063"
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="PRIMARY_UNIVERSE_TOO_SMALL"):
        inspect(data, manifest_path, now=now)


def test_sparse_breadth_denominator_cannot_seal_an_empty_decision(source):
    data, manifest_path, now, _ = source
    finding = inspect(data, manifest_path, now=now)
    complete = finding["universe"]["000001"]
    # Ten valid latest closes, but nine lack one recent session after alignment.
    finding["universe"] = {str(i): (complete.copy() if i == 0 else
                                  complete.drop(complete.index[-2])) for i in range(10)}
    finding["fresh_codes"] = list(finding["universe"])
    with pytest.raises(ValueError, match="MARKET_BREADTH_COVERAGE_INSUFFICIENT"):
        build_record(finding, manifest_path)


def test_outcomes_stay_pending_until_full_horizon(source):
    data, manifest_path, now, runs = source
    first = capture(data, manifest_path, runs, now=now)
    record = first["record"]
    record["strategies"]["early_contraction"]["candidates"] = [
        {"code": "000001", "market": "KOSPI", "close": 10000.0}]
    path = runs / f'{record["as_of"]}.json'
    path.write_text(json.dumps(record), encoding="utf-8")
    finding = inspect(data, manifest_path, now=now)
    result = resolve(runs, finding["universe"], finding["as_of"])
    assert result["pending_count"] == 1
    assert result["resolved"] == []


def test_two_rankings_are_sealed_separately(source, monkeypatch):
    data, manifest_path, now, _ = source
    finding = inspect(data, manifest_path, now=now)
    finding["name_by_code"] = {"000001": "테스트종목"}
    day = pd.Timestamp(finding["as_of"])
    monkeypatch.setattr(forward, "calculate_market_breadth",
                        lambda universe: pd.Series({day: 60.0}))
    monkeypatch.setattr(forward, "compute_early_contraction_rankings",
                        lambda universe, as_of: pd.DataFrame([{"code": "000001", "close": 10000,
                            "contraction_score": .9, "cmf20": .1}]))
    monkeypatch.setattr(forward, "compute_early_inception_rankings",
                        lambda universe, as_of: pd.DataFrame([{"code": "000001", "close": 10000,
                            "inception_score": .7, "cmf20": .1}]))
    record = build_record(finding, manifest_path)
    assert record["strategies"]["early_contraction"]["candidates"][0]["contraction_score"] == .9
    assert record["strategies"]["early_inception"]["candidates"][0]["inception_score"] == .7
    assert record["strategies"]["early_contraction"]["candidates"][0]["market"] == "KOSPI"
    assert record["strategies"]["early_contraction"]["candidates"][0]["name"] == "테스트종목"


def test_source_universe_names_are_read_only_from_hashed_snapshot(source, monkeypatch, tmp_path):
    data, manifest_path, now, _ = source
    snapshot_dir = tmp_path / "quant-research" / "data" / "vcp_snapshots"
    snapshot_dir.mkdir(parents=True)
    snapshot = snapshot_dir / "universe_test.csv"
    snapshot.write_text("code,name,market\n000001,테스트종목,KOSPI\n", encoding="utf-8")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["universe_file"] = snapshot.name
    manifest["universe_sha256"] = hashlib.sha256(snapshot.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(forward, "ROOT", tmp_path)
    assert inspect(data, manifest_path, now=now)["name_by_code"] == {"000001": "테스트종목"}
    snapshot.write_text("code,name,market\n000001,다른종목,KOSPI\n", encoding="utf-8")
    with pytest.raises(ValueError, match="UNIVERSE_HASH_MISMATCH"):
        inspect(data, manifest_path, now=now)


def test_mode2_outcome_waits_for_and_uses_next_20_sessions(source):
    data, manifest_path, now, runs = source
    finding = inspect(data, manifest_path, now=now)
    frame = finding["universe"]["000001"]
    signal_day = frame.index[-21]
    runs.mkdir()
    record = {"schema_version": 2, "as_of": str(signal_day.date()), "run_id": "test",
              "strategies": {"mode2": {"candidates": [{"code": "000001", "market": "KOSPI"}]},
                             "early_inception": {"candidates": []}}}
    (runs / f'{signal_day.date()}.json').write_text(json.dumps(record))
    result = resolve(runs, finding["universe"], finding["as_of"])
    assert result["pending_count"] == 0
    assert len(result["resolved"]) == 1
    trade = result["resolved"][0]
    assert trade["strategy"] == "mode2"
    assert trade["entry_date"] == str(frame.index[-20].date())
    assert trade["exit_date"] == str(frame.index[-1].date())


def test_unresolved_candidate_is_kept_when_daily_universe_rotates(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    record = {"as_of": "2026-09-23", "strategies": {
        "mode2": {"candidates": [{"code": "192820", "market": "KOSPI"}]},
        "early_inception": {"candidates": []}}}
    (runs / "2026-09-23.json").write_text(json.dumps(record), encoding="utf-8")
    today = pd.DataFrame([{"code": "050890", "market": "KOSDAQ"}])
    extended, carried = include_unresolved(today, runs)
    assert carried == ["192820"]
    assert extended["code"].tolist() == ["050890", "192820"]
    (tmp_path / "outcomes.json").write_text(json.dumps({"resolved": [
        {"signal_date": "2026-09-23", "strategy": "mode2", "code": "192820"}]}))
    extended, carried = include_unresolved(today, runs)
    assert carried == []
    assert extended["code"].tolist() == ["050890"]


def test_readme_update_keeps_other_dashboard_sections(tmp_path):
    path = tmp_path / "README.md"
    path.write_text("header\n<!-- DUAL_FORWARD:START -->\nold\n<!-- DUAL_FORWARD:END -->\n"
                    "<!-- QUANT_DASHBOARD:START -->\ncollector\n<!-- QUANT_DASHBOARD:END -->\n",
                    encoding="utf-8")
    update_readme_panel(path, "new dual report")
    content = path.read_text(encoding="utf-8")
    assert "new dual report" in content and "old" not in content
    assert "collector" in content
    path.write_text("no markers", encoding="utf-8")
    with pytest.raises(ValueError, match="README_PANEL_MARKERS"):
        update_readme_panel(path, "x")


def test_consecutive_observation_days_uses_sealed_market_sessions(tmp_path):
    sessions = pd.to_datetime(["2026-09-25", "2026-09-28", "2026-09-29"])
    universe = {"A": pd.DataFrame(index=sessions)}
    prior = lambda code: {"strategies": {"mode2": {"candidates": [{"code": code}]},
                                            "early_inception": {"candidates": []}}}
    (tmp_path / "2026-09-25.json").write_text(json.dumps(prior("A")))
    (tmp_path / "2026-09-28.json").write_text(json.dumps(prior("A")))
    current = {"as_of": "2026-09-29", "strategies": {
        "mode2": {"candidates": [{"code": "A"}]},
        "early_inception": {"candidates": [{"code": "A"}]}}}
    counts = consecutive_observation_days(current, tmp_path, universe)
    assert counts == {("mode2", "A"): 3, ("early_inception", "A"): 1}
    (tmp_path / "2026-09-28.json").unlink()
    assert consecutive_observation_days(current, tmp_path, universe)[("mode2", "A")] == 1


def test_contraction_review_is_separate_from_breakouts_and_deduplicated():
    pick = dict(code="005930", name="관찰주", close=70000, prior_h20=71000)
    record = {"as_of": "2026-12-11", "fetched_at": "2026-12-11T18:00:00+09:00",
              "market_breadth_pct": 35, "blocked_observations": {"early_contraction": [pick, pick]},
              "strategies": {"early_inception": {"candidates": []}}}
    panel = forward.render_simple_panel(record, {})
    assert "확정 **0종목**" in panel and panel.count("code=005930") == 1
    assert "수축 · 돌파 전 · 20일 고점 71,000원" in panel
    assert "참고수량" not in panel and "손절" not in panel
    record.pop("blocked_observations")
    record["market_breadth_pct"] = 55
    record["strategies"]["early_contraction"] = {"candidates": [pick]}
    assert "돌파 전 수축 관찰 종목" in forward.render_simple_panel(record, {})
    record["strategies"]["early_inception"] = {"candidates": [pick]}
    assert "주목 종목" not in forward.render_simple_panel(record, {})


def test_main_renders_stock_details_for_both_strategies(tmp_path, monkeypatch):
    runs = tmp_path / "runs"
    runs.mkdir()
    readme = tmp_path / "README.md"
    readme.write_text("<!-- DUAL_FORWARD:START -->\nold\n<!-- DUAL_FORWARD:END -->\n",
                      encoding="utf-8")
    record = {
        "as_of": "2026-09-25", "fetched_at": "2026-09-25T09:00:00+00:00",
        "fresh_count": 150, "universe_count": 150, "market_breadth_pct": 55.0,
        "strategies": {
            "mode2": {"score_field": "composite_score", "candidates": [{
                "code": "000001", "name": "모드종목", "close": 10000,
                "composite_score": .8, "mom60_5": .2, "risk_adj_mom": .7, "cmf20": .1}]},
            "early_inception": {"score_field": "inception_score", "candidates": [{
                "code": "000002", "name": "초입종목", "close": 20000,
                "prior_h20": 19800, "breakout_ext_pct": 1.0, "stop_price_5pct": 19000, "sma10": 19500,
                "inception_score": .7, "contraction_ratio": .52, "range_width_ratio": .18,
                "vol_ratio": 1.5, "vol_spike_1d": 2.0, "cmf20": .2}]},
        },
    }
    monkeypatch.setattr(forward, "capture", lambda *args: {
        "finding": {"universe": {}, "as_of": record["as_of"]},
        "record": record, "reused": False})
    monkeypatch.setattr(forward, "resolve", lambda *args: {"resolved": [], "pending_count": 0})
    monkeypatch.setattr(forward.sys, "argv", ["forward", "--manifest", str(tmp_path / "x"),
                                           "--runs", str(runs), "--readme", str(readme)])
    assert forward.main() == 0
    panel = readme.read_text(encoding="utf-8")
    assert panel.index("### ① 시장 상태") < panel.index("### ② 일반주 — 20일 돌파")
    assert "갱신: `2026-09-25 18:00 KST` · 기준 완료 일봉: `2026-09-25`" in panel
    assert "확정 **1종목** · 기술적 돌파 충족 **1종목** · 돌파 직전 수축 **0종목**" in panel
    assert "초입종목 (`000002`) | 1일 | 20,000원 | **익일 시초가**" in panel
    assert "19,800원 | -7% 18,600원 / SMA10 19,500원" in panel
    assert "익일 눌림 매수가" not in panel
    assert "약세장 관찰 기록" not in panel


def test_backfill_missing_recovers_unsealed_interim_sessions(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    days = pd.bdate_range("2026-04-01", periods=130)
    close = np.full(len(days), 10000.0)
    frame = pd.DataFrame({"Date": days, "Open": close, "High": close * 1.01,
                          "Low": close * .99, "Close": close,
                          "Volume": np.full(len(days), 100000.0),
                          "AdjClose": close}).set_index("Date")
    universe = {"000001": frame}
    finding = {
        "as_of": str(days[-1].date()),
        "primary_codes": ["000001"],
        "fresh_codes": ["000001"],
        "universe": universe,
        "hashes": {"000001.csv": "abc"},
        "rejected": {"missing_ohlcv": 0, "invalid_ohlcv": 0},
        "fetched_at": f"{days[-1].date()}T18:00:00+09:00",
        "symbol_by_code": {"000001": "000001.KS"},
        "name_by_code": {"000001": "테스트"},
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps({"primary_codes": ["000001"]}))

    missing_day = str(days[-2].date())
    prior_day = str(days[-3].date())
    (runs / f"{prior_day}.json").write_text(json.dumps({
        "as_of": prior_day,
        "source": {"manifest_sha256": "fake_sha"},
        "strategies": {"mode2": {"candidates": []}, "early_inception": {"candidates": []}},
    }))

    recovered = forward.backfill_missing(finding, manifest_path, runs, lookback=5)
    assert recovered == [missing_day]
    assert (runs / f"{missing_day}.json").exists()
    sealed = json.loads((runs / f"{missing_day}.json").read_text(encoding="utf-8"))
    assert sealed["as_of"] == missing_day
    assert sealed["backfill"]["recovered_from_as_of"] == str(days[-1].date())


@pytest.fixture
def panel_record():
    basic = {"code": "000001", "name": "돌파종목", "close": 10000,
             "prior_h20": 9900, "breakout_ext_pct": 1.01, "stop_price_5pct": 9500, "sma10": 9750,
             "inception_score": .7, "contraction_ratio": .55, "range_width_ratio": .18,
             "vol_ratio": 1.5, "vol_spike_1d": 2.0, "cmf20": .2}
    contraction = {"code": "000003", "name": "수축종목", "close": 410000,
                   "prior_h20": 419000, "breakout_ext_pct": -2.15, "stop_price_5pct": 389500, "sma10": 404950,
                   "contraction_score": .48, "contraction_ratio": .26, "range_width_ratio": .062,
                   "vol_ratio": 1.49, "vol_spike_1d": 2.06, "cmf20": .01}
    return {"as_of": "2026-10-08", "fetched_at": "2026-10-08T18:00:00+09:00",
            "market_breadth_pct": 55.0, "strategies": {
                "early_inception": {"score_field": "inception_score", "candidates": [
                    basic, {**basic, "code": "000002", "name": "기본종목"}]},
                "early_contraction": {"score_field": "contraction_score", "candidates": [contraction]}}}


def test_panel_renders_final_early_inception_and_retires_3d(panel_record):
    before = json.dumps(panel_record, ensure_ascii=False)
    panel = forward.render_panel(panel_record, {("early_inception", "000001"): 3})
    rows = [line for line in panel.splitlines() if line.startswith("| 1 |") or line.startswith("| 2 |")]
    assert "3거래일째" in rows[0]
    assert "**9,900원** / 9,800원" in rows[0]
    assert "9,900원 (+1.0%)" in rows[0]
    assert "-5% 9,500원 · SMA10 9,750원" in rows[0]
    assert "### 🌐 시장 상황" in panel
    assert "### 🎯 오늘의 대응 지침 (규칙 기반 요약)" in panel
    assert "### 상승 초입 · 20일 돌파 확정" in panel
    assert "### 🧭 최종 상승 초입 관찰 안내" not in panel
    assert "### 상승 초입 · 20일 수축 돌파임박" not in panel
    assert "### 상승초입 3일 이내" not in panel
    assert "🎯 3일 목록 포함" not in panel
    assert all(line.count("|") == 9 for line in rows)
    assert json.dumps(panel_record, ensure_ascii=False) == before


def test_panel_empty_candidates_and_market_gate(panel_record):
    panel_record["market_breadth_pct"] = 30
    for block in panel_record["strategies"].values():
        block["candidates"] = []
    panel = forward.render_panel(panel_record, {})
    assert "🔴 후보 선별 중단" in panel
    assert panel.count("| - | 조건 충족 없음 | - | - | - | - | - | - |") == 1
    assert "### 🧭 최종 상승 초입 관찰 안내" not in panel
    assert "### 상승초입 3일 이내" not in panel


def test_panel_legacy_mode2_and_retired_3d_records_render_cleanly(panel_record):
    strategies = panel_record["strategies"]
    strategies.pop("early_contraction")
    strategies["early_inception_3d"] = {"score_field": "inception_3d_score", "candidates": [{
        "code": "000099", "name": "폐기된3일종목", "close": 10000, "inception_3d_score": .9}]}
    panel_3d = forward.render_panel(panel_record, {})
    assert "### 상승초입 3일 이내" not in panel_3d
    assert "폐기된3일종목" not in panel_3d
    assert "### 상승 초입 · 20일 돌파 확정" in panel_3d

    strategies.pop("early_inception_3d")
    strategies["mode2"] = {"score_field": "composite_score", "candidates": [{
        "code": "000001", "name": "과거종목", "close": 10000,
        "composite_score": .8, "mom60_5": .2, "risk_adj_mom": .7, "cmf20": .1}]}
    panel = forward.render_panel(panel_record, {})
    assert "### 모드 2 · 과거 봉인 기록" in panel
    assert "60일 모멘텀 +20.0%" in panel
    assert "### 상승초입 3일 이내" not in panel


def test_main_reused_record_refreshes_panel_without_rewriting_seal(tmp_path, monkeypatch, panel_record, capsys):
    runs = tmp_path / "runs"
    runs.mkdir()
    seal = runs / "2026-10-08.json"
    seal.write_text(json.dumps(panel_record), encoding="utf-8")
    sealed_bytes = seal.read_bytes()
    readme = tmp_path / "README.md"
    prefix = "header\n<!-- DUAL_FORWARD:START -->"
    suffix = "<!-- DUAL_FORWARD:END -->\n<!-- QUANT_DASHBOARD:START -->collector content"
    readme.write_text(prefix + "\nold\n" + suffix, encoding="utf-8")
    def changed_capture(*args):
        raise ValueError("SIGNAL_DATE_ALREADY_SEALED_WITH_DIFFERENT_INPUT")
    monkeypatch.setattr(forward, "capture", changed_capture)
    monkeypatch.setattr(forward, "inspect", lambda *args: {"as_of": "2026-10-08", "universe": {}})
    monkeypatch.setattr(forward, "backfill_missing", lambda *args: [])
    monkeypatch.setattr(forward, "resolve", lambda *args: {"resolved": [], "pending_count": 3})
    monkeypatch.setattr(forward.sys, "argv", ["forward", "--manifest", str(tmp_path / "manifest"),
                                           "--runs", str(runs), "--readme", str(readme)])
    assert forward.main() == 0
    assert json.loads(capsys.readouterr().out)["status"] == "REUSED"
    panel = readme.read_text(encoding="utf-8")
    assert panel.startswith(prefix) and panel.endswith(suffix)
    assert "### ② 일반주 — 20일 돌파" in panel and "돌파종목 (`000001`)" in panel
    assert seal.read_bytes() == sealed_bytes
    assert (runs.parent / "latest.md").read_text(encoding="utf-8") in panel


def test_to_frame_strips_unclosed_same_day_bar_before_16_kst():
    from scripts.fetch_daily_history import to_frame
    ts_prev = int(datetime(2026, 10, 15, 0, 0, tzinfo=ZoneInfo("Asia/Seoul")).timestamp())
    ts_curr = int(datetime(2026, 10, 16, 0, 0, tzinfo=ZoneInfo("Asia/Seoul")).timestamp())
    item = {
        "timestamp": [ts_prev, ts_curr],
        "indicators": {
            "quote": [{
                "open": [10000.0, 10100.0],
                "high": [10200.0, 10100.0],
                "low": [9900.0, 10100.0],
                "close": [10050.0, 10100.0],
                "volume": [100000, 0],
            }],
            "adjclose": [{"adjclose": [10050.0, 10100.0]}],
        },
    }
    fetched_early = datetime(2026, 10, 16, 3, 20, tzinfo=ZoneInfo("Asia/Seoul"))
    df_early = to_frame(item, fetched_at=fetched_early)
    assert len(df_early) == 1
    assert str(df_early.index[-1].date()) == "2026-10-15"

    fetched_after_close = datetime(2026, 10, 16, 18, 0, tzinfo=ZoneInfo("Asia/Seoul"))
    df_after = to_frame(item, fetched_at=fetched_after_close)
    assert len(df_after) == 2
    assert str(df_after.index[-1].date()) == "2026-10-16"


def test_inspect_allows_short_history_ipos_in_primary_codes(source):
    data, manifest_path, now, _ = source
    short_days = pd.bdate_range("2026-08-01", periods=30)
    short_close = np.full(len(short_days), 5000.0)
    short_df = pd.DataFrame({
        "Date": short_days, "Open": short_close, "High": short_close * 1.01,
        "Low": short_close * 0.99, "Close": short_close, "Volume": np.full(len(short_days), 50000.0)
    })
    short_path = data / "000002.csv"
    short_df.to_csv(short_path, index=False)

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["succeeded"] = 2
    manifest["primary_codes"] = ["000001", "000002"]
    manifest["files"].append({
        "code": "000002", "symbol": "000002.KQ",
        "last": str(short_days[-1].date()),
        "sha256": hashlib.sha256(short_path.read_bytes()).hexdigest(),
    })
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    # Even though 000002 has <125 rows (50% of primary_codes), 000001 (100% of eligible_primary) is fresh.
    finding = inspect(data, manifest_path, now=now)
    assert finding["fresh_codes"] == ["000001"]


def test_non_destructive_correction_overlay_is_used_without_modifying_seal(source):
    data, manifest_path, now, runs = source
    first = capture(data, manifest_path, runs, now=now)
    as_of = first["record"]["as_of"]
    seal_path = runs / f"{as_of}.json"
    orig_bytes = seal_path.read_bytes()

    corr_dir = runs / "corrections"
    corr_dir.mkdir(parents=True, exist_ok=True)
    corrected = json.loads(orig_bytes.decode("utf-8"))
    corrected["market_breadth_pct"] = 65.97
    corrected["strategies"]["early_inception"]["candidates"] = [
        {"code": "000001", "name": "보정종목", "market": "KOSPI", "close": 10000.0}
    ]
    (corr_dir / f"{as_of}.json").write_text(json.dumps(corrected), encoding="utf-8")

    eff = forward.load_effective_record(runs, as_of)
    assert eff["market_breadth_pct"] == 65.97
    assert len(eff["strategies"]["early_inception"]["candidates"]) == 1
    assert seal_path.read_bytes() == orig_bytes

    finding = inspect(data, manifest_path, now=now)
    res = resolve(runs, finding["universe"], finding["as_of"])
    assert res["pending_count"] == 1

    today_univ = pd.DataFrame([{"code": "999999", "market": "KOSPI"}])
    _, carried = include_unresolved(today_univ, runs)
    assert carried == ["000001"]


def test_regime_context_detects_weakening_and_ignores_future_records(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    sessions = [
        ("2026-10-01", 89.2),
        ("2026-10-02", 88.7),
        ("2026-10-06", 87.9),
        ("2026-10-07", 85.9),
        ("2026-10-08", 80.9),
        ("2026-10-12", 95.0),  # Future relative to 10-07 / 10-08
    ]
    for day, b in sessions:
        (runs / f"{day}.json").write_text(
            json.dumps({"as_of": day, "market_breadth_pct": b}), encoding="utf-8"
        )

    # On 2026-10-07: 3 consecutive drops (89.2 -> 88.7 -> 87.9 -> 85.9) triggers WEAKENING
    ctx_07 = forward.compute_regime_context({"as_of": "2026-10-07", "market_breadth_pct": 85.9}, runs)
    assert ctx_07 is not None
    assert ctx_07["status"] == "WEAKENING"
    assert "🟡 레짐 둔화 주의" in ctx_07["badge"]
    assert ctx_07["consecutive_drops"] == 3
    assert [item["date"] for item in ctx_07["history"]] == [
        "2026-10-01", "2026-10-02", "2026-10-06", "2026-10-07"
    ]

    # On 2026-10-08: drawdown from peak is -8.3%p, ignores 2026-10-12
    ctx_08 = forward.compute_regime_context({"as_of": "2026-10-08", "market_breadth_pct": 80.9}, runs)
    assert ctx_08["status"] == "WEAKENING"
    assert ctx_08["drawdown_from_peak_pct"] == pytest.approx(-8.3)
    assert all(item["date"] <= "2026-10-08" for item in ctx_08["history"])

    # Stable/rising regime
    (runs / "2026-10-07.json").write_text(json.dumps({"as_of": "2026-10-07", "market_breadth_pct": 88.5}))
    (runs / "2026-10-08.json").write_text(json.dumps({"as_of": "2026-10-08", "market_breadth_pct": 89.5}))
    ctx_stable = forward.compute_regime_context({"as_of": "2026-10-08", "market_breadth_pct": 89.5}, runs)
    assert ctx_stable["status"] == "STABLE"
    assert "🟢 레짐 안정/확장" in ctx_stable["badge"]


def test_gate_funnel_monotonicity_and_prefix_invariance():
    from research.early_inception_engine import (
        compute_early_contraction_rankings,
        compute_early_inception_rankings,
    )
    days = pd.bdate_range("2026-03-01", periods=140)
    eval_date = days[-5]

    # Stock 1: passes all basic breakout gates on eval_date, then crashes in future bars
    c1 = np.full(len(days), 10000.0)
    h1 = np.full(len(days), 10200.0)
    l1 = np.full(len(days), 9900.0)
    v1 = np.full(len(days), 100000.0)
    idx = list(days).index(eval_date)
    # Tighten 20-day range relative to 60-day range
    h1[idx - 55 : idx - 25] = 11000.0
    l1[idx - 55 : idx - 25] = 9000.0
    c1[idx - 20 : idx] = 10050.0
    h1[idx - 20 : idx] = 10100.0
    l1[idx - 20 : idx] = 9950.0
    c1[idx] = 10150.0
    h1[idx] = 10160.0
    l1[idx] = 10000.0
    v1[idx] = 250000.0
    # Future crash after eval_date (must be ignored by prefix slice)
    c1[idx + 1 :] = 5000.0

    # Stock 2: tight contraction within -3% of 20d high (10100) with volume ignition and Close >= SMA20
    c2 = c1.copy()
    h2 = h1.copy()
    l2 = l1.copy()
    v2 = v1.copy()
    c2[idx] = 10080.0
    h2[idx] = 10090.0
    l2[idx] = 9950.0

    # Stock 3: below SMA20/SMA60 (downtrend)
    c3 = np.linspace(15000.0, 8000.0, len(days))
    h3 = c3 * 1.01
    l3 = c3 * 0.99
    v3 = np.full(len(days), 100000.0)

    def make_df(c, h, l, v):
        return pd.DataFrame(
            {"Open": c * 0.995, "High": h, "Low": l, "Close": c, "Volume": v},
            index=days,
        )

    full_univ = {
        "000001": make_df(c1, h1, l1, v1),
        "000002": make_df(c2, h2, l2, v2),
        "000003": make_df(c3, h3, l3, v3),
    }
    prefix_univ = {k: df.loc[:eval_date].copy() for k, df in full_univ.items()}

    f_full = forward.compute_gate_funnel(full_univ, eval_date)
    f_prefix = forward.compute_gate_funnel(prefix_univ, eval_date)
    assert f_full == f_prefix
    assert f_full["eligible"] == 3
    assert (
        f_full["eligible"]
        >= f_full["trend_liquidity"]
        >= f_full["not_overextended"]
        >= f_full["contraction"]
        >= f_full["breakout_20d"]
        >= f_full["final_basic"]
        >= 1
    )
    assert f_full["final_basic"] == len(compute_early_inception_rankings(prefix_univ, eval_date))
    assert f_full["final_contraction"] == len(compute_early_contraction_rankings(prefix_univ, eval_date))
    assert f_full["final_contraction"] == 1

    f_halted = forward.compute_gate_funnel(prefix_univ, eval_date, market_breadth_pct=30.0)
    assert f_halted["breakout_20d"] == f_prefix["breakout_20d"]
    assert f_halted["final_basic"] == 0 and f_halted["final_contraction"] == 0


def test_render_panel_includes_regime_and_gate_funnel_and_survives_heartbeat(panel_record, tmp_path):
    from scripts.refresh_forward_status import refresh
    regime_ctx = {
        "status": "WEAKENING",
        "badge": "🟡 레짐 둔화 주의",
        "history": [
            {"date": "2026-10-06", "breadth_pct": 87.9},
            {"date": "2026-10-07", "breadth_pct": 85.9},
            {"date": "2026-10-08", "breadth_pct": 55.0},
        ],
        "delta_pct": -32.9,
        "drawdown_from_peak_pct": -32.9,
        "consecutive_drops": 2,
    }
    funnel = {
        "eligible": 144,
        "trend_liquidity": 53,
        "not_overextended": 7,
        "contraction": 4,
        "breakout_20d": 0,
        "final_basic": 0,
        "final_contraction": 1,
    }
    panel = forward.render_panel(panel_record, {}, regime_context=regime_ctx, gate_funnel=funnel)
    assert "🟡 레짐 둔화 주의 · **최근 3거래일 추이:** 87.9% (`10-06`) → 85.9% (`10-07`) → 55.0% (`10-08`)" in panel
    assert "**게이트별 생존 (`144`종목 평가):** 추세·대금 `53` → 비과열 `7` → 20일 수축 `4` → **최종 통과: 돌파 확정 `0`건 (고점돌파 `0`)**" in panel

    readme = tmp_path / "README.md"
    latest = tmp_path / "latest.md"
    readme.write_text(f"<!-- DUAL_FORWARD:START -->\n{panel}\n<!-- DUAL_FORWARD:END -->\n", encoding="utf-8")
    refresh(readme, latest, "CAPTURED", now=datetime(2026, 10, 8, 20, 10, tzinfo=ZoneInfo("Asia/Seoul")))
    refreshed = readme.read_text(encoding="utf-8")
    assert "🟡 레짐 둔화 주의" in refreshed
    assert "게이트별 생존 (`144`종목 평가)" in refreshed





def test_compute_action_directive_covers_all_operational_states_and_nan_safety(panel_record):
    # 1. Invalid / NaN breadth never defaults to buy-ready
    bad_rec = {"as_of": "2026-10-29", "market_breadth_pct": float("nan"), "strategies": panel_record["strategies"]}
    d_nan = forward.compute_action_directive(bad_rec, {"status": "STABLE"})
    assert d_nan["code"] == "DATA_INVALID"
    assert "판단 보류" in d_nan["headline"]

    # 2. Below 40% breadth -> HALTED_CASH even if regime_context omitted or stale
    halted_rec = {
        "as_of": "2026-10-26",
        "fetched_at": "2026-10-26T18:00:00+09:00",
        "market_breadth_pct": 39.6,
        "strategies": {
            "early_inception": {"score_field": "inception_score", "candidates": []},
            "early_contraction": {"score_field": "contraction_score", "candidates": []},
        },
    }
    d_halt = forward.compute_action_directive(halted_rec, {"status": "STABLE"})
    assert d_halt["code"] == "HALTED_CASH"
    assert "신규 매수 중단" in d_halt["headline"] and "기존 보유는 최초 신호의 청산 기준 적용" in d_halt["headline"]
    assert "현금화" in d_halt["headline"]

    # 3. Breadth >= 40% + WEAKENING + 0 candidates (e.g. 2026-10-29 45.4%) -> WEAKENING_NO_SIGNAL_CASH
    weak_empty = {**halted_rec, "as_of": "2026-10-29", "market_breadth_pct": 45.4}
    d_weak0 = forward.compute_action_directive(weak_empty, {"status": "WEAKENING"})
    assert d_weak0["code"] == "WEAKENING_NO_SIGNAL_CASH"
    assert "관망 · 현금 유지" in d_weak0["headline"]

    # 4. Breadth >= 40% + WEAKENING + candidates present -> WEAKENING_DEFENSIVE
    d_weak_cand = forward.compute_action_directive(panel_record, {"status": "WEAKENING"})
    assert d_weak_cand["code"] == "WEAKENING_DEFENSIVE"
    assert "방어 우선" in d_weak_cand["headline"]

    # 5. Breadth >= 40% + STABLE + 0 candidates -> STABLE_WAIT_CASH
    d_stable0 = forward.compute_action_directive(weak_empty, {"status": "STABLE"})
    assert d_stable0["code"] == "STABLE_WAIT_CASH"
    assert "현금 대기" in d_stable0["headline"]

    # 6. Breadth >= 40% + STABLE + only contraction watch candidates -> STABLE_WATCH_PIVOT
    watch_only = {
        **weak_empty,
        "market_breadth_pct": 62.0,
        "strategies": {
            "early_inception": {"score_field": "inception_score", "candidates": []},
            "early_contraction": {
                "score_field": "contraction_score",
                "candidates": panel_record["strategies"]["early_contraction"]["candidates"],
            },
        },
    }
    d_watch = forward.compute_action_directive(watch_only, {"status": "STABLE"})
    assert d_watch["code"] == "STABLE_WATCH_PIVOT"
    assert "고점 돌파 확인 후 매수" in d_watch["headline"]

    # 7. Breadth >= 40% + STABLE + breakout candidates -> STABLE_BUY_READY & renders cleanly in panel
    before = json.dumps(panel_record, ensure_ascii=False)
    d_buy = forward.compute_action_directive(panel_record, {"status": "STABLE"})
    assert d_buy["code"] == "STABLE_BUY_READY"
    assert "이제 분할 매수 가능" in d_buy["headline"]
    rendered = forward.render_panel(panel_record, {}, regime_context={"status": "STABLE"})
    assert "### 🎯 오늘의 대응 지침 (규칙 기반 요약)" in rendered
    assert rendered.index("### 🌐 시장 상황") < rendered.index("### 🎯 오늘의 대응 지침 (규칙 기반 요약)") < rendered.index("### 상승 초입 · 20일 돌파 확정")
    assert json.dumps(panel_record, ensure_ascii=False) == before


def test_blocked_observations_never_pollute_outcomes_or_buy_fields(source, monkeypatch):
    data, manifest_path, now, runs = source
    finding = inspect(data, manifest_path, now=now)
    finding["name_by_code"] = {"000001": "차단통과종목"}
    day = pd.Timestamp(finding["as_of"])

    monkeypatch.setattr(forward, "calculate_market_breadth", lambda universe: pd.Series({day: 25.0}))
    monkeypatch.setattr(
        forward,
        "compute_early_inception_rankings",
        lambda universe, as_of: pd.DataFrame([{
            "code": "000001", "close": 10000.0, "prior_h20": 9900.0,
            "pullback_buy_1": 9950.0, "pullback_buy_2": 9800.0, "stop_price_5pct": 9500.0,
            "contraction_ratio": 0.55, "inception_score": 0.85, "cmf20": 0.15,
        }]),
    )
    monkeypatch.setattr(forward, "compute_early_contraction_rankings", lambda universe, as_of: pd.DataFrame())

    record = build_record(finding, manifest_path)
    # Official strategy candidates MUST stay empty so outcomes.json never counts blocked days
    assert record["strategies"]["early_inception"]["candidates"] == []
    assert record["strategies"]["early_contraction"]["candidates"] == []

    blocked = record["blocked_observations"]
    assert blocked["reason"] == "BREADTH_BELOW_40"
    assert len(blocked["early_inception"]) == 1
    item = blocked["early_inception"][0]
    assert item["code"] == "000001" and item["name"] == "차단통과종목"
    assert "pullback_buy_1" not in item
    assert "pullback_buy_2" not in item
    assert "stop_price_5pct" not in item

    # Even with 25 future sessions appended, resolve() produces 0 trades from blocked_observations
    runs.mkdir()
    (runs / f'{record["as_of"]}.json').write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    ext_days = pd.bdate_range(day + pd.Timedelta(days=1), periods=25)
    ext_df = pd.DataFrame(
        {"Open": 11000.0, "High": 11500.0, "Low": 10800.0, "Close": 11200.0, "Volume": 150000.0},
        index=ext_days,
    )
    full_univ = {"000001": pd.concat([finding["universe"]["000001"], ext_df])}
    out = resolve(runs, full_univ, str(ext_days[-1].date()))
    assert out["pending_count"] == 0
    assert out["resolved"] == []


def test_regime_observations_distinguish_pre_halt_tracking_blocked_first_and_falling_rs(tmp_path):
    from scripts.refresh_forward_status import refresh

    runs = tmp_path / "runs"
    runs.mkdir()
    days = pd.bdate_range("2026-04-01", periods=140)
    as_of_idx = -4
    as_of_ts = days[as_of_idx]
    as_of_str = str(as_of_ts.date())
    pre_halt_ts = days[as_of_idx - 5]
    pre_halt_str = str(pre_halt_ts.date())

    # 1. Pre-halt captured stock (035900 JYP-like): captured before halt at 40,050, now +15.1% (46,100)
    c_jyp = np.full(len(days), 40050.0)
    c_jyp[as_of_idx - 4 : as_of_idx + 1] = [40500.0, 42000.0, 43500.0, 45000.0, 46100.0]
    # Inject extreme future crash after as_of_ts to verify strict prefix invariance
    c_jyp[as_of_idx + 1 :] = 10000.0

    # 2. Blocked-regime stock with positive relative strength ONLY because market dropped -12% while stock dropped -4%
    c_rel = np.full(len(days), 20000.0)
    c_rel[as_of_idx] = 19200.0  # -4.0% over 20d (falling in absolute terms!)
    c_rel[as_of_idx + 1 :] = 99999.0

    # 3-5. Market median stocks dropping -12.0% over 20d
    c_mkt = np.full(len(days), 10000.0)
    c_mkt[as_of_idx] = 8800.0  # -12.0% over 20d

    def make_frame(c_arr):
        return pd.DataFrame(
            {"Open": c_arr, "High": c_arr * 1.02, "Low": c_arr * 0.98, "Close": c_arr, "Volume": 200000.0},
            index=days,
        )

    full_univ = {
        "035900": make_frame(c_jyp),
        "000002": make_frame(c_rel),
        "000003": make_frame(c_mkt),
        "000004": make_frame(c_mkt),
        "000005": make_frame(c_mkt),
    }
    prefix_univ = {k: df.loc[:as_of_ts].copy() for k, df in full_univ.items()}

    # Seal pre-halt record on pre_halt_str
    (runs / f"{pre_halt_str}.json").write_text(
        json.dumps({
            "as_of": pre_halt_str,
            "market_breadth_pct": 50.7,
            "strategies": {
                "early_inception": {"score_field": "inception_score", "candidates": []},
                "early_contraction": {
                    "score_field": "contraction_score",
                    "candidates": [{"code": "035900", "name": "JYP Ent.", "close": 40050.0}],
                },
            },
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    cur_record = {
        "as_of": as_of_str,
        "fetched_at": f"{as_of_str}T18:00:00+09:00",
        "market_breadth_pct": 20.3,
        "strategies": {
            "early_inception": {"score_field": "inception_score", "candidates": []},
            "early_contraction": {"score_field": "contraction_score", "candidates": []},
        },
        "blocked_observations": {
            "reason": "BREADTH_BELOW_40",
            "early_inception": [],
            "early_contraction": [{"code": "000002", "name": "상대방어종목", "close": 19200.0, "contraction_ratio": 0.58}],
        },
    }

    obs_full = forward.compute_regime_observations(cur_record, run_dir=runs, full_universe=full_univ, eval_universe=full_univ)
    obs_prefix = forward.compute_regime_observations(cur_record, run_dir=runs, full_universe=prefix_univ, eval_universe=prefix_univ)
    assert obs_full == obs_prefix
    assert obs_full["is_blocked"] is True
    assert len(obs_full["pre_halt_rows"]) == 1
    assert len(obs_full["blocked_rows"]) == 1

    r_track = obs_full["pre_halt_rows"][0]
    assert "차단 전 포착 추적" in r_track["category"]
    assert r_track["code"] == "035900"
    assert "+15.1%" in r_track["current_path_str"]
    assert "상대강도 우위(" in r_track["status_str"]

    r_blocked = obs_full["blocked_rows"][0]
    assert r_blocked["category"] == "차단 중 첫 포착"
    assert r_blocked["code"] == "000002"
    # Market dropped -12%, stock dropped -4% -> MUST say 상대강도 우위·절대하락, NEVER 독자 상승
    assert "상대강도 우위·절대하락" in r_blocked["status_str"]
    assert "레짐 때문에 제외" in r_blocked["status_str"]

    panel = forward.render_panel(cur_record, {}, regime_observations=obs_full)
    obs_section = panel.split("#### 🔍 약세장 관찰 기록", 1)[1]
    assert "JYP Ent." in obs_section and "상대방어종목" in obs_section
    assert "소액" not in obs_section
    assert "익일 눌림 매수가" not in obs_section
    assert "수량" not in obs_section or "매수가·수량·손절선을 제시하지 않는" in obs_section

    # Ensure refresh_forward_status heartbeat works without EXPECTED_TWO_FORWARD_TIMESTAMPS error
    readme = tmp_path / "README.md"
    latest = tmp_path / "latest.md"
    readme.write_text(f"<!-- DUAL_FORWARD:START -->\n{panel}\n<!-- DUAL_FORWARD:END -->\n", encoding="utf-8")
    refresh(readme, latest, "CAPTURED", now=datetime(2026, 11, 6, 20, 0, tzinfo=ZoneInfo("Asia/Seoul")))
    assert "#### 🔍 약세장 관찰 기록" in readme.read_text(encoding="utf-8")


def test_partial_universe_kosdaq_timeout_raises_instead_of_returning_kospi_only(monkeypatch):
    import scripts.run_vcp_scanner as vcp

    kospi_stocks = [
        {
            "itemCode": f"{i:05d}0",
            "stockName": f"코스피{i}",
            "stockEndType": "stock",
            "marketValue": "5,000",  # 500B KRW
            "closePrice": "10,000",
            "accumulatedTradingValue": str(100000 - i),
        }
        for i in range(1, 160)
    ]

    def fake_get_json(url, params=None, **kwargs):
        if "KOSDAQ" in url:
            raise RuntimeError("timeout on KOSDAQ")
        if params["page"] == 1:
            return {"totalCount": 160, "stocks": kospi_stocks[:100]}
        return {
            "totalCount": 160,
            "stocks": kospi_stocks[100:]
            + [{
                "itemCode": "999990",
                "stockName": "소형주",
                "stockEndType": "stock",
                "marketValue": "500",  # 50B < 100B MCAP_MIN
                "closePrice": "5,000",
                "accumulatedTradingValue": "10",
            }],
        }

    monkeypatch.setattr(vcp, "get_json", fake_get_json)
    with pytest.raises(RuntimeError, match="PARTIAL_UNIVERSE_FETCH:KOSDAQ"):
        vcp.get_universe_with_meta()


def test_fallback_manifest_is_rejected_and_main_returns_skipped(source, capsys, monkeypatch):
    data, manifest_path, now, runs = source
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["universe_fallback"] = {"reason": "PARTIAL_UNIVERSE_FETCH:KOSDAQ", "used": "universe_old.csv"}
    manifest["universe_status"] = "FALLBACK_STALE_SNAPSHOT"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="UNIVERSE_FALLBACK_OR_PARTIAL"):
        inspect(data, manifest_path, now=now)

    monkeypatch.setattr(
        forward.sys,
        "argv",
        ["forward", "--data", str(data), "--manifest", str(manifest_path), "--runs", str(runs)],
    )
    assert forward.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"status": "SKIPPED", "reason": "UNIVERSE_FALLBACK_OR_PARTIAL"}


def test_rollover_blocked_record_renders_halted_lamp_badge_and_preserves_technical_funnel(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    for day, b in [("2026-12-03", 63.4), ("2026-12-04", 55.2)]:
        (runs / f"{day}.json").write_text(
            json.dumps({"as_of": day, "market_breadth_pct": b}), encoding="utf-8"
        )
    rec = {
        "as_of": "2026-12-04",
        "fetched_at": "2026-12-05T01:21:00+09:00",
        "market_breadth_pct": 55.2,
        "strategies": {
            "early_inception": {"score_field": "inception_score", "candidates": []},
            "early_contraction": {"score_field": "contraction_score", "candidates": []},
        },
        "regime_evaluation": {
            "blocked": True,
            "reason": "REGIME_ROLLOVER",
            "breadth_pct": 55.2,
            "rollover_triggered": True,
        },
        "blocked_observations": {"reason": "REGIME_ROLLOVER", "early_inception": [], "early_contraction": []},
    }
    ctx = forward.compute_regime_context(rec, runs)
    assert ctx["status"] == "HALTED"
    assert "롤오버" in ctx["badge"]
    directive = forward.compute_action_directive(rec, ctx)
    assert directive["code"] == "HALTED_CASH"
    assert "롤오버" in directive["new_buy"]

    funnel = {
        "eligible": 145,
        "trend_liquidity": 23,
        "not_overextended": 2,
        "contraction": 1,
        "breakout_20d": 1,
        "technical_basic": 1,
        "technical_contraction": 0,
        "final_basic": 0,
        "final_contraction": 0,
        "regime_blocked": True,
    }
    panel = forward.render_panel(rec, {}, regime_context=ctx, gate_funnel=funnel)
    assert "🔴 후보 선별 중단 (레짐 롤오버)" in panel
    assert "🟢 관찰 가능" not in panel
    assert "기술통과 `1`건(레짐차단 제외)" in panel


def test_resolve_preserves_completed_outcomes_when_symbol_leaves_universe(source):
    data, manifest_path, now, runs = source
    finding = inspect(data, manifest_path, now=now)
    frame = finding["universe"]["000001"]
    signal_day = frame.index[-21]
    runs.mkdir()
    record = {
        "schema_version": 2,
        "as_of": str(signal_day.date()),
        "run_id": "test-preserve",
        "strategies": {
            "early_inception": {"candidates": [{"code": "000001", "market": "KOSPI"}]},
            "early_contraction": {"candidates": []},
        },
    }
    (runs / f"{signal_day.date()}.json").write_text(json.dumps(record), encoding="utf-8")

    # Day 1: 000001 is present and resolves cleanly
    first_out = resolve(runs, finding["universe"], finding["as_of"])
    assert len(first_out["resolved"]) == 1
    assert first_out["pending_count"] == 0
    assert first_out["resolved"][0]["rule_version"] == "early_inception_next_open_v2"
    (runs.parent / "outcomes.json").write_text(json.dumps(first_out), encoding="utf-8")

    # Day 2: 000001 rotated out of universe (missing from finding["universe"])
    second_out = resolve(runs, {}, finding["as_of"])
    assert len(second_out["resolved"]) == 1
    assert second_out["pending_count"] == 0
    assert second_out["resolved"][0]["code"] == "000001"
    assert second_out["resolved"][0]["status"] == "COMPLETED"


def test_reused_legacy_record_with_different_inputs_does_not_mix_new_funnel(
    tmp_path, monkeypatch, panel_record
):
    runs = tmp_path / "runs"
    runs.mkdir()
    legacy_rec = {
        **panel_record,
        "source": {"price_sha256": {"000001.csv": "old_hash"}},
    }
    (runs / "2026-10-08.json").write_text(json.dumps(legacy_rec), encoding="utf-8")
    readme = tmp_path / "README.md"
    readme.write_text("<!-- DUAL_FORWARD:START -->\nold\n<!-- DUAL_FORWARD:END -->\n", encoding="utf-8")

    def changed_capture(*args):
        raise ValueError("SIGNAL_DATE_ALREADY_SEALED_WITH_DIFFERENT_INPUT")

    monkeypatch.setattr(forward, "capture", changed_capture)
    monkeypatch.setattr(
        forward,
        "inspect",
        lambda *args: {
            "as_of": "2026-10-08",
            "universe": {},
            "fresh_codes": [],
            "hashes": {"000002.csv": "new_hash"},
        },
    )
    monkeypatch.setattr(forward, "backfill_missing", lambda *args: [])
    monkeypatch.setattr(forward, "resolve", lambda *args: {"resolved": [], "pending_count": 0})
    funnel_called = []
    monkeypatch.setattr(
        forward,
        "compute_gate_funnel",
        lambda *args, **kwargs: funnel_called.append(True) or {"eligible": 99, "trend_liquidity": 99, "not_overextended": 99, "contraction": 99, "breakout_20d": 99, "final_basic": 0},
    )
    monkeypatch.setattr(
        forward.sys,
        "argv",
        ["forward", "--manifest", str(tmp_path / "manifest"), "--runs", str(runs), "--readme", str(readme)],
    )
    assert forward.main() == 0
    assert funnel_called == []
    assert "게이트별 생존" not in readme.read_text(encoding="utf-8")


def test_v2_kodex200_sma120_regime_quarterly_universe_and_next_open_rendering(tmp_path):
    """T-190: v2 stock forward uses KODEX 200 >= SMA120 single regime, quarterly snapshot helper,
    and NEXT_OPEN + 1% risk budget rendering with prefix invariance."""
    import scripts.fetch_daily_history as fdh

    dates = pd.bdate_range("2026-01-02", periods=140)
    as_of = dates[-1].date().isoformat()
    # Bullish KODEX 200 (>= SMA120) vs Bearish KODEX 200 (< SMA120)
    bull_b = pd.DataFrame(
        {"Open": np.linspace(90, 120, 140), "High": np.linspace(91, 121, 140),
         "Low": np.linspace(89, 119, 140), "Close": np.linspace(90, 120, 140), "Volume": 1_000_000.0},
        index=dates,
    )
    bear_b = pd.DataFrame(
        {"Open": np.linspace(120, 80, 140), "High": np.linspace(121, 81, 140),
         "Low": np.linspace(119, 79, 140), "Close": np.linspace(120, 80, 140), "Volume": 1_000_000.0},
        index=dates,
    )
    # Prefix invariance check for compute_kodex200_regime (including gap_delta_pp)
    mid_day = dates[125].date().isoformat()
    reg_trunc = forward.compute_kodex200_regime(bull_b.iloc[:126], mid_day)
    bull_mut = bull_b.copy()
    bull_mut.iloc[126:, bull_mut.columns.get_indexer(["Open", "High", "Low", "Close"])] *= 0.2
    reg_mut = forward.compute_kodex200_regime(bull_mut, mid_day)
    assert reg_trunc == reg_mut and reg_trunc["bullish"] is True
    assert reg_trunc["gap_delta_pp"] is not None

    # Directional simple panel rendering: shows SMA120 gap delta, breadth delta, and contraction pulse
    simple_bear = forward.render_simple_panel(
        {
            "schema_version": 3,
            "as_of": as_of,
            "fetched_at": f"{as_of}T17:00:00+09:00",
            "market_breadth_pct": 35.9,
            "regime_evaluation": {
                "regime_mode": "KODEX200_SMA120",
                "blocked": True,
                "reason": "KODEX200_BELOW_SMA120",
                "kodex200": forward.compute_kodex200_regime(bear_b, as_of),
                "same_universe_recent_4d": [
                    {"date": "2026-07-14", "breadth_pct": 38.7},
                    {"date": as_of, "breadth_pct": 35.9},
                ],
            },
            "evaluation_meta": {"technical_pass_counts": {"early_inception": 1, "early_contraction": 4}},
            "blocked_observations": {
                "reason": "KODEX200_BELOW_SMA120",
                "early_inception": [{"code": "005930", "name": "삼성전자", "close": 70000.0}],
                "early_contraction": [],
            },
            "strategies": {
                "early_inception": {"score_field": "inception_score", "candidates": []},
                "early_contraction": {"score_field": "contraction_score", "candidates": []},
            },
        },
        {},
        live_us_regime=forward.compute_benchmark_sma120_regime(bear_b, as_of, code="360750", name="TIGER 미국S&P500"),
    )
    assert "### ① 시장 상태" in simple_bear
    assert "시장 폭 **35.9%** (`▼ -2.8%p`)" in simple_bear
    assert "확정 **0종목** · 기술적 돌파 충족 **1종목** · 돌파 직전 수축 **4종목**" in simple_bear
    assert "| 주목 종목 | 종가 | 상태 |" in simple_bear
    assert "삼성전자" in simple_bear
    assert "진입 후보가 아닙니다" in simple_bear
    assert "익일 시초가 · 참고수량" not in simple_bear

    reg_bull = forward.compute_kodex200_regime(bull_b, as_of)
    reg_bear = forward.compute_kodex200_regime(bear_b, as_of)
    assert reg_bull is not None and reg_bull["bullish"] is True
    assert reg_bear is not None and reg_bear["bullish"] is False

    # Case 1: KODEX 200 bullish overrides low breadth (35%) -> STABLE_BUY_READY with NEXT_OPEN table
    v2_bull_rec = {
        "schema_version": 3,
        "as_of": as_of,
        "fetched_at": f"{as_of}T17:00:00+09:00",
        "market_breadth_pct": 35.0,
        "regime_evaluation": {
            "regime_mode": "KODEX200_SMA120",
            "blocked": False,
            "reason": None,
            "kodex200": reg_bull,
            "breadth_pct": 35.0,
        },
        "evaluation_meta": {
            "universe_status": "QUARTERLY_LOCKED",
            "universe_quarter": "2026Q4",
            "universe_file": "universe_quarterly_2026Q4.csv",
            "execution_mode": "NEXT_OPEN_RISK1PCT",
        },
        "strategies": {
            "early_inception": {
                "score_field": "inception_score",
                "candidates": [
                    {
                        "code": "005930",
                        "name": "삼성전자",
                        "close": 70_000.0,
                        "prior_h20": 69_000.0,
                        "breakout_ext_pct": 1.45,
                        "sma10": 68_500.0,
                        "range_width_ratio": 0.10,
                        "contraction_ratio": 0.65,
                        "vol_ratio": 1.5,
                        "vol_spike_1d": 1.8,
                        "cmf20": 0.12,
                        "atr20": 1_500.0,
                        "ref_qty_30m_risk1pct": 100,
                        "emergency_stop_7pct": 65_100.0,
                    }
                ],
            },
            "early_contraction": {"score_field": "contraction_score", "candidates": []},
        },
    }
    d_bull = forward.compute_action_directive(v2_bull_rec)
    assert d_bull["code"] == "STABLE_BUY_READY"
    assert "NEXT_OPEN" in d_bull["new_buy"]
    panel_bull = forward.render_panel(v2_bull_rec, {("early_inception", "005930"): 1})
    assert "KODEX 200 ≥ SMA120" in panel_bull
    assert "QUARTERLY_LOCKED/2026Q4" in panel_bull
    assert "**익일 시초가** · `100주`" in panel_bull
    assert "-7% 65,100원" in panel_bull
    assert "익일 눌림 매수가" not in panel_bull

    # Case 2: KODEX 200 bearish blocks even when breadth is high (65%) -> HALTED_CASH
    v2_bear_rec = {
        **v2_bull_rec,
        "market_breadth_pct": 65.0,
        "regime_evaluation": {
            "regime_mode": "KODEX200_SMA120",
            "blocked": True,
            "reason": "KODEX200_BELOW_SMA120",
            "kodex200": reg_bear,
            "breadth_pct": 65.0,
        },
        "strategies": {
            "early_inception": {"score_field": "inception_score", "candidates": []},
            "early_contraction": {"score_field": "contraction_score", "candidates": []},
        },
    }
    d_bear = forward.compute_action_directive(v2_bear_rec)
    assert d_bear["code"] == "HALTED_CASH"
    assert "153130" in d_bear["cash_plan"]
    panel_bear = forward.render_panel(v2_bear_rec, {})
    assert "🔴 후보 선별 중단 (KODEX 200 < SMA120)" in panel_bear

    # Case 3: Quarterly snapshot validation helper
    q_csv = tmp_path / "universe_quarterly_2026Q4.csv"
    rows = [{"code": f"{i:05d}0", "name": f"S{i}", "market": "KOSPI" if i < 75 else "KOSDAQ"} for i in range(150)]
    pd.DataFrame(rows).to_csv(q_csv, index=False, encoding="utf-8-sig")
    ok_q, q_df = fdh.is_valid_quarterly_snapshot(q_csv)
    assert ok_q is True and q_df is not None and len(q_df) == 150
    # KOSPI-only snapshot must fail validation
    pd.DataFrame([{"code": f"{i:05d}0", "name": f"S{i}", "market": "KOSPI"} for i in range(150)]).to_csv(
        q_csv, index=False, encoding="utf-8-sig"
    )
    ok_kospi_only, _ = fdh.is_valid_quarterly_snapshot(q_csv)
    assert ok_kospi_only is False




