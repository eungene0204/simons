"""일일 증분 갱신이 실패해도 기존 가격 이력 파일을 지우지 않는다(2026-12-11 결함).

KRX 종목별 시세는 최근 약 3,000거래일(2014-09-23~)만 준다. 증분 갱신이 실패할 때 파일을 지우고
전체를 다시 받으면 1996~2014년 이력이 조용히 사라진다 — KRX 로그인 장애 기간(10-16~12-04)에
현존 종목 492곳이 이렇게 잘렸다.
"""
import importlib.util
import sys
from pathlib import Path

import pandas as pd
import polars as pl
import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def sync_data():
    for p in (str(ROOT), str(ROOT / "backend")):
        if p not in sys.path:
            sys.path.append(p)
    spec = importlib.util.spec_from_file_location("sync_data_keep_history", ROOT / "scripts" / "sync_data.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_history(path: Path) -> pl.DataFrame:
    dates = pd.bdate_range("2005-01-03", periods=50)
    df = pl.DataFrame({
        "date": dates, "open": [100.0] * 50, "high": [101.0] * 50, "low": [99.0] * 50,
        "close": [100.0] * 50, "volume": [1000.0] * 50, "change": [0.0] * 50,
        "market_cap": [10.0] * 50, "raw_close": [100.0] * 50,
    }).with_columns(pl.col("date").cast(pl.Datetime("us")))
    df.write_parquet(path)
    return df


def test_incremental_failure_keeps_existing_file(sync_data, tmp_path, monkeypatch):
    before = _write_history(tmp_path / "000020.parquet")

    def krx_down(*_a, **_k):
        raise ValueError("Expecting value: line 13 column 1 (char 25)")  # KRX 응답이 JSON이 아님

    refetched = []
    monkeypatch.setattr(sync_data, "_fetch_ohlcv_pykrx", krx_down)
    monkeypatch.setattr(sync_data, "fetch_and_enrich", lambda s, d, *a, **k: refetched.append(s) or True)

    assert sync_data.update_ohlcv_incremental("000020", str(tmp_path)) is False
    assert refetched == []  # 전체 재다운로드(12년 한계)로 가지 않는다
    after = pl.read_parquet(tmp_path / "000020.parquet")
    assert after.equals(before)


def test_missing_file_still_downloads_new_listing(sync_data, tmp_path, monkeypatch):
    refetched = []
    monkeypatch.setattr(sync_data, "fetch_and_enrich", lambda s, d, *a, **k: refetched.append(s) or True)
    assert sync_data.update_ohlcv_incremental("0099X0", str(tmp_path)) is True
    assert refetched == ["0099X0"]
