"""미조정 기업 행위(무상증자·분할·병합) 소급 조정 — parquet 가격 열의 연속성 수리.

배경(2026-11-28, 무인 실행 결함 160b0102): 일일 갱신(scripts/sync_data.py)은 마지막 날짜
이후의 새 봉만 덧붙여, 기업 행위가 생겨도 그 이전 가격을 다시 조정하지 않았다. 가온전선
(000500)은 2026-06-29 1.8배 무상증자 뒤 06-26 종가 329,000원 → 06-29 190,600원으로 하루
-42%가 남았고, 엔진 안전장치(하루 -45% 초과만 조정)도 못 잡았다. 2026-06 이후 156종목.

판정(결정론): 거래소가 주는 그날 등락률(`change`)은 조정된 기준가 대비라, 종가 비율과 크게
어긋나는 날이 곧 과거 가격이 조정되지 않은 날이다. `change` 단위는 파일·기간마다 퍼센트(4.26)
또는 비율(0.0426)로 섞여 있어 둘 중 하나라도 맞으면 정상으로 본다.

조정 비율은 KIS 수정주가(FID_ORG_ADJ_PRC=0)의 사건 전날·당일 종가로 정확히 구하고, **KIS가
확인하고 거래소 등락률 비율과 5% 안에서 같을 때만** 조정한다. KIS가 비율 1을 주거나(이미 올바른
가격 — 등락률 칸만 이상), 두 비율이 어긋나거나, KIS를 못 부르면 조정하지 않고 보고만 한다(엔진
불러오기 안전장치가 남는다). 조정은 사건일 이전 행의 시가·고가·저가·종가(× 비율)와 거래량
(÷ 비율)만 바꾸고 행·재무·시가총액·PER·PBR 등 다른 칸은 건드리지 않는다(시가총액·PER·PBR은
당시 실제 값이라 조정 대상이 아니다).
"""
from __future__ import annotations

from typing import Callable, List, Optional, Tuple

import numpy as np
import pandas as pd

PRICE_COLS = ("open", "high", "low", "close")
MISMATCH_TOL = 0.05      # 종가 비율과 등락률이 5% 넘게 어긋나면 미조정 기업 행위
KIS_NOOP_TOL = 0.01      # KIS 비율이 1±1%면 기업 행위가 아니다(데이터 오류 — 손대지 않음)
AGREE_TOL = 0.05         # KIS 비율과 거래소 등락률 비율이 5% 안에서 같아야 조정한다

# (종목, 사건 전날, 사건일, 전날 원 종가, 당일 원 종가) → 비율 = (전날 KIS 종가 ÷ 원 종가) ÷ (당일 같은 값)
KisStep = Callable[[str, pd.Timestamp, pd.Timestamp, float, float], Optional[float]]


def _implied_ratio(raw: float, change: float) -> Optional[float]:
    """등락률이 가리키는 (원 종가 비율 ÷ 기준가 비율). 퍼센트·비율 해석 중 1에 가까운 쪽."""
    best = None
    for implied in (1.0 + change / 100.0, 1.0 + change):
        if implied <= 0.6:          # 하한가(-30%) 밖 해석은 버린다
            continue
        ratio = raw / implied
        if best is None or abs(ratio - 1.0) < abs(best - 1.0):
            best = ratio
    return best


def detect_unadjusted_events(df: pd.DataFrame, start_row: int = 1) -> List[Tuple[int, float]]:
    """(행 번호, 등락률이 가리키는 조정 비율) — 종가 비율과 등락률이 어긋나는 날."""
    if "change" not in df.columns or "close" not in df.columns:
        return []
    close = df["close"].to_numpy(dtype=float)
    change = df["change"].to_numpy(dtype=float)
    events = []
    for i in range(max(1, start_row), len(df)):
        prev, cur, ch = close[i - 1], close[i], change[i]
        if not (prev > 0 and cur > 0 and np.isfinite(ch)):
            continue
        ratio = _implied_ratio(cur / prev, ch)
        if ratio is not None and abs(ratio - 1.0) > MISMATCH_TOL:
            events.append((i, ratio))
    return events


def _status(step: Optional[float], implied: float) -> str:
    """조정 여부 — KIS가 확인하고 거래소 비율과 맞을 때만 조정한다(2026-11-28 전수 dry-run:
    등락률만 어긋난 654건 중 460건은 KIS 기준 이미 올바른 가격이었고, 10건은 두 비율의 방향까지
    달랐다 — 등락률만 믿고 조정하면 멀쩡한 이력을 망친다)."""
    if step is None or not np.isfinite(step) or step <= 0:
        return "kis_unavailable"
    if abs(step - 1.0) <= KIS_NOOP_TOL:
        return "kis_noop"
    if abs(step / implied - 1.0) > AGREE_TOL:
        return "kis_disagree"
    return "applied"


def readjust(df: pd.DataFrame, symbol: str, kis_step: Optional[KisStep] = None,
             start_row: int = 1) -> Tuple[pd.DataFrame, List[dict]]:
    """미조정 사건을 뒤에서부터 소급 조정한 사본과 사건별 보고를 돌려준다.

    뒤 사건부터 처리해야 앞 사건의 비율을 구할 때 이미 반영된 뒤쪽 조정이 양쪽에 같이 들어가
    상쇄된다(KIS 값은 모든 뒤쪽 조정을 포함한다)."""
    out = df.copy().reset_index(drop=True)
    for c in (*PRICE_COLS, "volume"):
        if c in out.columns:
            out[c] = out[c].astype(float)
    report: List[dict] = []
    events = detect_unadjusted_events(out, start_row)
    for i, implied in reversed(events):
        prev_date, day = pd.Timestamp(out.at[i - 1, "date"]), pd.Timestamp(out.at[i, "date"])
        step = None
        if kis_step is not None:
            try:
                step = kis_step(symbol, prev_date, day,
                                float(out.at[i - 1, "close"]), float(out.at[i, "close"]))
            except Exception:
                step = None
        status = _status(step, implied)
        rec = {"symbol": symbol, "date": day.strftime("%Y-%m-%d"),
               "implied": round(float(implied), 6),
               "step": None if step is None else round(float(step), 6),
               "status": status, "applied": status == "applied"}
        report.append(rec)
        if status != "applied":
            continue
        for c in PRICE_COLS:
            if c in out.columns:
                out.loc[: i - 1, c] = out.loc[: i - 1, c] * step
        if "volume" in out.columns:
            out.loc[: i - 1, "volume"] = out.loc[: i - 1, "volume"] / step
    return out, report


def kis_step_factory(fetch_window: Callable[[str, str, str], list]) -> KisStep:
    """KIS 일봉 조회 함수로 사건 비율을 구하는 함수를 만든다(사건 앞뒤 2주 창 1회 조회)."""
    def step(symbol: str, prev_date: pd.Timestamp, day: pd.Timestamp,
             prev_close: float, day_close: float) -> Optional[float]:
        d0 = (prev_date - pd.Timedelta(days=14)).strftime("%Y%m%d")
        d1 = (day + pd.Timedelta(days=3)).strftime("%Y%m%d")
        rows = {o.get("stck_bsop_date"): o for o in fetch_window(symbol, d0, d1) or []}
        p = rows.get(prev_date.strftime("%Y%m%d"))
        d = rows.get(day.strftime("%Y%m%d"))
        if not p or not d:
            return None
        kp, kd = float(p["stck_clpr"]), float(d["stck_clpr"])
        if kp <= 0 or kd <= 0 or prev_close <= 0 or day_close <= 0:
            return None
        return (kp / prev_close) / (kd / day_close)
    return step
