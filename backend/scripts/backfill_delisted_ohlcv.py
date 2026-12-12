"""
상장폐지 주권(KOSPI·KOSDAQ) 중 가격 파일이 없는 종목의 전 기간 일봉을 채운다.

가격 이력 자체가 생존 종목 위주면 유니버스 명부를 고쳐도 폐지 종목을 백테스트에 넣을 수 없다.

출처는 KIS 수정주가다(2026-12-12 — 종전 FDR/KRX 종목별 시세는 최근 약 3,000거래일만 줘서
2014년 9월 이전이 비었다). 대상 명부는 KRX 상장폐지 목록(build_stock_master._load_delisted,
폐지일 2005-01-01~)이고, 펀드·리츠·선박투자회사는 주권이 아니라 들어오지 않는다.

KIS 조회는 토큰 발급 제한(1분 1회)이나 일시 오류 때 **오류 없이 빈 목록**을 준다. 그래서
KRX 날짜별 종가 캐시(data/.raw_close_krx_days)에 있는 그 종목의 거래일을 기대값으로 두고,
KIS가 준 날짜가 그중 99%에 못 미치면 저장하지 않고 보고한다.

함께 채우는 칸: sector(명부), raw_close(KRX 날짜별 캐시), market_cap(KRX 일별 시가총액 저장소).
배당은 이어서 scripts/backfill_dividends.py로, 명부는 refresh_stock_master.py로 반영한다.

**프로덕션에서 실행한다**(parquet 정본=프로덕션):
    python backend/scripts/backfill_delisted_ohlcv.py --out-dir /tmp/delisted   # 시험: 운영 폴더에 쓰지 않음
    python backend/scripts/backfill_delisted_ohlcv.py --apply

이미 파일이 있는 종목은 건너뛴다(다시 실행하면 남은 종목만 이어서 받는다).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import pandas as pd
import polars as pl

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine.fundamental_backfill import apply_real_market_cap  # noqa: E402

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
_DATA = _PROJECT_ROOT / "data"
_FLOOR = "19960101"          # KIS 일봉 하한
MIN_DAY_COVERAGE = 0.99      # KRX 거래일 대비 KIS가 준 날짜 비율


def build_frame(prices: pd.DataFrame | None, row: dict, raw: pd.Series, caps: pd.Series
                ) -> tuple[pd.DataFrame | None, dict]:
    """(저장할 표 또는 None, 보고). raw·caps는 날짜 인덱스(실제 종가 원, 시가총액 억원)."""
    rep = {"symbol": row["symbol"], "name": row["name"], "krx_days": len(raw)}
    if prices is None or prices.empty:
        return None, {**rep, "status": "kis_empty"}
    if raw.empty:
        return None, {**rep, "status": "no_krx_reference", "rows": len(prices)}
    out = prices[prices["close"] > 0].copy()
    days = pd.DatetimeIndex(out["date"])
    rep.update(rows=len(out), start=str(days.min())[:10], end=str(days.max())[:10],
               coverage=round(float(raw.index.isin(days).mean()), 4))
    if rep["coverage"] < MIN_DAY_COVERAGE:
        return None, {**rep, "status": "incomplete"}
    out["sector"] = row.get("sector")
    out["sector"] = out["sector"].astype("string")
    out["raw_close"] = raw.reindex(days).to_numpy()
    out = apply_real_market_cap(out, caps)
    if "market_cap" not in out.columns:
        out["market_cap"] = float("nan")
    rep["market_cap_days"] = int(out["market_cap"].notna().sum())
    return out, {**rep, "status": "ok"}


def _series_by_symbol(paths: list[Path], symbols: set[str], value: str, scale: float,
                      ) -> dict[str, pd.Series]:
    """연도별 긴 표(date, symbol, value)를 {symbol: 날짜 인덱스 Series}로."""
    frames = []
    for p in paths:
        f = pl.read_parquet(p).filter(pl.col("symbol").is_in(list(symbols)))
        if f.schema["date"] == pl.Utf8:
            f = f.with_columns(pl.col("date").str.strptime(pl.Datetime("us"), "%Y%m%d"))
        frames.append(f.select(pl.col("date").cast(pl.Datetime("us")), "symbol",
                               (pl.col(value).cast(pl.Float64) * scale).alias("v")))
    if not frames:
        return {}
    pdf = pl.concat(frames).to_pandas()
    return {s: pd.Series(g["v"].to_numpy(), index=pd.DatetimeIndex(g["date"])).sort_index()
            for s, g in pdf.groupby("symbol")}


def _wait_for_token(rk) -> None:
    """토큰 발급은 1분 1회 — 못 받은 채 조회하면 전부 빈 값이 된다."""
    for _ in range(8):
        try:
            rk._get_token()
            return
        except RuntimeError as error:
            print(f"[backfill] KIS 토큰 대기: {str(error)[:120]}", flush=True)
            time.sleep(15)
    raise SystemExit("KIS 토큰을 받지 못했다 — 중단")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", help="시험 실행: 결과를 여기에 쓴다")
    ap.add_argument("--apply", action="store_true", help="data/ohlcv에 새 파일로 쓴다")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--report", default="delisted_backfill_report.jsonl")
    args = ap.parse_args()
    if bool(args.out_dir) == bool(args.apply):
        raise SystemExit("--out-dir(시험) 또는 --apply 중 하나만")

    import FinanceDataReader as fdr

    from scripts import resync_kis_adjusted as rk
    from scripts.build_stock_master import _load_delisted

    ohlcv = _DATA / "ohlcv"
    targets = [r for s, r in sorted(_load_delisted(fdr).items()) if not (ohlcv / f"{s}.parquet").exists()]
    if args.limit:
        targets = targets[: args.limit]
    out_dir = Path(args.out_dir) if args.out_dir else ohlcv
    out_dir.mkdir(parents=True, exist_ok=True)
    symbols = {r["symbol"] for r in targets}
    print(f"[backfill] 대상 {len(targets)}종목", flush=True)
    raws = _series_by_symbol(sorted((_DATA / ".raw_close_krx_days").glob("*.parquet")), symbols, "raw_close", 1.0)
    caps = _series_by_symbol(sorted((_DATA / "fundamentals" / "market_cap_daily").glob("*.parquet")),
                             symbols, "cap_won", 1e-8)

    _wait_for_token(rk)
    counts: dict[str, int] = {}
    empty = pd.Series(dtype=float, index=pd.DatetimeIndex([]))
    with open(args.report, "w", encoding="utf-8") as rf:
        for i, row in enumerate(targets, 1):
            sym, end = row["symbol"], pd.Timestamp(row["delistingDate"])
            raw = raws.get(sym, empty)
            prices = rk._fetch_full(sym, _FLOOR, end.strftime("%Y%m%d"))
            frame, rep = build_frame(prices, row, raw[raw.index <= end], caps.get(sym, empty))
            if frame is not None:
                tmp = out_dir / f"{sym}.parquet.tmp"
                pl.from_pandas(frame).with_columns(
                    pl.col("date").cast(pl.Datetime("us")), pl.col("sector").cast(pl.Utf8),
                ).write_parquet(tmp)
                os.replace(tmp, out_dir / f"{sym}.parquet")
            counts[rep["status"]] = counts.get(rep["status"], 0) + 1
            rf.write(json.dumps(rep, ensure_ascii=False) + "\n")
            rf.flush()
            if i % 25 == 0:
                print(f"[backfill] {i}/{len(targets)} {counts}", flush=True)
    print(f"[backfill] {'APPLIED' if args.apply else 'DRY'} {counts}", flush=True)


if __name__ == "__main__":
    main()
