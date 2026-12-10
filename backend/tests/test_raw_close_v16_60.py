"""실제 종가 필터(raw_close, 엔진 v16.60).

배경(2026-12-06): 소형주 가치·성장 멀티팩터 요청의 '주가 1,000원 이상'을 엔진이 표현하지 못했다.
parquet close는 분할·병합을 소급 조정한 수정주가라 과거 가격 수준이 아니다(삼성전자 2018-05-03
실제 2,650,000원 → 수정 53,000원). KRX 실제 거래가를 별도 칸 raw_close에 싣는다.

고정하는 것: ① 백필(원주가 페이지 수집·빈 칸만 채움) ② 일일 갱신(하루=그 봉 close, 여러 날=KRX 실제 거래가·없으면 KIS 예비,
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

import scripts.backfill_raw_close as brc
from scripts.backfill_raw_close import (collect_raw_closes, kis_raw_and_ratio, krx_raw_closes,
                                        merge_raw_close, raw_closes_on_close_basis, seconds_to_resume)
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


def _parquet(tmp_path, dates, closes):
    path = tmp_path / "007860.parquet"
    pl.DataFrame({"date": pd.to_datetime(dates), "close": closes}).write_parquet(path)
    return path


def test_krx_actual_trade_price_is_used_as_is_regardless_of_parquet_close(tmp_path):
    """2026-12-10 표본 대조: 예비 규칙은 KIS 원주가가 옛 액면 변경을 놓친 날(007860 1997-02-05 KRX 42,400 /
    KIS 4,240) 10배 틀린 값을 넣었고, 최근 parquet close가 KRX와 다른 날(263920 2,635 / 2,530)을 그대로
    실었다. KRX 실제 거래가가 있으면 그것을 그대로 쓰고 KIS는 부르지 않는다."""
    path = _parquet(tmp_path, ["1997-02-05", "2026-12-08"], [2175.0, 2635.0])

    def never(*_a):
        raise AssertionError("KRX 값이 있으면 KIS를 부르지 않는다")

    changed, left, rejected, fallback = brc._backfill_one(
        path, never, fetch_krx=lambda s, a, b: {"19970205": 42400.0, "20261208": 2530.0, "20261209": 2600.0})

    assert pl.read_parquet(path)["raw_close"].to_list() == [42400.0, 2530.0]   # parquet에 없는 날은 안 넣음
    assert (changed, left, rejected, fallback) == (2, 0, 0, False)


def test_krx_without_response_falls_back_to_kis_closest_candidate(tmp_path):
    """ETF·ETN 등 pykrx 주식 조회 대상이 아닌 종목(2026-12-10 표본 471780·530092·266420)."""
    path = _parquet(tmp_path, ["2024-01-05"], [10000.0])

    def no_krx(*_a):
        raise KeyError("종가")      # pykrx는 실패를 출력하고 빈 표를 준다

    def kis(sym, d0, d1, adjusted):
        return [{"stck_bsop_date": "20240105", "stck_clpr": "10000"}]

    changed, _, _, fallback = brc._backfill_one(path, kis, fetch_krx=no_krx)

    assert fallback and changed == 1 and pl.read_parquet(path)["raw_close"].to_list() == [10000.0]


def test_day_major_collection_caches_each_year_and_resumes(tmp_path):
    """전 종목은 날짜 단위로 받는다 — 종목 단위 전 기간 조회는 종목당 약 9분(2026-12-10 실측)."""
    calls = []

    def day(d):
        calls.append(d)
        return {"005930": 2650000.0 if d < "2019" else 50000.0, "007860": 0.0}   # 0원은 값 없음

    first = brc.collect_krx_days(["20180430", "20180502", "20190102"], day, tmp_path)
    again = brc.collect_krx_days(["20180430", "20180502", "20190102"], lambda d: 1 / 0, tmp_path)

    assert calls == ["20180430", "20180502", "20190102"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["2018.parquet", "2019.parquet"]
    assert first.sort("date").rows() == again.sort("date").rows() == [
        ("20180430", "005930", 2650000.0), ("20180502", "005930", 2650000.0), ("20190102", "005930", 50000.0)]


def test_day_major_collection_stops_on_consecutive_empty_days(tmp_path):
    """KRX 로그인 만료 등으로 빈 응답이 이어지면 '값 없음'으로 굳히지 않고 멈춘다(캐시도 안 쓴다)."""
    days = [f"201801{d:02d}" for d in range(2, 12)]

    with pytest.raises(RuntimeError):
        brc.collect_krx_days(days, lambda d: {}, tmp_path)
    assert not (tmp_path / "2018.parquet").exists()


def test_precomputed_krx_values_skip_per_symbol_fetch(tmp_path):
    path = _parquet(tmp_path, ["2018-04-30"], [53000.0])

    def never(*_a):
        raise AssertionError("날짜 단위로 받은 값이 있으면 종목 단위로 다시 받지 않는다")

    changed, *_ = brc._backfill_one(path, never, fetch_krx=never, krx={"20180430": 2650000.0})

    assert changed == 1 and pl.read_parquet(path)["raw_close"].to_list() == [2650000.0]


def test_full_run_skips_file_with_unreadable_dates(tmp_path, monkeypatch):
    """2026-12-10 프로덕션: 날짜 칸이 문자열인 TEST_STOCK.parquet 하나 때문에 전 종목 실행이 시작도 못 했다."""
    _parquet(tmp_path, ["2018-04-30"], [53000.0])
    pl.DataFrame({"date": ["2023-01-02"], "close": [1.0]}).write_parquet(tmp_path / "TEST_STOCK.parquet")
    monkeypatch.setattr(brc, "_OHLCV_DIR", tmp_path)
    monkeypatch.setattr(brc, "_OVERWRITE_PROGRESS_PATH", tmp_path / ".done.json")
    monkeypatch.setattr(brc, "_DAY_CACHE_DIR", tmp_path / "days")
    monkeypatch.setattr(brc, "_KRX_SLEEP", 0)
    monkeypatch.setattr(brc, "pykrx_raw_close_fetch", lambda *_: {"20261201": 1.0})
    monkeypatch.setattr(brc, "pykrx_day_fetch", lambda d: {"007860": 2650000.0})
    monkeypatch.setattr(brc, "seconds_to_resume", lambda now: 0)
    monkeypatch.setattr("scripts.resync_kis_adjusted._fetch_window", lambda *a, **k: [])

    assert brc.main(["--overwrite"]) == 0
    assert pl.read_parquet(tmp_path / "007860.parquet")["raw_close"].to_list() == [2650000.0]


def test_krx_zero_close_is_no_value():
    assert krx_raw_closes("X", "a", "b", lambda *_: {"20240104": 0.0, "20240105": 5000.0}) == {"20240105": 5000.0}


def test_backfill_stops_when_krx_is_unreachable(monkeypatch):
    """KRX 비밀번호 만료는 조용히 실패한다(2026-12-07) — 전 종목이 예비 규칙으로 새지 않게 멈춘다."""
    monkeypatch.setattr(brc, "pykrx_raw_close_fetch", lambda *_: {})
    monkeypatch.setattr(brc, "_OHLCV_DIR", Path("/nonexistent"))

    assert brc.main([]) == 1


def test_value_is_close_times_kis_adjustment_ratio_not_kis_close():
    """2026-12-07 실측: KIS 종가가 KRX와 달랐다(12-04 KRX 190,900 / KIS 188,800) — 배수만 쓴다."""
    def fetch(sym, d0, d1, adjusted):
        return [{"stck_bsop_date": "20261204", "stck_clpr": "188800"},
                {"stck_bsop_date": "20180430", "stck_clpr": "53000" if adjusted else "2650000"}]

    kis = kis_raw_and_ratio("005930", "20180101", "20261204", fetch)
    raw, rejected = raw_closes_on_close_basis(["20180430", "20261204"], [53000.0, 190900.0], kis)

    assert raw == {"20180430": 2650000.0, "20261204": 190900.0}   # 분할 전=50배, 최근=KRX 종가 그대로
    assert rejected == 0


def test_unadjusted_close_is_kept_instead_of_inflated_by_ratio():
    """2026-12-09 실측: parquet close가 원 가격인 날(미조정 기업 행위)에 배수를 곱하면 부풀었다
    (143460 2021-04-29 실제 10,115 → 10,917). 두 후보 중 KIS 원주가에 가까운 쪽을 고른다."""
    kis = {"20210429": (10115.0, 10115.0 / 9372.0),       # KIS 수정주가 9,372 — 작은 소급 조정
           "20260108": (342.0, 0.1),                      # 10:1 병합 전 — parquet은 원 가격 342
           "20180430": (2650000.0, 50.0)}                 # 분할 전 — parquet은 조정된 53,000

    raw, rejected = raw_closes_on_close_basis(["20210429", "20260108", "20180430"],
                                              [10115.0, 342.0, 53000.0], kis)

    assert raw == {"20210429": 10115.0, "20260108": 342.0, "20180430": 2650000.0} and rejected == 0


def test_both_candidates_far_from_kis_raw_are_left_empty():
    kis = {"20240105": (2650000.0, 50.0)}

    raw, rejected = raw_closes_on_close_basis(["20240105"], [30000.0], kis)   # 30,000 / 1,500,000 둘 다 멂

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


def test_several_new_days_use_krx_actual_trade_price(sync_data):
    calls = []

    def krx(sym, d0, d1):
        calls.append((sym, d0, d1))
        return {"20261205": 2550000.0, "20261207": 51000.0}

    def never(*_a, **_k):
        raise AssertionError("KRX 값이 있으면 KIS를 부르지 않는다")

    out = sync_data._raw_closes_for_new_rows(
        "005930", _new_rows(["2026-12-04", "2026-12-05", "2026-12-07"], [50000.0, 51000.0, 51000.0]),
        pd.Timestamp("2026-12-04"), None, fetch_kis=never, fetch_krx=krx)

    assert calls == [("005930", "20261205", "20261207")]
    assert out == [None, 2550000.0, 51000.0]


def test_several_new_days_fall_back_to_close_times_kis_adjustment_ratio(sync_data):
    calls = []

    def fetch(sym, d0, d1, adjusted):
        calls.append((sym, d0, d1, adjusted))
        return [{"stck_bsop_date": "20261207", "stck_clpr": "50800"},       # KIS 종가는 KRX와 조금 다름
                {"stck_bsop_date": "20261205", "stck_clpr": "51000" if adjusted else "2550000"}]   # 그 사이 분할

    out = sync_data._raw_closes_for_new_rows(
        "005930", _new_rows(["2026-12-04", "2026-12-05", "2026-12-07"], [50000.0, 51000.0, 51000.0]),
        pd.Timestamp("2026-12-04"), None, fetch_kis=fetch, fetch_krx=lambda *_: {})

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
