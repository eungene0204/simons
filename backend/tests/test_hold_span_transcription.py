"""보유 기간 옮겨 적기 표기 → 거래일 정규화(2026-11-28).

환산표를 프롬프트로 외우게 하던 시절 '60거래일 보유'가 3개월 값 63으로 끌려갔다
(nemotron 실측 3/3, 무인 실행 결함 7098bbe2). 이제 인터프리터는 "60d"·"3m"처럼
말한 단위 그대로 옮겨 적고, 환산은 결정론 정규화가 한다.
"""
import pytest

from strategy_conversation.interpreter.models import PatchOp, PortfolioSpec


@pytest.mark.parametrize("raw, days", [
    ("60d", 60), ("2w", 10), ("3m", 63), ("6M", 126), ("1y", 252), (" 20 d ", 20),
    (60, 60), ("60", 60),
])
def test_hold_span_normalizes_to_trading_days(raw, days):
    assert PortfolioSpec(hold_period_days=raw).hold_period_days == days
    assert PortfolioSpec(min_hold_period_days=raw).min_hold_period_days == days


def test_sixty_trading_days_is_not_pulled_to_three_months():
    assert PortfolioSpec(hold_period_days="60d").hold_period_days == 60


def test_hold_patch_value_is_normalized():
    patch = PatchOp(op="replace", path="/portfolio/hold_period_days", value="3m")
    assert patch.value == 63


def test_other_patch_values_are_untouched():
    patch = PatchOp(op="replace", path="/portfolio/rebalance_frequency", value="3m")
    assert patch.value == "3m"


def test_holding_check_accepts_week_unit():
    # 본 프롬프트가 "Nw"를 열었으므로 수정 턴 대조도 주 단위를 5거래일로 확인한다.
    import json
    from strategy_conversation.interpreter.holding_period_check import reconcile_holding_days
    from strategy_conversation.interpreter.models import StrategyIntent

    intent = StrategyIntent(intent="MODIFY_STRATEGY", patches=[
        PatchOp(op="replace", path="/portfolio/hold_period_days", value=14, source_text="2주 보유")])

    def chat(system, user, max_tokens=None):
        return json.dumps({"items": [{"id": "1", "quote": "2주 보유", "number_text": "2", "unit": "week"}]})

    out = reconcile_holding_days(intent, "보유 기간을 2주 보유로 바꿔줘", chat)
    assert out.patches[0].value == 10
