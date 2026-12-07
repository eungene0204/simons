"""
실제 종가(raw_close, 원) 백필 — 엔진 v16.60.

parquet의 close는 수정주가(분할·병합·무상증자를 소급 조정한 값)라, 과거 어느 날 실제로 거래된
가격이 아니다(삼성전자 2018-05-03 실제 2,650,000원 → parquet 53,000원). '주가 1,000원 이상' 같은
가격 수준 필터는 그날의 실제 가격을 봐야 하므로 KIS 원주가(FID_ORG_ADJ_PRC=1)를 별도 칸
`raw_close`에 싣는다. KRX 로그인이 필요 없고, 상장폐지 종목·2005년 이전 봉에도 응답한다.

병합은 **빈 칸만 채운다**(이미 값이 있는 날은 건드리지 않는다). 가격 칸(open~close)은 바꾸지 않는다.

**프로덕션에서 실행한다**(parquet 정본=프로덕션, 로컬은 pull):
    docker compose exec backend python scripts/backfill_raw_close.py [--symbols 005930,000660] [--limit N]

재실행하면 진행 기록(data/ohlcv/.raw_close_done.json)에 있는 종목은 건너뛴다.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

import polars as pl

_BACKEND = Path(__file__).resolve().parent.parent
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

_PROJECT_ROOT = _BACKEND.parent
_OHLCV_DIR = _PROJECT_ROOT / "data" / "ohlcv"
_PROGRESS_PATH = _OHLCV_DIR / ".raw_close_done.json"
_SLEEP = 0.09          # ~11 req/s (resync_kis_adjusted와 같은 속도)

RAW_CLOSE = "raw_close"

FetchWindow = Callable[[str, str, str], list]


def collect_raw_closes(sym: str, start: str, end: str, fetch: FetchWindow,
                       sleep: float = 0.0) -> dict[str, float]:
    """[start, end](YYYYMMDD) 구간의 실제 종가 {YYYYMMDD: 원}. 응답은 최근부터 ≤100행씩 거꾸로 받는다."""
    rows: dict[str, float] = {}
    cur_end = end
    for _ in range(200):   # 안전 한도(약 2만 거래일)
        out = fetch(sym, start, cur_end)
        if sleep:
            time.sleep(sleep)
        if not out:
            break
        for o in out:
            d, c = o.get("stck_bsop_date"), o.get("stck_clpr")
            try:
                price = float(c)
            except (TypeError, ValueError):
                continue
            if d and price > 0 and d not in rows:
                rows[d] = price
        oldest = min(o["stck_bsop_date"] for o in out if o.get("stck_bsop_date"))
        if oldest <= start or len(out) < 100:
            break
        cur_end = (datetime.strptime(oldest, "%Y%m%d") - timedelta(days=1)).strftime("%Y%m%d")
    return rows


def merge_raw_close(df: pl.DataFrame, raw: dict[str, float]) -> tuple[pl.DataFrame, int]:
    """raw_close의 빈 칸만 채운다. (새 프레임, 새로 채운 칸 수)."""
    keys = df["date"].cast(pl.Datetime("us")).dt.strftime("%Y%m%d")
    incoming = pl.Series(RAW_CLOSE, [raw.get(k) for k in keys.to_list()], dtype=pl.Float64)
    current = (df[RAW_CLOSE].cast(pl.Float64) if RAW_CLOSE in df.columns
               else pl.Series(RAW_CLOSE, [None] * df.height, dtype=pl.Float64))
    merged = current.fill_null(incoming)
    filled = int(merged.is_not_null().sum() - current.is_not_null().sum())
    return df.with_columns(merged.alias(RAW_CLOSE)), filled


def _needs_fill(df: pl.DataFrame) -> bool:
    return RAW_CLOSE not in df.columns or df[RAW_CLOSE].is_null().any()


def _backfill_one(path: Path, fetch: FetchWindow) -> tuple[int, int]:
    df = pl.read_parquet(path)
    if df.height == 0 or not _needs_fill(df):
        return 0, 0
    dates = df["date"].cast(pl.Datetime("us"))
    start, end = dates.min().strftime("%Y%m%d"), dates.max().strftime("%Y%m%d")
    raw = collect_raw_closes(path.stem, start, end, fetch, sleep=_SLEEP)
    if not raw:
        return 0, df.height
    out, filled = merge_raw_close(df, raw)
    if filled:
        tmp = path.with_suffix(".parquet.tmp")
        out.write_parquet(tmp)
        os.replace(tmp, path)
    return filled, int(out[RAW_CLOSE].is_null().sum())


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="실제 종가(raw_close) 백필 — KIS 원주가")
    ap.add_argument("--symbols", default="", help="쉼표로 구분한 종목 코드(없으면 전체)")
    ap.add_argument("--limit", type=int, default=0, help="처리할 최대 종목 수(시험용)")
    args = ap.parse_args(argv)

    from scripts.resync_kis_adjusted import _fetch_window

    def fetch(sym: str, d0: str, d1: str) -> list:
        return _fetch_window(sym, d0, d1, adjusted=False)

    done = set(json.loads(_PROGRESS_PATH.read_text())) if _PROGRESS_PATH.exists() else set()
    wanted = {s.strip() for s in args.symbols.split(",") if s.strip()}
    paths = sorted(p for p in _OHLCV_DIR.glob("*.parquet")
                   if (not wanted or p.stem in wanted) and p.stem not in done)
    if args.limit:
        paths = paths[:args.limit]

    total_filled = no_data = 0
    t0 = time.time()
    for i, path in enumerate(paths, 1):
        try:
            filled, left = _backfill_one(path, fetch)
        except Exception as e:  # noqa: BLE001 — 한 종목 실패가 전체를 멈추지 않는다(다음 실행이 다시 시도)
            print(f"[ERROR] {path.stem}: {e}", flush=True)
            continue
        total_filled += filled
        if filled == 0 and left:
            no_data += 1      # 응답 없음 — 진행 기록에 넣지 않아 다음 실행이 다시 시도한다
        else:
            done.add(path.stem)
        if i % 50 == 0 or i == len(paths):
            _PROGRESS_PATH.write_text(json.dumps(sorted(done)))
            print(f"[{i}/{len(paths)}] 채움 {total_filled:,}칸 · 원주가 응답 없음 {no_data}종목 · "
                  f"{time.time() - t0:.0f}초", flush=True)
    _PROGRESS_PATH.write_text(json.dumps(sorted(done)))
    print(f"완료: {len(paths)}종목, 채움 {total_filled:,}칸, 응답 없음 {no_data}종목")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
