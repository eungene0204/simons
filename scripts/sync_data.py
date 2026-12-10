import os
import sys
import json
import argparse
import re
import time
from zoneinfo import ZoneInfo
import pandas as pd
import polars as pl
import pykrx.stock as pykrx
from tqdm import tqdm
from pathlib import Path
from datetime import datetime
import FinanceDataReader as fdr
from dotenv import load_dotenv

def _internal_headers() -> dict:
    """백엔드 내부·운영 변경 엔드포인트의 내부 토큰(backend/internal_auth.py, NFR-SEC-012)."""
    token = os.environ.get("INTERNAL_API_TOKEN", "").strip()
    return {"X-Internal-Token": token} if token else {}


def _notify_backend(event: str, **kwargs):
    """백엔드 서버에 동기화 이벤트를 알린다. 서버가 꺼져 있으면 조용히 무시한다."""
    try:
        import requests
        backend_url = os.environ.get("BACKEND_URL", "http://localhost:8000")
        requests.post(
            f"{backend_url}/internal/sync/event",
            json={"event": event, **kwargs},
            headers=_internal_headers(),
            timeout=3,
        )
    except Exception:
        pass


def _sync_listing_status_from_dart(days: int = 7) -> None:
    """DART 공시로 Stock.listingStatus를 갱신한다(백엔드 엔드포인트 위임, 원장 등록 없음)."""
    print(f"\nSyncing listing status from OpenDART notices (past {days} days)...")
    try:
        import requests as req_lib
        backend_url = os.environ.get("BACKEND_URL", "http://localhost:8000")
        resp = req_lib.get(f"{backend_url}/market/dart/notices", params={"days": days},
                           headers=_internal_headers(), timeout=60)
        payload = resp.json() if resp.status_code == 200 else {}
        notices = payload.get("notices") or []
        print(f"  DART 상장폐지 관련 공시 {len(notices)}건 발견")
        for notice in notices:
            print(f"  - [{notice.get('rcept_dt')}] {notice.get('corp_name')} "
                  f"({notice.get('stock_code')}): {notice.get('report_nm')}")
        status_updated = payload.get("status_updated") or {}
        if status_updated:
            print(f"  상장 상태 갱신 {len(status_updated)}건: {status_updated}")
        if not notices:
            print("  DART 상장폐지 공시 없음")
    except Exception as e:
        print(f"  [WARNING] DART 공시 동기화 실패: {e}")


def _now_kst() -> datetime:
    return datetime.now(KST)


# 한 번의 동기화에서 이 수를 넘겨 명부에서 사라지면 상폐가 아니라 조회 누락으로 본다.
# 실제 KRX 상장폐지는 하루 0~수 건이다.
MAX_AUTO_DELIST_PER_SYNC = 20


def _mark_delisted(symbol: str, name: str) -> bool:
    """상장폐지 원장에 등록한다(백엔드 경유 — 원장 쓰기 경로를 한 곳으로 유지).

    반환: 새로 등록됐으면 True(이미 있거나 실패면 False)."""
    try:
        import requests as req_lib
        backend_url = os.environ.get("BACKEND_URL", "http://localhost:8000")
        r = req_lib.post(f"{backend_url}/market/delist/{symbol}", json={"name": name},
                         headers=_internal_headers(), timeout=5)
        if r.status_code == 404:
            # 내부 토큰(INTERNAL_API_TOKEN)이 없거나 틀리면 보호 경로는 404다 — 조용히 넘기지 않는다.
            print(f"  [WARNING] 상장폐지 원장 등록 거부({symbol}): 404 — INTERNAL_API_TOKEN 설정을 확인하세요")
            return False
        return r.status_code == 200 and bool(r.json().get("added"))
    except Exception as e:
        print(f"  [WARNING] 상장폐지 원장 등록 실패({symbol}): {e}")
        return False

# Add root and backend to path
sys.path.append(os.getcwd())
sys.path.append(os.path.join(os.getcwd(), "backend"))

from backend.engine.data_fetcher import fetch_and_enrich, enrich_existing_parquet
from backend.engine.sector_mapper import get_sector_from_industry
from backend.engine.fundamental_fetcher import _read_cache
from backend.universe_history import (
    build_universe_sync_log_lines,
    load_universe_history,
    record_universe_sync,
)

KST = ZoneInfo("Asia/Seoul")

