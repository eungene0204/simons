"""관리종목 지정 이력(엔진 v16.59) — 그날 관리종목이었던 종목을 후보에서 뺀다.

정본: ``data/kr-administrative-issues.json`` — ``scripts/build_administrative_issue_history.py``가
KIND 공시 검색(거래소 시장조치 공시 '관리종목지정'·'관리종목 해제')에서 종목별 지정 구간을 만든다.
DART에는 2010년대 이후 지정·해제 공시가 넘어오지 않아(2015·2023년 3~4월 실측 0건) 쓰지 않는다.

구간 ``[start, end)``의 날짜는 이미 **적용 시작일**이다: 공시가 장 마감(15:30) 전이면 공시일,
이후면 다음 날(수집 스크립트가 정한다). 해제 공시가 없으면 ``end``는 null — 상장폐지까지 지정 상태다.
명단에 없는 종목은 지정 이력이 없는 종목으로 보고 남긴다(공시 이력이 정본이라 '모름'이 아니다).
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import pandas as pd

HISTORY_PATH = Path(__file__).resolve().parent.parent.parent / "data" / "kr-administrative-issues.json"


@lru_cache(maxsize=1)
def load_intervals() -> Dict[str, List[Tuple[pd.Timestamp, Optional[pd.Timestamp]]]]:
    """{심볼: [(적용 시작일, 해제 적용일 또는 None), ...]}."""
    payload = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
    out: Dict[str, List[Tuple[pd.Timestamp, Optional[pd.Timestamp]]]] = {}
    for symbol, spans in payload["intervals"].items():
        out[symbol] = [
            (pd.Timestamp(start), pd.Timestamp(end) if end else None) for start, end in spans
        ]
    return out


def history_start() -> str:
    """이력 수집 시작일(경고 문구용)."""
    return json.loads(HISTORY_PATH.read_text(encoding="utf-8"))["coverage_from"]


def allowed_panel(symbols: Sequence[str], index: pd.DatetimeIndex,
                  intervals: Optional[Dict[str, list]] = None) -> pd.DataFrame:
    """날짜×종목 bool 패널 — True=그날 관리종목이 아니다(후보 가능)."""
    intervals = load_intervals() if intervals is None else intervals
    panel = pd.DataFrame(True, index=index, columns=list(symbols), dtype=bool)
    for symbol in panel.columns:
        for start, end in intervals.get(symbol, ()):
            hit = index >= start
            if end is not None:
                hit &= index < end
            panel.loc[hit, symbol] = False
    return panel
