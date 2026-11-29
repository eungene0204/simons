import json

import pytest

from strategy_conversation.interpreter import ranking_check
from strategy_conversation.interpreter.models import StrategyIntent
from strategy_conversation.response.output_guard import guard_text

TEXT = (
    "KOSPI 종목 중 PER과 PBR이 낮은 편이면서 최근 60거래일 수익률도 양호한 종목을 함께 보고 싶습니다. "
    "너무 단순한 저평가 함정은 피하고 싶은 의도입니다. 월 1회 리밸런싱으로 상위 10종목을 유지하고, "
    "손절 -10%, 익절 +20%를 적용해 주세요."
)


def composite_intent(ranking=None):
    # 2026-11-29 예시 25 트레이스(nemotron-3.5-super-vl 1/4): 의도 문구에서 지어낸 ROE를 순위 합산 항목에 넣음.
    ranking = ranking if ranking is not None else [
        {"metric": "fundamental.per", "direction": "bottom"},
        {"metric": "fundamental.pbr", "direction": "bottom"},
        {"metric": "fundamental.roe_or_gpa", "direction": "top"},
        {"metric": "return", "lookback_days": 60, "direction": "top"},
    ]
    return StrategyIntent.model_validate({"intent": "CREATE_STRATEGY", "strategy": {
        "universe": {"markets": ["KOSPI"]}, "ranking": ranking}})


def answers(*values):
    return json.dumps({"items": [{"expresses": v} for v in values]})


def test_fabricated_fundamental_rank_removed_after_two_no_verdicts():
    intent = composite_intent()
    calls = []

    def chat(system, user, **kwargs):
        calls.append(user)
        return answers("yes", "yes", "no") if len(calls) == 1 else answers("no")

    notices = ranking_check.drop_unrequested_rankings(intent, TEXT, chat)
    assert [r.metric for r in intent.strategy.ranking] == ["fundamental.per", "fundamental.pbr", "return"]
    # 재무 지표 항목만 묻고(수익률은 대상 아님), 재확인은 no 항목만.
    assert "3. ROE(자기자본이익률) 높은 순" in calls[0] and "수익률" not in calls[0].split("[순위 기준]")[1]
    assert calls[1].split("[순위 기준]")[1].strip() == "1. ROE(자기자본이익률) 높은 순"
    assert notices == ["전략 문장에서 ROE(자기자본이익률)을(를) 종목을 고르는 기준으로 확인하지 못해 순위 기준에 넣지 않았어요."]
    assert guard_text(notices[0]) == notices[0]


@pytest.mark.parametrize("confirmation", [answers("yes"), answers("unclear"), "not json", RuntimeError("down")])
def test_rank_kept_without_confirmed_rejection(confirmation):
    intent = composite_intent()
    calls = []

    def chat(system, user, **kwargs):
        calls.append(system)
        if len(calls) == 1:
            return answers("yes", "yes", "no")
        if isinstance(confirmation, Exception):
            raise confirmation
        return confirmation

    assert ranking_check.drop_unrequested_rankings(intent, TEXT, chat) == []
    assert len(intent.strategy.ranking) == 4


def test_single_rank_and_non_fundamental_composite_not_checked():
    def chat(*_a, **_k):
        raise AssertionError("호출 없어야 함")

    single = composite_intent([{"metric": "fundamental.roe_or_gpa", "direction": "top"}])
    assert ranking_check.drop_unrequested_rankings(single, TEXT, chat) == []
    momentum = composite_intent([{"metric": "return", "lookback_days": 60},
                                 {"metric": "ranking.volatility", "direction": "bottom"}])
    assert ranking_check.drop_unrequested_rankings(momentum, TEXT, chat) == []


def test_never_removes_every_rank():
    intent = composite_intent([{"metric": "fundamental.per", "direction": "bottom"},
                               {"metric": "fundamental.pbr", "direction": "bottom"}])

    def chat(system, user, **kwargs):
        return answers("no", "no")

    assert ranking_check.drop_unrequested_rankings(intent, TEXT, chat) == []
    assert len(intent.strategy.ranking) == 2