# 알려진 주요 종목 — sync 후 데이터 정합성 검증에 사용
KNOWN_STOCKS = {
    "000100": ("유한양행", "KOSPI"),
    "005930": ("삼성전자", "KOSPI"),
    "000660": ("SK하이닉스", "KOSPI"),
    "035420": ("NAVER", "KOSPI"),
    "005380": ("현대자동차", "KOSPI"),
    "068270": ("셀트리온", "KOSPI"),
    "035720": ("카카오", "KOSPI"),
    "207940": ("삼성바이오로직스", "KOSPI"),
    "323410": ("카카오뱅크", "KOSPI"),
    "373220": ("LG에너지솔루션", "KOSPI"),
}

_ALNUM_SYMBOL_RE = re.compile(r"^[0-9A-Z]{6}$")


def _is_krx_symbol(symbol: str) -> bool:
    return bool(_ALNUM_SYMBOL_RE.fullmatch(symbol or ""))


def fetch_etf_symbols() -> list[str]:
    """FinanceDataReader로 KRX 전체 ETF 종목 코드를 반환한다.

    pykrx get_etf_ticker_list가 불안정하므로 fdr을 primary로 사용한다.
    실패 시 빈 리스트를 반환한다.
    """
    try:
        df = fdr.StockListing('ETF/KR')
        symbols = [str(s).zfill(6) for s in df['Symbol'].dropna().tolist()]
        symbols = [s for s in symbols if _is_krx_symbol(s)]
        print(f"  FinanceDataReader ETF/KR: {len(symbols)}개")
        return symbols
    except Exception as e:
        print(f"  [WARNING] ETF 목록 조회 실패 (fdr): {e}")
        return []

def _fetch_kind_market(market_type: str, market_label: str) -> list[dict]:
    """KRX KIND 상장법인 목록에서 종목 정보를 가져온다.
    market_type: 'stockMkt'(KOSPI) or 'kosdaqMkt'(KOSDAQ)
    market_label: 'KOSPI' or 'KOSDAQ'
    """
    import requests
    import io
    url = "https://kind.krx.co.kr/corpgeneral/corpList.do"
    params = {"method": "download", "searchType": "13", "marketType": market_type}
    r = requests.get(url, params=params, timeout=15)
    r.encoding = "euc-kr"
    df = pd.read_html(io.StringIO(r.text))[0]

    result = []
    for _, row in df.iterrows():
        raw_code = str(row.get("종목코드", "")).strip()
        symbol = raw_code.zfill(6)
        name = str(row.get("회사명", "")).strip()
        industry = str(row.get("업종", "")).strip()
        if not symbol or not name:
            continue
        # KIND 원본은 영문 포함 6자리 KRX 코드도 내려주므로 그대로 유지한다.
        if not _is_krx_symbol(symbol):
            continue
        sector = get_sector_from_industry(symbol, industry, name)
        result.append({
            "symbol": symbol,
            "name": name,
            "market": market_label,
            "sector": sector,
            "industry": industry,
        })
    return result


def needs_fundamental_enrichment(parquet_path, symbol) -> bool:
    """이 종목의 parquet에 재무 보강이 필요한지.

    종합 펀더멘털(roa=신규 팩터 sentinel)이 이미 있고 캐시가 유효하면 건너뛴다
    (roe만 보면 구버전 컬럼만 가진 종목이 영구 스킵되어 신규 팩터가 안 채워진다).

    판정은 **마지막 행** 기준이다(2026-08-08). `notna().any()`로 보면 한 행이라도 값이
    있는 순간 영구 스킵되는데, OHLCV 갱신이 새로 붙인 봉은 재무 컬럼이 null이라
    (pykrx 응답에 없어 `pl.lit(None)`로 맞춘다) 그 null이 **캐시 만료(90일) 전까지
    채워지지 않았다** — 최근 구간의 재무 필터·랭킹이 종목에 따라 통째로 비는 원인이다.
    마지막 행을 보면 매 동기화가 그날 붙인 봉을 그 자리에서 메운다. 보강은 결측만
    채우므로(merge_fundamentals=기존 값 우선) 반복해도 기존 값을 덮지 않는다.
    """
    df_check = pd.read_parquet(parquet_path)
    has_roa = (
        "roa" in df_check.columns
        and not df_check.empty
        and pd.notna(df_check["roa"].iloc[-1])
    )
    return not (has_roa and _read_cache(symbol) is not None)


