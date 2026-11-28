"""1주 값이 종목 몫보다 비싼 후보의 빈자리를 다음 후보로 채운다(엔진 v16.53).

배경(2026-11-26 속설 무인 실행, 결함 d04ebc38): 500만원·10종목에서 1주가 종목당 몫(50만원)보다
비싼 상위 후보(SK하이닉스 등)를 루프가 '편입'으로 세어, 체결은 0주인데 그 자리가 20거래일
비었다(10종목 중 4종목만 매수). 사용자 결정(11-28): 다음 후보로 채운다.
"""
from __future__ import annotations

import pandas as pd
import pytest

from engine.simulator import Simulator

_OPTS = {"execution_type": "same_close", "fee_rate": 0, "slippage_rate": 0}


def _frames(prices: dict, n=6):
    idx = pd.date_range("2024-01-01", periods=n, freq="D")
    px = pd.DataFrame({s: float(p) for s, p in prices.items()}, index=idx)
    ents = pd.DataFrame(True, index=idx, columns=list(prices))
    exts = pd.DataFrame(False, index=idx, columns=list(prices))
    syms = list(prices)
    rank = pd.DataFrame({s: float(len(syms) - k) for k, s in enumerate(syms)}, index=idx)
    return px, ents, exts, rank


def _risk(**extra):
    base = {"max_positions": 2, "init_cash": 1_000_000.0, "allocation_type": "equal",
            "entry_signal_driven": True, "max_holding_days": 20}
    base.update(extra)
    return base


def _held(pf) -> set:
    shares = pf.assets().iloc[0]
    return {s for s, q in shares.items() if q > 0}


def test_unaffordable_top_candidate_is_replaced_by_next():
    """종목당 몫 50만원 — 1주 80만원인 1순위 A는 건너뛰고 B·C로 두 자리를 채운다."""
    px, ents, exts, rank = _frames({"A": 800_000, "B": 10_000, "C": 10_000})
    sim = Simulator()
    pf = sim.run(px, px, ents, exts, _risk(), _OPTS, rank_df=rank)
    assert _held(pf) == {"B", "C"}
    assert sim.unaffordable_skips > 0


def test_result_unchanged_when_every_entry_fills():
    """모든 진입이 체결되면 재실행 없이 종전 결과 그대로(건너뛴 후보 0)."""
    px, ents, exts, rank = _frames({"A": 100_000, "B": 10_000, "C": 10_000})
    sim = Simulator()
    pf = sim.run(px, px, ents, exts, _risk(), _OPTS, rank_df=rank)
    assert _held(pf) == {"A", "B"}
    assert sim.unaffordable_skips == 0
