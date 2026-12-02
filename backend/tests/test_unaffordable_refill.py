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


class _StubPf:
    def __init__(self, nav):
        self._nav = nav

    def value(self):
        return pd.Series(self._nav)


class _ScriptedSim(Simulator):
    """회차 결과를 대본대로 돌려주는 시뮬레이터 — 재실행 수렴 판정(_run_once)만 시험한다.

    매 회차: 진입 칸 (0,0) 하나가 미체결로 남는다. 목표 비중 0.1, 체결가 price,
    자산 nav=1,000,000 → 1주 값이 몫(100,000)을 넘는지는 price가 정한다.
    """

    def __init__(self, price):
        super().__init__()
        self.passes = 0
        self._price = price

    def _run_once_pass(self, *args, nav_hint=None, **kwargs):
        import numpy as np
        self.passes += 1
        self._entry_cells = [(0, 0)]
        self._entry_targets = np.array([[0.1]])
        self._entry_prices = np.array([[float(self._price)]])
        self._entry_buy_fee = 0.0
        self.unaffordable_skips = 1 if nav_hint is not None else 0
        return _StubPf([1_000_000.0])

    def _unfilled_entry_cells(self, pf):
        return list(self._entry_cells)


def test_refill_stops_when_remaining_unfilled_are_affordable():
    """2회차 뒤 남은 미체결이 실제 자산으로 1주를 살 수 있는 칸뿐이면(현금 부족 등) 멈춘다.

    2026-12-02 실측: KOSDAQ 1,835종목·비중 조정 리밸런싱 전략에서 미체결 132→69→65→64로
    줄지 않는데 상한(4회차)까지 전체 시뮬레이션을 반복해 시뮬레이션만 18초가 걸렸다.
    """
    sim = _ScriptedSim(price=50_000)       # 몫 100,000 ≥ 1주 50,000 — 건너뛰어도 소용없는 미체결
    sim._run_once()
    assert sim.passes == 2


def test_refill_continues_while_unaffordable_unfilled_remain():
    """남은 미체결에 실제 자산으로도 1주를 못 사는 칸이 있으면 상한까지 다시 돈다(종전 동작)."""
    from engine.simulator import UNAFFORDABLE_MAX_ROUNDS
    sim = _ScriptedSim(price=500_000)      # 몫 100,000 < 1주 500,000
    sim._run_once()
    assert sim.passes == 1 + UNAFFORDABLE_MAX_ROUNDS