def sync_symbols(stocks_path):
    """Fetch latest KOSPI/KOSDAQ symbols and update korea-stocks.json.

    데이터 소스 우선순위:
    1. KRX KIND 상장법인 목록 (kind.krx.co.kr) — 공식 + 올바른 이름-코드 매핑
    2. FinanceDataReader StockListing — fallback
    """
    print("Fetching latest stock listings from KRX KIND...")
    new_list = []

    try:
        kospi_list = _fetch_kind_market("stockMkt", "KOSPI")
        kosdaq_list = _fetch_kind_market("kosdaqMkt", "KOSDAQ")
        new_list = kospi_list + kosdaq_list
        print(f"  KRX KIND: KOSPI={len(kospi_list)}, KOSDAQ={len(kosdaq_list)}")
    except Exception as e:
        print(f"  KRX KIND 실패: {e}")
        print("  Falling back to pykrx StockListing...")
        try:
            for market_code, market_label in (("KOSPI", "KOSPI"), ("KOSDAQ", "KOSDAQ")):
                tickers = pykrx.get_market_ticker_list(market=market_code)
                for ticker in tickers:
                    name = pykrx.get_market_ticker_name(ticker)
                    if not name:
                        continue
                    sector = get_sector_from_industry(ticker, "", name)
                    new_list.append({
                        "symbol": ticker,
                        "name": name,
                        "market": market_label,
                        "sector": sector,
                        "industry": "",
                    })
        except Exception as e2:
            print(f"  pykrx StockListing도 실패: {e2}")

    if not new_list:
        return [], [], []

    # Compare with existing
    existing_stocks = []
    if os.path.exists(stocks_path):
        with open(stocks_path, 'r', encoding='utf-8') as f:
            existing_stocks = json.load(f)

    existing_symbols = {s['symbol'] for s in existing_stocks}
    new_symbols_set = {s['symbol'] for s in new_list}
    new_symbols_found = [s for s in new_list if s['symbol'] not in existing_symbols]
    delisted_symbols = [s for s in existing_stocks if s['symbol'] not in new_symbols_set]

    if new_symbols_found:
        print(f"Found {len(new_symbols_found)} new symbols!")
        for ns in new_symbols_found[:5]:
            print(f"  - {ns['name']} ({ns['symbol']})")
        if len(new_symbols_found) > 5:
            print("  ...")

    if delisted_symbols:
        print(f"Found {len(delisted_symbols)} delisted/removed symbols!")
        for ds in delisted_symbols[:5]:
            print(f"  - {ds['name']} ({ds['symbol']})")
        if len(delisted_symbols) > 5:
            print("  ...")

    # Atomic write (tmp → rename)
    tmp_path = stocks_path + ".tmp"
    with open(tmp_path, 'w', encoding='utf-8') as f:
        json.dump(new_list, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, stocks_path)

    print(f"Updated {stocks_path} with {len(new_list)} symbols.")
    return new_list, new_symbols_found, delisted_symbols

def _fetch_ohlcv_pykrx(symbol: str, start: str) -> pd.DataFrame:
    """pykrx로 start~오늘까지 OHLCV를 조회해 표준 컬럼명으로 반환한다.

    숫자+알파벳 혼합 KRX 코드(예: 0007C0)도 지원한다.
    반환 컬럼: date, open, high, low, close, volume, change
    """
    today = datetime.now(KST).strftime("%Y%m%d")
    start_str = start.replace("-", "")
    df = pykrx.get_market_ohlcv_by_date(start_str, today, symbol)
    if df is None or df.empty:
        return pd.DataFrame()
    df = df.reset_index()
    col_map = {
        "날짜": "date", "시가": "open", "고가": "high",
        "저가": "low", "종가": "close", "거래량": "volume", "등락률": "change",
    }
    df = df.rename(columns=col_map)
    df["date"] = pd.to_datetime(df["date"])
    for col in ["open", "high", "low", "close", "volume", "change"]:
        if col in df.columns:
            df[col] = df[col].astype(float)
    return df


_MCAP_SNAPSHOT_CACHE: dict = {}


