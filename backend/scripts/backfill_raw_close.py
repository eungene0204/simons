"""
실제 종가(raw_close, 원) 백필 — 엔진 v16.60.

parquet의 close는 수정주가(분할·병합·무상증자를 소급 조정한 값)라, 과거 어느 날 실제로 거래된
가격이 아니다(삼성전자 2018-05-03 실제 2,650,000원 → parquet 53,000원). '주가 1,000원 이상' 같은
가격 수준 필터는 그날의 실제 가격을 봐야 하므로 별도 칸 `raw_close`에 싣는다.

값 = KRX 실제 거래가(pykrx `get_market_ohlcv(adjusted=False)`의 종가) 그대로 — 거래소 정본이라
날짜마다 수정 기준이 섞인 parquet close(미조정 기업 행위·배수 오류, 2026-12-09 실측)와 무관하다.
KRX가 응답하지 않는 종목(ETF·ETN·일부 신규 코드 — pykrx 주식 조회 대상 아님)만 예비 규칙을 쓴다:
두 후보 ① parquet close 그대로 ② parquet close × (KIS 원주가 ÷ KIS 수정주가) 중 KIS 원주가에 더
가까운 것, 둘 다 5% 넘게 어긋나면 비움(fail-closed). KIS 원주가를 그대로 쓰지 않는 이유: 2026-09-14
이후 KIS 종가가 KRX와 최대 3.5% 다르고(12-07 실측) 옛 액면 변경을 반영 못 한 날도 있다(007860
1997년 KRX 42,400 / KIS 4,240, 12-10 표본 대조).

전 종목 실행은 **날짜 단위**로 받는다 — 하루치 전 종목 시세 한 번(약 1.5초) × 거래일 약 7,800일 ≈ 3~4시간.
종목 단위(전 기간 한 번)는 종목당 약 9분이라 5천여 종목에 수개월(2026-12-10 실측). 받은 날짜는 연도별
캐시(data/.raw_close_krx_days/YYYY.parquet)에 남겨, 끊겨도 같은 명령으로 이어 간다. `--symbols`는
종목 단위로 받는다(소수 종목 시험·수리용).

시작 전에 KRX 응답을 한 번 확인하고, 없으면 멈춘다 — KRX 비밀번호 만료(조용한 실패, 2026-12-07)로
전 종목이 예비 규칙으로 새지 않게 한다.

병합은 **빈 칸만 채운다**(`--overwrite`면 다시 계산해 덮는다). 가격 칸(open~close)은 바꾸지 않는다.
매일 20:40~23:30(KST)은 일일 동기화(21:00)가 같은 파일을 쓰므로 쉬었다가 이어 간다.

**프로덕션에서 실행한다**(parquet 정본=프로덕션, 로컬은 pull):
    docker compose exec backend python scripts/backfill_raw_close.py [--symbols 005930,000660] [--limit N] [--overwrite]

재실행하면 진행 기록(data/ohlcv/.raw_close_done.json, --overwrite는 .raw_close_krx_overwrite_done.json)에
있는 종목은 건너뛴다.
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
_DAY_CACHE_DIR = _PROJECT_ROOT / "data" / ".raw_close_krx_days"   # 날짜 단위 KRX 응답(연도별)
_OVERWRITE_PROGRESS_PATH = _OHLCV_DIR / ".raw_close_krx_overwrite_done.json"   # --overwrite 전수 재계산용(KRX 기준)
_SLEEP = 0.09          # ~11 req/s (resync_kis_adjusted와 같은 속도)
_KRX_SLEEP = 0.2       # KRX 정보데이터시스템 — 종목당 한 번

RAW_CLOSE = "raw_close"
_TOLERANCE = 0.05      # 고른 후보 vs KIS 원주가 허용 차이(KIS·KRX 종가 차이 실측 최대 3.5%)
_KST = ZoneInfo("Asia/Seoul")
_PAUSE_FROM, _PAUSE_UNTIL = (20, 40), (23, 30)   # 일일 동기화(21:00) 구간

FetchWindow = Callable[[str, str, str], list]
FetchKis = Callable[[str, str, str, bool], list]   # (종목, 시작, 끝, 수정주가 여부)
FetchKrx = Callable[[str, str, str], dict]          # (종목, 시작, 끝) → {YYYYMMDD: 종가}
FetchKrxDay = Callable[[str], dict]                 # (YYYYMMDD) → {종목: 종가}
_MAX_EMPTY_DAYS_IN_A_ROW = 5


def pykrx_day_fetch(day: str) -> dict[str, float]:
    """그날 전 종목(KOSPI·KOSDAQ·KONEX) KRX 실제 종가. 거래일 시세표는 수정주가가 아니다."""
    from pykrx import stock
    closes = stock.get_market_ohlcv(day, market="ALL")["종가"]
    return {str(t): float(v) for t, v in closes.items()}


def collect_krx_days(days: list[str], fetch_day: FetchKrxDay, cache_dir: Path,
                     sleep: float = 0.0, pause: Callable[[], None] = lambda: None) -> pl.DataFrame:
    """거래일마다 전 종목 실제 종가를 받아 (date, symbol, raw_close) 긴 표로. 연도가 끝날 때마다 캐시에
    쓰고, 이미 캐시된 연도는 다시 받지 않는다. 응답 없는 날이 연달아 이어지면(로그인 만료 등) 멈춘다 —
    빈 날을 '값 없음'으로 굳히지 않는다."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    by_year: dict[str, list[str]] = {}
    for d in sorted(set(days)):
        by_year.setdefault(d[:4], []).append(d)
    frames = []
    for year, ydays in by_year.items():
        path = cache_dir / f"{year}.parquet"
        if path.exists():
            frames.append(pl.read_parquet(path))
            continue
        rows: list[tuple[str, str, float]] = []
        empty_run = 0
        for d in ydays:
            pause()
            try:
                got = fetch_day(d)
            except Exception:  # noqa: BLE001 — 빈 응답과 같게 센다
                got = {}
            if sleep:
                time.sleep(sleep)
            got = {t: c for t, c in got.items() if c is not None and c > 0}
            if not got:
                empty_run += 1
                print(f"[경고] {d} KRX 응답 없음", flush=True)
                if empty_run >= _MAX_EMPTY_DAYS_IN_A_ROW:
                    raise RuntimeError(f"KRX 응답 없는 날이 {empty_run}일 연속 — 멈춘다({d})")
                continue
            empty_run = 0
            rows.extend((d, t, c) for t, c in got.items())
        frame = pl.DataFrame(rows, schema={"date": pl.Utf8, "symbol": pl.Utf8, RAW_CLOSE: pl.Float64},
                             orient="row")
        tmp = path.with_suffix(".parquet.tmp")
        frame.write_parquet(tmp)
        os.replace(tmp, path)
        print(f"[KRX] {year}년 {len(ydays)}일 · {frame.height:,}행", flush=True)
        frames.append(frame)
    return pl.concat(frames) if frames else pl.DataFrame(
        schema={"date": pl.Utf8, "symbol": pl.Utf8, RAW_CLOSE: pl.Float64})


