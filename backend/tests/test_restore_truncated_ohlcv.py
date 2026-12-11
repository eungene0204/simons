"""잘린 가격 이력 복구(backend/scripts/restore_truncated_ohlcv.py, 2026-12-11)."""
import importlib.util
from pathlib import Path

import pandas as pd
import polars as pl

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("restore_truncated_ohlcv",
                                               ROOT / "backend" / "scripts" / "restore_truncated_ohlcv.py")
rt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rt)

DATES = pd.bdate_range("2014-01-01", periods=80)


def _frame(dates, closes, extra=None):
    df = pl.DataFrame({
        "date": list(dates), "open": closes, "high": closes, "low": closes, "close": closes,
        "volume": [1000.0] * len(closes), "market_cap": [50.0] * len(closes),
    }).with_columns(pl.col("date").cast(pl.Datetime("us")))
    if extra:
        df = df.with_columns(**extra)
    return df


def _backup(closes):
    return _frame(DATES, closes)


def _current(bak_closes, scale=1.0, start=40):
    cur = _frame(DATES[start:], [c * scale for c in bak_closes[start:]])
    return cur.with_columns(raw_close=pl.lit(1.0), ncav=pl.lit(None).cast(pl.Float64))


def test_same_basis_prepends_backup_rows_unchanged():
    closes = [100.0 + i for i in range(80)]
    cur, bak = _current(closes), _backup(closes)
    out, rep = rt.restore_symbol(cur, bak)
    assert rep["status"] == "ok" and rep["scale"] == 1.0
    assert len(out) == 80
    assert out.filter(pl.col("date") >= cur["date"].min()).equals(cur)  # 현재 행은 그대로
    assert out["close"][0] == 100.0
    assert out["raw_close"][0] is None and out["ncav"][0] is None    # 백업에 없던 칸은 비운다


def test_corporate_action_after_backup_rescales_old_rows():
    closes = [100.0 + i for i in range(80)]
    cur, bak = _current(closes, scale=5.0), _backup(closes)   # 백업 뒤 5:1 병합 → 현재가 5배
    out, rep = rt.restore_symbol(cur, bak)
    assert rep["status"] == "ok" and abs(rep["scale"] - 5.0) < 1e-9
    assert out["close"][0] == 500.0
    assert out["volume"][0] == 200.0
    assert out["market_cap"][0] == 50.0   # 시가총액(원 단위 총액)은 수정 대상이 아니다


def test_unstable_boundary_is_not_prepended():
    closes = [100.0 + i for i in range(80)]
    cur = _current(closes)
    cur = cur.with_columns(pl.when(pl.int_range(pl.len()) == 3).then(pl.col("close") * 1.3)
                           .otherwise(pl.col("close")).alias("close"))
    out, rep = rt.restore_symbol(cur, _backup(closes))
    assert out is None and rep["status"] == "unstable_boundary"


def test_raw_close_filled_from_krx_day_cache():
    closes = [100.0 + i for i in range(80)]
    raw = pl.DataFrame({"date": list(DATES[:2]), "raw_close": [9100.0, 9200.0]}).with_columns(
        pl.col("date").cast(pl.Datetime("us")))
    out, rep = rt.restore_symbol(_current(closes), _backup(closes), raw)
    assert rep["raw_close_filled"] == 2
    assert out["raw_close"][:3].to_list() == [9100.0, 9200.0, None]


def test_nothing_to_prepend_when_backup_not_older():
    closes = [100.0 + i for i in range(80)]
    cur = _current(closes, start=0)
    out, rep = rt.restore_symbol(cur, _backup(closes))
    assert out is None and rep["status"] == "nothing_to_prepend"


def test_null_typed_current_column_takes_backup_values():
    closes = [100.0 + i for i in range(80)]
    bak = _backup(closes).with_columns(eps_growth_status=pl.lit("ok"))
    cur = _current(closes).with_columns(eps_growth_status=pl.lit(None))   # 재다운로드가 Null 형식으로 만든 칸
    assert cur.schema["eps_growth_status"] == pl.Null
    out, rep = rt.restore_symbol(cur, bak)
    assert rep["status"] == "ok"
    assert out["eps_growth_status"][0] == "ok"
    assert out.filter(pl.col("date") >= cur["date"].min())["eps_growth_status"].null_count() == 40


def test_columns_lost_by_redownload_are_restored():
    closes = [100.0 + i for i in range(80)]
    divs = [0.0] * 80
    divs[10], divs[60] = 3.0, 4.0
    bak = _backup(closes).with_columns(dividends=pl.Series(divs), dividend_yield=pl.lit(0.02))
    cur = _current(closes, scale=2.0).drop("market_cap")                 # 재다운로드가 칸을 잃음
    out, rep = rt.restore_symbol(cur, bak)
    assert rep["status"] == "ok"
    assert set(rep["restored_cols"]) == {"dividends", "dividend_yield", "market_cap"}
    assert out["dividends"][10] == 6.0                                    # 옛 행 주당 배당은 수정 기준 맞춤
    assert out["dividends"][60] is None                                   # 현재 구간 주당 값은 배당 백필 몫
    assert out["market_cap"].null_count() == 0                            # 총액 칸은 같은 날 백업 값
    assert out["dividend_yield"][60] == 0.02