def _market_cap_snapshot(date_str: str) -> dict:
    """해당 일자 전 시장 시가총액(원) 스냅샷 {symbol: 시가총액}. 실패는 빈 dict 캐시.

    날짜별 1콜을 전 심볼이 공유한다 — 하루 sync에 새 봉 날짜는 1~2개뿐이라 실질
    추가 호출도 1~2회다. 실패한 날짜의 시총은 null로 남고, 이후 재무 보강의
    add_market_cap(gap-fill 근사)이 폴백으로 메운다.
    """
    if date_str not in _MCAP_SNAPSHOT_CACHE:
        try:
            snap = pykrx.get_market_cap_by_ticker(date_str, market="ALL")
            ok = snap is not None and not snap.empty and "시가총액" in snap.columns
            _MCAP_SNAPSHOT_CACHE[date_str] = snap["시가총액"].to_dict() if ok else {}
        except Exception as e:
            print(f"[WARNING] market cap snapshot {date_str} failed: {e}")
            _MCAP_SNAPSHOT_CACHE[date_str] = {}
    return _MCAP_SNAPSHOT_CACHE[date_str]


def _readjust_new_corporate_actions(df_combined: pl.DataFrame, symbol: str, last_date) -> pl.DataFrame:
    """새로 붙인 봉에 기업 행위(무상증자·분할·병합)가 있으면 그 이전 가격을 소급 조정한다.

    새 봉만 덧붙이면 기업 행위 이전 가격이 조정되지 않은 채 남는다(2026-11-28 사고: 가온전선
    1.8배 무상증자가 하루 -42%로 남아 백테스트 손익을 왜곡, 2026-06 이후 156종목). 판정·조정은
    backend/engine/corporate_action_adjust — KIS 수정주가가 확인할 때만 조정(못 부르면 보고만).
    """
    from backend.engine.corporate_action_adjust import kis_step_factory, readjust
    try:
        pdf = df_combined.to_pandas()
        start_row = int((pd.to_datetime(pdf["date"]) < pd.Timestamp(last_date)).sum())
        kis_step = None
        try:
            from backend.scripts.resync_kis_adjusted import _fetch_window
            kis_step = kis_step_factory(_fetch_window)
        except Exception as e:  # noqa: BLE001 — KIS가 없으면 조정하지 않는다(보고만)
            print(f"[WARNING] KIS adjusted unavailable ({e}); corporate action left for engine safety net")
        out, report = readjust(pdf, symbol, kis_step, start_row=max(1, start_row))
        for r in report:
            print(f"[INFO] corporate action {symbol}: {r}")
        if not any(r["applied"] for r in report):
            return df_combined
        return pl.from_pandas(out).cast(df_combined.schema, strict=False).select(df_combined.columns)
    except Exception as e:  # noqa: BLE001 — 조정 실패가 일일 갱신을 막지 않는다(엔진 안전장치가 남음)
        print(f"[WARNING] corporate action readjust failed for {symbol}: {e}")
        return df_combined


def _raw_closes_for_new_rows(symbol: str, df_new_pd: pd.DataFrame, last_date, old_raw_at_last,
                             fetch_kis=None, fetch_krx=None) -> list:
    """새 봉의 실제 종가(raw_close, 원, v16.60). pykrx close는 수정주가라 그대로 쓸 수 없다.

    - 마지막 저장일(last_date) 행: 이미 저장된 값을 그대로 둔다(덮지 않는다).
    - 새 날짜가 하루뿐이면 그 봉은 조회 시점의 최신 봉이라 수정 계수가 1 → close가 곧 실제 종가.
    - 새 날짜가 여럿이면(동기화를 건너뛴 날) 그 사이 기업 행위로 앞 봉이 조정됐을 수 있어
      KRX 실제 거래가(adjusted=False)를 쓴다(백필과 같은 방식). KRX가 응답하지 않는 종목만
      close × KIS 수정 배수 예비 규칙. 못 구한 날은 값 없음(필터는 그 날 종목을 뺀다).
    """
    dates = pd.to_datetime(df_new_pd["date"])
    cutoff = pd.Timestamp(last_date)
    new_mask = dates > cutoff
    raw: dict = {}
    if new_mask.sum() == 1:
        raw = {dates[new_mask].iloc[0].strftime("%Y%m%d"): float(df_new_pd.loc[new_mask, "close"].iloc[0])}
    elif new_mask.sum() > 1:
        try:
            from backend.scripts.backfill_raw_close import (kis_raw_and_ratio, krx_raw_closes,
                                                            pykrx_raw_close_fetch, raw_closes_on_close_basis)
            start, end = dates[new_mask].min().strftime("%Y%m%d"), dates.max().strftime("%Y%m%d")
            raw = krx_raw_closes(symbol, start, end, fetch_krx or pykrx_raw_close_fetch)
            if not raw:
                if fetch_kis is None:
                    from backend.scripts.resync_kis_adjusted import _fetch_window as fetch_kis
                kis = kis_raw_and_ratio(symbol, start, end,
                                        lambda s, a, b, adj: fetch_kis(s, a, b, adjusted=adj))
                days = [d.strftime("%Y%m%d") for d in dates[new_mask]]
                raw, _ = raw_closes_on_close_basis(days, df_new_pd.loc[new_mask, "close"].tolist(), kis)
        except Exception as e:  # noqa: BLE001 — 실제 종가를 못 받아도 가격 갱신은 막지 않는다
            print(f"[WARNING] raw close unavailable for {symbol}: {e}")
    out = []
    for d in dates:
        if d <= cutoff:
            out.append(old_raw_at_last if d == cutoff else None)
        else:
            out.append(raw.get(d.strftime("%Y%m%d")))
    return out


