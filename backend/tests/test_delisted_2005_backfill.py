"""2005~2014 상장폐지 종목 편입(2026-12-12) 회귀."""
import json

import pandas as pd
import pytest

from engine import data_coverage, fundamental_fetcher, universe_pit
from scripts.backfill_delisted_ohlcv import build_frame
from scripts.build_stock_master import _DELISTING_FLOOR
from scripts.refresh_stock_master import refresh

ROW = {"symbol": "006210", "name": "휴리프", "sector": "섹터"}


def _prices(days):
    return pd.DataFrame({"date": days, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0,
                         "volume": 5.0, "change": 0.0})


def _ser(days, v):
    return pd.Series(float(v), index=pd.DatetimeIndex(days))


def test_frame_carries_raw_close_market_cap_and_sector():
    days = pd.bdate_range("2008-01-02", periods=200)
    out, rep = build_frame(_prices(days), ROW, _ser(days, 100), _ser(days[:150], 7))
    assert rep["status"] == "ok" and rep["coverage"] == 1.0
    assert (out["raw_close"] == 100).all() and (out["close"] == 10).all()
    assert out["market_cap"].notna().sum() == 150
    assert (out["sector"] == "섹터").all()


@pytest.mark.parametrize("prices,status", [
    (None, "kis_empty"),
    (_prices(pd.bdate_range("2008-06-02", periods=90)), "incomplete"),
])
def test_silent_empty_or_partial_kis_response_is_not_saved(prices, status):
    """KIS는 토큰 제한 때 오류 없이 빈 값·일부만 준다 — 짧은 이력으로 굳히지 않는다."""
    days = pd.bdate_range("2008-01-02", periods=200)
    out, rep = build_frame(prices, ROW, _ser(days, 100), _ser(days, 7))
    assert out is None and rep["status"] == status


def test_no_krx_reference_is_not_saved():
    days = pd.bdate_range("2008-01-02", periods=20)
    out, rep = build_frame(_prices(days), ROW, _ser([], 0), _ser([], 0))
    assert out is None and rep["status"] == "no_krx_reference"


def test_refresh_moves_delisting_floor_to_the_filled_range():
    out = refresh({"delistingFloor": "2015-01-01", "stocks": []}, {}, {}, {})
    assert out["delistingFloor"] == _DELISTING_FLOOR == "2005-01-01"


@pytest.fixture
def master(tmp_path, monkeypatch):
    path = tmp_path / "stock-master.json"
    path.write_text(json.dumps({"stocks": [
        {"symbol": "006210", "delistingDate": "2009-07-15"},
        {"symbol": "000360", "delistingDate": "2015-04-15"},
        {"symbol": "005930", "delistingDate": None},
    ]}), encoding="utf-8")
    monkeypatch.setattr(universe_pit, "_MASTER_PATH", path)
    universe_pit.reload_master()
    yield
    universe_pit.reload_master()


@pytest.mark.parametrize("symbol,asks", [("006210", False), ("000360", True), ("005930", True)])
def test_old_delisted_names_never_trigger_live_fundamental_fetch(master, tmp_path, monkeypatch, symbol, asks):
    """출처가 없는 옛 폐지 종목 수백 개가 백테스트 한 번에 실시간 조회를 쏟아내지 않는다."""
    monkeypatch.setattr(fundamental_fetcher, "_CACHE_DIR", tmp_path / "cache")
    called = []
    monkeypatch.setattr(fundamental_fetcher, "_fetch_fundamentals_from_naver", lambda *a: None)
    monkeypatch.setattr(fundamental_fetcher, "_fetch_cash_flow_from_dart",
                        lambda s, **window: called.append((s, window)))
    assert fundamental_fetcher.fetch_fundamentals(symbol) is None
    assert bool(called) is asks
    if symbol == "000360":  # 폐지된 해까지만 묻는다
        assert called == [("000360", {"end_year": 2015})]


@pytest.mark.parametrize("metrics,expected", [
    (["pbr"], True), (["market_cap", "roe_or_gpa"], True),
    (["market_cap", "raw_close", "dividend_yield"], False), ([], False),
])
def test_statement_metric_detection(metrics, expected):
    assert data_coverage.uses_statement_metrics(metrics) is expected


@pytest.mark.parametrize("start", [None, "2005-01-01"])
def test_full_period_universe_includes_names_delisted_since_the_floor(tmp_path, monkeypatch, start):
    """'전체 기간'(시작일 없음)도 명부 하한을 따른다 — 하한이 2015로 따로 박혀 있어 빠지던 결함."""
    path = tmp_path / "stock-master.json"
    path.write_text(json.dumps({"delistingFloor": "2005-01-01", "stocks": [
        {"symbol": "006210", "name": "휴리프", "market": "KOSPI", "delistingDate": "2009-07-15",
         "dataStart": "1996-01-03", "dataEnd": "2009-07-14", "hasOhlcv": True},
    ]}), encoding="utf-8")
    monkeypatch.setattr(universe_pit, "_MASTER_PATH", path)
    universe_pit.reload_master()
    try:
        assert universe_pit.resolve_symbols("kospi", start, "2026-12-11") == ["006210"]
    finally:
        universe_pit.reload_master()