def pykrx_raw_close_fetch(sym: str, start: str, end: str) -> dict[str, float]:
    """KRX 실제 거래가(수정 안 한 종가). pykrx는 실패를 출력만 하고 빈 표를 주므로 KeyError로 드러난다."""
    from pykrx import stock
    closes = stock.get_market_ohlcv(start, end, sym, adjusted=False)["종가"]
    return {d.strftime("%Y%m%d"): float(v) for d, v in closes.items()}


def krx_raw_closes(sym: str, start: str, end: str, fetch: FetchKrx) -> dict[str, float]:
    """{YYYYMMDD: KRX 실제 종가} — 0원(값 없음)은 뺀다. 조회 실패면 {}(예비 규칙으로)."""
    try:
        rows = fetch(sym, start, end)
    except Exception:  # noqa: BLE001 — KRX 대상 아님(ETF 등)·일시 오류 → 예비 규칙
        return {}
    return {d: float(c) for d, c in rows.items() if c is not None and c > 0}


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
    """후보(close 그대로, close × KIS 수정 배수) 중 KIS 원주가에 가까운 값.
    (값, 두 후보 모두 허용 차이를 넘어 비운 날 수)."""
    out: dict[str, float] = {}
    rejected = 0
    for d, close in zip(days, closes):
        if d not in kis or close is None or not close > 0:
            continue
        kis_raw, ratio = kis[d]
        value = min((float(close), float(round(close * ratio))), key=lambda v: abs(v / kis_raw - 1))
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


def _backfill_one(path: Path, fetch: FetchKis, overwrite: bool = False,
                  fetch_krx: FetchKrx = pykrx_raw_close_fetch,
                  krx: dict[str, float] | None = None) -> tuple[int, int, int, bool]:
    """(바뀐 칸, 남은 빈 칸, 예비 규칙에서 허용 차이로 비운 날, 예비 규칙을 썼는지).
    krx: 날짜 단위로 미리 받은 이 종목의 KRX 실제 종가(None이면 종목 단위로 받는다)."""
    df = pl.read_parquet(path)
    if df.height == 0 or not (overwrite or _needs_fill(df)):
        return 0, 0, 0, False
    days = df["date"].cast(pl.Datetime("us")).dt.strftime("%Y%m%d").to_list()
    raw = krx if krx is not None else krx_raw_closes(path.stem, min(days), max(days), fetch_krx)
    rejected, fallback = 0, not raw
    if fallback:
        kis = kis_raw_and_ratio(path.stem, min(days), max(days), fetch, sleep=_SLEEP)
        if not kis:
            return 0, df.height, 0, True
        raw, rejected = raw_closes_on_close_basis(days, df["close"].to_list(), kis)
    out, changed = merge_raw_close(df, raw, overwrite=overwrite)
    if changed:
        tmp = path.with_suffix(".parquet.tmp")
        out.write_parquet(tmp)
        os.replace(tmp, path)
    return changed, int(out[RAW_CLOSE].is_null().sum()), rejected, fallback