def update_ohlcv_incremental(symbol, data_dir):
    """Update parquet file with latest data if exists, else full download.

    pykrx를 사용해 숫자 전용 코드와 숫자+알파벳 혼합 코드 모두 지원한다.
    """
    file_path = os.path.join(data_dir, f"{symbol}.parquet")

    if not os.path.exists(file_path):
        return fetch_and_enrich(symbol, data_dir)

    try:
        df_old = pl.read_parquet(file_path)
        last_date = df_old["date"].max()
        if isinstance(last_date, str):
            last_date = datetime.strptime(last_date, "%Y-%m-%d")

        df_new_pd = _fetch_ohlcv_pykrx(symbol, start=last_date.strftime("%Y-%m-%d"))
        if df_new_pd.empty:
            return True  # Already up to date

        # 새 봉의 실측 시가총액(억원) — 근사(종가×현재 주식수)가 아닌 당일 실제 값.
        # 스냅샷에 없는 심볼(ETF 등)·실패 날짜는 null → add_market_cap 폴백이 메운다.
        caps = [
            _market_cap_snapshot(d.strftime("%Y%m%d")).get(symbol)
            for d in df_new_pd["date"]
        ]
        df_new_pd["market_cap"] = pd.Series(
            [c / 1e8 if c else None for c in caps], dtype=float
        )

        if "raw_close" not in df_old.columns:
            df_old = df_old.with_columns(pl.lit(None).cast(pl.Float64).alias("raw_close"))
        old_at_last = df_old.filter(pl.col("date") == df_old["date"].max())["raw_close"]
        df_new_pd["raw_close"] = pd.Series(
            _raw_closes_for_new_rows(symbol, df_new_pd, last_date,
                                     old_at_last[0] if len(old_at_last) else None),
            dtype=float,
        )

        df_new = pl.from_pandas(df_new_pd)
        df_old = df_old.with_columns(pl.col("date").cast(pl.Datetime("us")))
        df_new = df_new.with_columns(pl.col("date").cast(pl.Datetime("us")))

        # pykrx 응답에는 재무/섹터 컬럼이 없으므로 기존 parquet 컬럼 기준으로 맞춤
        for col in df_old.columns:
            if col not in df_new.columns:
                df_new = df_new.with_columns(pl.lit(None).cast(df_old[col].dtype).alias(col))
        df_new = df_new.select(df_old.columns)

        df_combined = (
            pl.concat([df_old, df_new])
            .unique(subset=["date"], keep="last")
            .sort("date")
        )
        df_combined = _readjust_new_corporate_actions(df_combined, symbol, last_date)
        df_combined.write_parquet(file_path)
        return True

    except Exception as e:
        print(f"[WARNING] Failed to update {symbol} incrementally: {e}")
        print(f"[INFO] Attempting full re-download for {symbol}...")
        try:
            if os.path.exists(file_path):
                os.remove(file_path)
            return fetch_and_enrich(symbol, data_dir)
        except Exception as e2:
            print(f"[ERROR] Full re-download failed for {symbol}: {e2}")
            return False

