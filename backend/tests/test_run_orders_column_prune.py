"""주문 없는 종목 칸을 빼고 체결해도 전체 칸으로 체결한 결과와 같다(2026-12-02, 속도 수리).

배경: KOSDAQ 1,835종목 전략에서 실제 주문이 나간 종목은 ≈520개인데 체결 계산(vectorbt
from_orders)은 1,835칸 전부를 매일 훑어 1회 4.6초가 걸렸다. `Simulator._run_orders`는 이제
주문 칸이 있는 종목만으로 체결하고 주문 기록의 종목 번호를 원래 번호로 되돌려 전체 모양으로 묶는다.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
import vectorbt as vbt

from engine.simulator import Simulator


def _full_reference(price, target, fees, slip, init_cash):
    return vbt.Portfolio.from_orders(
        close=price, size=target, size_type='targetpercent', price=price, fees=fees,
        slippage=slip, init_cash=init_cash, cash_sharing=True, group_by=True, call_seq='auto',
        direction='longonly', size_granularity=1.0, freq='D',
    )


def _frames(n=40, k=6, seed=7):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=n, freq="D")
    cols = [f"S{i}" for i in range(k)]
    price = pd.DataFrame(1000 * np.cumprod(1 + rng.normal(0, 0.02, (n, k)), axis=0), index=idx, columns=cols)
    price.iloc[:5, 4] = np.nan       # 늦게 상장한 미거래 종목(가격 NaN)도 섞는다
    target = pd.DataFrame(np.nan, index=idx, columns=cols)
    target.iloc[0, [1, 3]] = 0.4      # 1·3번만 주문 — 0·2·4·5번은 전 기간 주문 없음
    target.iloc[20, 1] = 0.0
    target.iloc[20, 3] = 0.6
    target.iloc[30, 3] = 0.0
    return price, target


@pytest.mark.parametrize("matrix_slippage", [False, True])
def test_pruned_orders_match_full_columns(matrix_slippage):
    price, target = _frames()
    n, k = price.shape
    fees = np.full((n, k), 0.00015)
    sell_fee = np.full(n, 0.0023)
    slip = np.full((n, k), 0.001) if matrix_slippage else 0.001
    pf = Simulator._run_orders(price, price, target, fees.copy(), 0.00015, sell_fee, slip, 1_000_000.0)

    # 기준: 전체 칸으로 같은 수수료 보정(매도 칸 → 매도 비용)을 거친 체결
    ref_fees = fees.copy()
    ref = _full_reference(price, target, ref_fees, slip, 1_000_000.0)
    for _ in range(2):
        rec = ref.orders.records_arr
        sells = rec[rec['side'] == 1]
        under = ref_fees[sells['idx'], sells['col']] < sell_fee[sells['idx']]
        if not under.any():
            break
        ref_fees[sells['idx'][under], sells['col'][under]] = sell_fee[sells['idx'][under]]
        ref = _full_reference(price, target, ref_fees, slip, 1_000_000.0)

    assert list(pf.wrapper.columns) == list(price.columns)
    np.testing.assert_array_equal(pf.orders.records_arr, ref.orders.records_arr)
    np.testing.assert_allclose(pf.value().values, ref.value().values)
    pd.testing.assert_frame_equal(pf.assets(), ref.assets())
    assert len(pf.trades.records_arr) == len(ref.trades.records_arr)