def _krx_of(part: pl.DataFrame | None) -> dict[str, float]:
    return {} if part is None else dict(zip(part["date"].to_list(), part[RAW_CLOSE].to_list()))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="실제 종가(raw_close) 백필 — KRX 실제 거래가")
    ap.add_argument("--symbols", default="", help="쉼표로 구분한 종목 코드(없으면 전체)")
    ap.add_argument("--limit", type=int, default=0, help="처리할 최대 종목 수(시험용)")
    ap.add_argument("--overwrite", action="store_true",
                    help="칸 전체를 다시 계산해 덮는다(진행 기록은 따로 — 끊기면 같은 명령으로 이어 간다)")
    args = ap.parse_args(argv)

    from scripts.resync_kis_adjusted import _fetch_window

    def fetch(sym: str, d0: str, d1: str, adjusted: bool) -> list:
        return _fetch_window(sym, d0, d1, adjusted=adjusted)

    if not krx_raw_closes("005930", "20261201", "20261204", pykrx_raw_close_fetch):
        print("[ERROR] KRX 실제 거래가 응답 없음(로그인 만료?) — 예비 규칙으로 새지 않게 멈춘다", flush=True)
        return 1

    progress = _OVERWRITE_PROGRESS_PATH if args.overwrite else _PROGRESS_PATH
    done = set(json.loads(progress.read_text())) if progress.exists() else set()
    wanted = {s.strip() for s in args.symbols.split(",") if s.strip()}
    paths = sorted(p for p in _OHLCV_DIR.glob("*.parquet")
                   if (not wanted or p.stem in wanted) and (bool(wanted) or p.stem not in done))
    if args.limit:
        paths = paths[:args.limit]

    def pause() -> None:
        wait = seconds_to_resume(datetime.now(_KST))
        if wait:
            progress.write_text(json.dumps(sorted(done)))
            print(f"[대기] 일일 동기화 구간 — {wait / 60:.0f}분 쉰다", flush=True)
            time.sleep(wait)

    by_symbol: dict[str, pl.DataFrame] | None = None
    if not wanted and paths:       # 전 종목: 날짜 단위로 한 번에 받는다
        all_days: set[str] = set()
        for p in paths:
            try:
                all_days.update(pl.read_parquet(p, columns=["date"])["date"].cast(pl.Datetime("us"))
                                .dt.strftime("%Y%m%d").to_list())
            except Exception as e:  # noqa: BLE001 — 날짜 칸이 문자열인 시험 파일(TEST_STOCK) 등은 뺀다
                print(f"[경고] {p.stem} 날짜를 읽지 못해 거래일 목록에서 뺀다: {type(e).__name__}", flush=True)
        print(f"[KRX] 거래일 {len(all_days):,}일 받기 시작", flush=True)
        long = collect_krx_days(sorted(all_days), pykrx_day_fetch, _DAY_CACHE_DIR, sleep=_KRX_SLEEP, pause=pause)
        by_symbol = {k[0]: v for k, v in long.partition_by("symbol", as_dict=True).items()}
        del long
        print(f"[KRX] {len(by_symbol):,}종목 받음 — parquet에 싣는다", flush=True)

    total_filled = no_data = total_rejected = fallbacks = 0
    t0 = time.time()
    for i, path in enumerate(paths, 1):
        pause()
        try:
            filled, left, rejected, fallback = _backfill_one(
                path, fetch, overwrite=args.overwrite,
                krx=None if by_symbol is None else _krx_of(by_symbol.pop(path.stem, None)))
            if by_symbol is None:
                time.sleep(_KRX_SLEEP)
        except Exception as e:  # noqa: BLE001 — 한 종목 실패가 전체를 멈추지 않는다(다음 실행이 다시 시도)
            print(f"[ERROR] {path.stem}: {e}", flush=True)
            continue
        total_filled += filled
        total_rejected += rejected
        fallbacks += fallback
        if filled == 0 and left and fallback and not rejected:
            no_data += 1      # KRX·KIS 모두 응답 없음 — 진행 기록에 넣지 않아 다음 실행이 다시 시도한다
        else:
            done.add(path.stem)
        if i % 50 == 0 or i == len(paths):
            progress.write_text(json.dumps(sorted(done)))
            print(f"[{i}/{len(paths)}] 채움 {total_filled:,}칸 · KIS 예비 {fallbacks}종목 · 예비에서 비움 {total_rejected:,}칸 · "
                  f"원주가 응답 없음 {no_data}종목 · {time.time() - t0:.0f}초", flush=True)
    progress.write_text(json.dumps(sorted(done)))
    print(f"완료: {len(paths)}종목, 채움 {total_filled:,}칸, KIS 예비 {fallbacks}종목, "
          f"예비에서 비움 {total_rejected:,}칸, 응답 없음 {no_data}종목")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
