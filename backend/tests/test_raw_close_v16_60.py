"""실제 종가 필터(raw_close, 엔진 v16.60).

배경(2026-12-06): 소형주 가치·성장 멀티팩터 요청의 '주가 1,000원 이상'을 엔진이 표현하지 못했다.
parquet close는 분할·병합을 소급 조정한 수정주가라 과거 가격 수준이 아니다(삼성전자 2018-05-03
실제 2,650,000원 → 수정 53,000원). KIS 원주가를 별도 칸 raw_close에 싣는다.

고정하는 것: ① 백필(원주가 페이지 수집·빈 칸만 채움) ② 일일 갱신(하루=그 봉 close, 여러 날=KIS 원주가,
마지막 저장일 값은 덮지 않음) ③ 엔진 해결(칸 없으면 fail-closed) ④ 해석 레인 관통(방향 없는 지표).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pandas as pd
import polars as pl
import pytest

from engine.data_resolver import DataResolver
from engine.nl_parser import FundamentalFilter
from datetime import datetime
from zoneinfo import ZoneInfo

from scripts.backfill_raw_close import (collect_raw_closes, kis_raw_and_ratio, merge_raw_close,
                                        raw_closes_on_close_basis, seconds_to_resume)
from strategy_conversation.compiler.strategy_compiler import compile_partial
from strategy_conversation.interpreter.models import StrategyIntent
from strategy_conversation.registry.concept_ontology import natural_ranking_direction
from strategy_conversation.registry.indicator_registry import REGISTRY
from strategy_conversation.validation.pipeline import run_validation

ROOT = Path(__file__).resolve().parents[2]


# ── ① 백필 ─────────────────────────────────────────────────────────────────────

def _pages(calls):
    """최근부터 100행씩 거꾸로 주는 가짜 KIS — 두 번째 쪽은 100행 미만이라 끝."""
    first = [{"stck_bsop_date": f"2024{m:02d}{d:02d}", "stck_clpr": "1000"}
             for m in range(12, 7, -1) for d in range(28, 8, -1)][:100]
    second = [{"stck_bsop_date": "20240105", "stck_clpr": "2650000"},
              {"stck_bsop_date": "20240104", "stck_clpr": "0"}]          # 0원은 값 없음

    def fetch(sym, d0, d1):
        calls.append(d1)
        return first if len(calls) == 1 else second
    return fetch


def test_collect_pages_backwards_until_short_page_and_skips_zero():
    calls = []

    raw = collect_raw_closes("005930", "20240101", "20241231", _pages(calls))

    assert len(calls) == 2 and calls[1] < "20240809"     # 둘째 쪽은 첫 쪽 가장 옛날 날 전날까지
    assert raw["20240105"] == 2650000.0
    assert "20240104" not in raw


def test_merge_fills_only_empty_cells():
    df = pl.DataFrame({
        "date": pd.to_datetime(["2024-01-04", "2024-01-05", "2024-01-08"]),
        "close": [53000.0, 53000.0, 54000.0],
        "raw_close": [2650000.0, None, None],
    })

    out, filled = merge_raw_close(df, {"20240104": 1.0, "20240105": 2700000.0})

    assert out["raw_close"].to_list() == [2650000.0, 2700000.0, None]   # 있던 값은 그대로
    assert filled == 1
    assert out["close"].to_list() == df["close"].to_list()             # 수정주가는 건드리지 않는다


def test_value_is_close_times_kis_adjustment_ratio_not_kis_close():
    """2026-12-07 실측: KIS 종가가 KRX와 달랐다(12-04 KRX 190,900 / KIS 188,800) — 배수만 쓴다."""
    def fetch(sym, d0, d1, adjusted):
        return [{"stck_bsop_date": "20261204", "stck_clpr": "188800"},
                {"stck_bsop_date": "20180430", "stck_clpr": "53000" if adjusted else "2650000"}]

    kis = kis_raw_and_ratio("005930", "20180101", "20261204", fetch)
    raw, rejected = raw_closes_on_close_basis(["20180430", "20261204"], [53000.0, 190900.0], kis)

    assert raw == {"20180430": 2650000.0, "20261204": 190900.0}   # 분할 전=50배, 최근=KRX 종가 그대로
    assert rejected == 0


def test_value_far_from_kis_raw_is_left_empty():
    """parquet과 KIS의 수정 기준이 다른 날(예: parquet이 아직 분할 미반영) — 지어내지 않는다."""
    kis = {"20240105": (2650000.0, 50.0)}

    raw, rejected = raw_closes_on_close_basis(["20240105"], [2650000.0], kis)   # 이미 원주가 기준 close

    assert raw == {} and rejected == 1


def test_overwrite_recomputes_whole_column_and_clears_unresolved_days():
    df = pl.DataFrame({"date": pd.to_datetime(["2026-12-04", "2026-12-05"]),
                       "close": [190900.0, 191000.0], "raw_close": [188800.0, 189000.0]})

    out, changed = merge_raw_close(df, {"20261204": 190900.0}, overwrite=True)

    assert out["raw_close"].to_list() == [190900.0, None] and changed == 2   # 옛 KIS 종가를 남기지 않는다


def test_pauses_around_daily_sync_window():
    kst = ZoneInfo("Asia/Seoul")

    assert seconds_to_resume(datetime(2026, 12, 7, 20, 39, tzinfo=kst)) == 0
    assert seconds_to_resume(datetime(2026, 12, 7, 21, 30, tzinfo=kst)) == 2 * 3600
    assert seconds_to_resume(datetime(2026, 12, 7, 23, 30, tzinfo=kst)) == 0


def test_merge_adds_column_when_absent():
    df = pl.DataFrame({"date": pd.to_datetime(["2024-01-04"]), "close": [53000.0]})

    out, filled = merge_raw_close(df, {"20240104": 2650000.0})

    assert out["raw_close"].to_list() == [2650000.0] and filled == 1


# ── ② 일일 갱신 ────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def sync_data():
    for p in (str(ROOT), str(ROOT / "backend")):
        if p not in sys.path:
            sys.path.append(p)
    spec = importlib.util.spec_from_file_location("sync_data_raw_close", ROOT / "scripts" / "sync_data.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _new_rows(dates, closes):
    return pd.DataFrame({"date": pd.to_datetime(dates), "close": closes})


def test_single_new_day_uses_its_close_and_keeps_stored_last_day(sync_data):
    def never(*_a):
        raise AssertionError("하루치 갱신은 KIS를 부르지 않는다")

    out = sync_data._raw_closes_for_new_rows(
        "005930", _new_rows(["2026-12-04", "2026-12-07"], [50000.0, 51000.0]),
        pd.Timestamp("2026-12-04"), 2500000.0, fetch_kis=never)

    assert out == [2500000.0, 51000.0]


def test_several_new_days_use_close_times_kis_adjustment_ratio(sync_data):
    calls = []

    def fetch(sym, d0, d1, adjusted):
        calls.append((sym, d0, d1, adjusted))
        return [{"stck_bsop_date": "20261207", "stck_clpr": "50800"},       # KIS 종가는 KRX와 조금 다름
                {"stck_bsop_date": "20261205", "stck_clpr": "51000" if adjusted else "2550000"}]   # 그 사이 분할

    out = sync_data._raw_closes_for_new_rows(
        "005930", _new_rows(["2026-12-04", "2026-12-05", "2026-12-07"], [50000.0, 51000.0, 51000.0]),
        pd.Timestamp("2026-12-04"), None, fetch_kis=fetch)

    assert {c[:3] for c in calls} == {("005930", "20261205", "20261207")}
    assert out == [None, 2550000.0, 51000.0]


# ── ③ 엔진 해결 ────────────────────────────────────────────────────────────────

_ENTRY = {"conditions": [{"type": "fundamental", "id": "raw_close", "params": {}}]}


def test_resolver_reads_raw_close_column_as_is():
    df_pl = pl.DataFrame({"date": pd.bdate_range("2024-01-01", periods=2),
                          "close": [53000.0, 53000.0], "raw_close": [2650000.0, 2650000.0]})

    out, logs = DataResolver().resolve("005930", df_pl, _ENTRY, None)

    assert out["raw_close"].to_list() == [2650000.0, 2650000.0]
    assert not any("미해결" in log["message"] for log in logs)


def test_resolver_without_raw_close_never_falls_back_to_adjusted_close():
    df_pl = pl.DataFrame({"date": pd.bdate_range("2024-01-01", periods=2), "close": [53000.0, 53000.0]})

    out, logs = DataResolver().resolve("005930", df_pl, _ENTRY, None)

    assert "raw_close" not in out.columns
    assert any("미해결" in log["message"] for log in logs)


# ── ④ 해석 레인 관통 ───────────────────────────────────────────────────────────

def test_raw_close_is_a_directionless_price_level_metric():
    spec = REGISTRY.get("fundamental.raw_close")

    assert spec is not None and spec.engine_binding == ("fundamental_filter", "raw_close")
    assert natural_ranking_direction("fundamental.raw_close") is None


def test_price_floor_reaches_engine_filter():
    intent, report = run_validation(StrategyIntent(intent="CREATE_STRATEGY", strategy={
        "universe": {"markets": ["KOSPI", "KOSDAQ"]},
        "entry_conditions": [
            {"factor": "fundamental.raw_close", "operator": ">=", "value": 1000, "source_text": "주가 1,000원 이상"},
            {"factor": "fundamental.per", "operator": "<=", "value": 10, "source_text": "PER 10 이하"},
        ],
        "portfolio": {"selection_count": 20, "rebalance_frequency": "quarterly"},
    }))
    parsed = compile_partial(intent, report, "주가 1,000원 이상, PER 10 이하")[0]

    assert report.errors == []
    assert any(f.metric == "raw_close" and f.operator == ">=" and f.value == 1000
               for f in parsed.fundamental_filters)


def test_engine_schema_accepts_raw_close_filter():
    assert FundamentalFilter(metric="raw_close", operator=">=", value=1000).metric == "raw_close"


def test_kis_resync_carries_raw_close_without_forward_fill(tmp_path, monkeypatch):
    import scripts.resync_kis_adjusted as kis
    monkeypatch.setattr(kis, "_OHLCV_DIR", tmp_path)
    pl.DataFrame({
        "date": pd.to_datetime(["2024-01-04", "2024-01-05"]),
        "close": [53000.0, 53000.0], "raw_close": [2650000.0, None],
    }).write_parquet(tmp_path / "005930.parquet")
    new = pd.DataFrame({"date": pd.to_datetime(["2024-01-04", "2024-01-05", "2024-01-08"]),
                        "close": [53000.0, 53500.0, 54000.0]})

    out = kis._merge_fundamentals(new, "005930")

    assert out["raw_close"].iloc[0] == 2650000.0
    assert out["raw_close"].iloc[1:].isna().all()     # 빈 날에 옛 가격을 지어내지 않는다
