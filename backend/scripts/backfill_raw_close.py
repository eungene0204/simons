"""
실제 종가(raw_close, 원) 백필 — 엔진 v16.60.

parquet의 close는 수정주가(분할·병합·무상증자를 소급 조정한 값)라, 과거 어느 날 실제로 거래된
가격이 아니다(삼성전자 2018-05-03 실제 2,650,000원 → parquet 53,000원). '주가 1,000원 이상' 같은
가격 수준 필터는 그날의 실제 가격을 봐야 하므로 별도 칸 `raw_close`에 싣는다.

값 = parquet close(KRX 종가 기준) × (KIS 원주가 ÷ KIS 수정주가). KIS는 그날의 수정 배수를 재는 데만
쓴다(2026-12-07 실측: 2026-09-14 이후 KIS 종가가 KRX 종가와 최대 3.5% 달라 원주가를 그대로 쓰면
출처가 섞인다). 분할이 없는 날은 배수 1이라 KRX 종가 그대로다. 계산값이 KIS 원주가와 10% 넘게
어긋나면(parquet과 KIS의 수정 기준이 다른 날) 값을 비워 둔다(fail-closed).

병합은 **빈 칸만 채운다**(`--overwrite`면 다시 계산해 덮는다). 가격 칸(open~close)은 바꾸지 않는다.
매일 20:40~23:30(KST)은 일일 동기화(21:00)가 같은 파일을 쓰므로 쉬었다가 이어 간다.

**프로덕션에서 실행한다**(parquet 정본=프로덕션, 로컬은 pull):
    docker compose exec backend python scripts/backfill_raw_close.py [--symbols 005930,000660] [--limit N] [--overwrite]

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
from zoneinfo import ZoneInfo

import polars as pl

_BACKEND = Path(__file__).resolve().parent.parent
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

_PROJECT_ROOT = _BACKEND.parent
_OHLCV_DIR = _PROJECT_ROOT / "data" / "ohlcv"
_PROGRESS_PATH = _OHLCV_DIR / ".raw_close_done.json"
_SLEEP = 0.09          # ~11 req/s (resync_kis_adjusted와 같은 속도)

RAW_CLOSE = "raw_close"
_TOLERANCE = 0.10      # 계산값 vs KIS 원주가 허용 차이(출처 차이 실측 최대 3.5%)
_KST = ZoneInfo("Asia/Seoul")
_PAUSE_FROM, _PAUSE_UNTIL = (20, 40), (23, 30)   # 일일 동기화(21:00) 구간

FetchWindow = Callable[[str, str, str], list]
FetchKis = Callable[[str, str, str, bool], list]   # (종목, 시작, 끝, 수정주가 여부)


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


def kis_raw_and_ratio(sym: str, start: str, end: str, fetch: FetchKis,
                      sleep: float = 0.0) -> dict[str, tuple[float, float]]:
    """{YYYYMMDD: (KIS 원주가, 원주가÷수정주가)} — 두 값이 모두 있는 날만."""
    raw = collect_raw_closes(sym, start, end, lambda s, a, b: fetch(s, a, b, False), sleep)
    adj = collect_raw_closes(sym, start, end, lambda s, a, b: fetch(s, a, b, True), sleep)
    return {d: (raw[d], raw[d] / adj[d]) for d in raw if d in adj}


def raw_closes_on_close_basis(days: list[str], closes: list, kis: dict[str, tuple[float, float]]
                              ) -> tuple[dict[str, float], int]:
    """parquet close × KIS 수정 배수. (값, KIS 원주가와 허용 차이를 넘어 비운 날 수)."""
    out: dict[str, float] = {}
    rejected = 0
    for d, close in zip(days, closes):
        if d not in kis or close is None or not close > 0:
            continue
        kis_raw, ratio = kis[d]
        value = float(round(close * ratio))
        if abs(value / kis_raw - 1) > _TOLERANCE:
            rejected += 1
            continue
        out[d] = value
    return out, rejected


def merge_raw_close(df: pl.DataFrame, raw: dict[str, float],
                    overwrite: bool = False) -> tuple[pl.DataFrame, int]:
    """raw_close의 빈 칸만 채운다. overwrite면 칸 전체를 새 계산값으로 바꾼다(못 구한 날은 비움 —
    옛 방식 값이 섞여 남지 않게). (새 프레임, 바뀐 칸 수)."""
    keys = df["date"].cast(pl.Datetime("us")).dt.strftime("%Y%m%d")
    incoming = pl.Series(RAW_CLOSE, [raw.get(k) for k in keys.to_list()], dtype=pl.Float64)
    current = (df[RAW_CLOSE].cast(pl.Float64) if RAW_CLOSE in df.columns
               else pl.Series(RAW_CLOSE, [None] * df.height, dtype=pl.Float64))
    merged = incoming if overwrite else current.fill_null(incoming)
    changed = int((merged.ne_missing(current)).sum())
    return df.with_columns(merged.alias(RAW_CLOSE)), changed


def seconds_to_resume(now: datetime) -> float:
    """일일 동기화 구간(KST 20:40~23:30)이면 끝날 때까지 남은 초, 아니면 0."""
    t = now.astimezone(_KST)
    if _PAUSE_FROM <= (t.hour, t.minute) < _PAUSE_UNTIL:
        until = t.replace(hour=_PAUSE_UNTIL[0], minute=_PAUSE_UNTIL[1], second=0, microsecond=0)
        return (until - t).total_seconds()
    return 0.0


def _needs_fill(df: pl.DataFrame) -> bool:
    return RAW_CLOSE not in df.columns or df[RAW_CLOSE].is_null().any()


def _backfill_one(path: Path, fetch: FetchKis, overwrite: bool = False) -> tuple[int, int, int]:
    """(바뀐 칸, 남은 빈 칸, 허용 차이로 비운 날)."""
    df = pl.read_parquet(path)
    if df.height == 0 or not (overwrite or _needs_fill(df)):
        return 0, 0, 0
    days = df["date"].cast(pl.Datetime("us")).dt.strftime("%Y%m%d").to_list()
    kis = kis_raw_and_ratio(path.stem, min(days), max(days), fetch, sleep=_SLEEP)
    if not kis:
        return 0, df.height, 0
    raw, rejected = raw_closes_on_close_basis(days, df["close"].to_list(), kis)
    out, changed = merge_raw_close(df, raw, overwrite=overwrite)
    if changed:
        tmp = path.with_suffix(".parquet.tmp")
        out.write_parquet(tmp)
        os.replace(tmp, path)
    return changed, int(out[RAW_CLOSE].is_null().sum()), rejected


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="실제 종가(raw_close) 백필 — KIS 원주가")
    ap.add_argument("--symbols", default="", help="쉼표로 구분한 종목 코드(없으면 전체)")
    ap.add_argument("--limit", type=int, default=0, help="처리할 최대 종목 수(시험용)")
    ap.add_argument("--overwrite", action="store_true", help="진행 기록을 무시하고 다시 계산해 덮는다")
    args = ap.parse_args(argv)

    from scripts.resync_kis_adjusted import _fetch_window

    def fetch(sym: str, d0: str, d1: str, adjusted: bool) -> list:
        return _fetch_window(sym, d0, d1, adjusted=adjusted)

    done = set(json.loads(_PROGRESS_PATH.read_text())) if _PROGRESS_PATH.exists() else set()
    wanted = {s.strip() for s in args.symbols.split(",") if s.strip()}
    paths = sorted(p for p in _OHLCV_DIR.glob("*.parquet")
                   if (not wanted or p.stem in wanted) and (args.overwrite or p.stem not in done))
    if args.limit:
        paths = paths[:args.limit]

    total_filled = no_data = total_rejected = 0
    t0 = time.time()
    for i, path in enumerate(paths, 1):
        wait = seconds_to_resume(datetime.now(_KST))
        if wait:
            _PROGRESS_PATH.write_text(json.dumps(sorted(done)))
            print(f"[대기] 일일 동기화 구간 — {wait / 60:.0f}분 쉰다", flush=True)
            time.sleep(wait)
        try:
            filled, left, rejected = _backfill_one(path, fetch, overwrite=args.overwrite)
        except Exception as e:  # noqa: BLE001 — 한 종목 실패가 전체를 멈추지 않는다(다음 실행이 다시 시도)
            print(f"[ERROR] {path.stem}: {e}", flush=True)
            continue
        total_filled += filled
        total_rejected += rejected
        if filled == 0 and left and not rejected:
            no_data += 1      # 응답 없음 — 진행 기록에 넣지 않아 다음 실행이 다시 시도한다
        else:
            done.add(path.stem)
        if i % 50 == 0 or i == len(paths):
            _PROGRESS_PATH.write_text(json.dumps(sorted(done)))
            print(f"[{i}/{len(paths)}] 채움 {total_filled:,}칸 · 수정 기준 불일치로 비움 {total_rejected:,}칸 · "
                  f"원주가 응답 없음 {no_data}종목 · {time.time() - t0:.0f}초", flush=True)
    _PROGRESS_PATH.write_text(json.dumps(sorted(done)))
    print(f"완료: {len(paths)}종목, 채움 {total_filled:,}칸, 비움 {total_rejected:,}칸, 응답 없음 {no_data}종목")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
