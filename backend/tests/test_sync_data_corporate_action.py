"""일일 증분 갱신의 기업 행위 소급 조정 연결(scripts/sync_data.py, 2026-11-28 결함 160b0102)."""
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
    spec = importlib.util.spec_from_file_location("sync_data_under_test", ROOT / "scripts" / "sync_data.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _frame():
    dates = pd.to_datetime(["2026-06-24", "2026-06-25", "2026-06-26", "2026-06-29", "2026-06-30"])
    return pl.DataFrame({
        "date": dates, "open": [311500.0, 298500.0, 329000.0, 190600.0, 233500.0],
        "high": [311500.0, 298500.0, 329000.0, 190600.0, 233500.0],
        "low": [311500.0, 298500.0, 329000.0, 190600.0, 233500.0],
        "close": [311500.0, 298500.0, 329000.0, 190600.0, 233500.0],
        "volume": [100.0] * 5, "change": [-6.03, -4.17, 10.22, 4.2555, 22.51],
        "market_cap": [5.0] * 5,
    }).with_columns(pl.col("date").cast(pl.Datetime("us")))


def _kis(fetched):
    def fetch(sym, d0, d1):
        fetched.append((sym, d0, d1))
        return [{"stck_bsop_date": "20260626", "stck_clpr": "182820"},
                {"stck_bsop_date": "20260629", "stck_clpr": "190600"}]
    return fetch


def test_new_bar_event_readjusts_prior_prices(sync_data, monkeypatch):
    import backend.scripts.resync_kis_adjusted as kis
    fetched = []
    monkeypatch.setattr(kis, "_fetch_window", _kis(fetched))
    df = _frame()
    out = sync_data._readjust_new_corporate_actions(df, "000500", pd.Timestamp("2026-06-26"))
    assert out.schema == df.schema and out.columns == df.columns and out.height == df.height
    assert out["close"][2] == pytest.approx(182820.0)
    assert out["close"][3] == 190600.0
    assert out["market_cap"].to_list() == [5.0] * 5
    assert fetched


def test_event_before_new_bars_is_not_rechecked(sync_data, monkeypatch):
    import backend.scripts.resync_kis_adjusted as kis
    fetched = []
    monkeypatch.setattr(kis, "_fetch_window", _kis(fetched))
    df = _frame()
    out = sync_data._readjust_new_corporate_actions(df, "000500", pd.Timestamp("2026-06-30"))
    assert out.equals(df) and fetched == []


def test_failure_keeps_original(sync_data, monkeypatch):
    import backend.engine.corporate_action_adjust as ca
    monkeypatch.setattr(ca, "readjust", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    df = _frame()
    assert sync_data._readjust_new_corporate_actions(df, "000500", pd.Timestamp("2026-06-26")).equals(df)


def test_batch_dry_run_does_not_write(tmp_path):
    sys.path.insert(0, str(ROOT / "backend"))
    from scripts.readjust_corporate_actions import adjust_file
    path = tmp_path / "000500.parquet"
    _frame().write_parquet(path)
    before = path.read_bytes()
    report = adjust_file(path, lambda *a: 182820 / 329000, apply=False)
    assert report[0]["applied"] and path.read_bytes() == before
    adjust_file(path, lambda *a: 182820 / 329000, apply=True)
    assert pl.read_parquet(path)["close"][2] == pytest.approx(182820.0)