def validate_stock_list(stocks: list) -> list[str]:
    """알려진 주요 종목을 기준으로 데이터 정합성을 검증한다. 문제 목록을 반환한다."""
    stock_map = {s['symbol']: s for s in stocks}
    warnings = []
    for code, (expected_name_part, expected_market) in KNOWN_STOCKS.items():
        entry = stock_map.get(code)
        if entry is None:
            warnings.append(f"[MISSING] {code} ({expected_name_part}) 누락")
        elif entry['market'] != expected_market:
            warnings.append(f"[MARKET]  {code} 시장 오류: expected={expected_market}, got={entry['market']}")
        elif expected_name_part not in entry['name']:
            warnings.append(f"[NAME]    {code} 이름 불일치: expected≈{expected_name_part}, got={entry['name']}")
    return warnings


def main(argv=None):
    # .env 로드는 실행 시점에만(import 부작용으로 전역 env를 오염시키지 않도록).
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    parser = argparse.ArgumentParser(description="Sync Korean stock data")
    parser.add_argument(
        "--symbols-only",
        action="store_true",
        help="종목 목록(korea-stocks.json)만 업데이트하고 OHLCV 다운로드는 건너뜀",
    )
    args = parser.parse_args(argv)

    base_dir = Path(os.getcwd())
    stocks_path = base_dir / "data" / "korea-stocks.json"
    data_dir = base_dir / "data" / "ohlcv"

    if not data_dir.exists():
        data_dir.mkdir(parents=True)

    _notify_backend("start")

    # 1. Sync Symbols
    stocks, new_symbols, delisted_symbols = sync_symbols(str(stocks_path))

    if not stocks:
        print("[WARNING] Symbol sync failed. Falling back to existing korea-stocks.json...")
        if stocks_path.exists():
            with open(stocks_path, 'r', encoding='utf-8') as f:
                stocks = json.load(f)
            new_symbols = []
            delisted_symbols = []
            symbol_sync_ok = False
        else:
            print("[ERROR] No existing stock list found. Aborting.")
            return 1
    else:
        symbol_sync_ok = True

    # 2. Validate
    warnings = validate_stock_list(stocks)
    if warnings:
        print(f"\n[WARN] 데이터 검증 경고 {len(warnings)}건:")
        for w in warnings:
            print(f"  {w}")
    else:
        print("[OK] 주요 종목 검증 통과")

    now_kst = _now_kst()
    kospi_count = sum(1 for s in stocks if s.get("market") == "KOSPI")
    kosdaq_count = sum(1 for s in stocks if s.get("market") == "KOSDAQ")
    history_entry = record_universe_sync(
        date=now_kst.strftime("%Y-%m-%d"),
        synced_at=now_kst.isoformat(),
        total_count=len(stocks),
        kospi_count=kospi_count,
        kosdaq_count=kosdaq_count,
        added=new_symbols,
        delisted=delisted_symbols,
    )
    print(
        "[OK] 유니버스 이력 기록 완료 "
        f"({history_entry['date']} total={history_entry['totalCount']}, "
        f"added={history_entry['addedCount']}, delisted={history_entry['delistedCount']})"
    )
    for line in build_universe_sync_log_lines(history_entry, load_universe_history()):
        print(line)

    # 2.5. 상장폐지 원장 자동 등록 — KRX 명부에서 사라진 종목(= 폐지 '완료')만 등록한다.
    #      원장에 오르면 시세 조회가 provider 체인 진입 전에 끊기고 가상계좌 평가가 0원이
    #      되므로, 아직 상장 상태인 거래정지·심사·폐지결정 단계는 절대 담지 않는다
    #      (그 단계들은 Stock.listingStatus가 표현한다 — FR-VM-068b).
    if symbol_sync_ok and delisted_symbols:
        if len(delisted_symbols) > MAX_AUTO_DELIST_PER_SYNC:
            # 한 번의 동기화에서 수십 종목이 한꺼번에 사라지는 일은 실제 상폐가 아니라
            # KRX 조회 누락이다 — 대량 오등록은 시세를 통째로 끊으므로 등록하지 않는다.
            print(f"  [WARNING] 명부 이탈 {len(delisted_symbols)}건 — 상한"
                  f"({MAX_AUTO_DELIST_PER_SYNC}) 초과로 상장폐지 원장 자동 등록을 건너뜁니다"
                  " (KRX 조회 누락 의심). 실제 상폐면 관리자 등록으로 처리하세요.")
        else:
            registered = []
            for ds in delisted_symbols:
                if _mark_delisted(ds["symbol"], ds.get("name", "")):
                    registered.append({"symbol": ds["symbol"], "name": ds.get("name", "")})
                    print(f"  → 상장폐지 원장 등록: {ds.get('name', '')} ({ds['symbol']})")
            if registered:
                _notify_backend("delist_registered", delisted_symbols=registered)

    # 3. DART 공시 → 상장 상태(거래정지·심사·상장폐지 결정) 갱신
    #
    # 여기서 상장폐지 원장(data/delisted-stocks.json)에 등록하지 않는다. 원장은 시세 조회를
    # 통째로 끊고 0원 평가를 유발하는 '폐지 완료' 표식이고, 공시가 말하는 결정·정리매매는
    # 아직 상장 상태이기 때문이다(정리매매 기간엔 매도할 수 있어야 한다). 확정 판정도 여기서
    # 다시 하지 않는다 — 낱말 목록 사본이 정본(engine.listing_status.is_confirmed_delisting)과
    # 갈라져 '절차 미진행' 공시를 폐지로 등록하던 사고가 있었다(2026-09-16). 판정과 상태 반영은
    # 백엔드 엔드포인트 한 곳에서 한다.
    _sync_listing_status_from_dart()

    if args.symbols_only:
        print(f"\n[--symbols-only] OHLCV 동기화 건너뜀. 종목 목록 업데이트 완료 ({len(stocks)}개)")
        if not symbol_sync_ok:
            print("[ERROR] 종목 목록 실시간 갱신 실패: 기존 korea-stocks.json으로 폴백했습니다.")
            return 2
        return 0

    # 4. Sync OHLCV (일반 종목)
    print(f"Starting OHLCV synchronization for {len(stocks)} symbols...")
    success_count = 0
    fail_count = 0

    for s in tqdm(stocks, desc="Updating OHLCV"):
        symbol = s['symbol']
        if update_ohlcv_incremental(symbol, str(data_dir)):
            success_count += 1
        else:
            fail_count += 1

    # 4b. Sync ETF OHLCV (Korea ETF — KIND API에 미포함되어 별도 처리)
    print("\nFetching ETF symbol list...")
    etf_symbols = fetch_etf_symbols()
    etf_success, etf_fail = 0, 0
    if etf_symbols:
        print(f"Starting ETF OHLCV synchronization for {len(etf_symbols)} ETFs...")
        for sym in tqdm(etf_symbols, desc="Updating ETF OHLCV"):
            if update_ohlcv_incremental(sym, str(data_dir)):
                etf_success += 1
            else:
                etf_fail += 1
    else:
        print("[WARNING] ETF 목록 조회 실패 — ETF OHLCV 업데이트 건너뜀")

    # 5. Fundamental Enrichment (EPS/BPS/PER/PBR/ROE)
    #    캐시 미보유 또는 만료된 종목만 네트워크 요청, 나머지는 캐시 사용
    print(f"\nStarting fundamental enrichment for {len(stocks)} symbols...")
    fund_success, fund_fail, fund_skip = 0, 0, 0

    for s in tqdm(stocks, desc="Enriching fundamentals"):
        symbol = s['symbol']
        parquet_path = os.path.join(str(data_dir), f"{symbol}.parquet")
        if not os.path.exists(parquet_path):
            fund_skip += 1
            continue

        try:
            if not needs_fundamental_enrichment(parquet_path, symbol):
                fund_skip += 1
                continue
        except Exception:
            pass

        try:
            if enrich_existing_parquet(symbol, str(data_dir)):
                fund_success += 1
            else:
                fund_fail += 1
        except Exception:
            fund_fail += 1

        time.sleep(0.3)

    print(f"Fundamental Enrichment Summary:")
    print(f"- Success: {fund_success}")
    print(f"- Failed: {fund_fail}")
    print(f"- Skipped (already up-to-date): {fund_skip}")

    # 6. 시장지수(코스피·코스닥) 일봉 갱신 — 토스 Open API 최근 200봉 upsert(파일이 없으면 전체 백필).
    #    OHLCV와 별개 저장소(data/index)라 실패해도 종목 갱신 결과에는 영향이 없다.
    import subprocess
    print("\nUpdating market index history (data/index)...")
    idx_result = subprocess.run(
        [sys.executable, "backend/scripts/backfill_index_history.py"],
        capture_output=True, text=True,
    )
    for line in (idx_result.stdout or "").strip().splitlines()[-4:]:
        print(f"  {line}")
    if idx_result.returncode != 0:
        print(f"[WARNING] 시장지수 갱신 실패 (exit {idx_result.returncode}): "
              f"{(idx_result.stderr or '').strip()[-300:]}")

    # 6-0. 매크로 시계열(VIX·환율·금리 등, data/macro) 갱신 — 야후·FRED 전체 이력 교체(v16.31).
    print("\nUpdating macro series (data/macro)...")
    macro_result = subprocess.run(
        [sys.executable, "backend/scripts/sync_macro_series.py"],
        capture_output=True, text=True,
    )
    for line in (macro_result.stdout or "").strip().splitlines()[-4:]:
        print(f"  {line}")
    if macro_result.returncode != 0:
        print(f"[WARNING] 매크로 시계열 갱신 실패 (exit {macro_result.returncode}): "
              f"{(macro_result.stderr or '').strip()[-300:]}")

    # 6-1. 지수 구성종목 명부(KOSPI200·KOSDAQ150) 갱신 + 시점별 명단 이력에 오늘의 관측 덧붙이기.
    #      KIS 종목마스터(인증 없음)라 KRX처럼 막히지 않는다. 실패해도 기존 명부·이력은 그대로다.
    print("\nUpdating index rosters and membership history (data/index-membership)...")
    roster_result = subprocess.run(
        [sys.executable, "backend/scripts/build_index_rosters.py"],
        capture_output=True, text=True,
    )
    for line in (roster_result.stdout or "").strip().splitlines()[-4:]:
        print(f"  {line}")
    if roster_result.returncode != 0:
        print(f"[WARNING] 지수 명부 갱신 실패 (exit {roster_result.returncode}): "
              f"{(roster_result.stderr or roster_result.stdout or '').strip()[-300:]}")

    # 7. 잔차 반전 시그널 사전계산 캐시(data/factor_cache) — 가격·지수가 확정된 뒤에 만든다.
    #    캐시는 데이터 지문이 맞을 때만 쓰이므로 실패해도 백테스트 결과는 같다(그 자리 계산으로 느려질 뿐).
    print("\nBuilding residual factor cache (data/factor_cache)...")
    factor_result = subprocess.run(
        [sys.executable, "backend/scripts/build_residual_factor_cache.py"],
        capture_output=True, text=True,
    )
    for line in (factor_result.stdout or "").strip().splitlines()[-2:]:
        print(f"  {line}")
    if factor_result.returncode != 0:
        print(f"[WARNING] 잔차 반전 시그널 캐시 구축 실패 (exit {factor_result.returncode}): "
              f"{(factor_result.stderr or '').strip()[-300:]}")

    print(f"\nFinal Summary:")
    print(f"- Total Stocks: {len(stocks)}")
    print(f"- New symbols added: {len(new_symbols)}")
    print(f"- Delisted symbols removed: {len(delisted_symbols)}")
    print(f"- OHLCV Update Success: {success_count}")
    print(f"- OHLCV Update Failure: {fail_count}")
    print(f"- ETF OHLCV Success: {etf_success}, Failed: {etf_fail} (total ETFs: {len(etf_symbols)})")
    print(f"- Fundamental Enriched: {fund_success}, Failed: {fund_fail}, Skipped: {fund_skip}")

    _notify_backend(
        "end",
        date=history_entry["date"],
        total=len(stocks),
        kospi=kospi_count,
        kosdaq=kosdaq_count,
        new_symbols=len(new_symbols),
        added_symbols=new_symbols,
        delisted_symbols=delisted_symbols,
        success=success_count,
        fail=fail_count,
        fundamental_success=fund_success,
        fundamental_fail=fund_fail,
        fundamental_skip=fund_skip,
    )

    if not symbol_sync_ok:
        print("[ERROR] 종목 목록 실시간 갱신 실패: 기존 korea-stocks.json으로 OHLCV만 갱신했습니다.")
        return 2

    return 0

if __name__ == "__main__":
    raise SystemExit(main())
