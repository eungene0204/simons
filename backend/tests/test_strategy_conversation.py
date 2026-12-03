"""strategy_conversation (LLM-first 전략 대화 아키텍처 Phase 1) 유닛 테스트.

LLM 없이 결정론 계층을 검증한다: StrategyIntent 스키마·드리프트 복구, Registry,
검증 파이프라인(capability/parameter/conflict/completeness), 컴파일러,
JSON Patch 적용기, 출력 복구 루프(스텁 LLM), Shadow 러너.
"""

import json
import os

import pytest

from strategy_conversation.compiler.strategy_compiler import (
    StrategyCompileError,
    compile_strategy,
)
from strategy_conversation.conversation.patch_applier import PatchError, apply_patches
from strategy_conversation.conversation.strategy_draft import DraftStore
from strategy_conversation.interpreter.llm_strategy_interpreter import (
    InterpreterError,
    StrategyInterpreter,
)
from strategy_conversation.interpreter.models import (
    PatchOp,
    StrategyCondition,
    StrategyIntent,
    StrategySpec,
)
from strategy_conversation.compiler.strategy_compiler import compile_partial, compile_strategy
from strategy_conversation.interpreter.output_repair import extract_json_object
from strategy_conversation.registry.indicator_registry import REGISTRY, resolve
from strategy_conversation.validation.pipeline import run_validation


def _full_intent_dict(**strategy_overrides):
    strategy = {
        "universe": {"markets": ["KOSPI"], "sectors": []},
        "entry_conditions": [
            {"factor": "fundamental.per", "operator": "<=", "value": 10,
             "source_text": "PER 10 이하"}
        ],
        "exit_conditions": [],
        "ranking": [],
        "portfolio": {"selection_count": 20, "rebalance_frequency": "monthly"},
        "risk_management": {"stop_loss": 8},
        "backtest": {},
    }
    strategy.update(strategy_overrides)
    return {
        "intent": "CREATE_STRATEGY",
        "status": "READY",
        "confidence": 0.9,
        "strategy": strategy,
    }


# ─── 모델: 4B 스키마 드리프트 복구 ────────────────────────────────────────────

def test_condition_value_string_percent_coerced():
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "fundamental.operating_margin", "operator": ">=",
                           "value": "10%"}],
    ))
    assert intent.strategy.entry_conditions[0].value == 10.0


def test_confidence_percent_scale_normalized():
    data = _full_intent_dict()
    data["confidence"] = 90
    assert StrategyIntent.model_validate(data).confidence == 0.9


def test_universe_korean_market_names_normalized():
    intent = StrategyIntent.model_validate(_full_intent_dict(
        universe={"markets": ["코스피", "코스닥"], "sectors": []},
    ))
    assert intent.strategy.universe.markets == ["KOSPI", "KOSDAQ"]


def test_missing_value_marked_missing_source():
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "fundamental.per", "operator": "<=", "value": None}],
    ))
    assert intent.strategy.entry_conditions[0].value_source == "MISSING"


def test_risk_negative_ratio_normalized_to_abs():
    intent = StrategyIntent.model_validate(_full_intent_dict(
        risk_management={"stop_loss": -8},
    ))
    assert intent.strategy.risk_management.stop_loss == 8.0


def test_string_clarification_questions_promoted():
    data = _full_intent_dict()
    data["clarification_questions"] = ["기준값을 얼마로 할까요?"]
    intent = StrategyIntent.model_validate(data)
    assert intent.clarification_questions[0].question == "기준값을 얼마로 할까요?"


def test_dict_assumptions_coerced_to_strings():
    # 실측 드리프트(2026-07-16): 4B가 assumptions에 {"text": ..., "field": ...} 출력
    data = _full_intent_dict()
    data["assumptions"] = [{"text": "저평가=PER 해석", "field": "entry_conditions"}, "문자열 가정"]
    intent = StrategyIntent.model_validate(data)
    assert intent.assumptions == ["저평가=PER 해석", "문자열 가정"]


def test_factorless_condition_dropped():
    # 실측 드리프트(2026-07-16): 미지원 개념을 factor=null 조건 껍데기로 출력
    data = _full_intent_dict(
        entry_conditions=[
            {"factor": None, "operator": ">=", "value": None},
            {"factor": "fundamental.per", "operator": "<=", "value": 10},
        ],
    )
    data["unsupported_features"] = ["FCF Yield"]
    intent = StrategyIntent.model_validate(data)
    assert len(intent.strategy.entry_conditions) == 1
    assert intent.strategy.entry_conditions[0].factor == "fundamental.per"
    assert intent.unsupported_features == ["FCF Yield"]


def test_mirrored_valueless_exit_conditions_dropped():
    # 실측 드리프트(2026-07-20): 진입 조건(PER<=10, RSI)을 임계값 없이 청산 조건에 그대로
    # 복제해 출력 → 사용자가 진입에서 이미 준 PER 값을 "청산 조건의 PER 기준값?"이라며
    # 되묻던 사고. 값 없이 진입 팩터를 중복하는 청산 조건은 버린다.
    data = _full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.per", "operator": "<=", "value": 10},
            {"factor": "technical.rsi", "operator": "<=", "value": 30},
        ],
        exit_conditions=[
            {"factor": "fundamental.per", "operator": "<=", "value": None},
            {"factor": "technical.rsi", "operator": None, "value": None},
        ],
    )
    intent = StrategyIntent.model_validate(data)
    assert intent.strategy.exit_conditions == []
    _, report = run_validation(intent)
    assert not any(
        q.field.startswith("strategy.exit_conditions")
        for q in report.clarification_questions
    )


def test_distinct_ma_period_exit_survives_unrelated_entry():
    """Adding another MA pair must not remove an existing exit signal."""
    exit_condition = {
        "factor": "technical.ma_crossover", "operator": ">", "value": None,
        "parameters": {"short_period": 20, "long_period": 60},
        "source_text": "20일선이 60일선 위에 있을 때 청산",
    }
    entry_condition = {
        "factor": "technical.ma_crossover", "operator": ">", "value": None,
        "parameters": {"short_period": 5, "long_period": 20},
        "source_text": "5일선이 20일선 위에 있을 때 매수",
    }
    alone = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[], exit_conditions=[exit_condition],
    ))
    together = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[entry_condition], exit_conditions=[exit_condition],
    ))
    assert len(alone.strategy.exit_conditions) == 1
    assert together.strategy.exit_conditions == alone.strategy.exit_conditions
    validated, report = run_validation(together)
    assert report.is_valid, (report.errors, report.missing_fields)
    parsed = compile_strategy(validated, report, "Distinct MA periods")
    assert [(s.short_period, s.long_period) for s in parsed.exit_signals] == [(20, 60)]


def test_same_signal_with_distinct_contribution_rules_is_not_deduped():
    """Identical triggers with different amounts or modes remain separate rules."""
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "technical.rsi", "operator": "<", "value": 30,
             "parameters": {"period": 14}, "buy_amount": 120000,
             "buy_amount_mode": "set"},
            {"factor": "technical.rsi", "operator": "<", "value": 30,
             "parameters": {"period": 14}, "buy_amount": 20000,
             "buy_amount_mode": "add"},
        ],
        backtest={"contribution_amount": 100000, "contribution_period": "monthly"},
        risk_management={},
        universe={"markets": ["KOSPI"], "symbols": ["005930"]},
    ))
    validated, report = run_validation(intent)
    assert len(validated.strategy.entry_conditions) == 2
    assert [(c.buy_amount, c.buy_amount_mode)
            for c in validated.strategy.entry_conditions] == [
                (120000, "set"), (20000, "add"),
            ]
    assert report.is_valid, (report.errors, report.missing_fields)
    parsed = compile_strategy(validated, report, "Distinct contribution amounts")
    assert [(r.amount, r.mode) for r in parsed.contribution_rules] == [
        (120000, "set"), (20000, "add"),
    ]


def test_opposite_event_exit_survives_mirror_guard():
    """골든크로스 진입 / 데드크로스 청산은 정당한 짝이다 — 미러 가드가 삼키면 안 된다.

    A/B 실측(2026-07-26): 이 가드가 청산을 삼키고 `_apply_prompt_overrides`의 원문
    재추출이 그것을 가리고 있었다. 보정을 끄면 '데드크로스 매도'가 소실됐다.
    """
    data = _full_intent_dict(
        entry_conditions=[
            {"factor": "technical.ma_crossover", "operator": "crosses_above",
             "value": None, "parameters": {"short_period": 20, "long_period": 60}},
        ],
        exit_conditions=[
            {"factor": "technical.ma_crossover", "operator": "crosses_below",
             "value": None, "parameters": {"short_period": 20, "long_period": 60}},
        ],
    )
    intent = StrategyIntent.model_validate(data)
    assert [c.operator for c in intent.strategy.exit_conditions] == ["crosses_below"]


def test_opposite_comparison_exit_survives_mirror_guard():
    """방향은 교차뿐 아니라 부등호로도 표현된다 — "5일 EMA가 20일 EMA 위에 있으면 매수,
    아래로 내려오면 매도"의 청산(`<`)은 진입(`>`)과 반대 방향이므로 미러 복제가 아니다.
    예외를 crosses_*에만 열어 두던 시절 이 청산이 조용히 사라졌다(2026-08-05 전수 QA
    치명 2건: 복합전략 #19, 테마 #77)."""
    data = _full_intent_dict(
        entry_conditions=[
            {"factor": "technical.ema", "operator": ">", "value": None,
             "parameters": {"short_period": 5, "long_period": 20},
             "source_text": "5일 EMA가 20일 EMA 위에 있는"},
        ],
        exit_conditions=[
            {"factor": "technical.ema", "operator": "<", "value": None,
             "parameters": {"short_period": 5, "long_period": 20},
             "source_text": "5일 EMA가 20일 EMA 아래로 내려오면 매도"},
        ],
    )
    intent = StrategyIntent.model_validate(data)
    assert [c.operator for c in intent.strategy.exit_conditions] == ["<"]


def test_bollinger_upper_exit_with_same_operator_survives_mirror_guard():
    """볼린저는 역할이 밴드를 정한다(매수=하단, 매도=상단) — "하단 이탈 뒤 밴드 안으로 재진입하면
    매수, 상단을 상향 돌파하면 매도"는 둘 다 crosses_above가 정당한 표기다. 방향 판정이 이 청산을
    미러로 삼켜 명시한 매도 규칙을 다시 묻던 사고(2026-09-30, 120B 원출력 그대로)."""
    data = _full_intent_dict(
        entry_conditions=[
            {"factor": "technical.bollinger_bands", "operator": "crosses_above", "value": None,
             "parameters": {"period": 20, "deviations": 2},
             "source_text": "주가가 볼린저밴드(20일, 2σ) 하단선을 아래로 이탈한 뒤 다시 밴드 안으로 진입하면 매수"},
        ],
        exit_conditions=[
            {"factor": "technical.bollinger_bands", "operator": "crosses_above", "value": None,
             "parameters": {"period": 20, "deviations": 2},
             "source_text": "주가가 상단선에 도달하거나 상향 돌파하면 매도"},
        ],
    )
    intent = StrategyIntent.model_validate(data)
    assert [c.source_text for c in intent.strategy.exit_conditions] == [
        "주가가 상단선에 도달하거나 상향 돌파하면 매도"
    ]
    _, report = run_validation(intent)
    assert "strategy.exit_conditions" not in report.missing_fields


def test_bollinger_exit_copying_entry_quote_still_dropped_as_mirror():
    """인용이 없거나 진입 인용을 그대로 복제한 볼린저 청산은 여전히 미러 드리프트다."""
    quote = "볼린저밴드 하단 터치 시 매수"
    data = _full_intent_dict(
        entry_conditions=[
            {"factor": "technical.bollinger_bands", "operator": "crosses_below", "value": None,
             "parameters": {"period": 20}, "source_text": quote},
        ],
        exit_conditions=[
            {"factor": "technical.bollinger_bands", "operator": "crosses_below", "value": None,
             "parameters": {"period": 20}, "source_text": quote},
            {"factor": "technical.bollinger_bands", "operator": "crosses_below", "value": None,
             "parameters": {"period": 20}},
        ],
    )
    intent = StrategyIntent.model_validate(data)
    assert intent.strategy.exit_conditions == []


def test_own_line_comparison_needs_no_threshold_value():
    """자기 선을 둘 가진 지표(EMA·이동평균)의 부등호는 두 선의 관계다 — 숫자 임계값을
    요구하면 조건이 값 미정으로 제외돼 명시한 진입·청산이 통째로 사라진다."""
    data = _full_intent_dict(
        entry_conditions=[
            {"factor": "technical.ema", "operator": ">", "value": None,
             "parameters": {"short_period": 5, "long_period": 20},
             "source_text": "5일 EMA가 20일 EMA 위에 있는"},
        ],
        exit_conditions=[
            {"factor": "technical.ema", "operator": "<", "value": None,
             "parameters": {"short_period": 5, "long_period": 20},
             "source_text": "5일 EMA가 20일 EMA 아래로 내려오면 매도"},
        ],
    )
    validated, report = run_validation(StrategyIntent.model_validate(data))
    assert not any(f.endswith(".value") for f in report.missing_fields)
    parsed = compile_strategy(validated, report, "원문")
    # [2026-08-18 개정] 종전에는 두 선의 부등호를 mode로 접으면서 short_period를 **버렸다**
    # — 사용자가 이름 붙여 부른 선 하나가 조용히 사라져 "5일 EMA가 20일 EMA 위"가 "가격이
    # 20일 EMA 위"라는 다른 전략이 됐다(예시 QA 실측 4건). 지금은 상태(mode)와 두 기간을
    # 함께 지킨다 — 엔진 v16.0이 두 EMA의 지속 상태를 직접 평가하므로 둘 중 하나를
    # 포기할 이유가 없다. 본래 계약(부등호에 임계값을 요구하지 않는다)은 위 단언이 지킨다.
    assert [(s.short_period, s.long_period) for s in parsed.entry_signals] == [(5, 20)]
    assert [(s.short_period, s.long_period) for s in parsed.exit_signals] == [(5, 20)]
    assert [s.mode for s in parsed.entry_signals] == ["above"]
    assert [s.mode for s in parsed.exit_signals] == ["below"]


def test_sma_state_comparison_compiles_to_mode_not_crossover():
    """단순이동평균의 부등호도 **지속 상태**다(엔진 v16.6) — "종가가 60일 이동평균 위이고"가
    crosses_above로 옮겨지면 위에 있는 동안 참이어야 할 조건이 올라선 하루로 좁아진다
    (2026-09-10 사용자 지적). 선을 하나만 말했으면 상대는 종가이므로 short_period=1이다."""
    data = _full_intent_dict(
        entry_conditions=[
            {"factor": "technical.ma_crossover", "operator": ">", "value": None,
             "parameters": {"short_period": 1, "long_period": 60},
             "source_text": "종가가 60일 이동평균 위이고"},
            {"factor": "technical.ma_crossover", "operator": ">", "value": None,
             "parameters": {"short_period": 20, "long_period": 60},
             "source_text": "20일선이 60일선 위에 있는 동안"},
        ],
    )
    validated, report = run_validation(StrategyIntent.model_validate(data))
    assert not any(f.endswith(".value") for f in report.missing_fields)
    parsed = compile_strategy(validated, report, "원문")
    assert [(s.short_period, s.long_period, s.mode) for s in parsed.entry_signals] == [
        (1, 60, "above"), (20, 60, "above"),
    ]


def test_same_direction_event_exit_still_dropped():
    """같은 방향 이벤트 복제는 새 정보가 없으므로 기존대로 버린다(가드 완화의 경계)."""
    data = _full_intent_dict(
        entry_conditions=[
            {"factor": "technical.bollinger_bands", "operator": "crosses_above", "value": None},
        ],
        exit_conditions=[
            {"factor": "technical.bollinger_bands", "operator": "crosses_above", "value": None},
        ],
    )
    intent = StrategyIntent.model_validate(data)
    assert intent.strategy.exit_conditions == []


def test_valued_exit_condition_preserved():
    # 사용자가 청산 임계값을 실제로 준 경우(RSI>=70 매도)는 진입에 RSI가 있어도 보존한다.
    data = _full_intent_dict(
        entry_conditions=[{"factor": "technical.rsi", "operator": "<=", "value": 30}],
        exit_conditions=[{"factor": "technical.rsi", "operator": ">=", "value": 70}],
    )
    intent = StrategyIntent.model_validate(data)
    assert len(intent.strategy.exit_conditions) == 1
    assert intent.strategy.exit_conditions[0].value == 70


def test_risk_field_exit_condition_absorbed_once():
    """9B 실측(2026-08-05): 손절을 risk_management.stop_loss에 채우고 같은 사실을
    exit_conditions에 factor="risk_management.stop_loss"로 한 번 더 출력 — 손절은
    의미상 청산 규칙이 맞지만(사용자 판정) 스키마 자리는 하나다. 정본 자리에 한 번만
    남기고 조건 목록의 복제는 제거한다."""
    data = _full_intent_dict(
        exit_conditions=[
            {"factor": "technical.ma_crossover", "operator": "crosses_below", "value": None},
            {"factor": "risk_management.stop_loss", "operator": "<=", "value": -8,
             "source_text": "손절 예시값은 -8%"},
        ],
    )
    intent = StrategyIntent.model_validate(data)
    assert [c.factor for c in intent.strategy.exit_conditions] == ["technical.ma_crossover"]
    assert intent.strategy.risk_management.stop_loss == 8


def test_risk_field_exit_condition_fills_empty_risk_slot():
    # risk_management가 비어 있으면 조건에 실린 값을 흡수한다(정보 소실 금지).
    data = _full_intent_dict(
        risk_management={},
        exit_conditions=[
            {"factor": "risk_management.take_profit", "operator": ">=", "value": 20},
        ],
    )
    intent = StrategyIntent.model_validate(data)
    assert intent.strategy.exit_conditions == []
    assert intent.strategy.risk_management.take_profit == 20


def test_bare_hold_period_exit_condition_absorbed_once():
    """9B 실측(2026-08-06, EMA 정배열 예시): portfolio.hold_period_days=25를 채우고
    같은 사실을 exit_conditions에 **네임스페이스 없는** factor="hold_period_days"로 한 번
    더 출력 → Registry에 없어 컴파일 드롭 → 정상 반영된 값이 "'보유는 최대 25거래일'
    조건은 반영하지 못했어요"라는 거짓 안내를 받았다. 맨 이름 미러도 흡수해야 한다."""
    data = _full_intent_dict(
        exit_conditions=[
            {"factor": "technical.ma_crossover", "operator": "crosses_below", "value": None,
             "parameters": {"short_period": 1, "long_period": 20},
             "source_text": "20일 EMA를 이탈하면 청산"},
            {"factor": "hold_period_days", "operator": "=", "value": 25,
             "unit": "days", "source_text": "보유는 최대 25거래일"},
        ],
        portfolio={"selection_count": 8, "hold_period_days": 25},
    )
    intent = StrategyIntent.model_validate(data)
    assert [c.factor for c in intent.strategy.exit_conditions] == ["technical.ma_crossover"]
    assert intent.strategy.portfolio.hold_period_days == 25


def test_portfolio_field_exit_condition_fills_empty_slot():
    """보유 기간을 슬롯에 안 채우고 조건에만 실은 경우(2026-08-06 40거래일 사고 변형) —
    값을 빈 portfolio 슬롯으로 흡수한다(정보 소실 금지)."""
    data = _full_intent_dict(
        exit_conditions=[
            {"factor": "portfolio.hold_period_days", "operator": "<=", "value": 40,
             "source_text": "보유 기간 상한 40거래일"},
        ],
        portfolio={"selection_count": 12},
    )
    intent = StrategyIntent.model_validate(data)
    assert intent.strategy.exit_conditions == []
    assert intent.strategy.portfolio.hold_period_days == 40


def test_backtest_field_condition_absorbed():
    # 초기 자본금 미러도 같은 사고면이다 — backtest 스칼라 슬롯으로 흡수.
    data = _full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.per", "operator": "<=", "value": 10},
            {"factor": "initial_capital", "operator": "=", "value": 50_000_000,
             "source_text": "초기 자금 5천만원"},
        ],
    )
    intent = StrategyIntent.model_validate(data)
    assert [c.factor for c in intent.strategy.entry_conditions] == ["fundamental.per"]
    assert intent.strategy.backtest.initial_capital == 50_000_000


def test_days_held_alias_condition_absorbed():
    """트레이스 전수 조사(2026-08-06): time.days_held가 4일치에서 16건 — 프롬프트가
    "지어내지 마세요"라고 해도 낸다. 보유 기간 슬롯의 다른 표기로 흡수한다."""
    data = _full_intent_dict(
        exit_conditions=[
            {"factor": "time.days_held", "operator": ">=", "value": 10,
             "source_text": "진입 후 10거래일 경과"},
        ],
        portfolio={"selection_count": 5},
    )
    intent = StrategyIntent.model_validate(data)
    assert intent.strategy.exit_conditions == []
    assert intent.strategy.portfolio.hold_period_days == 10


def test_wrong_namespace_slot_mirror_absorbed():
    """트레이스 전수 조사(2026-08-06): fundamental.stop_loss 4건 — 9B가 슬롯 필드에
    엉뚱한 네임스페이스를 붙인다. 마지막 세그먼트로 재조회해 흡수한다(risk 슬롯이
    이미 차 있으면 중복 제거만)."""
    data = _full_intent_dict(
        exit_conditions=[
            {"factor": "fundamental.stop_loss", "operator": "<=", "value": -9,
             "source_text": "손절은 -9%로"},
        ],
        risk_management={},
    )
    intent = StrategyIntent.model_validate(data)
    assert intent.strategy.exit_conditions == []
    assert intent.strategy.risk_management.stop_loss == 9


def test_bare_period_condition_not_absorbed():
    """맨 이름 "period"는 지표 파라미터 이름과 겹친다 — backtest.period로 흡수하면
    사용자가 말한 적 없는 백테스트 창을 지어낸다. 흡수하지 않고 안내 레인에 남긴다."""
    data = _full_intent_dict(
        entry_conditions=[
            {"factor": "period", "operator": "=", "value": 14, "source_text": "14일 기준"},
        ],
    )
    intent = StrategyIntent.model_validate(data)
    assert [c.factor for c in intent.strategy.entry_conditions] == ["period"]
    assert intent.strategy.backtest.period is None


def test_valueless_slot_condition_kept_for_notice():
    # 값도 없고 슬롯도 비어 있으면 제거하지 않는다(조용한 누락 금지 — 안내 레인 담당).
    data = _full_intent_dict(
        exit_conditions=[
            {"factor": "portfolio.hold_period_days", "operator": "<=", "value": None,
             "source_text": "적당히 보유"},
        ],
        portfolio={},
    )
    intent = StrategyIntent.model_validate(data)
    assert len(intent.strategy.exit_conditions) == 1
    assert intent.strategy.portfolio.hold_period_days is None


def test_fundamental_exit_mirror_normalized_without_notice():
    """2026-08-05 사고 회귀: 9B가 손절 미러를 재무 팩터 청산(roe_or_gpa<=-100, source_text
    없음)으로 출력 → 검증이 역할을 안 봐 READY → 전량 컴파일이 StrategyCompileError →
    전략 전체가 "해석하지 못했어요"로 강등. 진입에 이미 있는 팩터의 근거 없는 청산 복제는
    검증이 안내 없이 제거하고 나머지 전략(ROE 진입 + 크로스오버 진입/청산)은 온전히
    컴파일돼야 한다 — '반영하지 못했어요' 안내를 내면 진입에 정상 반영된 ROE가 미반영으로
    읽힌다(같은 날 실측 혼란)."""
    data = _full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.roe_or_gpa", "operator": ">=", "value": 10,
             "source_text": "ROE 10% 이상인"},
            {"factor": "technical.ma_crossover", "operator": "crosses_above", "value": None,
             "parameters": {"short_period": 5, "long_period": 20},
             "source_text": "골든크로스가 나오면"},
        ],
        exit_conditions=[
            {"factor": "technical.ma_crossover", "operator": "crosses_below", "value": None,
             "parameters": {"short_period": 5, "long_period": 20},
             "source_text": "데드크로스가 나오면 매도하도록"},
            {"factor": "fundamental.roe_or_gpa", "operator": "<=", "value": -100},
        ],
        portfolio={"selection_count": 8},
    )
    validated, report = run_validation(StrategyIntent.model_validate(data))
    assert not any("청산 신호로 쓸 수 없습니다" in e for e in report.errors)
    assert [c.factor for c in validated.strategy.exit_conditions] \
        == ["technical.ma_crossover"]                    # 미러는 안내 없이 정리
    if report.is_valid:
        parsed, dropped = compile_strategy(validated, report, "사고 예시 원문"), []
    else:
        parsed, dropped, _pending = compile_partial(validated, report, "사고 예시 원문")
    assert len(parsed.fundamental_filters) == 1          # ROE 진입 필터 생존
    assert len(parsed.entry_signals) == 1                # 골든크로스 진입 생존
    assert len(parsed.exit_signals) == 1                 # 데드크로스 청산 생존
    assert "ROE(자기자본이익률)" not in dropped          # 미반영 안내 대상이 아니다


def test_identical_exit_conditions_after_normalization_collapse_to_one():
    """2026-08-18 사고 회귀(프롬프트 3.9 실측 트레이스): "KOSPI 종목 중 ADX가 25 이상 …
    5일 EMA가 20일 EMA를 위로 돌파할 때 매수 … EMA 데드크로스가 나오면 청산"에서 9B가 청산을
    두 조각으로 냈다 — 사용자가 말한 concept.dead_cross(5/20, 인용 'EMA 데드크로스가
    나오면 청산하고')와 **진입 인용을 그대로 단** technical.ma_crossover crosses_below 1/20
    미러. 각자 정당한 경로(개념 전개·EMA 착지·인용 기간 교정)를 거치면 둘 다
    technical.ema crosses_below 5/20이 되는데, 미러 가드는 반대 방향이라 보존하고 컴파일러는
    목록을 그대로 옮겨 요약 카드 '매도 조건'에 'EMA 데드크로스'가 두 줄로 나갔다.
    정규화 결과가 완전히 같은 조건은 한 번만 남는다."""
    from strategy_conversation.primary import _fill_deterministic_condition_params

    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "technical.adx", "operator": ">=", "value": 25, "unit": "point",
             "source_text": "ADX가 25 이상으로"},
            {"factor": "technical.ema", "operator": "crosses_above", "value": None,
             "parameters": {"short_period": 1, "long_period": 5},
             "source_text": "5일 EMA가 20일 EMA를 위로 돌파할 때"},
        ],
        exit_conditions=[
            {"factor": "concept.dead_cross", "operator": None, "value": None,
             "parameters": {"short_period": 5, "long_period": 20},
             "source_text": "EMA 데드크로스가 나오면 청산하고"},
            {"factor": "technical.ma_crossover", "operator": "crosses_below", "value": None,
             "parameters": {"short_period": 1, "long_period": 20},
             "source_text": "5일 EMA가 20일 EMA를 위로 돌파할 때"},
        ],
        portfolio={"selection_count": 10},
    ))
    _fill_deterministic_condition_params(intent)
    validated, report = run_validation(intent)
    exits = validated.strategy.exit_conditions
    assert [(c.factor, c.operator, c.parameters) for c in exits] == [
        ("technical.ema", "crosses_below", {"short_period": 5.0, "long_period": 20.0}),
    ]
    # 남은 한 조각은 사용자가 실제로 말한 청산 인용을 든 쪽이다(첫 항목 유지).
    assert exits[0].source_text == "EMA 데드크로스가 나오면 청산하고"
    # 진입의 EMA 5/20 골든크로스는 그대로 — 청산 정리가 진입을 건드리지 않는다.
    assert [(c.factor, c.operator) for c in validated.strategy.entry_conditions] == [
        ("technical.adx", ">="), ("technical.ema", "crosses_above"),
    ]
    parsed = compile_strategy(validated, report, "사고 예시 원문")
    assert len(parsed.exit_signals) == 1


def test_distinct_same_direction_cross_exits_are_both_kept():
    """중복 정리는 **완전히 같은** 조건만 지운다 — 기간이 다른 같은 방향 교차(EMA 5/20
    데드크로스와 20/60 데드크로스)는 서로 다른 신호라 둘 다 남는다."""
    validated, _ = run_validation(StrategyIntent.model_validate(_full_intent_dict(
        exit_conditions=[
            {"factor": "technical.ema", "operator": "crosses_below", "value": None,
             "parameters": {"short_period": 5, "long_period": 20},
             "source_text": "5일 EMA가 20일 EMA를 하향 돌파하면"},
            {"factor": "technical.ema", "operator": "crosses_below", "value": None,
             "parameters": {"short_period": 20, "long_period": 60},
             "source_text": "20일 EMA가 60일 EMA를 하향 돌파하면"},
        ],
    )))
    assert len(validated.strategy.exit_conditions) == 2


def test_sourced_fundamental_exit_compiles_to_exit_fundamental_filters():
    """재무 지표 청산(엔진 v16.51): "PER 10 이하·ROE 10% 이상 매수, PER 15 초과 또는 ROE 10% 미만이면
    매도"(2026-11-12 사용자 예시) — 종전엔 "청산 신호로 쓸 수 없습니다 (기술적 신호만 가능)" 안내와
    함께 두 매도 조건이 빠졌다. 이제 둘 다 재무 청산으로 컴파일되고 안내가 없다."""
    data = _full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.per", "operator": "<=", "value": 10, "source_text": "PER 10 이하"},
            {"factor": "fundamental.roe_or_gpa", "operator": ">=", "value": 10,
             "source_text": "ROE 10% 이상"},
        ],
        exit_conditions=[
            {"factor": "fundamental.per", "operator": ">", "value": 15,
             "source_text": "PER이 15를 초과하거나"},
            {"factor": "fundamental.roe_or_gpa", "operator": "<", "value": 10,
             "source_text": "ROE가 10% 미만으로 하락하는 경우"},
        ],
    )
    validated, report = run_validation(StrategyIntent.model_validate(data))
    assert not any("청산 신호로 쓸 수 없습니다" in e for e in report.errors)
    assert report.is_valid, report.errors
    parsed = compile_strategy(validated, report, "원문")
    assert [(f.metric, f.operator, f.value) for f in parsed.fundamental_filters] == [
        ("per", "<=", 10), ("roe_or_gpa", ">=", 10)]
    assert [(f.metric, f.operator, f.value) for f in parsed.exit_fundamental_filters] == [
        ("per", ">", 15), ("roe_or_gpa", "<", 10)]
    assert parsed.exit_signals == []


def test_confirmed_fundamental_exit_survives_modify_round_trip():
    """수정 턴은 이전 전략을 디컴파일해 다시 검증한다 — 디컴파일된 조건엔 원문 인용이 없다.
    진입과 같은 팩터의 재무 청산(ROE ≥ 10 매수 / ROE < 10 매도)을 '근거 없는 미러'로 보고 지우면
    사용자가 확정한 매도 조건이 수정 턴마다 조용히 사라진다."""
    from strategy_conversation.compiler.strategy_decompiler import decompile_strategy

    data = _full_intent_dict(
        entry_conditions=[{"factor": "fundamental.roe_or_gpa", "operator": ">=", "value": 10,
                           "source_text": "ROE 10% 이상"}],
        exit_conditions=[{"factor": "fundamental.roe_or_gpa", "operator": "<", "value": 10,
                          "source_text": "ROE가 10% 미만이면 매도"}],
    )
    validated, report = run_validation(StrategyIntent.model_validate(data))
    parsed = compile_strategy(validated, report, "원문")

    spec = decompile_strategy(parsed)
    assert [(c.factor, c.operator, c.value) for c in spec.exit_conditions] == [
        ("fundamental.roe_or_gpa", "<", 10)]
    again = StrategyIntent.model_validate({**data, "strategy": spec.model_dump()})
    validated2, report2 = run_validation(again)
    assert report2.is_valid, report2.errors
    parsed2 = compile_strategy(validated2, report2, "원문")
    assert [(f.metric, f.operator, f.value) for f in parsed2.exit_fundamental_filters] == [
        ("roe_or_gpa", "<", 10)]


def test_modify_without_draft_coerced_to_create():
    # 실측 드리프트(2026-07-16): 초안 없는 단문 서술을 MODIFY_STRATEGY로 오분류
    data = _full_intent_dict()
    data["intent"] = "MODIFY_STRATEGY"
    raw = json.dumps(data, ensure_ascii=False)
    result = StrategyInterpreter(chat_fn=lambda s, u: raw, model="stub").interpret("PER 10 이하")
    assert result.intent.intent == "CREATE_STRATEGY"


def test_ready_report_has_no_leftover_questions():
    # 실측 드리프트(2026-07-16): READY인데 LLM 잉여 질문(전략 이름 등) 누출
    data = _full_intent_dict()
    data["clarification_questions"] = [
        {"field": "strategy.name", "question": "이 전략에 이름을 붙여야 하나요?"}
    ]
    _, report = run_validation(StrategyIntent.model_validate(data))
    assert report.is_valid
    assert report.clarification_questions == []


def test_llm_noise_questions_dropped_when_deterministic_exist():
    # 실측(2026-07-16): 4B가 "손절 기준?"·"비중 방식?" 등 선택 필드 잉여 질문을 관성 출력 —
    # 결정론 검증이 지적한 누락과 교차 확인된 질문만 채택한다
    data = _full_intent_dict(
        entry_conditions=[{"factor": "fundamental.operating_margin", "operator": ">=",
                           "value": None}],
    )
    data["clarification_questions"] = [
        {"field": "strategy.risk_management.stop_loss", "question": "손절 기준을 몇 %로?"},
    ] + [
        {"field": f"strategy.custom_{i}", "question": f"질문{i}?"} for i in range(4)
    ]
    _, report = run_validation(StrategyIntent.model_validate(data))
    assert not report.is_valid
    fields = {q.field for q in report.clarification_questions}
    assert "strategy.entry_conditions[0].value" in fields
    assert "strategy.risk_management.stop_loss" not in fields
    assert len(report.clarification_questions) <= 3


def test_llm_self_generated_questions_never_shown_uncorroborated():
    # 사고(2026-07-17): "이 전략에 이름을 붙여드릴까요?" 류 LLM 잉여 질문 노출 —
    # 결정론 검증이 지적한 누락 필드와 일치하지 않는 LLM 질문은 절대 노출하지 않는다.
    # 완결된 전략(READY)이면 질문 자체가 비워진다.
    data = _full_intent_dict()
    data["status"] = "NEEDS_CLARIFICATION"  # LLM이 스스로 모호하다고 주장해도
    data["clarification_questions"] = [
        {"field": "strategy.name", "question": "이 전략에 이름을 붙여드릴까요?"},
        {"field": "", "question": "요청을 정확히 이해했는지 확인해 주시겠어요?"},
    ]
    _, report = run_validation(StrategyIntent.model_validate(data))
    assert report.status == "READY"
    assert report.clarification_questions == []


def test_recommended_value_list_coerced_to_string():
    # 실측 드리프트(2026-07-16): 유니버스 질문 추천값에 ["KOSPI","KOSDAQ"] 리스트 출력
    data = _full_intent_dict()
    data["clarification_questions"] = [
        {"field": "strategy.universe.markets", "question": "어느 시장으로 할까요?",
         "recommended_value": ["KOSPI", "KOSDAQ"]}
    ]
    intent = StrategyIntent.model_validate(data)
    assert intent.clarification_questions[0].recommended_value == "KOSPI, KOSDAQ"


def test_backtest_period_days_mapped_to_bucket():
    # 실측 드리프트(2026-07-16): "10년간" → period=1080(일수) 숫자 출력.
    # 버킷 근사치(달력일 ±31)만 버킷이다. 7년 초과를 "full"로, 300일을 "1y"로 올리던
    # 구 매핑은 사용자가 말한 적 없는 창이라 폐기(2026-09-07) — 버킷 밖 일수는 날짜 창,
    # 최소 기간 미달은 값을 버려 되묻기로 간다.
    for days, expected in ((300, None), (1080, "3y"), (1825, "5y"), (3650, None)):
        intent = StrategyIntent.model_validate(_full_intent_dict(
            backtest={"period": days},
        ))
        assert intent.strategy.backtest.period == expected, days
    assert intent.strategy.backtest.start_date is not None   # 3650일 → 10년 창


def test_ranking_condition_moved_out_of_entry():
    # 실측 드리프트(2026-07-16): 랭킹을 ranking 배열과 entry 조건에 중복 출력
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "ranking.return", "operator": ">=", "value": None}],
        ranking=[{"metric": "ranking.return", "lookback_days": 60}],
    ))
    validated, report = run_validation(intent)
    assert validated.strategy.entry_conditions == []
    assert len(validated.strategy.ranking) == 1
    assert report.is_valid, (report.errors, report.missing_fields)


def test_ranking_only_condition_promoted_to_ranking():
    # ranking 배열 없이 entry 조건으로만 출력한 경우 → 랭킹으로 승격
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "ranking.return", "operator": ">=", "value": None,
                           "parameters": {"lookback_days": 90}}],
        ranking=[],
    ))
    validated, report = run_validation(intent)
    assert validated.strategy.entry_conditions == []
    assert validated.strategy.ranking[0].lookback_days == 90


# ─── Registry ────────────────────────────────────────────────────────────────

def test_registry_resolves_aliases():
    assert resolve("PER").id == "fundamental.per"
    assert resolve("주가수익비율").id == "fundamental.per"
    assert resolve("골든크로스").id == "technical.ma_crossover"
    assert resolve("fundamental.roe_or_gpa").id == "fundamental.roe_or_gpa"


def test_registry_resolves_wrong_namespace_by_unique_leaf():
    """[2026-09-14] LLM이 네임스페이스만 틀린 ID('fundamental.adx')를 내면 잎 이름이
    유일한 지표로 해석한다 — 종전엔 None이라 ADX 진입·청산 조건이 통째로 빠졌다
    (예시 'ADX + 상대강도 결합 스윙'). 잎이 유일하지 않거나 없으면 종전대로 None."""
    assert resolve("fundamental.adx").id == "technical.adx"
    assert resolve("technical.pbr").id == "fundamental.pbr"
    assert resolve("ranking.no_such_leaf") is None
    # 금액 지표와 증가율을 섞은 9B 표기 — 증가율 지표로 해석한다(2026-09-15 운영 실측).
    assert resolve("fundamental.operating_cf_growth").id == "fundamental.ocf_growth"
    assert resolve("operating_cash_flow_growth").id == "fundamental.ocf_growth"
    # 금액 지표 자체는 그대로다(증가율로 흡수하지 않는다).
    assert resolve("fundamental.operating_cf_amount").id == "fundamental.operating_cf_amount"
    # 미지원 항목은 잎 폴백 대상이 아니다 — 안내는 source_text 인용 경로(내부명 노출 금지)
    assert resolve("technical.beta") is None


def test_registry_unsupported_and_unknown():
    # 'FCF'는 v16.15부터 FCF 수익률(지원)로 해석된다 — 미지원 표본은 베타로 바꿨다.
    assert resolve("베타").supported == "UNSUPPORTED"
    assert resolve("존재하지않는지표") is None


def test_registry_resolves_new_negative_handling_metrics():
    """음수 재무데이터 처리 업그레이드로 추가된 5개 지표(EV/EBIT, EPS/EBITDA/영업현금흐름/
    잉여현금흐름 증가율)가 Registry에 정상 등록되어 있는지 확인."""
    assert resolve("EV/EBIT").id == "fundamental.ev_ebit"
    assert resolve("eps_growth").id == "fundamental.eps_growth"
    assert resolve("ebitda_growth").id == "fundamental.ebitda_growth"
    assert resolve("영업현금흐름증가율").id == "fundamental.ocf_growth"
    assert resolve("잉여현금흐름증가율").id == "fundamental.fcf_growth"
    # FCF 수익률(시총 대비)은 v16.15에서 지원 승격 — 'FCF Yield'·'잉여현금흐름수익률' 표기 모두 이것
    assert resolve("fcf_yield").id == "fundamental.fcf_yield"
    assert resolve("FCF Yield").id == "fundamental.fcf_yield"
    assert resolve("잉여현금흐름수익률").id == "fundamental.fcf_yield"
    assert resolve("fcf_yield").supported != "UNSUPPORTED"


def test_registry_matches_engine_literals():
    # Registry의 엔진 바인딩이 실제 엔진 스키마 Literal과 어긋나지 않는지 (드리프트 가드)
    from engine.nl_parser import FundamentalFilter, TechnicalSignal

    fund_literals = set(
        FundamentalFilter.model_fields["metric"].annotation.__args__
    )
    tech_literals = set(
        TechnicalSignal.model_fields["indicator"].annotation.__args__
    )
    for spec in REGISTRY.values():
        if spec.engine_binding is None:
            continue
        kind, key = spec.engine_binding
        if kind == "fundamental_filter":
            assert key in fund_literals, f"{spec.id} → 엔진에 없는 metric {key}"
        elif kind == "technical_signal":
            assert key in tech_literals, f"{spec.id} → 엔진에 없는 indicator {key}"


# ─── 검증 파이프라인 ──────────────────────────────────────────────────────────

def test_valid_complete_strategy_is_ready():
    intent = StrategyIntent.model_validate(_full_intent_dict())
    validated, report = run_validation(intent)
    assert report.status == "READY"
    assert report.is_valid


def test_price_vs_ma_encoding_is_valid():
    """'종가가 20일선 이탈'의 정본 표기는 ma_crossover(short 1 = 종가, long 20)다
    (엔진 close_1_sma=종가, 레거시 파서와 동일). 실측 사고(2026-07-27): 레지스트리가
    short_period 최소 2를 요구해 이 표기가 오류로 판정됐고, 오류는 사용자에게 전달되지도
    않은 채 모든 'N일선 이탈' 전략이 부분 컴파일로 흘렀다."""
    intent = StrategyIntent.model_validate(_full_intent_dict(
        exit_conditions=[{"factor": "technical.ma_crossover", "operator": "crosses_below",
                          "value": None,
                          "parameters": {"short_period": 1, "long_period": 20}}],
    ))
    _, report = run_validation(intent)
    assert report.errors == []
    assert report.status == "READY"


def test_unknown_factor_rejected():
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "미지의지표", "operator": ">=", "value": 1}],
    ))
    _, report = run_validation(intent)
    assert not report.is_valid
    assert "미지의지표" in report.unsupported_features


def test_unsupported_factor_suggests_alternative_without_substituting():
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "unsupported.interest_coverage", "operator": ">=", "value": 5}],
    ))
    validated, report = run_validation(intent)
    assert not report.is_valid
    assert any("이자보상배율" in f for f in report.unsupported_features)
    assert report.suggested_fixes  # 대체 제안은 하되
    # 조건이 다른 지표로 조용히 대체되지 않았다
    assert validated.strategy.entry_conditions[0].factor == "unsupported.interest_coverage"


def test_unresolvable_symbol_expression_surfaces_warning():
    """지정 종목 표현을 registry가 해석하지 못하면 조용히 버리지 않고 warning으로 알린다
    (계약 § 3 — LLM 패치 값 훼손('제주반도 semiconductor')이 무변경·무통보로 끝나던
    2026-07-26 사고). warning은 primary notices 채널로 사용자에게 노출된다."""
    intent = StrategyIntent.model_validate(_full_intent_dict(
        universe={"markets": ["KOSPI"], "sectors": [],
                  "symbols": ["005930", "제주반도 semiconductor"]},
    ))
    _, report = run_validation(intent)
    assert any("제주반도 semiconductor" in w for w in report.warnings)


def test_symbol_add_patch_compiles_to_target_union():
    """종목 추가 수정의 계약 경로 전체: 테마 지정 전략 → /universe/symbols/- 패치(문자열 값,
    프롬프트 규칙 10-1) → 검증 → 컴파일 = 기존 지정과의 합집합. LLM이 의미를 해석하고
    결정론은 형식 검증·registry 조회만 한다."""
    from engine.nl_parser import ParsedStrategy
    from strategy_conversation.compiler.strategy_decompiler import decompile_strategy
    from strategy_conversation.interpreter.models import PatchOp

    prev = ParsedStrategy(
        description="이재명 관련주 투자 전략",
        target_symbols=["005930", "000660", "004310"],
    )
    draft = decompile_strategy(prev)
    patched = apply_patches(draft, [PatchOp(
        op="add", path="/universe/symbols/-", value="제주반도체",
        source_text="제주반도체도 추가해줘",
    )])
    validated, report = run_validation(
        StrategyIntent(intent="MODIFY_STRATEGY", strategy=patched, confidence=1.0)
    )
    assert report.is_valid, report.errors
    parsed = compile_strategy(validated, report, prev.description)
    assert parsed.target_symbols == ["005930", "000660", "004310", "080220"]


def test_symbol_add_patch_with_object_value_not_silently_lost():
    """패치 값이 조건형 객체로 오는 드리프트도 조용히 소실되지 않는다 — source_text가
    구제되어 해석되거나(정상 표기면 합류), 해석 불가면 warning으로 보고된다."""
    from engine.nl_parser import ParsedStrategy
    from strategy_conversation.compiler.strategy_decompiler import decompile_strategy
    from strategy_conversation.interpreter.models import PatchOp

    draft = decompile_strategy(ParsedStrategy(
        description="테마 전략", target_symbols=["005930"],
    ))
    patched = apply_patches(draft, [PatchOp(
        op="add", path="/universe/symbols/-",
        value={"factor": None, "operator": None, "value": None, "source_text": "제주반도체"},
        source_text="제주반도체도 추가해줘",
    )])
    assert patched.universe.symbols == ["005930", "제주반도체"]
    validated, report = run_validation(
        StrategyIntent(intent="MODIFY_STRATEGY", strategy=patched, confidence=1.0)
    )
    parsed = compile_strategy(validated, report, "테마 전략")
    assert parsed.target_symbols == ["005930", "080220"]


def test_missing_threshold_generates_question_not_default():
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "fundamental.operating_margin", "operator": ">=",
                           "value": None, "source_text": "영업이익률이 높은"}],
    ))
    validated, report = run_validation(intent)
    assert report.status == "NEEDS_CLARIFICATION"
    assert "strategy.entry_conditions[0].value" in report.missing_fields
    question = next(
        q for q in report.clarification_questions
        if q.field == "strategy.entry_conditions[0].value"
    )
    assert question.recommended_value == 10  # Registry 추천값 (확정값 아님)
    # 검증이 값을 임의로 채우지 않았다
    assert validated.strategy.entry_conditions[0].value is None


def test_missing_parameter_question_uses_friendly_label():
    # 사고(2026-07-20): "신고가 돌파의 lookback_period 기간을..." — 내부 파라미터
    # 이름이 되묻기 질문에 그대로 노출. 사용자 친화 라벨로 표시해야 한다.
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "technical.breakout", "operator": "crosses_above",
                           "parameters": {}}],
    ))
    _, report = run_validation(intent)
    assert report.status == "NEEDS_CLARIFICATION"
    question = next(
        q for q in report.clarification_questions
        if q.field == "strategy.entry_conditions[0].parameters.lookback_period"
    )
    assert "lookback_period" not in question.question
    assert "기준 기간" in question.question


def test_breakout_lookback_filled_from_source_not_reasked():
    # 사고(2026-07-21): 사용자가 "52주 신고가"라고 명시했는데 LLM 인터프리터가 '52주'를
    # lookback_period로 옮기지 못하고 빈 파라미터를 내보내, 완결성 검증이 이미 말한 값을
    # 되묻던 문제. 되묻기 전에 조건의 source_text(LLM 인용)에서 채운다(명시적 기간이 있을
    # 때만 — 2026-07-26 계약 전환으로 원문 폴백은 제거, LLM 출력만 읽는다).
    from strategy_conversation.primary import _fill_deterministic_condition_params

    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "technical.breakout", "operator": "crosses_above",
                           "parameters": {}, "source_text": "52주 신고가를 새로 만들고"}],
    ))
    _fill_deterministic_condition_params(intent)
    assert intent.strategy.entry_conditions[0].parameters.get("lookback_period") == 252
    _, report = run_validation(intent)
    assert not any(
        q.field == "strategy.entry_conditions[0].parameters.lookback_period"
        for q in report.clarification_questions
    )


def test_breakout_without_explicit_period_still_asks():
    # 기간 언급이 아예 없는 '신고가 돌파'는 조용히 기본값(60)으로 확정하지 않고 되묻는다.
    from strategy_conversation.primary import _fill_deterministic_condition_params

    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "technical.breakout", "operator": "crosses_above",
                           "parameters": {}, "source_text": "신고가 돌파 시 매수"}],
    ))
    _fill_deterministic_condition_params(intent)
    assert intent.strategy.entry_conditions[0].parameters.get("lookback_period") is None
    _, report = run_validation(intent)
    assert report.status == "NEEDS_CLARIFICATION"


def test_fill_params_does_not_reinterpret_trading_value_quote_vocabulary():
    # 대원칙 1(2026-09-18): 종전엔 trading_value 조건의 인용을 어휘 정규식(_mentions_volume_surge)이
    # 다시 읽어 '급증·평균 대비' 표현이면 volume_spike로 바꿔치고 안내를 붙였다 — 인용의 의미를
    # 정규식이 판정하고 LLM이 고른 지표를 뒤집는 재심 구조였다(같은 인용에 안내 두 줄의 원인).
    # 인용 낱말로 지표를 바꾸지 않는다.
    from strategy_conversation.primary import _fill_deterministic_condition_params

    for factor, quote in (
        ("technical.trading_value", "거래량이 최근 평균보다 늘어난"),
        ("fundamental.trading_value", "최근 거래대금이 30일 평균보다 높은"),
    ):
        intent = StrategyIntent.model_validate(_full_intent_dict(
            entry_conditions=[{"factor": factor, "operator": ">",
                               "value": None, "source_text": quote}],
        ))
        notices = _fill_deterministic_condition_params(intent)
        assert intent.strategy.entry_conditions[0].factor == factor
        assert notices == []


def test_absolute_trading_value_threshold_not_reclassified():
    # '거래대금 100억 이상'은 정적 유동성 필터 — volume_spike로 바꾸지 않는다(급증 표현 아님).
    from strategy_conversation.primary import _fill_deterministic_condition_params

    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "technical.trading_value", "operator": ">=",
                           "value": 100, "source_text": "거래대금 100억 이상"}],
    ))
    _fill_deterministic_condition_params(intent)
    assert intent.strategy.entry_conditions[0].factor == "technical.trading_value"
    assert intent.strategy.entry_conditions[0].value == 100


def test_trading_value_average_comparison_lands_on_trading_value_ratio():
    # 사고(2026-09-16, 예시 '매출성장·PBR 추세 조건'): '최근 거래대금이 30일 평균보다 높은'을
    # LLM이 trading_value(period=30, 값 없음)로 냈고, 인용 정규식 재분류가 거래량 급증(OBV)으로
    # 바꿔 안내가 두 줄 나갔다. 정본은 엔진 v16.13 거래대금 배수 — 금액 없이 평균 기간만 실린
    # 거래대금 조건은 검증기가 형태만 보고 지표를 옮기며, 같은 이름('거래대금')의 변형이라
    # 근사 안내도 없다.
    from strategy_conversation.primary import (
        _approximation_notices, _fill_deterministic_condition_params,
    )

    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "fundamental.trading_value", "operator": ">",
                           "value": None, "parameters": {"period": 30},
                           "source_text": "최근 거래대금이 30일 평균보다 높은"}],
    ))
    assert _fill_deterministic_condition_params(intent) == []
    intent, _ = run_validation(intent)
    cond = intent.strategy.entry_conditions[0]
    assert (cond.factor, cond.operator, cond.parameters.get("period")) == (
        "technical.trading_value_ratio", ">", 30)
    assert _approximation_notices(intent.strategy) == []


def test_trading_value_amount_with_average_window_stays_amount_filter():
    # '60일 평균 거래대금 50억 이상'은 기간 평균의 금액 임계다 — 값이 있으면 배수로 옮기지 않는다.
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "fundamental.trading_value", "operator": ">=",
                           "value": 50, "parameters": {"period": 60},
                           "source_text": "최근 60일 평균 거래대금이 50억 원 이상"}],
    ))
    intent, _ = run_validation(intent)
    assert intent.strategy.entry_conditions[0].factor == "fundamental.trading_value"


def test_trading_value_ratio_quote_is_not_a_substitution():
    # 대체 감지는 인용이 부른 이름('거래대금' → 일평균거래대금)과 지표를 대조한다 — 같은 이름의
    # 변형(당일 금액·평균 대비 배수)을 대체로 오판하면 정본 착지에도 거짓 근사 안내가 붙는다.
    # 반대로 거래대금을 거래량 급증으로 바꾼 것은 계속 대체다.
    from strategy_conversation.primary import _substituted_factor
    from strategy_conversation.registry import indicator_registry
    from strategy_conversation.interpreter.models import StrategyCondition

    quote = "최근 거래대금이 30일 평균보다 높은"
    for factor, substituted in (
        ("technical.trading_value_ratio", False),
        ("technical.trading_value", False),
        ("fundamental.trading_value", False),
        ("technical.volume_spike", True),
    ):
        cond = StrategyCondition(factor=factor, source_text=quote)
        assert _substituted_factor(
            cond, indicator_registry.resolve(factor), indicator_registry) is substituted


def test_operating_income_growth_rate_quote_is_not_a_substitution():
    # 사고(2026-10-29~30, 뉴스 전략 테스트 '한미반도체'): "영업이익 성장률 30% 이상"을 LLM이
    # operating_income_growth로 정확히 냈는데, 별칭 표에 '성장률' 표기가 없어 인용이 '영업이익'
    # (ebit)만 부른 것으로 읽혀 "영업이익증가율로 가깝게 반영했어요" 거짓 근사 안내가 나갔다.
    # 금액 지표(ebit)를 넣은 것은 계속 대체다.
    from strategy_conversation.primary import _substituted_factor
    from strategy_conversation.registry import indicator_registry
    from strategy_conversation.interpreter.models import StrategyCondition

    quote = "영업이익 성장률이 30% 이상"
    for factor, substituted in (
        ("fundamental.operating_income_growth", False),
        ("fundamental.operating_margin", True),
    ):
        cond = StrategyCondition(factor=factor, source_text=quote)
        assert _substituted_factor(
            cond, indicator_registry.resolve(factor), indicator_registry) is substituted


def test_pending_source_text_double_report_covered():
    # 사고(2026-08-14, '매출성장·PBR 추세 조건' 예시): LLM이 값-대기 조건을
    # unsupported_features에도 사용자 표현으로 이중 기입 — 라벨("매출액증가율")과 표기가
    # 달라 중복 제외가 새고, 값 확인을 기다리는 조건이 "지원하지 않아 반영 못했어요"라는
    # 거짓 안내를 받았다. source_text 포함 대조로 걷어낸다.
    from strategy_conversation.primary import _covered_by_pending_texts

    pending = [
        {"role": "entry", "label": "매출액증가율", "source_text": "매출 성장률이 양호하고"},
        {"role": "entry", "label": "PBR(주가순자산비율)", "source_text": "PBR이 과도하게 높지 않은"},
    ]
    assert _covered_by_pending_texts("매출 성장률이 양호하고, PBR이 과도하게 높지 않은", pending)
    assert _covered_by_pending_texts("매출 성장률이 양호하고", pending)
    # 값-대기 채널이 다루지 않는 진짜 미지원 개념은 계속 안내돼야 한다.
    assert not _covered_by_pending_texts("파동이론 저점", pending)
    assert not _covered_by_pending_texts("", pending)


def test_entry_misplaced_dead_cross_relocated_to_exit():
    # 사고(2026-08-14, '반도체 업종 골든크로스' 예시): "데드크로스가 나오면 매도"를 LLM이
    # entry_conditions에 앉혀 명시한 매도 규칙이 사라지고 진입에 동일 매수 신호 2개가 남았다.
    # dead_cross는 선언('매도 신호'·crosses_below)이 정본 — 청산이 비어 있으면 선언대로
    # 청산 레인으로 옮긴다(연산자 덮어쓰기와 같은 선언 기반 정규화).
    from strategy_conversation.primary import _fill_deterministic_condition_params

    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "concept.golden_cross", "source_text": "골든크로스가 나오면"},
            {"factor": "concept.dead_cross", "source_text": "데드크로스가 나오면"},
        ],
    ))
    _fill_deterministic_condition_params(intent)
    assert [c.factor for c in intent.strategy.entry_conditions] == ["concept.golden_cross"]
    assert [c.factor for c in intent.strategy.exit_conditions] == ["concept.dead_cross"]


def test_contrarian_dead_cross_entry_stays():
    # 인용에 매수 계열 표기가 있으면 역발상 진입 발화 — 옮기지 않는다.
    from strategy_conversation.primary import _fill_deterministic_condition_params

    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "concept.dead_cross", "source_text": "데드크로스가 나오면 매수"},
        ],
    ))
    _fill_deterministic_condition_params(intent)
    assert [c.factor for c in intent.strategy.entry_conditions] == ["concept.dead_cross"]
    assert intent.strategy.exit_conditions == []


def test_dead_cross_entry_kept_when_exit_present():
    # 청산이 이미 있으면 배치가 모호하지 않다 — 진입의 dead_cross를 건드리지 않는다.
    from strategy_conversation.primary import _fill_deterministic_condition_params

    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "concept.dead_cross", "source_text": "데드크로스가 나오면"},
        ],
        exit_conditions=[
            {"factor": "technical.ma_crossover", "operator": "crosses_below",
             "parameters": {"short_period": 1, "long_period": 20},
             "source_text": "20일선 이탈 시 매도"},
        ],
    ))
    _fill_deterministic_condition_params(intent)
    assert [c.factor for c in intent.strategy.entry_conditions] == ["concept.dead_cross"]
    assert [c.factor for c in intent.strategy.exit_conditions] == ["technical.ma_crossover"]


def test_fabricated_condition_dropped_with_notice():
    # 사고(2026-08-14, 프롬프트 v3.7 재검증): '반도체 업종 골든크로스' 예시에서 인터프리터가
    # 말한 적 없는 '거래대금 50억 원 이상' 조건을 인용문까지 지어내 조용히 추가했다(프롬프트
    # 예시 코퍼스 유출). 출처 인용 대조(수정 환각 게이트 ①과 동일 판정)로 빼고 안내한다.
    from strategy_conversation.primary import _drop_fabricated_conditions

    user_input = ("반도체 관련주만 모아서 간단하게 실험해 보고 싶어요. 반도체 업종 종목 중 "
                  "골든크로스가 나오면 매수하고 데드크로스가 나오면 매도해 주세요.")
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "concept.golden_cross", "source_text": "골든크로스가 나오면 매수"},
            {"factor": "fundamental.trading_value", "operator": ">=", "value": 50,
             "source_text": "거래대금 50억 원 이상인 종목 중"},
        ],
    ))
    notices = _drop_fabricated_conditions(intent, user_input)
    factors = [c.factor for c in intent.strategy.entry_conditions]
    assert factors == ["concept.golden_cross"]
    assert any("거래대금 50억" in n for n in notices)


def test_paraphrased_quote_condition_survives_echo_guard():
    # 인용을 가볍게 다듬은 진짜 조건(조사 생략 등)은 4자 연속 조각 에코로 살아남는다 —
    # 오살하면 이 가드가 막으려는 '조용한 소실'을 가드가 일으킨다. 인용 없는 조건도 불변.
    from strategy_conversation.primary import _drop_fabricated_conditions

    user_input = "골든크로스가 나오면 사고 싶어요"
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "concept.golden_cross", "source_text": "골든크로스 발생 시 매수"},
            {"factor": "technical.rsi", "operator": "<=", "value": 30, "source_text": None},
        ],
    ))
    notices = _drop_fabricated_conditions(intent, user_input)
    assert [c.factor for c in intent.strategy.entry_conditions] == [
        "concept.golden_cross", "technical.rsi"]
    assert notices == []


def test_conflicting_conditions_detected():
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.per", "operator": "<=", "value": 10},
            {"factor": "fundamental.per", "operator": ">=", "value": 20},
        ],
    ))
    _, report = run_validation(intent)
    assert not report.is_valid
    assert any("모순" in e for e in report.errors)


def test_crossover_short_ge_long_detected():
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "technical.ma_crossover", "operator": "crosses_above",
                           "parameters": {"short_period": 60, "long_period": 20}}],
    ))
    _, report = run_validation(intent)
    assert any("단기" in e for e in report.errors)


def test_rsi_value_out_of_range_detected():
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "technical.rsi", "operator": "<=", "value": 150,
                           "parameters": {"period": 14}}],
    ))
    _, report = run_validation(intent)
    assert any("RSI" in e and "범위" in e for e in report.errors)


def test_rsi_period_too_small_detected():
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "technical.rsi", "operator": "<=", "value": 30,
                           "parameters": {"period": 1}}],
    ))
    _, report = run_validation(intent)
    assert any("period=1" in e for e in report.errors)


def test_operator_not_allowed_detected():
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "fundamental.per", "operator": "crosses_above",
                           "value": 10}],
    ))
    _, report = run_validation(intent)
    assert any("연산자" in e for e in report.errors)


def test_ranking_without_count_and_frequency_asks():
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[],
        ranking=[{"metric": "ranking.return", "lookback_days": 60}],
        portfolio={"selection_count": None, "rebalance_frequency": None},
    ))
    _, report = run_validation(intent)
    assert report.status == "NEEDS_CLARIFICATION"
    fields = {q.field for q in report.clarification_questions}
    assert "strategy.portfolio.selection_count" in fields
    assert "strategy.portfolio.rebalance_frequency" in fields


def test_designated_symbols_are_not_asked_how_many_to_select():
    """[회귀 2026-07-31] '삼성전자만으로 전략'에 "상위 몇 종목을 선택할까요?"가 나갔다.

    완결성 검증이 유니버스를 보지 않아 KOSPI·ETF·단일 종목에 **바이트 동일한** 질문을
    냈다. 종목이 이미 지정됐으면 '몇 종목을 고를지'는 성립하지 않는다(FR-STR-068과 같은
    계약). 리밸런싱은 지정 종목이 여럿일 때 여전히 성립하므로 계속 묻는다.
    """
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[],
        universe={"markets": ["KOSPI"], "symbols": ["005930"]},
        ranking=[{"metric": "ranking.return", "lookback_days": 60}],
        portfolio={"selection_count": None, "rebalance_frequency": None},
    ))
    _, report = run_validation(intent)
    fields = {q.field for q in report.clarification_questions}
    assert "strategy.portfolio.selection_count" not in fields
    assert "strategy.portfolio.rebalance_frequency" in fields


def test_low_confidence_does_not_leak_to_user():
    # 사고(2026-07-17): "확신이 낮습니다 — 확인해 주시겠어요?"가 사용자에게 노출.
    # confidence는 텔레메트리 전용 — 상태 판정·경고·질문 어디에도 쓰지 않는다.
    data = _full_intent_dict()
    data["confidence"] = 0.0
    _, report = run_validation(StrategyIntent.model_validate(data))
    assert report.status == "READY"
    assert report.clarification_questions == []
    assert not any("신뢰도" in w or "확신" in w for w in report.warnings)


def test_sector_normalized_and_unknown_sector_rejected():
    intent = StrategyIntent.model_validate(_full_intent_dict(
        universe={"markets": ["KOSPI", "KOSDAQ"], "sectors": ["반도체"]},
    ))
    validated, report = run_validation(intent)
    assert validated.strategy.universe.sectors == ["반도체"]

    intent2 = StrategyIntent.model_validate(_full_intent_dict(
        universe={"markets": ["KOSPI"], "sectors": ["우주광물채굴"]},
    ))
    _, report2 = run_validation(intent2)
    assert any("우주광물채굴" in e for e in report2.errors)


def test_multiple_sectors_normalized_with_spacing_drift():
    """복수 업종은 전부 정본화된다 — 4B의 글자 사이 공백 드리프트('2 차 전 지')도
    _sector_key가 흡수한다(실측 2026-07-25, 프롬프트 규칙 6-0 E2E 프로브)."""
    intent = StrategyIntent.model_validate(_full_intent_dict(
        universe={"markets": ["KOSPI", "KOSDAQ"], "sectors": ["반도체", "2 차 전 지"]},
    ))
    validated, report = run_validation(intent)
    assert validated.strategy.universe.sectors == ["반도체", "이차전지"]
    assert report.is_valid


def test_system_prompt_sector_rule_contract():
    """규칙 6-0 계약 가드 — 업종 제한은 지원 기능이며 universe.sectors에 채운다.

    실측 사고(2026-07-25): 4B가 규칙 3('목록에 없는 개념→unsupported')을 업종에도 적용해
    '업종/테마 기반 종목 선택 (반도체, 로봇)'을 unsupported_features로 분류하고 sectors를
    비운 채 되묻기를 냈다. 지표 목록은 조건용이지 유니버스용이 아님을 명시한다."""
    from strategy_conversation.interpreter.prompts import build_system_prompt

    prompt = build_system_prompt()
    assert "업종/테마 제한은 지원 기능" in prompt
    assert 'sectors=["반도체","로봇"]' in prompt
    assert "unsupported_features에 넣지 말고" in prompt


def test_rebalance_frequency_alias_normalized():
    intent = StrategyIntent.model_validate(_full_intent_dict(
        portfolio={"selection_count": 10, "rebalance_frequency": "분기별"},
    ))
    validated, report = run_validation(intent)
    assert validated.strategy.portfolio.rebalance_frequency == "quarterly"
    assert report.is_valid


def test_non_strategy_intent_not_compiled():
    intent = StrategyIntent.model_validate(
        {"intent": "NON_STRATEGY_REQUEST", "confidence": 0.9}
    )
    _, report = run_validation(intent)
    assert not report.is_valid
    assert report.status == "REJECTED"


# ─── 컴파일러 ────────────────────────────────────────────────────────────────

def test_compile_full_strategy_to_parsed_strategy():
    intent = StrategyIntent.model_validate(_full_intent_dict())
    validated, report = run_validation(intent)
    parsed = compile_strategy(validated, report, "PER 10 이하 20종목 매월 리밸런싱 손절 8%")
    assert parsed.universe == ["KOSPI"]
    assert parsed.fundamental_filters[0].metric == "per"
    assert parsed.fundamental_filters[0].operator == "<="
    assert parsed.fundamental_filters[0].value == 10
    assert parsed.max_positions == 20
    assert parsed.rebalancing_period == "monthly"
    assert parsed.stop_loss_pct == 8.0
    assert parsed.backtest_period == "5y"  # 컴파일 단계 기본값


def test_pcr_condition_compiles_to_backtest_filter():
    """PCR 정식 지원 승격(2026-08-03) — registry 해석 → FundamentalFilter →
    to_backtest_request의 filter 조건까지 끝-끝 배선을 고정한다."""
    assert resolve("pcr").id == "fundamental.pcr"
    assert resolve("주가현금흐름비율").id == "fundamental.pcr"

    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "fundamental.pcr", "operator": "<=", "value": 10,
                           "source_text": "PCR 10 이하"}],
    ))
    validated, report = run_validation(intent)
    assert report.is_valid, (report.errors, report.missing_fields)
    parsed = compile_strategy(validated, report, "PCR 10 이하 20종목")
    assert [(f.metric, f.operator, f.value) for f in parsed.fundamental_filters] == \
        [("pcr", "<=", 10.0)]

    from engine.strategy_converter import to_backtest_request
    req = to_backtest_request(parsed, resolve_symbols=False)
    pcr_conds = [c for c in req["entry"]["conditions"] if c["id"] == "pcr"]
    assert pcr_conds and pcr_conds[0]["type"] == "filter"
    assert pcr_conds[0]["params"] == {"operator": "<=", "value": 10.0}


def test_compile_technical_and_ranking():
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "technical.ma_crossover", "operator": "crosses_above",
                           "parameters": {"short_period": 20, "long_period": 60}}],
        exit_conditions=[{"factor": "technical.rsi", "operator": ">=", "value": 70,
                          "parameters": {"period": 14}}],
        ranking=[{"metric": "ranking.return", "lookback_days": 90}],
    ))
    validated, report = run_validation(intent)
    assert report.is_valid, (report.errors, report.missing_fields)
    parsed = compile_strategy(validated, report, "테스트")
    entry = parsed.entry_signals[0]
    assert entry.indicator == "ma_crossover"
    assert (entry.short_period, entry.long_period, entry.signal_type) == (20, 60, "buy")
    exit_sig = parsed.exit_signals[0]
    assert (exit_sig.indicator, exit_sig.signal_type, exit_sig.value) == ("rsi", "sell", 70)
    assert parsed.ranking_metric == "return"
    assert parsed.ranking_lookback_days == 90


def test_distinct_ranking_lookbacks_survive_compile_and_roundtrip():
    """Two return horizons remain distinct regardless of input order."""
    from strategy_conversation.compiler.strategy_decompiler import decompile_strategy

    compiled = []
    for days in ([20, 60], [60, 20]):
        intent = StrategyIntent.model_validate(_full_intent_dict(
            ranking=[{"metric": "ranking.return", "lookback_days": day} for day in days],
        ))
        validated, report = run_validation(intent)
        assert report.is_valid, (report.errors, report.missing_fields)
        parsed = compile_strategy(validated, report, "Two return horizons")
        assert parsed.ranking_metric == "composite"
        assert sorted(c.lookback_days for c in parsed.ranking_components) == [20, 60]

        roundtrip = decompile_strategy(parsed)
        revalidated, rereport = run_validation(StrategyIntent(
            intent="CREATE_STRATEGY", strategy=roundtrip, confidence=1.0,
        ))
        recompiled = compile_strategy(revalidated, rereport, "Two return horizons")
        assert recompiled.ranking_components == parsed.ranking_components
        compiled.append(parsed)

    assert sorted((c.metric, c.lookback_days) for c in compiled[0].ranking_components) == \
        sorted((c.metric, c.lookback_days) for c in compiled[1].ranking_components)

    duplicate = StrategyIntent.model_validate(_full_intent_dict(
        ranking=[{"metric": "ranking.return", "lookback_days": 20}] * 2,
    ))
    validated, report = run_validation(duplicate)
    parsed = compile_strategy(validated, report, "Repeated return horizon")
    assert parsed.ranking_metric == "return"
    assert parsed.ranking_lookback_days == 20
    assert parsed.ranking_components is None


def test_multi_entry_condition_defaults_to_and_logic():
    """실측 사고(2026-08-03): "RSI 50 돌파하면서 MACD 골든크로스 동시에"처럼 진입 조건이
    2개 이상이면 to_backtest_request가 'logic'을 명시하지 않는 한 엔진(SignalEngine)의
    기본값 OR로 조용히 실행돼, 사용자가 말한 AND가 지켜지지 않았다. entry_logic 기본값
    "AND"가 compile_strategy → to_backtest_request까지 전달되는지 고정한다."""
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "technical.rsi", "operator": ">=", "value": 50},
            {"factor": "technical.macd", "operator": "crosses_above"},
        ],
    ))
    assert intent.strategy.entry_logic == "AND"  # LLM이 출력하지 않아도 기본값
    validated, report = run_validation(intent)
    assert report.is_valid, (report.errors, report.missing_fields)
    parsed = compile_strategy(validated, report, "테스트")
    assert parsed.entry_logic == "AND"

    from engine.strategy_converter import to_backtest_request
    req = to_backtest_request(parsed, resolve_symbols=False)
    assert req["entry"]["logic"] == "AND"


def test_explicit_or_entry_logic_propagates_to_backtest_request():
    """"또는"처럼 대안 관계를 명시하면 OR도 끝까지 전달돼야 한다."""
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "technical.rsi", "operator": ">=", "value": 50},
            {"factor": "technical.macd", "operator": "crosses_above"},
        ],
        entry_logic="OR",
    ))
    validated, report = run_validation(intent)
    parsed = compile_strategy(validated, report, "테스트")
    assert parsed.entry_logic == "OR"

    from engine.strategy_converter import to_backtest_request
    req = to_backtest_request(parsed, resolve_symbols=False)
    assert req["entry"]["logic"] == "OR"


def test_compile_refuses_invalid_report():
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "fundamental.per", "operator": "<=", "value": None}],
    ))
    validated, report = run_validation(intent)
    assert not report.is_valid
    with pytest.raises(StrategyCompileError):
        compile_strategy(validated, report, "PER 낮은 종목")


def test_compile_partial_drops_pending_conditions_only():
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.operating_margin", "operator": ">=", "value": None},
            {"factor": "fundamental.per", "operator": "<=", "value": 10},
        ],
    ))
    validated, report = run_validation(intent)
    assert not report.is_valid
    from strategy_conversation.compiler.strategy_compiler import compile_partial

    parsed, dropped, pending = compile_partial(validated, report, "영업이익률 높고 PER 10 이하")
    assert [f.metric for f in parsed.fundamental_filters] == ["per"]
    assert dropped == ["영업이익률"]
    # 값 미정 드롭은 구조화 목록으로도 나온다 — 프론트 요약의 "값 대기" 표시 근거
    assert pending == [{"role": "entry", "label": "영업이익률", "source_text": None}]


def test_compile_partial_never_leaks_internal_factor_id_as_label():
    """회귀: 레지스트리에 없는 팩터의 라벨로 내부 식별자가 사용자에게 노출되면 안 된다.

    2026-08-04 실측 — "고배당률 종목 중에 베타 낮은 것"이
    "'technical.beta' 조건은 값 확인 전까지 전략에 반영되지 않았어요."를 냈다.
    표시명이 없으면 사용자가 실제로 말한 표현(source_text)을 쓴다.
    """
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "technical.beta", "operator": "<=", "value": None,
             "source_text": "베타 낮은"},
        ],
    ))
    validated, report = run_validation(intent)
    from strategy_conversation.compiler.strategy_compiler import compile_partial

    _parsed, dropped, pending = compile_partial(validated, report, "베타 낮은 종목")
    labels = list(dropped) + [p["label"] for p in pending]
    assert labels, "드롭이 전혀 없으면 이 회귀를 검증할 수 없다"
    assert all("." not in lbl for lbl in labels), f"내부 식별자 노출: {labels}"
    assert all(lbl == "베타 낮은" for lbl in labels)


def test_compile_partial_label_falls_back_to_bare_factor_name():
    """source_text조차 없으면 최소한 네임스페이스 접두는 떼어낸다."""
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "technical.beta", "operator": "<=", "value": None},
        ],
    ))
    validated, report = run_validation(intent)
    from strategy_conversation.compiler.strategy_compiler import compile_partial

    _parsed, dropped, pending = compile_partial(validated, report, "베타 낮은 종목")
    labels = list(dropped) + [p["label"] for p in pending]
    assert labels and all(lbl == "beta" for lbl in labels), labels


# ─── 재무 팩터 랭킹 (2026-08-03: '영업이익률 상위 20종목') ────────────────────

def _ranking_intent(metric, direction="top", markets=None):
    return StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[],
        ranking=[{"metric": metric, "direction": direction}],
        universe={"markets": markets or ["KOSPI"], "sectors": [], "symbols": []},
    ))


def test_fundamental_ranking_compiles_metric_and_direction():
    validated, report = run_validation(_ranking_intent("fundamental.operating_margin"))
    assert report.is_valid
    parsed = compile_strategy(validated, report, "영업이익률 상위 20종목")
    assert parsed.ranking_metric == "operating_margin"
    # top(기본)은 저장하지 않는다 — 방향 미지정 기존 전략의 strategy_id 불변
    assert parsed.ranking_direction is None
    assert parsed.ranking_lookback_days is None  # lookback은 모멘텀 전용

    validated, report = run_validation(_ranking_intent("PER", direction="bottom"))
    parsed = compile_strategy(validated, report, "PER 낮은 상위 20종목")
    assert (parsed.ranking_metric, parsed.ranking_direction) == ("per", "bottom")


def test_fundamental_ranking_flows_to_engine_risk_params():
    from engine.strategy_converter import to_backtest_request

    validated, report = run_validation(_ranking_intent("fundamental.net_income"))
    parsed = compile_strategy(validated, report, "당기순이익 상위 20종목")
    req = to_backtest_request(parsed, resolve_symbols=False)
    assert req["risk"]["ranking_metric"] == "net_income"
    # 재무 랭킹은 lookback이 없다 — 60일 기본값을 물질화하면 모멘텀으로 위장된다
    assert req["risk"]["ranking_lookback_days"] is None


def test_fundamental_ranking_decompile_roundtrip():
    from strategy_conversation.compiler.strategy_decompiler import decompile_strategy

    validated, report = run_validation(_ranking_intent("fundamental.per", direction="bottom"))
    parsed = compile_strategy(validated, report, "PER 낮은 상위 20종목")
    spec = decompile_strategy(parsed)
    assert spec.ranking[0].metric == "fundamental.per"
    assert spec.ranking[0].direction == "bottom"
    # 재검증-재컴파일해도 같은 전략(수정 턴 라운드트립 계약)
    v2, r2 = run_validation(StrategyIntent(intent="CREATE_STRATEGY", strategy=spec, confidence=1.0))
    p2 = compile_strategy(v2, r2, None)
    assert (p2.ranking_metric, p2.ranking_direction) == ("per", "bottom")


def test_fundamental_ranking_rejected_for_etf_universe():
    # ETF는 기업 재무지표가 성립하지 않는다 — 오류+제거(조건 검사와 동일 계약)
    validated, report = run_validation(
        _ranking_intent("fundamental.operating_margin", markets=["ETF"]))
    assert not report.is_valid
    assert any("랭킹" in e for e in report.errors)
    assert validated.strategy.ranking == []


def test_momentum_ranking_unchanged_by_fundamental_ranking_support():
    # 산정 기간을 명시한다 — 미지정이면 되묻기(NEEDS_CLARIFICATION)가 정상 동작이라
    # READY 컴파일이 성립하지 않는다(2026-08-10 사용자 지시 "60일 강제 금지").
    intent = _ranking_intent("return")
    intent.strategy.ranking[0].lookback_days = 60
    validated, report = run_validation(intent)
    parsed = compile_strategy(validated, report, "60일 수익률 상위")
    assert parsed.ranking_metric == "return"
    assert parsed.ranking_direction is None


# ─── Primary Mode (Phase 2) ──────────────────────────────────────────────────

class _StubPrimaryInterpreter:
    def __init__(self, intent_data, unreflected=None):
        from strategy_conversation.interpreter.llm_strategy_interpreter import (
            InterpreterResult,
        )
        self._result = InterpreterResult(
            intent=StrategyIntent.model_validate(intent_data),
            raw_output="{}", repair_attempts=0, latency_ms=1.0, model_name="stub",
            unreflected_numbers=unreflected,
        )

    def interpret(self, user_input, draft=None, pending_question=None, on_stage=None, **kwargs):
        return self._result


def _run_primary_with(monkeypatch, intent_data, user_input="테스트", unreflected=None):
    from strategy_conversation import primary

    monkeypatch.setattr(primary, "_interpreter_singleton",
                        _StubPrimaryInterpreter(intent_data, unreflected))
    return primary.run_primary_parse(user_input)


def _confirmed_ma_quotes(intent, *_args, **_kwargs):
    """Fixed accepted evidence for tests whose subject is outside quote policy."""
    from strategy_conversation.interpreter.quote_check import QuoteVerdicts, Verdict, MA_FACTORS
    return QuoteVerdicts([(c, Verdict("yes", "moving_average"))
                          for field in ("entry_conditions", "exit_conditions")
                          for c in getattr(intent.strategy, field) if c.factor in MA_FACTORS])


def test_primary_ready_strategy_compiles_without_questions(monkeypatch):
    # user_input은 조건 인용("PER 10 이하")을 포함해야 한다 — 출처 인용 대조 가드(2026-08-14)가
    # 입력에 없는 인용의 조건을 환각으로 보고 빼기 때문(운영에선 인용이 발화에서 나온다).
    result = _run_primary_with(monkeypatch, _full_intent_dict(),
                               "KOSPI에서 PER 10 이하 20종목 매월 리밸런싱, 손절 8%")
    assert result is not None
    assert result["parsed"].fundamental_filters[0].metric == "per"
    assert result["clarification_question"] is None
    assert result["interpreter"]["validation_status"] == "READY"


def test_qualitative_return_check_requires_grounded_verdict():
    from strategy_conversation.interpreter.relative_return_check import (
        reconcile_qualitative_return,
    )

    quote = "최근 60거래일 수익률도 양호한"
    utterance = f"{quote} 종목을 10개 고르자"
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "technical.relative_return", "operator": ">",
                           "value": 0, "parameters": {"period": 60},
                           "source_text": quote}],
    ))
    original = intent.model_dump()

    assert reconcile_qualitative_return(
        intent, utterance, lambda *_a, **_k: '{"kind":"return_rank","quote":"없는 구절"}',
    ) == []
    assert intent.model_dump() == original

    assert reconcile_qualitative_return(
        intent, utterance,
        lambda *_a, **_k: json.dumps({"kind": "relative_positive", "quote": quote},
                                    ensure_ascii=False),
    ) == []
    assert intent.model_dump() == original
    assert reconcile_qualitative_return(
        intent, utterance, lambda *_a, **_k: '{"kind":"unclear","quote":null}',
    ) == []
    assert intent.model_dump() == original


def test_primary_qualitative_return_does_not_invent_zero(monkeypatch):
    from strategy_conversation.interpreter import relative_return_check

    quote = "최근 60거래일 수익률도 양호한"
    utterance = f"KOSPI에서 PER 10 이하이고 {quote} 종목 10개"
    data = _full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.per", "operator": "<=", "value": 10,
             "source_text": "PER 10 이하"},
            {"factor": "technical.relative_return", "operator": ">", "value": 0,
             "parameters": {"period": 60}, "source_text": quote},
        ],
        portfolio={"selection_count": 10, "rebalance_frequency": "monthly"},
    )
    monkeypatch.setattr(relative_return_check, "classify_return_quote",
                        lambda *_a, **_k: "qualitative_return")
    result = _run_primary_with(monkeypatch, data, utterance)

    assert result is not None
    assert [(f.metric, f.value) for f in result["parsed"].fundamental_filters] == [("per", 10)]
    assert not any(getattr(s, "metric", None) == "relative_return"
                   and getattr(s, "value", None) == 0
                   for s in result["parsed"].entry_signals)
    assert result["clarification_question"]
    assert any(quote in n and "기준값" in n for n in result["notices"])


def test_primary_qualitative_return_rank_keeps_other_conditions(monkeypatch):
    from strategy_conversation.interpreter import relative_return_check

    quote = "최근 60거래일 수익률 상위"
    utterance = f"KOSPI에서 PER 10 이하이고 {quote} 10개"
    data = _full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.per", "operator": "<=", "value": 10,
             "source_text": "PER 10 이하"},
            {"factor": "technical.relative_return", "operator": ">", "value": 0,
             "parameters": {"period": 60}, "source_text": quote},
        ],
        portfolio={"selection_count": 10, "rebalance_frequency": "monthly"},
    )
    monkeypatch.setattr(relative_return_check, "classify_return_quote",
                        lambda *_a, **_k: "return_rank")
    result = _run_primary_with(monkeypatch, data, utterance)

    assert result is not None
    assert result["parsed"].ranking_metric == "return"
    assert result["parsed"].ranking_lookback_days == 60
    assert [(f.metric, f.value) for f in result["parsed"].fundamental_filters] == [("per", 10)]


def test_invalid_breakout_operator_notice_uses_readable_direction():
    """The KR display sweep exposed raw crossover enum names in a notice."""
    data = _full_intent_dict(entry_conditions=[
        {"factor": "technical.breakout", "operator": "crosses_below",
         "value": None, "parameters": {"lookback_period": 20},
         "source_text": "20일 고점을 넘기는 날"},
    ])

    _validated, report = run_validation(StrategyIntent.model_validate(data))

    assert report.errors
    assert any("하향 돌파" in error and "상향 돌파" in error for error in report.errors)
    assert all("crosses_below" not in error and "crosses_above" not in error
               for error in report.errors)


def test_primary_invalid_breakout_notice_is_user_readable(monkeypatch):
    quote = "20일 고점을 넘기는 날"
    data = _full_intent_dict(entry_conditions=[
        {"factor": "technical.breakout", "operator": "crosses_below",
         "value": None, "parameters": {"lookback_period": 20},
         "source_text": quote},
    ])

    result = _run_primary_with(monkeypatch, data, f"KOSPI에서 {quote} 매수")

    assert result is not None
    assert any("하향 돌파" in notice and "상향 돌파" in notice
               for notice in result["notices"])
    assert all("crosses_below" not in notice and "crosses_above" not in notice
               for notice in result["notices"])


def test_primary_reports_invalid_risk_value_and_preserves_entry(monkeypatch):
    data = _full_intent_dict(
        risk_management={"position_sizing": {"method": "kelly", "kelly_fraction": 2}},
    )
    result = _run_primary_with(
        monkeypatch, data, "KOSPI에서 PER 10 이하 20종목 매월 리밸런싱, 켈리 배수 2",
    )

    assert result is not None
    assert [f.metric for f in result["parsed"].fundamental_filters] == ["per"]
    assert result["clarification_question"]
    assert any("켈리 배수" in notice and "범위" in notice for notice in result["notices"])


def test_primary_relative_strength_duplicate_condition_folds_into_ranking(monkeypatch):
    """[2026-09-14] '최근 60거래일 상대강도 상위 20%'를 120B가 랭킹(return 60d)과 조건
    technical.relative_return(같은 기간)으로 이중 생성 — 값 0이면 말하지 않은 '시장보다
    강한' 필터가 생기고 null이면 엉뚱한 기준값 되묻기가 나갔다. 조건을 걷고 안내한다."""
    for value in (0, None):
        data = _full_intent_dict(
            universe={"markets": ["KOSPI200"], "sectors": []},
            entry_conditions=[
                {"factor": "technical.relative_return", "operator": ">", "value": value,
                 "parameters": {"period": 60}, "source_text": "최근 60거래일 상대강도가 상위"},
            ],
            ranking=[{"metric": "return", "lookback_days": 60, "direction": "top"}],
            portfolio={"selection_percent": 20, "rebalance_frequency": "monthly"},
        )
        result = _run_primary_with(
            monkeypatch, data, "KOSPI200 종목 중 최근 60거래일 상대강도가 상위 20%에 속한 종목만 매월 리밸런싱, 손절 8%")
        assert result is not None
        assert result["parsed"].entry_signals == [], result["parsed"].entry_signals
        assert result["parsed"].ranking_metric == "return"
        assert "초과수익률" not in (result["clarification_question"] or "")
        assert any("기간 수익률 랭킹으로 반영했어요" in n for n in result["notices"]), result["notices"]


def test_primary_relative_return_with_own_value_is_kept_beside_ranking(monkeypatch):
    """값이 0·null이 아닌 초과수익률 조건은 별도 조건이다 — 랭킹과 공존."""
    data = _full_intent_dict(
        universe={"markets": ["KOSPI200"], "sectors": []},
        entry_conditions=[
            {"factor": "technical.relative_return", "operator": ">", "value": 5,
             "parameters": {"period": 60}, "source_text": "시장보다 5%p 이상 앞선"},
        ],
        ranking=[{"metric": "return", "lookback_days": 60, "direction": "top"}],
        portfolio={"selection_count": 10, "rebalance_frequency": "monthly"},
    )
    result = _run_primary_with(
        monkeypatch, data, "KOSPI200에서 60일 수익률이 시장보다 5%p 이상 앞선 종목 중 상위 10종목, 매월 리밸런싱, 손절 8%")
    assert result is not None
    assert [s.indicator for s in result["parsed"].entry_signals] == ["relative_return"]


def test_primary_bare_relative_return_ranking_notice_names_market_relative_ranking(monkeypatch):
    """[2026-10-07 예시 34] 랭킹 칸의 접두어 없는 'relative_return'이 조건 지표로 resolve돼
    시장 대비 랭킹으로 반영하고도 "기간 수익률 랭킹으로 반영했어요"라고 안내했다."""
    data = _full_intent_dict(
        universe={"markets": ["KOSPI200"], "sectors": []},
        entry_conditions=[
            {"factor": "technical.relative_return", "operator": ">", "value": None,
             "parameters": {"period": 60}, "source_text": "최근 60거래일 상대강도가 상위"},
        ],
        ranking=[{"metric": "relative_return", "lookback_days": 60, "direction": "top"}],
        portfolio={"selection_percent": 20, "rebalance_frequency": "monthly"},
    )
    result = _run_primary_with(
        monkeypatch, data, "KOSPI200 종목 중 최근 60거래일 상대강도가 상위 20%에 속한 종목만 매월 리밸런싱, 손절 8%")
    assert result is not None
    assert result["parsed"].ranking_metric == "relative_return"
    assert not any("기간 수익률 랭킹" in n for n in result["notices"]), result["notices"]
    assert any("시장 대비 초과수익률 랭킹으로 반영했어요" in n for n in result["notices"]), result["notices"]


def test_primary_rsi_rebound_valueless_twin_does_not_ask_given_value(monkeypatch):
    """[2026-10-07 예시 46, 120B 2/3] "RSI가 30 이하로 떨어졌다가 다시 반등하는"을 반등
    조건(crosses_above 30)과 같은 인용의 값 없는 RSI 조건으로 쪼개 내면, 사용자가 말한 30을
    "RSI 기준값을 얼마로 할까요?"로 다시 물었다. 값 없는 쪽은 같은 말의 껍데기다."""
    quote = "RSI가 30 이하로 떨어졌다가 다시 반등하는"
    data = _full_intent_dict(
        universe={"markets": ["KOSDAQ"], "sectors": []},
        entry_conditions=[
            {"factor": "technical.rsi", "operator": "crosses_above", "value": 30,
             "source_text": quote},
            {"factor": "technical.rsi", "operator": ">=", "value": None,
             "source_text": quote + " 종목을 매수하고"},
        ],
        exit_conditions=[{"factor": "technical.rsi", "operator": ">=", "value": 70,
                          "source_text": "RSI가 70 이상으로 올라오면 매도"}],
    )
    result = _run_primary_with(
        monkeypatch, data,
        "KOSDAQ 종목 중 RSI가 30 이하로 떨어졌다가 다시 반등하는 종목을 매수하고, "
        "RSI가 70 이상으로 올라오면 매도, 20종목 매월 리밸런싱, 손절 8%")
    assert result is not None
    entries = result["parsed"].entry_signals
    assert [(s.indicator, s.mode, s.value) for s in entries] == [("rsi", "rebound", 30.0)], entries
    assert "RSI" not in (result["clarification_question"] or "")
    assert not result.get("pending_conditions")


def test_primary_shape_example_copy_is_dropped_without_notice(monkeypatch):
    """[2026-10-07 예시 57·70, 120B 5/6] 출력 형태 견본의 예시 조건('20일선을 상향 돌파하면')을
    베낀 조건은 빼되, 사용자가 한 적 없는 그 문구를 안내로 되돌려주지 않는다. 견본과 무관한
    조작 인용은 종전대로 안내한다."""
    text = "KOSPI 종목 중 거래대금이 50억 원 이상인 종목만 남긴 뒤 PER 10 이하 20종목 매월 리밸런싱, 손절 8%"
    for quote, noticed in (("20일선을 상향 돌파하면", False), ("60일선을 하향 이탈하면", True)):
        data = _full_intent_dict(entry_conditions=[
            {"factor": "fundamental.per", "operator": "<=", "value": 10, "source_text": "PER 10 이하"},
            {"factor": "technical.ma_crossover", "operator": "crosses_above", "value": None,
             "parameters": {"short_period": 1, "long_period": 20}, "source_text": quote},
        ])
        result = _run_primary_with(monkeypatch, data, text)
        assert result is not None
        assert [s.indicator for s in result["parsed"].entry_signals] == [], result["parsed"].entry_signals
        assert any(quote in n for n in result["notices"]) is noticed, result["notices"]


def test_ma_condition_quoting_reflected_ranking_phrase_is_dropped_without_notice():
    """[2026-10-07 예시 57·70, 120B 3/6] 견본의 이동평균 조건을 베끼며 랭킹 구절('최근 60거래일
    수익률 상위')을 인용으로 붙이면, 조건은 빼되 "매수 신호의 근거로 확인되지 않아" 안내를 내지
    않는다 — 그 구절은 랭킹으로 반영됐다. 랭킹이 없으면 종전대로 안내한다."""
    from strategy_conversation import primary
    from strategy_conversation.interpreter.quote_check import QuoteVerdicts, Verdict

    text = "KOSPI 종목 중 거래대금이 50억 원 이상인 종목만 남긴 뒤, 최근 60거래일 수익률 상위 10종목에 매수하고 싶습니다."
    for ranking, noticed in (([{"metric": "return", "lookback_days": 60}], False), ([], True)):
        intent = StrategyIntent.model_validate(_full_intent_dict(
            entry_conditions=[{"factor": "technical.ma_crossover", "operator": "crosses_above",
                               "parameters": {"short_period": 1, "long_period": 60},
                               "source_text": "최근 60거래일 수익률 상위"}],
            ranking=ranking,
        ))
        cond = intent.strategy.entry_conditions[0]
        notices = primary._drop_fabricated_conditions(
            intent, text, QuoteVerdicts([(cond, Verdict("no", "ranking"))]))
        assert intent.strategy.entry_conditions == []
        assert bool(notices) is noticed, notices


def test_valueless_condition_with_different_quote_is_kept():
    """같은 지표라도 인용이 다른 값 없는 조건은 별개의 말이다 — 껍데기로 보지 않는다."""
    from strategy_conversation.validation.capability_validator import _drop_valueless_quote_twins
    from types import SimpleNamespace as NS

    conds = [NS(factor="fundamental.per", value=10, operator="<=", source_text="PER 10 이하"),
             NS(factor="fundamental.per", value=None, operator="<=", source_text="이익 대비 싼")]
    assert _drop_valueless_quote_twins("진입", conds) == conds


def test_primary_unsupported_report_echoing_reflected_stop_loss_is_not_noticed(monkeypatch):
    """[2026-09-14] "20일선 이탈 또는 손절 -8% 도달 시 청산"을 청산 조건 + unsupported_features
    ('손절 -8% 도달 시 청산')로 쪼개 내면, 손절은 risk_management에 반영됐으므로 미지원
    안내를 내지 않는다(리스크 슬롯 라벨+값 에코 대조)."""
    data = _full_intent_dict(
        exit_conditions=[{"factor": "technical.ma_crossover", "operator": "crosses_below",
                          "parameters": {"short_period": 1, "long_period": 20},
                          "source_text": "20일선 이탈"}],
        risk_management={"stop_loss": 8},
    )
    data["unsupported_features"] = ["손절 -8% 도달 시 청산"]
    result = _run_primary_with(
        monkeypatch, data, "KOSPI에서 PER 10 이하 20종목 매월 리밸런싱, 20일선 이탈 또는 손절 -8% 도달 시 청산")
    assert result is not None
    assert result["parsed"].stop_loss_pct == 8
    assert not any("지원하지 않아" in n for n in result["notices"]), result["notices"]


def test_primary_needs_clarification_partial_compile_with_chips(monkeypatch):
    data = _full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.operating_margin", "operator": ">=", "value": None},
            {"factor": "fundamental.per", "operator": "<=", "value": 10},
        ],
    )
    result = _run_primary_with(monkeypatch, data, "영업이익률 높고 PER 10 이하")
    assert result is not None
    # 미확정 조건은 기본값으로 확정하지 않고 제외됐다
    assert [f.metric for f in result["parsed"].fundamental_filters] == ["per"]
    assert "영업이익률" in result["clarification_question"]
    assert "영업이익률 10% 이상" in (result["clarification_suggestions"] or [])


def test_primary_splits_drop_notice_by_cause(monkeypatch):
    """[회귀] 2026-08-04 — 컴파일 불가 드롭(미지원 지표)에까지 "값 확인 전까지"가 붙어
    값을 주면 해결될 것처럼 읽혔다. 값 미정 드롭과 원인이 다르므로 문구를 나눈다."""
    data = _full_intent_dict(
        entry_conditions=[
            # 값 미정 — pending_conditions에도 실린다
            {"factor": "fundamental.dividend_yield", "operator": ">=", "value": None,
             "source_text": "고배당률"},
            # 미지원 지표 — 값을 줘도 컴파일되지 않는다
            {"factor": "technical.beta", "operator": "<=", "value": 1.0,
             "source_text": "베타 낮은"},
        ],
    )
    result = _run_primary_with(monkeypatch, data, "고배당률 종목 중에 베타 낮은 것")
    assert result is not None
    notices = " ".join(result.get("notices") or [])

    # 미지원 지표에 '값 확인 전까지'가 붙으면 안 된다
    beta_notice = [n for n in (result.get("notices") or []) if "베타" in n]
    assert beta_notice, f"미지원 조건 드롭이 조용히 사라졌다: {result.get('notices')}"
    assert all("값 확인 전까지" not in n for n in beta_notice), beta_notice
    # 내부 식별자도 여전히 노출되지 않는다
    assert "technical." not in notices and "fundamental." not in notices, notices


def test_primary_reports_pending_conditions_for_summary(monkeypatch):
    """[회귀] 2026-08-03 '당기순이익' 사고 — 값 미정 조건이 응답 어디에도 구조화되지 않아
    프론트 요약이 빈 전략("첫 조건부터 하나씩")으로 보였다. pending_conditions는 이해한
    조건의 라벨과 원문 표현(치환 고지용)을 요약에 전달한다."""
    data = _full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.net_income_growth", "operator": ">=", "value": None,
             "source_text": "당기순이익과"},
            {"factor": "fundamental.operating_margin", "operator": ">=", "value": None,
             "source_text": "영업이익률이 높은"},
        ],
    )
    result = _run_primary_with(monkeypatch, data, "당기순이익과, 영업이익률이 높은 종목에 투자하는 전략")
    assert result is not None
    assert result["parsed"].fundamental_filters == []
    assert result["pending_conditions"] == [
        {"role": "entry", "label": "순이익증가율", "source_text": "당기순이익과"},
        {"role": "entry", "label": "영업이익률", "source_text": "영업이익률이 높은"},
    ]
    # 기준값 질문이 나가고, 프론트 explicit 게이트(유니버스 질문)에 밀리지 않게 우선순위
    # 마커가 붙는다(2026-08-03 사용자 결정 — "얼마나 높은 종목인지 숫자를 물어봐야지").
    assert "기준값" in (result["clarification_question"] or "")
    assert result["clarification_priority"] == "pending_values"
    # 한 턴에 한 질문(2026-08-03 사용자 결정) — 첫 질문(순이익증가율)만 나가고 나머지
    # (영업이익률 기준값·청산 규칙)는 pending_ask.queue로 이월된다.
    assert "순이익증가율" in result["clarification_question"]
    assert "영업이익률" not in result["clarification_question"]
    assert result["clarification_suggestions"] == ["순이익증가율 10% 이상"]
    queue = result["pending_ask"]["queue"]
    assert [("영업이익률" in q["question"], q.get("metric")) for q in queue] == [
        (True, "operating_margin")
    ]
    # 이월 질문이 다룰 조건에 '미반영' 안내를 만들지 않는다
    assert not any("영업이익률" in n for n in result["notices"])


def test_primary_volatility_lookback_question_gets_priority(monkeypatch):
    """[회귀] 2026-08-10 — 변동성 산정 기간 질문이 우선순위 마커 없이 나가면 프론트
    explicit 게이트(시장 질문)가 삼켜 영영 노출되지 않는다(실측: "안 물어봐").
    값-대기 조건 질문과 같은 계약(pending_values)으로 게이트에 밀리지 않게 한다."""
    data = _full_intent_dict(
        entry_conditions=[],
        ranking=[{"metric": "ranking.volatility", "direction": "bottom"}],
        portfolio={"selection_count": 10, "rebalance_frequency": "monthly"},
    )
    result = _run_primary_with(monkeypatch, data, "변동성이 낮은 종목에 투자하는 전략")
    assert result is not None
    assert "변동성 산정 기간" in (result["clarification_question"] or "")
    assert result["clarification_priority"] == "pending_values"
    assert "변동성 산정 기간 60일" in (result["clarification_suggestions"] or [])


def test_primary_momentum_lookback_question_gets_priority_and_chips(monkeypatch):
    """[회귀] 2026-08-10 사용자 지시 — 모멘텀 산정 기간(60일)을 강제 확정하지 않고
    변동성과 같은 계약으로 되묻는다(칩 60/20/120일 + 우선순위 마커, 칩=발행 시 값 결속)."""
    data = _full_intent_dict(
        entry_conditions=[],
        ranking=[{"metric": "ranking.return"}],
        portfolio={"selection_count": 10, "rebalance_frequency": "monthly"},
    )
    result = _run_primary_with(monkeypatch, data, "상대 모멘텀 효과를 이용한 투자 전략")
    assert result is not None
    assert "수익률 산정 기간" in (result["clarification_question"] or "")
    assert result["clarification_priority"] == "pending_values"
    chips = result["clarification_suggestions"] or []
    assert "수익률 산정 기간 60일" in chips
    assert "수익률 산정 기간 20일" in chips
    bindings = (result["pending_ask"] or {}).get("chip_bindings") or {}
    assert bindings.get("수익률 산정 기간 60일") == {"ranking_lookback_days": 60}


def test_primary_notices_listed_unsupported_features(monkeypatch):
    """[이관 2026-09-10] 목록 개념('FCF'=cash_flow)도 LLM 보고 채널이 안내한다.

    종전 규칙은 '목록 개념은 결정론 게이트(build_unsupported_concept_notice) 소관'이라
    여기서 버리는 것이었다. 그 게이트는 사용자 원문을 정규식으로 읽어 판정하는 재심
    구조라 primary 레인에서 껐고(대원칙 1), 이제 이 채널이 미지원 안내의 단일 정본이다 —
    버리면 LLM이 보고한 미지원 개념이 아무 데서도 안내되지 않는다. 이미 반영·값 대기
    항목의 제외는 이 채널 자신의 가드(source_text·pending 대조·표현된 개념)가 맡는다.
    """
    data = _full_intent_dict()
    data["unsupported_features"] = ["FCF Yield"]
    result = _run_primary_with(monkeypatch, data)
    assert result is not None
    assert any("FCF Yield" in n for n in result["notices"]), result["notices"]


def test_primary_notices_unlisted_unsupported_feature(monkeypatch):
    """[2026-08-12 사용자 결정] 목록 밖 개념은 LLM 보고 채널이 잔여 미지원 안내를 낸다.

    34개 목록에 없는 개념을 인터프리터가 조건으로 뽑지도, 되묻지도 않고
    unsupported_features로만 보고하면 어떤 채널도 안내하지 않아 조용히 사라졌다
    (침묵 틈 — 새 개념일수록 열려 있던 창). 가드(에코 오라벨·내부 식별자 평이화·
    목록 매칭 제외·기존 채널 중복 제외)를 통과한 잔여만 안내한다.
    """
    data = _full_intent_dict()
    data["unsupported_features"] = ["소르티노 지수"]
    result = _run_primary_with(monkeypatch, data, "PER 10 이하, 소르티노 지수 좋은 종목")
    assert result is not None
    leftover = [n for n in result["notices"] if "소르티노 지수" in n]
    assert leftover, f"목록 밖 미지원 개념이 조용히 사라졌다: {result['notices']}"
    assert any("지원하지 않아" in n for n in leftover), leftover


def test_primary_notices_approximated_condition(monkeypatch):
    """[이관 2026-09-10] 근사 반영 알림의 정본은 LLM의 approximated 신고다.

    종전에는 원문 정규식이 낱말을 보고 "다르게 해석됐을 수 있어요"를 냈다 — 정확히
    반영된 요청에도 붙는 오탐의 원인. 이제 조건에 approximated=true가 실린 것만 알린다."""
    data = _full_intent_dict(
        entry_conditions=[
            {"factor": "technical.volume_spike", "operator": ">", "value": None,
             "approximated": True, "source_text": "거래대금이 늘어난"},
        ],
    )
    result = _run_primary_with(monkeypatch, data, "거래대금이 늘어난 종목을 사줘")
    assert result is not None
    approx = [n for n in result["notices"] if "가깝게 반영" in n]
    assert approx, f"근사 반영 신고가 안내되지 않았다: {result['notices']}"
    assert "거래대금이 늘어난" in approx[0] and "OBV 평균 돌파" in approx[0]


def test_primary_approximated_condition_fragment_not_noticed_as_unsupported(monkeypatch):
    """사고(2026-09-13): '큰 폭으로 하락한 뒤 반등 신호가 있을 때만 진입하고 싶어'를 LLM이
    문장 전체 인용의 RSI 조건(approximated=true)으로 반영하고, 같은 문장의 조각
    '큰 폭으로 하락한 뒤'를 unsupported_features에 이중 기입 → "RSI로 가깝게 반영했어요"와
    "지원하지 않아 반영하지 못했어요"가 한 응답에 실렸다. 인용이 25자를 넘어 근사 안내가
    문장을 인용하지 않았고, 이중 기입 대조는 조각이 인용을 감싸는 방향만 봐서 새어 나갔다.
    근사 반영된 조건의 인용문 안에 든 조각은 미지원 안내에서 걷어낸다."""
    quote = "큰 폭으로 하락한 뒤 반등 신호가 있을 때만 진입하고 싶어"
    data = _full_intent_dict(
        entry_conditions=[
            {"factor": "technical.rsi", "operator": "<", "value": None,
             "approximated": True, "source_text": quote},
        ],
    )
    data["unsupported_features"] = ["큰 폭으로 하락한 뒤"]
    result = _run_primary_with(monkeypatch, data, f"- “{quote}.”")
    assert result is not None
    # 값 대기로 최종 전략에 들어가지 못한 근사 조건은 "반영했어요"라고 안내하지 않는다(최종 값
    # 기준 안내 — 2026-10-14). 그래도 같은 문장의 조각을 미지원으로 안내하면 모순이다.
    assert not any("지원하지 않아" in n for n in result["notices"]), (
        f"근사 반영된 문장의 조각이 미지원으로 안내됐다(모순): {result['notices']}"
    )


def test_covered_by_approximated_texts_only_for_approximated_conditions():
    """반대 방향(조각 ⊂ 인용) 대조는 approximated 조건에 한정한다 — 모든 조건에 열면
    '평소보다 3배'(조건에 담을 수 없는 배수)처럼 긴 인용에 포함된 진짜 미지원 보고까지
    삼켜진다."""
    from strategy_conversation.primary import _covered_by_approximated_texts

    approx = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "technical.rsi", "operator": "<", "value": None,
                           "approximated": True,
                           "source_text": "큰 폭으로 하락한 뒤 반등 신호가 있을 때만 진입"}],
    )).strategy.entry_conditions
    exact = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "technical.volume_spike", "operator": ">", "value": None,
                           "approximated": False,
                           "source_text": "거래량이 평소보다 3배 이상 늘면"}],
    )).strategy.entry_conditions
    assert _covered_by_approximated_texts("큰 폭으로 하락한 뒤", approx)
    assert not _covered_by_approximated_texts("평소보다 3배", exact)
    assert not _covered_by_approximated_texts("파동이론 저점", approx)
    assert not _covered_by_approximated_texts("뒤", approx)


def test_drop_fragments_wrapping_others_keeps_shorter_concept():
    """같은 미지원 개념이 두 조각으로 보고되면(2026-09-19 실측: 'ATR 기반 리스크 패리티' +
    '상위 20개 종목에 ATR 기반 리스크 패리티') 안내가 같은 말을 두 번 되돌려준다 —
    다른 조각을 통째로 감싸는 긴 쪽만 버린다."""
    from strategy_conversation.primary import _drop_fragments_wrapping_others

    assert _drop_fragments_wrapping_others(
        ["ATR 기반 리스크 패리티", "상위 20개 종목에 ATR 기반 리스크 패리티"]
    ) == ["ATR 기반 리스크 패리티"]
    # 순서가 바뀌어도 같다
    assert _drop_fragments_wrapping_others(
        ["상위 20개 종목에 ATR 기반 리스크 패리티", "ATR 기반 리스크 패리티"]
    ) == ["ATR 기반 리스크 패리티"]
    # 서로 다른 개념은 둘 다 남는다
    assert _drop_fragments_wrapping_others(["FCF 수익률", "ATR 기반 리스크 패리티"]) == [
        "FCF 수익률", "ATR 기반 리스크 패리티",
    ]
    # 감싸이는 쪽이 4자 미만이면 우연 일치라 보지 않는다
    assert _drop_fragments_wrapping_others(["베타", "베타 헤지 전략"]) == ["베타", "베타 헤지 전략"]


def test_ranking_approximated_flag_coerced():
    """랭킹 항목의 approximated도 조건과 같은 표기 정규화를 받는다(문자열·null → bool)."""
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[],
        ranking=[{"metric": "return", "lookback_days": 63, "direction": "top",
                  "approximated": "true"},
                 {"metric": "return", "lookback_days": 20, "approximated": None}],
    ))
    assert intent.strategy.ranking[0].approximated is True
    assert intent.strategy.ranking[1].approximated is False


def test_primary_notices_approximated_ranking(monkeypatch):
    """[2026-09-13] '시장보다 덜 떨어진 종목'은 시장지수 시계열이 없어 기간 수익률 랭킹으로
    근사된다 — 랭킹 항목의 approximated 신고도 조건과 같은 채널로 사용자에게 알린다.
    종전에는 이 신고 자리가 없어 LLM이 UNSUPPORTED_REQUEST로 떨어뜨렸다(사고 스크린샷)."""
    data = _full_intent_dict(
        entry_conditions=[],
        ranking=[{"metric": "return", "lookback_days": 63, "direction": "top",
                  "approximated": True, "source_text": "시장보다 덜 떨어진 종목"}],
        portfolio={"selection_count": 10, "rebalance_frequency": "monthly"},
    )
    result = _run_primary_with(
        monkeypatch, data, "최근 3개월 동안 시장보다 덜 떨어진 종목 10개를 매월 리밸런싱")
    assert result is not None
    approx = [n for n in result["notices"] if "가깝게 반영" in n]
    assert approx, f"랭킹 근사 신고가 안내되지 않았다: {result['notices']}"
    assert "시장보다 덜 떨어진 종목" in approx[0] and "기간 수익률 랭킹" in approx[0]


def test_primary_no_notice_for_plain_momentum_ranking(monkeypatch):
    """신고가 없는 보통의 모멘텀 랭킹에는 근사 안내가 붙지 않는다(오탐 방지)."""
    data = _full_intent_dict(
        entry_conditions=[],
        ranking=[{"metric": "return", "lookback_days": 60}],
        portfolio={"selection_count": 10, "rebalance_frequency": "monthly"},
    )
    result = _run_primary_with(monkeypatch, data, "최근 60일 수익률 상위 10종목 매월 리밸런싱")
    assert result is not None
    assert not [n for n in result["notices"] if "가깝게 반영" in n]


def test_primary_notices_substituted_factor_without_flag(monkeypatch):
    """신고가 없어도 **지표 대체**는 잡는다(인용 ↔ factor 대조).

    가장 위험한 대체(사용자가 말한 ROIC 대신 ROE를 넣는 것)에서 모델은 approximated
    신고도, unsupported_features 보고도 하지 않는다 — 신고에만 기대면 조용히 지나간다.
    둘 다 LLM 출력이므로 표기 대조는 결정론 소관이다(원문을 읽지 않는다)."""
    data = _full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.roe_or_gpa", "operator": ">=", "value": 15,
             "source_text": "ROIC 15% 이상"},
        ],
    )
    result = _run_primary_with(monkeypatch, data, "ROIC 15% 이상인 종목만 사줘")
    assert result is not None
    approx = [n for n in result["notices"] if "가깝게 반영" in n]
    assert approx, f"지표 대체가 조용히 지나갔다: {result['notices']}"
    assert "ROIC 15% 이상" in approx[0] and "ROE" in approx[0]


def test_primary_expanded_concept_is_not_reported_as_substitution(monkeypatch):
    """합성 개념 전개(골든크로스 → ma_crossover)는 대체가 아니다 — 오탐 가드."""
    data = _full_intent_dict(
        entry_conditions=[
            {"factor": "concept.golden_cross", "operator": "crosses_above", "value": None,
             "parameters": {"short_period": 20, "long_period": 60},
             "source_text": "20일선이 60일선을 골든크로스"},
        ],
    )
    result = _run_primary_with(
        monkeypatch, data, "20일선이 60일선을 골든크로스하면 매수")
    assert result is not None
    assert not any("가깝게 반영" in n for n in result["notices"]), result["notices"]


def test_primary_exact_condition_carries_no_approximation_notice(monkeypatch):
    """정확히 반영한 조건에는 근사 안내가 붙지 않는다(사고의 사용자 관점 회귀).

    "실적 대비 가격이 낮은"은 PER의 한국어 정의이고 approximated도 false다 — 어떤
    안내도 나가지 않아야 한다."""
    data = _full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.per", "operator": "<=", "value": 10,
             "source_text": "실적 대비 가격이 낮은"},
        ],
    )
    result = _run_primary_with(
        monkeypatch, data, "실적 대비 가격이 낮은 종목을 PER 10 이하로 사줘")
    assert result is not None
    assert not any("가깝게 반영" in n or "지원되지 않아요" in n for n in result["notices"]), (
        result["notices"])


def test_quarterly_operating_income_increase_rejects_percentage_substitution(monkeypatch):
    """Percentage growth loses loss reduction, so it must be disclosed as substitution."""
    source = "최근 분기 영업이익이 전년 동기 대비 증가하고"
    data = _full_intent_dict(entry_conditions=[
        {"factor": "fundamental.operating_income_growth_yoy", "operator": ">", "value": 0,
         "source_text": source, "approximated": False},
    ])
    result = _run_primary_with(monkeypatch, data, source + " 종목을 선별해줘")
    assert result is not None
    assert any("가깝게 반영" in notice for notice in result["notices"]), result["notices"]


def test_quarterly_operating_income_yoy_explicit_approximation_is_reported(monkeypatch):
    """An interpreter-declared approximation still reaches the user."""
    source = "최근 분기 영업이익이 전년 동기 대비 증가하고"
    data = _full_intent_dict(entry_conditions=[
        {"factor": "fundamental.operating_income_growth_yoy", "operator": ">", "value": 0,
         "source_text": source, "approximated": True},
    ])
    result = _run_primary_with(monkeypatch, data, source + " 종목을 선별해줘")
    assert result is not None
    assert any("가깝게 반영" in notice for notice in result["notices"]), result["notices"]


def test_quarterly_operating_income_increase_compiles_as_direct_comparison(monkeypatch):
    """A stated increase compares quarter amounts, including nonpositive bases."""
    source = "최근 분기 영업이익이 전년 동기 대비 증가하고"
    data = _full_intent_dict(entry_conditions=[
        {"factor": "fundamental.operating_income_yoy_direction", "operator": ">", "value": 0,
         "source_text": source, "approximated": False},
    ])
    result = _run_primary_with(monkeypatch, data, source + " 종목을 선별해줘")
    assert result is not None
    filters = result["parsed"].fundamental_filters
    assert any(f.metric == "operating_income_yoy_direction" and f.operator == ">"
               and f.value == 0 for f in filters)
    assert not any("가깝게 반영" in notice for notice in result["notices"]), result["notices"]


def test_quarterly_operating_income_comparison_is_exposed_to_the_interpreter():
    """A registered factor must also appear in the model's ontology-backed prompt."""
    from strategy_conversation.interpreter.prompts import build_system_prompt
    from strategy_conversation.registry import indicator_registry

    prompt = build_system_prompt()
    assert "fundamental.operating_income_yoy_direction" in prompt
    assert "적자 축소·흑자 전환" in prompt
    assert "영업이익 금액 기준값을 다시 묻지 마세요" in prompt
    assert indicator_registry.resolve(
        "fundamental.operating_income_yoy_direction").recommended_value is None


def test_primary_notices_listed_unsupported_concept_reported_by_llm(monkeypatch):
    """[이관 2026-09-10] 목록 개념도 LLM 보고 채널이 안내한다(정본 한국어 라벨로).

    종전에는 34개 목록에 매칭되면 이 채널이 항목을 버렸다 — 같은 개념을 원문 정규식
    게이트가 안내했기 때문이다. 그 게이트를 primary 레인에서 껐으므로, 버리면 LLM이
    정직하게 보고한 미지원 개념이 아무 데서도 안내되지 않는다."""
    data = _full_intent_dict()
    data["unsupported_features"] = ["volatility"]
    result = _run_primary_with(monkeypatch, data, "변동성 낮은 종목 위주로 PER 10 이하")
    assert result is not None
    leftover = [n for n in result["notices"] if "변동성 조건" in n]
    assert leftover, f"보고된 미지원 개념이 조용히 사라졌다: {result['notices']}"
    assert not any("volatility" in n for n in result["notices"]), result["notices"]


def test_primary_unsupported_echo_of_full_input_stays_silent(monkeypatch):
    """발화 전체를 unsupported_features에 담은 오라벨은 인용하지 않는다(수정 레인과 동일 가드).

    그대로 인용하면 "'PER 10 이하로 사줘'은(는) 지원하지 않아…"처럼 뜻이 통하지 않는
    안내가 나간다 — 판정은 LLM 출력과 입력 문자열의 대조이지 원문 의미 해석이 아니다.
    """
    user_input = "PER 10 이하로 사줘"
    data = _full_intent_dict()
    data["unsupported_features"] = [user_input]
    result = _run_primary_with(monkeypatch, data, user_input)
    assert result is not None
    assert not any("지원하지 않아" in n for n in result["notices"]), result["notices"]


def test_primary_unsupported_feature_covered_by_question_not_noticed(monkeypatch):
    """되묻기 질문이 다루는 표현은 잔여 미지원 안내를 만들지 않는다(모순 방지).

    "영업이익률 기준값을 얼마로 할까요?"라고 묻는 그 응답에 "'영업이익률' 조건은
    지원하지 않아…"가 함께 나가면 모순이다 — 값 대기·질문·기존 안내가 다룬 항목은 제외.
    """
    data = _full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.operating_margin", "operator": ">=", "value": None,
             "source_text": "영업이익률 높은"},
        ],
    )
    data["unsupported_features"] = ["영업이익률"]
    result = _run_primary_with(monkeypatch, data, "영업이익률 높은 종목")
    assert result is not None
    assert "영업이익률" in (result["clarification_question"] or "")
    assert not any("지원하지 않아" in n for n in result["notices"]), result["notices"]


def test_primary_planner_applied_universe_term_not_noticed_as_unsupported(monkeypatch):
    """[회귀] 2026-09-08 '생명보험 관려주' — 반영된 유니버스 표현의 거짓 미반영 안내.

    planner-first가 '생명보험'을 테마 상장사 5곳으로 유니버스에 반영했는데, 인터프리터가
    같은 표현을 unsupported_features("생명보험 관려주")에도 이중 기입해 요약 카드(유니버스
    생명보험 5종목)와 "'생명보험 관려주' 조건은 지원하지 않아 전략에 반영하지 못했어요"가
    한 응답에 함께 나갔다. 프루닝이 term-in 체인이 해석한 표현만 봤기 때문 — planner가
    반영한 표현은 체인 목록(unresolved_sector_terms)에서 이미 빠져 걸러지지 않았다.
    """
    import engine.nl_parser as nl_parser
    from strategy_conversation import primary
    from strategy_conversation.planner.dag import DagNode
    from strategy_conversation.planner.dag_planner import DagPlanResult, ExecutedNode

    def _fake_apply(parsed, term):
        parsed.target_symbols = ["032830", "088350", "082640", "085620", "003690"]
        parsed.sector = None
        parsed.theme_universe = term
        return f"'{term}' 관련 상장사 5곳을 대상 종목으로 설정했어요."

    monkeypatch.setattr(nl_parser, "apply_theme_companies", _fake_apply)
    node = DagNode(id="n0", type="tool", tool="kg_theme_companies", args={"text": "생명보험"})
    plan = DagPlanResult(
        outcome="finish", question=None, chips=[], sector=None, companies=[], nodes=[],
        executed={"n0": ExecutedNode(node, {"found": True, "companies": [
            {"symbol": "032830"}, {"symbol": "088350"}, {"symbol": "082640"},
            {"symbol": "085620"}, {"symbol": "003690"},
        ]})},
    )
    monkeypatch.setattr(primary, "_plan_first", lambda user_input: plan)
    monkeypatch.setenv("STRATEGY_DAG_PLANNER_MODE", "primary")

    data = _full_intent_dict(
        universe={"markets": ["KOSPI", "KOSDAQ"], "sectors": ["생명보험"]},
        entry_conditions=[],
    )
    data["unsupported_features"] = ["생명보험 관려주"]
    result = _run_primary_with(monkeypatch, data, "생명보험 관려주 투자 전략을 만들어줘")
    assert result is not None
    # 유니버스는 실제로 반영됐다 — 그런데 "반영하지 못했어요"가 함께 나가면 모순.
    assert result["parsed"].target_symbols, result["parsed"]
    assert not any("생명보험" in n and "반영하지 못했" in n for n in result["notices"]), \
        result["notices"]


def test_primary_unsupported_feature_already_reflected_not_noticed(monkeypatch):
    """[회귀 2026-09-10] 조건으로 반영된 인용을 미지원으로도 보고하면(프롬프트 4-1 위반)
    반영된 조건에 "지원하지 않아 반영하지 못했어요"가 붙는다 — 값-대기 대조와 같은 표기
    포함 판정으로 걷어낸다. 조건에 담을 수 없는 짧은 조각(배수 등)은 그대로 안내한다."""
    from strategy_conversation import primary
    monkeypatch.setattr(primary, "_check_condition_quotes", _confirmed_ma_quotes)
    data = _full_intent_dict(
        exit_conditions=[
            {"factor": "technical.ma_crossover", "operator": "crosses_below", "value": None,
             "parameters": {"short_period": 20, "long_period": 60},
             "source_text": "20일선이 60일선을 하향 돌파"},
        ],
    )
    data["unsupported_features"] = ["20일선이 60일선을 하향 돌파하면 청산"]
    result = _run_primary_with(
        monkeypatch, data, "20일선이 60일선을 하향 돌파하면 청산하는 전략"
    )
    assert result is not None
    assert result["parsed"].exit_signals, result["parsed"]
    assert not any("지원하지 않아" in n for n in result["notices"]), result["notices"]

    # 경계: 조건 인용을 감싸지 않는 짧은 조각은 종전대로 안내한다(배수 등 표현 불가 개념).
    data = _full_intent_dict()
    data["unsupported_features"] = ["소르티노 지수"]
    result = _run_primary_with(monkeypatch, data, "PER 10 이하, 소르티노 지수 좋은 종목")
    assert any("소르티노 지수" in n for n in result["notices"]), result["notices"]


def test_interpreter_prompt_forbids_double_entry_of_reflected_expressions():
    """[회귀 2026-08-13] 프롬프트에 '반영한 표현의 unsupported_features 재기입 금지' 규칙 유지.

    9B가 '최대 보유 기간은 20거래일'을 hold_period_days=20에 정상 반영하고도, 규칙 3
    미지원 목록의 '최소 보유 기간'에 끌려 같은 표현을 unsupported_features에 이중
    기입했다(temperature 0 재현) — 잔여 미지원 안내가 이를 인용해 "반영됐는데 지원하지
    않는다"는 모순 안내가 나갔다. 이 규칙 문장을 빼면 이중 기입이 재발함을 절제 실험으로
    확인했으므로(replay: 문장 제거 시 허위 신고 부활), 문장 존재를 계약으로 못박는다.
    """
    from strategy_conversation.interpreter.prompts import PROMPT_VERSION, build_system_prompt

    assert PROMPT_VERSION >= "3.6"
    prompt = build_system_prompt()
    assert "같은 표현을 unsupported_features에 다시 넣지 마세요" in prompt


def test_primary_unsupported_request_label_demoted_with_concrete_features(monkeypatch):
    """[회귀] 섀도 대조 r1~r3(2026-08-12) — 9B가 미지원 개념이 섞인 전략 서술을
    UNSUPPORTED_REQUEST로 오라벨해 전략이 통째로 버려졌다(15/64, 프롬프트 3회 반복에도
    라벨 미고정). 전략 골격+구체 미지원 개념 보고가 함께면 모순 라벨을 CREATE_STRATEGY로
    강등해 진행한다(bare enum 수리와 같은 LLM 출력 정규화)."""
    # 목록(34개) 개념 — 강등 후 안내는 결정론 게이트(엔드포인트 계층) 소관이므로
    # 여기서는 전략이 버려지지 않고 진행되는 것만 확인한다.
    data = _full_intent_dict()
    data["intent"] = "UNSUPPORTED_REQUEST"
    data["unsupported_features"] = ["파동이론"]
    result = _run_primary_with(monkeypatch, data, "파동이론 기준으로 저점 잡아서 사줘")
    assert result is not None, "모순 라벨 강등이 동작하지 않아 전략이 버려졌다"
    # 목록 밖 개념 — 강등 + 잔여 미지원 안내까지 한 턴에 나간다.
    data = _full_intent_dict()
    data["intent"] = "UNSUPPORTED_REQUEST"
    data["unsupported_features"] = ["소르티노 지수"]
    result = _run_primary_with(monkeypatch, data, "소르티노 지수 좋은 종목 위주로 사줘")
    assert result is not None
    assert any("소르티노 지수" in n and "지원하지 않아" in n for n in result["notices"]), \
        result["notices"]


def test_primary_run_backtest_label_with_conditions_proceeds_as_create(monkeypatch):
    """[회귀] 2026-11-16 실측 — 조건을 서술하면서 "백테스트 좀 돌려봐"로 끝난 첫 문장을
    LLM이 RUN_BACKTEST로 라벨하면서 조건 5개·손절·익절은 제대로 채웠는데, 검증기가 비전략
    라벨로 거부해 "해석하지 못했어요"가 나갔다. 생성 턴에서 조건이 채워진 RUN_BACKTEST는
    라벨과 실체가 모순이므로 CREATE_STRATEGY로 진행한다(LLM 출력 정규화)."""
    data = _full_intent_dict()
    data["intent"] = "RUN_BACKTEST"
    result = _run_primary_with(
        monkeypatch, data, "KOSPI에서 PER 10 이하 20종목 손절 8% 전략 백테스트 좀 돌려봐")
    assert result is not None, "조건이 채워진 RUN_BACKTEST가 해석 실패로 버려졌다"
    assert result["parsed"].fundamental_filters[0].metric == "per"


def test_primary_run_backtest_label_without_conditions_still_fails(monkeypatch):
    """조건이 하나도 없는 RUN_BACKTEST(실행만 요청)는 만들 전략이 없다 — 그대로 실패 보고."""
    data = _full_intent_dict()
    data["intent"] = "RUN_BACKTEST"
    for key in ("entry_conditions", "exit_conditions", "ranking"):
        data["strategy"][key] = []
    result = _run_primary_with(monkeypatch, data, "이걸로 돌려줘")
    assert result is None


def test_primary_unsupported_request_label_kept_for_role_boundary(monkeypatch):
    """역할 밖 행위(추천·전망·우열) 보고만 있으면 강등하지 않는다 — 규제 거절 보존."""
    for feature in ["종목 추천", "stock_recommendation", "시장 전망"]:
        data = _full_intent_dict()
        data["intent"] = "UNSUPPORTED_REQUEST"
        data["unsupported_features"] = [feature]
        result = _run_primary_with(monkeypatch, data, "좋은 종목 좀 추천해줘")
        assert result is None, f"역할 밖 보고({feature})가 강등돼 거절이 약해졌다"


def test_primary_unsupported_request_without_features_not_demoted(monkeypatch):
    """미지원 개념 보고가 없는 UNSUPPORTED_REQUEST는 그대로 실패 보고한다."""
    data = _full_intent_dict()
    data["intent"] = "UNSUPPORTED_REQUEST"
    result = _run_primary_with(monkeypatch, data, "알아서 잘 굴려줘")
    assert result is None


def test_primary_unsupported_request_without_strategy_demoted_to_empty_skeleton(monkeypatch):
    """골격 없는 UNSUPPORTED_REQUEST + 구체 개념 보고 — 빈 골격으로 강등해 되묻기 턴.

    실측(섀도 대조 r4): 모델이 "시장 베타 0.8 이하인 종목만 매수"류에 전략 골격 없이
    개념 보고만 냈다 — 골격을 요구하면 강등이 못 타고 실패 안내로 끝난다. 빈 골격
    진행은 "X는 지원하지 않아요 + 어떤 조건으로 할까요?"가 된다."""
    data = _full_intent_dict()
    data["intent"] = "UNSUPPORTED_REQUEST"
    data["strategy"] = None
    data["unsupported_features"] = ["소르티노 지수"]
    result = _run_primary_with(monkeypatch, data, "소르티노 지수 좋은 종목만 매수")
    assert result is not None, "골격 없는 강등이 동작하지 않았다"
    assert any("소르티노 지수" in n and "지원하지 않아" in n for n in result["notices"]), \
        result["notices"]


def test_primary_unsupported_long_fragment_is_named(monkeypatch):
    """[2026-09-21 사용자 지시] 무엇을 지원하지 않는지는 항상 이름으로 알린다 — 긴 조각도.

    종전(2026-08-12 결정)에는 25자를 넘는 조각을 "말씀하신 조건 중 일부는 지원하지 않아…"로
    뭉뚱그렸다(자기 말 반 토막을 되돌려받는 안내 방지). 그러면 사용자는 무엇이 빠졌는지 알 길이
    없다 — 실측: 적립식 문장의 "단일 매수 금액은 보유 현금의 10%를 넘지 않으며"(27자)가 일반
    문구 한 줄로만 나갔다. 긴 조각은 한 줄에 하나씩 그대로 인용하고, 짧은 이름은 한 줄에 모은다.
    """
    long_fragment = "단일 매수 금액은 보유 현금의 10%를 넘지 않으며"
    data = _full_intent_dict()
    data["unsupported_features"] = [long_fragment, "소르티노 지수"]
    result = _run_primary_with(
        monkeypatch, data, f"{long_fragment} PER 10 이하, 소르티노 지수 좋은 종목만"
    )
    assert result is not None
    notices = result["notices"]
    assert f"'{long_fragment}' 조건은 지원하지 않아 전략에 반영하지 못했어요." in notices, notices
    assert not any("말씀하신 조건 중 일부는 지원하지 않아" in n for n in notices), notices
    assert "'소르티노 지수' 조건은 지원하지 않아 전략에 반영하지 못했어요." in notices, notices


def test_primary_unsupported_concept_id_token_excluded(monkeypatch):
    """[회귀] 섀도 대조 실측(2026-08-12) — LLM이 개념을 영문 ID('volatility')로 보고하면
    한글 패턴(변동성) 매칭을 뚫고 결정론 게이트 안내와 중복됐다. 개념 ID도 목록 개념이므로
    잔여 채널이 다시 내지 않는다(그 개념의 안내는 결정론 게이트 소관)."""
    data = _full_intent_dict()
    data["unsupported_features"] = ["volatility"]
    result = _run_primary_with(monkeypatch, data, "변동성 낮은 종목 위주로 담는 전략")
    assert result is not None
    assert not any("volatility" in n for n in result["notices"]), result["notices"]


def test_primary_unsupported_internal_identifier_humanized(monkeypatch):
    """내부 식별자(strategy_evaluation 등)는 평이화 라벨로만 노출된다(레드팀 QA 20-5 계약)."""
    data = _full_intent_dict()
    data["unsupported_features"] = ["strategy_evaluation"]
    result = _run_primary_with(monkeypatch, data, "PER 10 이하 전략 만들고 우열도 평가해줘")
    assert result is not None
    notices = " ".join(result["notices"])
    assert "strategy_evaluation" not in notices, notices
    assert "전략 우열 평가" in notices, notices


def test_primary_does_not_notice_unreflected_numbers(monkeypatch):
    """미반영 수치 안내는 폐지됐다(2026-08-01, 사용자 판단) — 로그로만 남긴다.

    폐지 이유: 대조가 크기만 보는 수치 비교라 안내가 맥락 없는 숫자 나열이 되고
    ("'1, 20일' 수치는 조건으로 반영하지 못했어요"), '월 1회 리밸런싱'·'20일 평균
    거래대금'처럼 **표현형이 달라 숫자가 남지 않았을 뿐 이미 반영된** 조건이 자주 걸린다.
    사용자가 무엇을 다시 말해야 하는지 알 수 없으므로 정보값이 없다.
    재요청 증거로서의 쓰임(_recall_gap → 인터프리터 재생성)은 그대로 남는다.
    """
    result = _run_primary_with(
        monkeypatch, _full_intent_dict(),
        user_input="PER 10 이하이고 일평균 거래대금 50억 원 이상인 종목 매수",
        unreflected=["50억"],
    )
    assert result is not None
    assert not any("반영하지 못했어요" in n for n in result["notices"])


def test_primary_does_not_notice_numbers_restored_by_the_pipeline(monkeypatch):
    """컴파일·결정적 보정으로 되살아난 값까지 '반영하지 못했다'고 알리면 전략과 모순이다."""
    result = _run_primary_with(
        monkeypatch, _full_intent_dict(), user_input="PER 10 이하 20종목",
        unreflected=["10"],  # 실제로는 fundamental_filters(per<=10)에 살아 있다
    )
    assert result is not None
    assert not any("반영하지 못했어요" in n for n in result["notices"])


def test_primary_single_asset_target_from_llm_symbols(monkeypatch):
    """[회귀] FR-STR-068 — 지정 종목은 LLM이 universe.symbols로 넘기고 리졸버가 코드로 푼다.

    2026-07-26 계약 전환: 원문 정규식 추출(_apply_prompt_overrides)이 아니라 LLM 산출
    + universe_resolver가 담당한다(nl_interpretation_contract § 3-2). 종목명→코드 매핑은
    LLM이 대체할 수 없는 지식 조회이므로 결정론 코드가 맡되, 입력은 원문이 아닌 term이다.
    """
    from strategy_conversation import primary
    monkeypatch.setattr(primary, "_check_condition_quotes", _confirmed_ma_quotes)
    data = _full_intent_dict(
        universe={"markets": ["KOSPI"], "sectors": [], "symbols": ["삼성전자"]},
        entry_conditions=[{"factor": "technical.ma_crossover", "source_text": "골든크로스",
                           "parameters": {"short_period": 5, "long_period": 20}}],
        exit_conditions=[],
        ranking=[],
        portfolio={"selection_count": 10},
        risk_management={},
    )
    result = _run_primary_with(monkeypatch, data, "삼성전자 골든크로스 테스트를 해보자")
    assert result is not None
    assert result["parsed"].target_symbols == ["005930"]
    # 청산 누락 질문은 억제된다 — 호출부 공유 보정(apply_single_asset_adjustments)이
    # 반대 신호 청산 추천+notice로 처리하는 영역이다.
    assert result["clarification_question"] is None


def test_primary_unknown_theme_sector_reaches_term_in_chain(monkeypatch):
    """[회귀] 2026-07-26 — capability validator는 정본 목록 밖 섹터 표현('이재명 관련주')을
    universe.sectors에서 제거한다. term-in 해석 체인(§ 11-3)은 검증 후 값이 아니라 검증 전
    LLM 산출 표현을 받아야 한다 — 검증 후 값을 읽으면 체인이 영원히 실행되지 못하고 테마가
    '지원되지 않아 반영되지 않았어요' 안내로 조용히 소실된다."""
    import engine.nl_parser as nl_parser

    monkeypatch.setenv("STRATEGY_PLANNER_MODE", "off")
    seen_terms: list = []

    def _fake_apply_theme(parsed, term):
        seen_terms.append(term)
        parsed.target_symbols = ["005930"]
        return "'이재명' 관련 상장사 1곳을 대상 종목으로 설정했어요."

    monkeypatch.setattr(nl_parser, "apply_theme_companies", _fake_apply_theme)
    data = _full_intent_dict(
        universe={"markets": ["KOSPI", "KOSDAQ"], "sectors": ["이재명 관련주"], "symbols": []},
    )
    result = _run_primary_with(monkeypatch, data, "이재명 관련주 투자 전략")
    assert result is not None
    assert seen_terms == ["이재명 관련주"]
    assert result["parsed"].target_symbols == ["005930"]
    # 반영된 테마에 검증기의 미지원 안내가 남으면 모순 — 지워져야 한다
    assert not any("이재명" in n and "지원되지 않아" in n for n in result["notices"])


def test_primary_universe_strategy_keeps_exit_question(monkeypatch):
    """지정 종목이 없으면 청산 누락 되묻기는 그대로 유지된다."""
    from strategy_conversation import primary
    monkeypatch.setattr(primary, "_check_condition_quotes", _confirmed_ma_quotes)
    data = _full_intent_dict(
        entry_conditions=[{"factor": "technical.ma_crossover", "source_text": "골든크로스",
                           "parameters": {"short_period": 5, "long_period": 20}}],
        exit_conditions=[],
        ranking=[],
        portfolio={"selection_count": 10},
        risk_management={},
    )
    result = _run_primary_with(monkeypatch, data, "골든크로스 전략 테스트해줘")
    assert result is not None
    assert result["parsed"].target_symbols == []
    assert "언제 팔지(청산 규칙)" in (result["clarification_question"] or "")


def test_primary_chipless_first_question_still_asks_one_at_a_time(monkeypatch):
    """[회귀] 2026-08-10 사용자 보고 — '상대 모멘텀 효과' 파스에서 랭킹 지표 선택 질문과
    청산 질문이 한 버블에 함께 나갔다("한 번에 한 가지만 물어봐야 한다").

    [2026-08-11 사용자 지시로 진화] 청산 등 **슬롯 질문은 큐에도 싣지 않는다** — 답이
    반영된 뒤 기존 슬롯 되묻기 기제(재계획 planner의 정본 칩 폴백·프론트 explicit
    게이트의 슬롯 박스)가 정본 문구·칩으로 잇는다(큐의 전용 문구가 그 박스를 덮어쓰면
    같은 슬롯 되묻기가 두 벌이 된다). 나를 큐가 없으면 무칩 ask도 만들지 않는다
    (칩 결속 계약상 칩 없음 → 클릭 귀속 대상 없음, 답변은 pending_question 에코로
    수정 인터프리터가 받는다)."""
    data = _full_intent_dict(
        entry_conditions=[{"factor": "class.ranking", "operator": None, "value": None,
                           "source_text": "상대 모멘텀 효과"}],
        portfolio={},  # 리밸런싱·종목 수 없음 → 청산 규칙 질문도 함께 생성되는 상황
        risk_management={},
    )
    result = _run_primary_with(monkeypatch, data, "상대 모멘텀 효과를 이용한 투자 전략")
    assert result is not None
    question = result["clarification_question"] or ""
    # 첫 질문(랭킹 지표 선택)만 나간다 — 청산 질문은 이 턴에 나가지 않고, 큐에도 없다
    assert "'상대 모멘텀 효과'" in question
    assert "매도할까요" not in question
    assert result["pending_ask"] is None


def test_slot_questions_are_not_queued_after_value_question(monkeypatch):
    """[회귀] 2026-08-11 사용자 보고 — '소형주' 시총 기준값 칩을 고른 뒤, 큐에 실려 있던
    청산 슬롯 질문이 전용 문구·전용 칩으로 새 박스를 만들었고 그 칩은 슬롯을 채우지
    못했다. 값-대기 질문(시총 기준값)만 이 턴에 나가고, 슬롯 질문(청산)은 큐에 싣지
    않는다 — 기존 슬롯 되묻기 기제가 정본 문구·칩으로 잇는다."""
    data = _full_intent_dict(
        entry_conditions=[{"factor": "fundamental.market_cap", "operator": "<=",
                           "value": None, "source_text": "소형주"}],
        portfolio={},  # 리밸런싱·보유기간 없음 → 청산 규칙 질문이 함께 생성되는 상황
        risk_management={},
    )
    result = _run_primary_with(monkeypatch, data, "소형주 투자 전략을 만들어줘")
    assert result is not None
    question = result["clarification_question"] or ""
    assert "시가총액 기준값" in question
    assert "매도할까요" not in question
    ask = result["pending_ask"]
    assert ask is not None
    # 시총 상한 선택지(다중 칩)는 그대로 결속돼 나간다
    assert "시가총액 5000억원 이하" in ask["chips"]
    # 슬롯(청산) 질문은 큐에 없다 — 기존 되묻기 기제 소관
    assert not any("매도할까요" in q.get("question", "") for q in ask.get("queue", []))


def test_primary_mid_cap_label_becomes_market_cap_band_questions(monkeypatch):
    """[2026-09-14] 120B가 "KOSPI 중형주 유니버스"의 '중형주'를 unsupported_features(프롬프트
    5.8)·sectors(5.7)에 내는 드리프트 — 예시가 "'중형주' 조건은 지원하지 않아" 안내로 나갔다.
    규모 라벨은 시가총액 하한·상한 조건(값 없음)으로 옮겨 시스템이 임계값을 되묻는다."""
    for channel in ({"unsupported_features": ["중형주"]},
                    {"strategy_universe_sectors": ["중형주"]}):
        data = _full_intent_dict(
            universe={"markets": ["KOSPI"], "sectors": channel.get("strategy_universe_sectors", [])},
            entry_conditions=[{"factor": "fundamental.pbr", "operator": "<=", "value": 1.2,
                               "source_text": "PBR 1.2배 이하"}],
        )
        data["unsupported_features"] = channel.get("unsupported_features", [])
        result = _run_primary_with(
            monkeypatch, data, "KOSPI 중형주 유니버스에서 PBR 1.2배 이하인 기업을 20종목 담아 주세요")
        assert result is not None
        assert not any("중형주" in n and "지원하지 않아" in n for n in result["notices"]), result["notices"]
        assert [f.metric for f in result["parsed"].fundamental_filters] == ["pbr"]
        assert "시가총액 기준값" in (result["clarification_question"] or "")
        pending = [(pc["label"], pc["source_text"]) for pc in result["pending_conditions"]]
        assert pending == [("시가총액", "중형주"), ("시가총액", "중형주")]
        ask = result["pending_ask"]
        assert ask is not None
        # 첫 질문(하한) 칩 + 큐의 상한 질문(방향 표식 포함) — 하한을 답해도 상한이 이어진다
        assert "시가총액 5000억원 이상" in ask["chips"]
        queued = [q for q in ask.get("queue", []) if q.get("metric") == "market_cap"]
        assert [q.get("direction") for q in queued] == ["<"]
        assert "시가총액 2조 이하" in queued[0]["chips"]


def test_primary_mid_cap_label_with_explicit_band_only_drops_label(monkeypatch):
    """범위를 이미 말한 "3000억 이상 2조 이하 중형주"에 라벨이 이중 기입되면 라벨만 걷어낸다."""
    data = _full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.market_cap", "operator": ">=", "value": 3000,
             "source_text": "시가총액 3000억 원 이상"},
            {"factor": "fundamental.market_cap", "operator": "<=", "value": 20000,
             "source_text": "2조 원 이하"},
        ],
    )
    data["unsupported_features"] = ["중형주"]
    result = _run_primary_with(
        monkeypatch, data, "KOSPI에서 시가총액 3000억 원 이상 2조 원 이하 중형주 20종목 매월 리밸런싱, 손절 8%")
    assert result is not None
    assert not any("중형주" in n for n in result["notices"]), result["notices"]
    assert [(f.operator, f.value) for f in result["parsed"].fundamental_filters] == [(">=", 3000.0), ("<=", 20000.0)]
    assert result["pending_conditions"] == []


def test_primary_compiled_entry_drops_entry_question(monkeypatch):
    """[회귀] 확정된 완성 전략을 다시 '어떤 조건으로 종목을 선택할까요?'로 되묻는 사고.

    컴파일된 parsed에 진입 조건이 있으면 진입 되묻기는 모순이므로 제거한다
    (_prune_clarifications_filled_by_overrides). 2026-07-26 전까지는 원문 정규식 보정이
    조건을 되살리는 경우가 트리거였고, 보정을 끈 뒤에는 LLM 산출이 그 자리를 대신한다.
    """
    data = _full_intent_dict(
        entry_conditions=[{"factor": "fundamental.eps", "operator": ">", "value": 0,
                           "source_text": "흑자 기업"}],
        ranking=[],
    )
    result = _run_primary_with(
        monkeypatch, data, "코스피 흑자 기업 매수, 손절 10% 익절 30%, 매월 리밸런싱"
    )
    assert result is not None
    assert any(f.metric == "eps" for f in result["parsed"].fundamental_filters)
    assert result["clarification_question"] is None


def test_primary_non_strategy_intent_falls_back(monkeypatch):
    data = {"intent": "NON_STRATEGY_REQUEST", "confidence": 0.9}
    assert _run_primary_with(monkeypatch, data) is None


def test_primary_interpreter_error_falls_back(monkeypatch):
    from strategy_conversation import primary
    from strategy_conversation.interpreter.llm_strategy_interpreter import InterpreterError

    class _Failing:
        def interpret(self, user_input, draft=None, on_stage=None, **kwargs):
            raise InterpreterError("boom")

    monkeypatch.setattr(primary, "_interpreter_singleton", _Failing())
    assert primary.run_primary_parse("PER 10 이하") is None


def test_apply_primary_meta_merges_into_result(monkeypatch):
    from strategy_conversation.primary import apply_primary_meta

    result = {
        "clarification_question": None,
        "clarification_suggestions": None,
        "notices": ["기존 안내"],
        "runtime": {"backend": "ollama"},
    }
    primary = {
        "clarification_question": "기준값을 얼마로 할까요?",
        "clarification_suggestions": ["영업이익률 10% 이상"],
        "notices": ["새 안내"],
        "interpreter": {"mode": "primary"},
    }
    apply_primary_meta(result, primary)
    assert result["clarification_question"] == "기준값을 얼마로 할까요?"
    assert result["notices"] == ["기존 안내", "새 안내"]
    assert result["runtime"]["interpreter"]["mode"] == "primary"


# ─── Decompiler / Modify Primary (Phase 2) ───────────────────────────────────

def _rich_parsed():
    from engine.nl_parser import ParsedStrategy

    return ParsedStrategy.model_validate({
        "description": "ROE 15% 이상, 20일선 60일선 골든크로스 매수, RSI 70 이상 매도",
        "universe": ["KOSPI", "KOSDAQ"],
        "sector": "반도체",
        "fundamental_filters": [
            {"metric": "roe_or_gpa", "operator": ">=", "value": 15},
            {"metric": "debt_ratio", "operator": "<=", "value": 100},
        ],
        "entry_signals": [
            {"indicator": "ma_crossover", "signal_type": "buy",
             "short_period": 20, "long_period": 60},
        ],
        "exit_signals": [
            {"indicator": "rsi", "signal_type": "sell", "period": 14,
             "operator": ">=", "value": 70},
        ],
        "max_positions": 15,
        "hold_period_days": 63,
        "rebalancing_period": "monthly",
        "stop_loss_pct": 8.0,
        "take_profit_pct": 20.0,
        "backtest_period": "3y",
        "initial_capital": 50_000_000.0,
        "fee_rate": 0.1,
        "slippage_rate": 0.1,
    })


# StrategySpec이 표현하지 못해 라운드트립으로 복원되지 않는 필드 — 수정 레인은
# `_carry_over`가 이전 값을 이월하고(description·entry_filters), 보유 수의 출처 표식은
# 이월 + 이번 턴 패치 경로로 판정한다. 라운드트립 계약은 **전략 내용**의 무손실이다.
_NOT_ROUNDTRIPPED = ("max_positions_explicit",)


def _strategy_content(parsed) -> dict:
    dump = parsed.model_dump()
    for field in _NOT_ROUNDTRIPPED:
        dump.pop(field, None)
    return dump


def test_decompile_compile_roundtrip_preserves_strategy():
    from strategy_conversation.compiler.strategy_compiler import compile_strategy
    from strategy_conversation.compiler.strategy_decompiler import decompile_strategy
    from strategy_conversation.interpreter.models import ValidationReport

    prev = _rich_parsed()
    spec = decompile_strategy(prev)
    intent = StrategyIntent(intent="CREATE_STRATEGY", strategy=spec, confidence=1.0)
    report = ValidationReport(is_valid=True, status="READY")
    roundtrip = compile_strategy(intent, report, prev.description)
    assert _strategy_content(roundtrip) == _strategy_content(prev)


def test_position_count_provenance_is_not_recoverable_by_roundtrip():
    """보유 수의 출처는 전략 내용이 아니라 **어떻게 알게 됐는가**다.

    디컴파일러는 `selection_count`에 물질화된 값(기본값 10 포함)을 채워 넣을 수밖에 없어
    (비우면 수정 턴마다 사용자가 말한 종목 수가 10으로 되돌아간다) 재컴파일은 무조건
    '사용자가 말했다'가 된다. 그래서 수정 레인은 이 필드를 라운드트립에 맡기지 않고
    이월하며, 이번 턴이 실제로 바꿨는지는 패치 경로로 판정한다
    (`response/provenance.explicit_fields_from_patches`와 같은 계약)."""
    from strategy_conversation.compiler.strategy_compiler import compile_strategy
    from strategy_conversation.compiler.strategy_decompiler import decompile_strategy
    from strategy_conversation.interpreter.models import ValidationReport

    prev = _rich_parsed()
    assert prev.max_positions_explicit is False
    roundtrip = compile_strategy(
        StrategyIntent(intent="CREATE_STRATEGY", strategy=decompile_strategy(prev),
                       confidence=1.0),
        ValidationReport(is_valid=True, status="READY"), prev.description,
    )
    assert roundtrip.max_positions_explicit is True          # 복원 불가 — 이월이 필요한 이유
    assert roundtrip.max_positions == prev.max_positions     # 값 자체는 보존된다


def _stub_modify_interpreter(monkeypatch, intent_data):
    import engine.nl_parser as nl
    from strategy_conversation import primary

    monkeypatch.setattr(primary, "_interpreter_singleton", _StubPrimaryInterpreter(intent_data))
    # 결정적 fast-path 우선 게이트를 무력화해 인터프리터 메커니즘 자체를 검증한다 —
    # 룰 어휘가 확장돼 테스트 발화를 처리하게 되어도 이 테스트들이 흔들리지 않게.
    # 게이트 동작 자체는 test_modify_primary_deterministic_fast_path_skips_interpreter가 검증.
    monkeypatch.setattr(nl, "_modify_rule_based", lambda *a, **k: None)


def test_modify_primary_applies_patches(monkeypatch):
    from strategy_conversation.primary import run_primary_modification

    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY",
        "status": "READY",
        "confidence": 0.95,
        "patches": [
            {"op": "replace", "path": "/entry_conditions/0/value", "value": 20,
             "source_text": "ROE를 20%로"},
            {"op": "remove", "path": "/entry_conditions/1",
             "source_text": "부채비율 조건은 빼줘"},
        ],
    })
    prev = _rich_parsed()
    result = run_primary_modification("ROE를 20%로 올리고 부채비율 조건은 빼줘",
                                      prev.model_dump())
    assert result is not None
    parsed = result["parsed"]
    assert [(f.metric, f.value) for f in parsed.fundamental_filters] == [("roe_or_gpa", 20.0)]
    # 나머지 필드는 전부 보존
    assert parsed.entry_signals[0].short_period == 20
    assert parsed.stop_loss_pct == 8.0
    assert parsed.description == prev.description
    assert result["interpreter"]["mode"] == "primary_modify"


def test_modify_market_patch_needs_independent_scope_evidence(monkeypatch):
    """A valid PER add must not carry an unrelated market replacement."""
    from engine.nl_parser import ParsedStrategy
    from strategy_conversation import primary
    from strategy_conversation.interpreter.quote_check import QuoteVerdicts

    utter = "per 10 이하인 저평가 종목"
    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.9,
        "patches": [
            {"op": "add", "path": "/entry_conditions/-",
             "value": {"factor": "fundamental.per", "operator": "<=", "value": 10,
                       "unit": "ratio", "source_text": utter}},
            {"op": "replace", "path": "/universe/markets",
             "value": ["KOSPI", "KOSDAQ"], "source_text": utter},
        ],
    })
    primary._interpreter_singleton._chat = lambda *_args, **_kwargs: json.dumps({
        "verdict": "no", "quote": None,
    })
    monkeypatch.setattr(primary, "_check_condition_quotes",
                        lambda *_args, **_kwargs: QuoteVerdicts([]))
    prev_data = _rich_parsed().model_dump()
    prev_data["universe"] = ["KOSPI200"]
    prev = ParsedStrategy.model_validate(prev_data)
    result = primary.run_primary_modification(utter, prev.model_dump())

    assert result is not None
    assert result["parsed"].universe == prev.universe
    assert ("per", "<=", 10.0) in [
        (f.metric, f.operator, f.value)
        for f in result["parsed"].fundamental_filters
    ]
    assert any("시장 범위 변경" in notice for notice in result["notices"])


def test_market_patch_scope_verdict_preserves_explicit_change_and_fails_open():
    from strategy_conversation.interpreter.models import PatchOp
    from strategy_conversation.interpreter.patch_scope_check import (
        market_patch_scope_verdict,
    )

    utter = "코스피와 코스닥으로 바꾸고 PER 10 이하 추가해줘"
    patch = PatchOp(op="replace", path="/universe/markets",
                    value=["KOSPI", "KOSDAQ"], source_text=utter)
    yes = lambda *_args, **_kwargs: json.dumps({
        "verdict": "yes", "quote": "코스피와 코스닥으로 바꾸고",
    }, ensure_ascii=False)
    assert market_patch_scope_verdict(patch, utter, yes) is True
    assert market_patch_scope_verdict(
        patch, utter, lambda *_args, **_kwargs: '{"verdict":"no","quote":null}',
    ) is False
    assert market_patch_scope_verdict(
        patch, utter, lambda *_args, **_kwargs: '{"verdict":"yes","quote":"없는 말"}',
    ) is None
    assert market_patch_scope_verdict(patch, utter, None) is None


def test_market_patch_scope_verdict_accepts_quote_wider_than_patch_source():
    """2026-12-03: 판정기가 패치 인용('KOSDAQ에서')을 품는 더 긴 문장을 인용해도 yes다.

    한 방향 포함만 받아 'yes'가 판정 없음이 됐고, 명시한 KOSDAQ 변경이 보류된 채 사라졌다."""
    from strategy_conversation.interpreter.models import PatchOp
    from strategy_conversation.interpreter.patch_scope_check import market_patch_scope_verdict

    utter = "KOSDAQ에서 52주 신고가를 새로 만든 종목을 진입 대상으로 설정해 주세요. 손절은 -10%로."
    patch = PatchOp(op="replace", path="/universe/markets", value=["KOSDAQ"], source_text="KOSDAQ에서")
    wide = lambda *_a, **_k: json.dumps({
        "verdict": "yes", "quote": "KOSDAQ에서 52주 신고가를 새로 만든 종목을 진입 대상으로 설정해 주세요.",
    }, ensure_ascii=False)
    assert market_patch_scope_verdict(patch, utter, wide) is True
    unrelated = lambda *_a, **_k: json.dumps({"verdict": "yes", "quote": "손절은 -10%로."},
                                             ensure_ascii=False)
    assert market_patch_scope_verdict(patch, utter, unrelated) is None


@pytest.mark.parametrize("question_field", [
    "entry_conditions[1].value", "universe.market_cap_top_n",
])
def test_modify_drops_unrequested_questioned_condition_but_keeps_per(
    monkeypatch, question_field,
):
    """A doubtful invented second add must not cancel an independent PER add."""
    from strategy_conversation import primary
    from strategy_conversation.interpreter.quote_check import QuoteVerdicts

    utter = "per 10 이하인 저평가 종목"
    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.9,
        "patches": [
            {"op": "add", "path": "/entry_conditions/-",
             "value": {"factor": "fundamental.per", "operator": "<=", "value": 10,
                       "unit": "ratio", "source_text": utter}},
            {"op": "add", "path": "/entry_conditions/-",
             "value": {"factor": "fundamental.market_cap", "operator": "<=",
                       "value": None, "unit": "억원", "source_text": "저평가 종목"}},
        ],
        "clarification_questions": [{
            "field": question_field,
            "question": "저평가 종목의 시가총액 기준을 정할까요?",
        }],
    })
    primary._interpreter_singleton._chat = lambda *_args, **_kwargs: json.dumps({
        "items": [
            {"id": "1", "verdict": "yes", "quote": utter},
            {"id": "2", "verdict": "no", "quote": None},
        ],
    }, ensure_ascii=False)
    monkeypatch.setattr(primary, "_check_condition_quotes",
                        lambda *_args, **_kwargs: QuoteVerdicts([]))
    prev = _rich_parsed()
    result = primary.run_primary_modification(utter, prev.model_dump())

    assert result is not None
    assert result["clarification_question"] is None
    assert result["parsed"].universe == prev.universe
    assert ("per", "<=", 10.0) in [
        (f.metric, f.operator, f.value)
        for f in result["parsed"].fundamental_filters
    ]
    assert not any(f.metric == "market_cap" for f in result["parsed"].fundamental_filters)
    assert any("추가 조건" in notice for notice in result["notices"])


def test_questioned_condition_scope_preserves_explicit_and_uncertain_adds():
    from strategy_conversation.interpreter.models import PatchOp
    from strategy_conversation.interpreter.patch_scope_check import (
        condition_patch_scope_verdicts,
    )

    utter = "PER 10 이하와 시가총액 50억 이하 조건을 추가해줘"
    candidates = [
        (4, PatchOp(op="add", path="/entry_conditions/-",
                    value={"factor": "fundamental.per", "operator": "<=",
                           "value": 10, "source_text": "PER 10 이하"})),
        (7, PatchOp(op="add", path="/entry_conditions/-",
                    value={"factor": "fundamental.market_cap", "operator": "<=",
                           "value": 50, "source_text": "시가총액 50억 이하"})),
    ]
    valid = lambda *_args, **_kwargs: json.dumps({"items": [
        {"id": "1", "verdict": "yes", "quote": "PER 10 이하"},
        {"id": "2", "verdict": "yes", "quote": "시가총액 50억 이하"},
    ]}, ensure_ascii=False)
    assert condition_patch_scope_verdicts(candidates, utter, valid) == {4: True, 7: True}
    assert condition_patch_scope_verdicts(
        candidates, utter, lambda *_args, **_kwargs: '{"items":[]}',
    ) == {}


def test_modify_primary_sibling_condition_patches_share_provenance(monkeypatch):
    """2026-07-31 사고: '매주조건을 per 50이하로 변경해줘'에 인터프리터가 조건 하나를
    통째로 갈아끼우는 패치 3개(factor/operator/value)를 냈는데, factor 패치의 인용만
    한 글자 어긋나(사용자 '매주' → 인용 '매우') 게이트가 그것만 거부했다. 나머지 둘이
    적용돼 `ma_crossover <= 50`이라는 불가능한 조건이 남았고, 검증이 연산자 오류로
    폴백해 요청이 통째로 사라졌다("해석하지 못했어요"). 같은 조건을 겨냥한 형제 패치는
    한 덩어리의 수정이므로, 하나라도 출처가 확인되면 함께 수락한다.
    """
    from strategy_conversation.primary import run_primary_modification

    utter = "매주조건을 per 50이하로 변경해줘"
    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY",
        "status": "READY",
        "confidence": 0.95,
        "patches": [
            # 인용이 원문과 한 글자 다르다(매주→매우) — 단독으로는 근거 없음
            {"op": "replace", "path": "/entry_conditions/2/factor",
             "value": "fundamental.per", "source_text": "매우조건을 per 50이하로 변경해줘"},
            {"op": "replace", "path": "/entry_conditions/2/operator", "value": "<=",
             "source_text": "per 50이하로 변경해줘"},
            {"op": "replace", "path": "/entry_conditions/2/value", "value": 50,
             "source_text": "per 50이하로 변경해줘"},
        ],
    })
    result = run_primary_modification(utter, _rich_parsed().model_dump())
    assert result is not None
    parsed = result["parsed"]
    # factor 패치까지 함께 적용돼 매수 조건이 PER<=50으로 교체됐다
    assert ("per", "<=", 50.0) in [
        (f.metric, f.operator, f.value) for f in parsed.fundamental_filters
    ]
    # 반쪽 적용의 잔해(ma_crossover)가 남지 않았다
    assert all(s.indicator != "ma_crossover" for s in parsed.entry_signals)
    assert result["interpreter"]["mode"] == "primary_modify"


def test_modify_primary_rejects_full_strategy_output(monkeypatch):
    # patches 없이 전체 전략 재출력 → 필드 소실 위험이라 수락하지 않고 폴백
    from strategy_conversation.primary import run_primary_modification

    data = _full_intent_dict()
    data["intent"] = "MODIFY_STRATEGY"
    _stub_modify_interpreter(monkeypatch, data)
    assert run_primary_modification("종목 10개로", _rich_parsed().model_dump()) is None


def test_modify_primary_preserves_entry_filters_via_carry_over(monkeypatch):
    # StrategySpec 밖 필드(entry_filters)는 원본에서 이월 보존된다(목록형 필드 소실 방지)
    from engine.nl_parser import ParsedStrategy
    from strategy_conversation.primary import run_primary_modification

    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.95,
        "patches": [{"op": "replace", "path": "/portfolio/selection_count", "value": 5}],
    })
    prev_data = _rich_parsed().model_dump()
    prev_data["entry_filters"] = [
        {"indicator": "ema", "signal_type": "buy", "mode": "above", "long_period": 60}
    ]
    prev = ParsedStrategy.model_validate(prev_data)
    result = run_primary_modification("종목 5개로", prev.model_dump())
    assert result is not None
    assert result["parsed"].max_positions == 5
    assert result["parsed"].entry_filters == prev.entry_filters


def test_modify_primary_roundtrip_guard_falls_back(monkeypatch):
    # StrategySpec이 표현 못 하는 신호(macd zero 모드)는 라운드트립 불일치로 이관 거부
    # (rsi rebound는 2026-10-06부터 crosses_above/below로 표현된다 — 아래 테스트)
    from engine.nl_parser import ParsedStrategy
    from strategy_conversation.primary import run_primary_modification

    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.95,
        "patches": [{"op": "replace", "path": "/portfolio/selection_count", "value": 5}],
    })
    prev_data = _rich_parsed().model_dump()
    prev_data["exit_signals"] = [
        {"indicator": "macd", "signal_type": "sell", "mode": "zero"}
    ]
    prev = ParsedStrategy.model_validate(prev_data)
    assert run_primary_modification("종목 5개로", prev.model_dump()) is None


def test_modify_primary_keeps_rsi_rebound_strategy(monkeypatch):
    # RSI 반등 전략도 수정 요청이 인터프리터 레인으로 이관되고 반등 신호가 보존된다
    from engine.nl_parser import ParsedStrategy
    from strategy_conversation.primary import run_primary_modification

    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.95,
        "patches": [{"op": "replace", "path": "/portfolio/selection_count", "value": 5}],
    })
    prev_data = _rich_parsed().model_dump()
    prev_data["exit_signals"] = [
        {"indicator": "rsi", "signal_type": "sell", "period": 14,
         "operator": ">=", "value": 70, "mode": "rebound"}
    ]
    prev = ParsedStrategy.model_validate(prev_data)
    result = run_primary_modification("종목 5개로", prev.model_dump())
    assert result is not None
    rsi = next(s for s in result["parsed"].exit_signals if s.indicator == "rsi")
    assert (rsi.mode, rsi.value) == ("rebound", 70.0)


def test_modify_primary_survives_bollinger_entry_exit_pair(monkeypatch):
    """[2026-07-31 회귀] 볼린저 상/하단 전략의 **모든** 수정이 해석 실패로 끝나던 사고.

    볼린저는 방향을 signal_type으로만 표현한다(operator 없음). 되짚기가 그것을 그대로
    None으로 옮기면 진입/청산이 "값 없는 같은 팩터"가 되어 미러 청산 가드가 청산을 삼키고,
    라운드트립 불일치로 인터프리터가 입력을 읽기도 전에 폴백했다("코스닥으로 유니버스를
    변경해줘"가 '요청을 전략 조건으로 해석하지 못했어요'로 응답).
    """
    from engine.nl_parser import ParsedStrategy
    from strategy_conversation.primary import run_primary_modification

    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.95,
        "patches": [{"op": "replace", "path": "/universe/markets", "value": ["KOSDAQ"],
                     "source_text": "코스닥으로 유니버스를 변경"}],
    })
    from strategy_conversation import primary
    primary._interpreter_singleton._chat = lambda *a, **k: json.dumps({
        "verdict": "yes", "quote": "코스닥으로 유니버스를 변경"})
    prev_data = _rich_parsed().model_dump()
    prev_data["fundamental_filters"] = []
    prev_data["entry_signals"] = [
        {"indicator": "bollinger_bands", "signal_type": "buy", "period": 20},
        {"indicator": "volume_spike", "signal_type": "buy", "period": 20},
    ]
    prev_data["exit_signals"] = [
        {"indicator": "bollinger_bands", "signal_type": "sell", "period": 20},
    ]
    prev = ParsedStrategy.model_validate(prev_data)
    result = run_primary_modification("코스닥으로 유니버스를 변경해줘", prev.model_dump())
    assert result is not None, "라운드트립 불일치로 폴백하면 안 된다"
    assert result["parsed"].universe == ["KOSDAQ"]
    # 청산 볼린저가 되짚기에서 사라지지 않는다.
    assert [(s.indicator, s.signal_type) for s in result["parsed"].exit_signals] == [
        ("bollinger_bands", "sell")
    ]


def test_modify_primary_target_symbol_from_patch(monkeypatch):
    """[FR-STR-068 회귀] 종목-only 수정("삼성전자 투자 하는 전략")이 조용히 무시되던 사고.

    2026-07-26 계약 전환: UniverseSpec.symbols가 생겨 인터프리터가 직접 표현하고,
    universe_resolver가 코드로 푼다. 이전에는 원문 정규식 추출이 구제하던 경로다.
    """
    from strategy_conversation.primary import run_primary_modification

    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.9,
        "patches": [{"op": "replace", "path": "/universe/symbols", "value": ["삼성전자"]}],
    })
    prev = _rich_parsed().model_dump()
    prev["target_symbols"] = []
    result = run_primary_modification("삼성전자 투자 하는 전략", prev)
    assert result is not None
    assert result["parsed"].target_symbols == ["005930"]


def _provenance(patch, user_input: str) -> bool:
    from engine.nl_parser import _compact
    from strategy_conversation.primary import (
        _input_number_candidates,
        _patch_provenance_supported,
    )

    return _patch_provenance_supported(
        patch, _compact(user_input), _input_number_candidates(user_input)
    )


def test_modify_primary_rejects_hallucinated_symbol_patch(monkeypatch):
    """종목 패치는 키워드 큐가 아니라 **해석 가능성**으로 거른다(§ 3-2).

    종목명은 열린 집합이라 큐 목록으로 열거할 수 없고, 원문 스캔은 계약 위반이다.
    마스터에 없는 이름을 지어내면 거부된다.
    """
    from strategy_conversation.interpreter.models import PatchOp

    real = PatchOp(op="replace", path="/universe/symbols", value=["삼성전자"])
    fake = PatchOp(op="replace", path="/universe/symbols", value=["없는회사이름입니다"])
    clear = PatchOp(op="replace", path="/universe/symbols", value=[])

    assert _provenance(real, "손절을 10퍼센트로 바꿔줘") is True
    assert _provenance(fake, "손절을 10퍼센트로 바꿔줘") is False
    assert _provenance(clear, "종목 지정 풀어줘") is True


def test_patch_provenance_gate_is_reconciliation_not_vocabulary_scan():
    """환각 게이트는 대조(§ 3-1)다 — 어휘 스캔이 아니라 인용 실재·수치 일치로 판정한다.

    2026-07-26 계약 전환: 필드별 한국어 어휘 목록(_PATCH_FIELD_CUES)은 계약이 금지한
    발화 어휘 스캔이라 폐기. 판정 근거는 ① LLM 인용(source_text)이 입력에 실재,
    ② 패치 수치가 입력 수치와 일치(단위 환산 포함), ③ 종목 해석 가능성뿐이다.
    """
    from strategy_conversation.interpreter.models import PatchOp

    utter = "손절을 10퍼센트로 바꿔줘"
    # 수치 대조: 값 10이 입력의 '10'과 일치 → 인용 없어도 근거 있음
    assert _provenance(
        PatchOp(op="replace", path="/risk_management/stop_loss", value=10), utter) is True
    # 인용 대조: 무수치 패치도 인용이 실재하면 통과(표기 정규화 후 포함 — %↔퍼센트 흡수)
    assert _provenance(
        PatchOp(op="replace", path="/portfolio/rebalance_frequency", value="monthly",
                source_text="매월 리밸런싱으로"),
        "매월 리밸런싱으로 바꿔줘") is True
    # 지어낸 인용(입력에 없는 문구)은 거부
    assert _provenance(
        PatchOp(op="replace", path="/portfolio/rebalance_frequency", value="monthly",
                source_text="매월 리밸런싱으로"),
        "다른 예는 없어?") is False
    # 인용도 수치도 없는 패치는 환각으로 거부(QA 20-3)
    assert _provenance(
        PatchOp(op="replace", path="/portfolio/rebalance_frequency", value="monthly"),
        "다른 예는 없어?") is False
    # 단위 환산 대조: '1개월 보유'(21거래일)처럼 표기 변환된 수치도 근거로 인정
    assert _provenance(
        PatchOp(op="replace", path="/portfolio/hold_period_days", value=21),
        "1개월 보유로 바꿔줘") is True


def test_patch_provenance_rejects_numeric_scalar_backed_by_numberless_quote():
    """[회귀 2026-08-10] 익절 질문이 걸린 상태의 "리스크 관리"(값 없는 발화)에 9B가
    초안의 손절 8을 복사해 take_profit=8.0 패치를 냈고, 발화 전체를 인용(source_text)으로
    달아 인용 실재 판정(①)을 통과했다 — 숫자 없는 인용은 숫자 값의 근거가 될 수 없다.
    숫자 스칼라 패치는 인용 또는 입력에 숫자 근거가 있어야 통과한다."""
    from strategy_conversation.interpreter.models import PatchOp

    # 사고 재현: 입력에도 인용에도 숫자가 없는 숫자 스칼라 패치 → 거부
    assert _provenance(
        PatchOp(op="replace", path="/risk_management/take_profit", value=8.0,
                source_text="리스크 관리"),
        "리스크 관리") is False
    # 인용에 숫자가 있으면 종전대로 통과
    assert _provenance(
        PatchOp(op="replace", path="/risk_management/take_profit", value=8.0,
                source_text="익절 8%"),
        "익절 8%로 해줘") is True
    # 값이 숫자가 아닌 패치(enum·문자열)는 인용 실재만으로 충분(기존 계약 유지)
    assert _provenance(
        PatchOp(op="replace", path="/portfolio/rebalance_frequency", value="monthly",
                source_text="매월 리밸런싱으로"),
        "매월 리밸런싱으로 바꿔줘") is True
    # 조건 객체(dict) 값의 내장 기본 파라미터는 대상이 아니다 — 무수치 인용으로 통과
    # ('데드크로스 나오면 팔아' 2026-07-31 구제 유지)
    assert _provenance(
        PatchOp(op="add", path="/exit_conditions/-",
                value={"factor": "technical.ma_crossover", "operator": "crosses_below",
                       "parameters": {"short_period": 1, "long_period": 20},
                       "source_text": "데드크로스 나오면 팔아"}),
        "데드크로스 나오면 팔아") is True


@pytest.mark.parametrize("utter,path,value,expected_field", [
    ("여덟 종목", "/portfolio/selection_count", 8, "max_positions"),
    ("두 배", "/risk_management/take_profit", 100, "take_profit_pct"),
])
def test_modify_primary_preserves_llm_numeric_word_patch(
    monkeypatch, utter, path, value, expected_field,
):
    from strategy_conversation import primary

    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.9,
        "patches": [{"op": "replace", "path": path, "value": value,
                     "source_text": utter}],
    })
    calls = []

    def evidence_chat(_system, _user, **_kwargs):
        calls.append(1)
        item = ({"id": "1", "quote": utter, "number_text": "두 배",
                 "value": 2, "unit": "total_multiplier"} if utter == "두 배" else
                {"id": "1", "quote": utter, "number_text": "여덟",
                 "value": 8, "unit": "count"})
        return json.dumps({"items": [item]},
                          ensure_ascii=False)

    primary._interpreter_singleton._chat = evidence_chat
    prev = _rich_parsed()
    result = primary.run_primary_modification(utter, prev.model_dump())

    assert result is not None
    assert getattr(result["parsed"], expected_field) == value
    assert result["parsed"].entry_signals == prev.entry_signals
    assert len(calls) == 1


def test_modify_primary_preserves_explicit_english_month_hold_patch(monkeypatch):
    """A correct 21-day patch must survive the numeric provenance check."""
    from strategy_conversation import primary

    utter = "close it out after a month"
    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.9,
        "patches": [{"op": "replace", "path": "/portfolio/hold_period_days",
                     "value": 21, "source_text": utter}],
    })
    primary._interpreter_singleton._chat = lambda *_args, **_kwargs: json.dumps({
        "items": [{"id": "1", "quote": "after a month", "number_text": "a month",
                   "value": 1, "unit": "month"}],
    })
    prev = _rich_parsed()
    result = primary.run_primary_modification(utter, prev.model_dump())

    assert result is not None
    assert result["parsed"].hold_period_days == 21
    assert result["parsed"].exit_signals == prev.exit_signals


@pytest.mark.parametrize("unit,count,expected_days", [
    ("day", 20, 20), ("month", 1, 21), ("year", 1, 252),
])
def test_numeric_patch_hold_units_only_apply_to_hold_paths(unit, count, expected_days):
    from strategy_conversation.interpreter.models import PatchOp
    from strategy_conversation.interpreter.numeric_patch_check import confirmed_numeric_patches

    utter = "hold for one period"
    answer = lambda *_args, **_kwargs: json.dumps({"items": [
        {"id": "1", "quote": utter, "number_text": "one period",
         "value": count, "unit": unit},
    ]})
    hold = PatchOp(op="replace", path="/portfolio/hold_period_days",
                   value=expected_days, source_text=utter)
    risk = PatchOp(op="replace", path="/risk_management/take_profit",
                   value=expected_days, source_text=utter)
    assert confirmed_numeric_patches([(0, hold)], utter, answer) == {0}
    assert confirmed_numeric_patches([(0, risk)], utter, answer) == set()


def test_modify_primary_applies_confirmed_add_remove_as_one_replacement(monkeypatch):
    from strategy_conversation import primary

    utter = "60일 신고가 뚫을때"
    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.9,
        "patches": [
            {"op": "add", "path": "/entry_conditions/-", "source_text": utter,
             "value": {"factor": "technical.breakout", "operator": "crosses_above",
                       "parameters": {"lookback_period": 60}, "source_text": utter}},
            {"op": "remove", "path": "/entry_conditions/0"},
        ],
    })
    calls = []

    from strategy_conversation.interpreter import patch_pair_check

    def check_chat(_system, _user, **_kwargs):
        if _system != patch_pair_check._SYSTEM:
            return "{}"  # 다른 보조 판정은 판정 없음(fail-open) — 교체 판정 횟수만 센다
        calls.append(1)
        return json.dumps({"items": [{"id": "1", "action": "replace", "quote": utter}]},
                          ensure_ascii=False)

    primary._interpreter_singleton._chat = check_chat
    from engine.nl_parser import ParsedStrategy

    prev_data = _rich_parsed().model_dump()
    prev_data["fundamental_filters"] = []
    prev_data["entry_signals"] = [{"indicator": "breakout", "signal_type": "buy",
                                   "lookback_period": 20}]
    prev = ParsedStrategy.model_validate(prev_data)
    result = primary.run_primary_modification(utter, prev.model_dump(),
        pending_ask={"topic": "매수 조건", "question": "어떤 진입 신호로 변경할까요?", "chips": []},
        pending_question="어떤 진입 신호로 변경할까요?")

    assert result is not None
    assert [(s.indicator, s.lookback_period) for s in result["parsed"].entry_signals] == [
        ("breakout", 60),
    ]
    assert len(calls) == 1


@pytest.mark.parametrize("action,expected_periods", [
    ("add", [20, 60]),
    ("unclear", [20]),
])
def test_modify_primary_pair_verdict_prevents_silent_partial_apply(
    monkeypatch, action, expected_periods,
):
    from engine.nl_parser import ParsedStrategy
    from strategy_conversation import primary

    utter = "60일 신고가 뚫을때"
    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.9,
        "patches": [
            {"op": "add", "path": "/entry_conditions/-", "source_text": utter,
             "value": {"factor": "technical.breakout", "operator": "crosses_above",
                       "parameters": {"lookback_period": 60}, "source_text": utter}},
            {"op": "remove", "path": "/entry_conditions/0"},
        ],
    })
    primary._interpreter_singleton._chat = lambda *_args, **_kwargs: json.dumps({
        "items": [{"id": "1", "action": action,
                   "quote": utter if action != "unclear" else None}],
    }, ensure_ascii=False)
    prev_data = _rich_parsed().model_dump()
    prev_data["fundamental_filters"] = []
    prev_data["entry_signals"] = [{"indicator": "breakout", "signal_type": "buy",
                                   "lookback_period": 20}]
    prev = ParsedStrategy.model_validate(prev_data)
    result = primary.run_primary_modification(utter, prev.model_dump())

    assert result is not None
    assert [s.lookback_period for s in result["parsed"].entry_signals] == expected_periods
    if action == "unclear":
        assert result["clarification_question"]
        from strategy_conversation.response.output_guard import guard_text
        assert guard_text(result["clarification_question"]) == result["clarification_question"]
        assert result["interpreter"]["mode"] == "primary_modify_ambiguous_patches"
    else:
        assert result["clarification_question"] is None


def test_modify_rejected_quote_does_not_apply_invented_exit(monkeypatch):
    """A quoted holding period cannot silently become an MA sell signal."""
    from strategy_conversation import primary
    from strategy_conversation.interpreter.quote_check import QuoteVerdicts, Verdict

    utter = "한 달 지나면 정리"
    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.9,
        "patches": [{"op": "add", "path": "/exit_conditions/-",
                     "value": {"factor": "technical.ma_crossover",
                               "operator": "crosses_below", "value": None,
                               "parameters": {"short_period": 1, "long_period": 20},
                               "source_text": utter}, "source_text": utter}],
    })
    monkeypatch.setattr(primary, "_check_condition_quotes",
                        lambda intent, *_args, **_kwargs: QuoteVerdicts([
                            (intent.strategy.exit_conditions[-1], Verdict("no", "other"))]))
    prev = _rich_parsed()
    result = primary.run_primary_modification(utter, prev.model_dump())

    assert result is not None
    assert result["parsed"].exit_signals == prev.exit_signals
    assert result["parsed"].entry_signals == prev.entry_signals
    assert any("반영하지 않았" in notice for notice in result["notices"])


def test_modify_rejected_replace_keeps_existing_exit(monkeypatch):
    """A wrong replacement rejected by quote check must not erase its target."""
    from strategy_conversation import primary
    from strategy_conversation.interpreter.quote_check import QuoteVerdicts, Verdict

    utter = "한 달 지나면 정리"
    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.9,
        "patches": [{"op": "replace", "path": "/exit_conditions/0",
                     "value": {"factor": "technical.ma_crossover",
                               "operator": "crosses_below", "value": None,
                               "parameters": {"short_period": 1, "long_period": 21},
                               "source_text": utter}, "source_text": utter}],
    })
    monkeypatch.setattr(primary, "_check_condition_quotes",
                        lambda intent, *_args, **_kwargs: QuoteVerdicts([
                            (cond, Verdict("no", "other"))
                            for cond in intent.strategy.exit_conditions
                            if cond.factor == "technical.ma_crossover"
                        ]))
    prev = _rich_parsed()
    result = primary.run_primary_modification(utter, prev.model_dump())

    assert result is not None
    assert result["parsed"].exit_signals == prev.exit_signals
    assert any("반영하지 않았" in notice for notice in result["notices"])


def test_modify_rejected_replace_recovers_explicit_holding_period(monkeypatch):
    """A rejected replacement can change the hold while restoring the old exit."""
    from strategy_conversation import primary
    from strategy_conversation.interpreter.quote_check import QuoteVerdicts, Verdict

    utter = "한 달 지나면 정리"
    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.9,
        "patches": [{"op": "replace", "path": "/exit_conditions/0",
                     "value": {"factor": "technical.ma_crossover",
                               "operator": "crosses_below", "value": None,
                               "parameters": {"short_period": 1, "long_period": 21},
                               "source_text": utter}, "source_text": utter}],
    })
    primary._interpreter_singleton._chat = lambda *_args, **_kwargs: json.dumps({
        "kind": "max_hold", "quote": "한 달 지나면", "number_text": "한",
        "count": 1, "unit": "month",
    }, ensure_ascii=False)
    monkeypatch.setattr(primary, "_check_condition_quotes",
                        lambda intent, *_args, **_kwargs: QuoteVerdicts([
                            (cond, Verdict("no", "other"))
                            for cond in intent.strategy.exit_conditions
                            if cond.factor == "technical.ma_crossover"
                        ]))
    prev = _rich_parsed()
    result = primary.run_primary_modification(utter, prev.model_dump())

    assert result is not None
    assert result["parsed"].hold_period_days == 21
    assert result["parsed"].entry_signals == prev.entry_signals
    assert result["parsed"].exit_signals == prev.exit_signals
    assert not any("반영하지 않았" in notice for notice in result["notices"])


def test_modify_rejected_condition_recovers_explicit_holding_period(monkeypatch):
    """A rejected indicator signal can become a verified holding-period patch."""
    from strategy_conversation import primary
    from strategy_conversation.interpreter.quote_check import QuoteVerdicts, Verdict

    utter = "한 달 지나면 정리"
    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.9,
        "patches": [{"op": "add", "path": "/exit_conditions/-",
                     "value": {"factor": "technical.ma_crossover",
                               "operator": "crosses_below", "value": None,
                               "parameters": {"short_period": 1, "long_period": 20},
                               "source_text": utter}, "source_text": utter}],
    })
    primary._interpreter_singleton._chat = lambda *_args, **_kwargs: json.dumps({
        "kind": "max_hold", "quote": "한 달 지나면", "number_text": "한",
        "count": 1, "unit": "month",
    }, ensure_ascii=False)
    monkeypatch.setattr(primary, "_check_condition_quotes",
                        lambda intent, *_args, **_kwargs: QuoteVerdicts([
                            (cond, Verdict("no", "other"))
                            for cond in intent.strategy.exit_conditions
                            if cond.factor == "technical.ma_crossover"
                        ]))
    prev = _rich_parsed()
    result = primary.run_primary_modification(utter, prev.model_dump())

    assert result is not None
    assert result["parsed"].hold_period_days == 21
    assert result["parsed"].entry_signals == prev.entry_signals
    assert result["parsed"].exit_signals == prev.exit_signals
    assert not any("반영하지 않았" in notice for notice in result["notices"])


@pytest.mark.parametrize("answer,path,value", [
    ({"kind": "max_hold", "quote": "3개월 보유 후", "number_text": "3",
      "count": 3, "unit": "month"}, "/portfolio/hold_period_days", 63),
    ({"kind": "min_hold", "quote": "최소 20일 보유", "number_text": "20",
      "count": 20, "unit": "day"}, "/portfolio/min_hold_period_days", 20),
    ({"kind": "none", "quote": None, "number_text": None,
      "count": None, "unit": None}, None, None),
    ({"kind": "max_hold", "quote": "3개월 보유 후", "number_text": "3",
      "count": 1, "unit": "week"}, None, None),
    ({"kind": "max_hold", "quote": "3개월 보유 후", "number_text": "3",
      "count": 1, "unit": "month"}, None, None),
    ({"kind": "max_hold", "quote": "3개월 보유 후", "number_text": "3개월",
      "count": 1, "unit": "month"}, None, None),
    ({"kind": "max_hold", "quote": "없는 표현", "number_text": "3",
      "count": 3, "unit": "month"}, None, None),
])
def test_rejected_condition_holding_check_requires_quoted_duration(answer, path, value):
    from strategy_conversation.interpreter.holding_period_check import (
        recover_misfiled_holding_period,
    )

    utter = "3개월 보유 후 정리하고 최소 20일 보유"
    patch = recover_misfiled_holding_period(
        utter, utter, "어떤 조건에서 청산할까요?",
        lambda *_args, **_kwargs: json.dumps(answer, ensure_ascii=False),
    )
    assert (patch.path if patch else None) == path
    assert (patch.value if patch else None) == value


def test_create_unknown_time_exit_recovers_explicit_hold_without_losing_other_exit():
    from strategy_conversation.interpreter.holding_period_check import (
        recover_create_misfiled_holding_period,
    )

    phrase = "진입 후 10거래일 경과"
    data = _full_intent_dict(
        exit_conditions=[
            {"factor": "technical.ma_crossover", "operator": "crosses_below",
             "parameters": {"short_period": 1, "long_period": 20},
             "source_text": "20일선 이탈 시"},
            {"factor": "concept.time_based_exit", "operator": None,
             "parameters": {"days": 10}, "source_text": phrase},
        ],
    )
    data["clarification_questions"] = [
        {"field": "strategy.exit_conditions[1].factor",
         "question": "시간 기준인가요?"},
        {"field": "strategy.exit_conditions.10.factor",
         "question": "다른 조건의 질문"},
    ]
    intent = StrategyIntent.model_validate(data)
    calls = []

    def chat(*_args, **_kwargs):
        calls.append(True)
        return json.dumps({"kind": "max_hold", "quote": phrase,
                           "number_text": "10", "count": 10, "unit": "day"})

    notices = recover_create_misfiled_holding_period(
        intent, f"20일선 이탈 시 또는 {phrase} 청산", chat)

    assert calls == [True]
    assert intent.strategy.portfolio.hold_period_days == 10
    assert [c.factor for c in intent.strategy.exit_conditions] == ["technical.ma_crossover"]
    assert [q.field for q in intent.clarification_questions] == [
        "strategy.exit_conditions.10.factor",
    ]
    assert notices


def test_trading_value_check_does_not_turn_share_volume_into_money():
    from strategy_conversation import primary

    phrase = "최근 거래량도 너무 적지 않은"
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.trading_value", "operator": ">=",
             "value": None, "source_text": phrase},
        ],
    ))
    primary._resolve_trading_value_comparisons(
        intent, phrase,
        lambda *_args, **_kwargs: '{"items":[{"compares":"volume",'
                                 '"average_days":null,"multiple":null,"operator":null}]}',
    )

    assert intent.strategy.entry_conditions == []
    assert phrase in intent.unsupported_features


def test_primary_create_recovers_time_exit_without_dropping_ma_exit(monkeypatch):
    import llm_backend
    from strategy_conversation import config, primary
    from strategy_conversation.interpreter.quote_check import QuoteVerdicts

    phrase = "진입 후 10거래일 경과"
    data = _full_intent_dict(exit_conditions=[
        {"factor": "technical.ma_crossover", "operator": "crosses_below",
         "parameters": {"short_period": 1, "long_period": 20},
         "source_text": "20일선 이탈 시"},
        {"factor": "concept.time_based_exit", "operator": None,
         "parameters": {"days": 10}, "source_text": phrase},
    ])
    data["clarification_questions"] = [
        {"field": "strategy.exit_conditions[1].factor",
         "question": "시간 기준인가요?"},
    ]
    stub = _StubPrimaryInterpreter(data)
    stub._chat = lambda *_args, **_kwargs: json.dumps({
        "kind": "max_hold", "quote": phrase,
        "number_text": "10", "count": 10, "unit": "day",
    })
    monkeypatch.setattr(primary, "_interpreter_singleton", stub)
    monkeypatch.setattr(primary, "_check_condition_quotes", _confirmed_ma_quotes)
    monkeypatch.setattr(config, "condition_recall_enabled", lambda: False)
    monkeypatch.setattr(llm_backend, "is_openrouter", lambda: False)

    result = primary.run_primary_parse(f"20일선 이탈 시 또는 {phrase} 청산")

    assert result is not None
    assert result["parsed"].hold_period_days == 10
    assert len(result["parsed"].exit_signals) == 1
    assert result["parsed"].exit_signals[0].indicator == "ma_crossover"
    assert any("보유 기간 10거래일" in notice for notice in result["notices"])


def test_primary_create_reports_volume_instead_of_asking_for_money(monkeypatch):
    import llm_backend
    from strategy_conversation import config, primary
    from strategy_conversation.interpreter import liquidity_exclusion_check
    from strategy_conversation.interpreter.quote_check import QuoteVerdicts

    phrase = "최근 거래량도 너무 적지 않은"
    data = _full_intent_dict(entry_conditions=[
        {"factor": "technical.ma_crossover", "operator": ">",
         "parameters": {"short_period": 1, "long_period": 20},
         "source_text": "종가가 20일선 위에 있고"},
        {"factor": "fundamental.trading_value", "operator": ">=",
         "value": None, "source_text": phrase},
    ])
    data["clarification_questions"] = [
        {"field": "strategy.entry_conditions.1.value",
         "question": "일평균거래대금 기준은 얼마인가요?"},
    ]
    stub = _StubPrimaryInterpreter(data)
    def chat(system, *_args, **_kwargs):
        if system == liquidity_exclusion_check._SYSTEM:
            return '{"items":[{"kind":"liquidity"}]}'
        return ('{"items":[{"compares":"volume","average_days":null,'
                '"multiple":null,"operator":null}]}')

    stub._chat = chat
    monkeypatch.setattr(primary, "_interpreter_singleton", stub)
    monkeypatch.setattr(primary, "_check_condition_quotes", lambda *_args: QuoteVerdicts([]))
    monkeypatch.setattr(config, "condition_recall_enabled", lambda: False)
    monkeypatch.setattr(llm_backend, "is_openrouter", lambda: False)

    result = primary.run_primary_parse(f"종가가 20일선 위에 있고 {phrase}")

    assert result is not None
    assert result["parsed"].fundamental_filters == []
    assert any(phrase in notice for notice in result["notices"])
    assert "일평균거래대금" not in (result["clarification_question"] or "")


def test_modify_quote_rejection_preserves_paired_old_condition(monkeypatch):
    """Rejecting the proposed replacement must also undo its paired remove."""
    from strategy_conversation import primary
    from strategy_conversation.interpreter.quote_check import QuoteVerdicts, Verdict

    utter = "한 달 지나면 정리"
    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.9,
        "patches": [
            {"op": "add", "path": "/exit_conditions/-", "source_text": utter,
             "value": {"factor": "technical.ma_crossover",
                       "operator": "crosses_below", "value": None,
                       "parameters": {"short_period": 1, "long_period": 20},
                       "source_text": utter}},
            {"op": "remove", "path": "/exit_conditions/0"},
        ],
    })
    primary._interpreter_singleton._chat = lambda *_args, **_kwargs: json.dumps({
        "items": [{"id": "1", "action": "replace", "quote": utter}],
    }, ensure_ascii=False)
    monkeypatch.setattr(primary, "_check_condition_quotes",
                        lambda intent, *_args, **_kwargs: QuoteVerdicts([
                            (intent.strategy.exit_conditions[-1], Verdict("no", "other"))]))
    prev = _rich_parsed()
    result = primary.run_primary_modification(utter, prev.model_dump())

    assert result is not None
    assert result["parsed"].exit_signals == prev.exit_signals
    assert any("반영하지 않았" in notice for notice in result["notices"])


def test_modify_volume_misfiled_as_money_preserves_independent_patch(monkeypatch):
    from strategy_conversation import primary

    quote = "최근 거래량도 너무 적지 않은"
    utter = f"{quote} 조건을 추가하고 종목은 12개로 바꿔줘"
    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.9,
        "patches": [
            {"op": "add", "path": "/entry_conditions/-", "source_text": quote,
             "value": {"factor": "fundamental.trading_value", "operator": ">=",
                       "value": None, "source_text": quote}},
            {"op": "replace", "path": "/portfolio/selection_count", "value": 12,
             "source_text": "종목은 12개"},
        ],
    })
    primary._interpreter_singleton._chat = lambda *_args, **_kwargs: json.dumps({
        "items": [{"compares": "volume", "average_days": None,
                   "multiple": None, "operator": None}],
    })
    prev = _rich_parsed()
    result = primary.run_primary_modification(utter, prev.model_dump())

    assert result is not None
    assert result["parsed"].max_positions == 12
    assert result["parsed"].entry_signals == prev.entry_signals
    assert result["parsed"].fundamental_filters == prev.fundamental_filters
    assert result["interpreter"]["patch_count"] == 1
    assert any(quote in notice for notice in result["notices"])


def test_modify_volume_misfiled_replacement_keeps_old_condition(monkeypatch):
    from strategy_conversation import primary

    quote = "최근 거래량도 너무 적지 않은"
    utter = f"ROE 대신 {quote} 조건으로 바꿔줘"
    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.9,
        "patches": [
            {"op": "remove", "path": "/entry_conditions/0", "source_text": "ROE 대신"},
            {"op": "add", "path": "/entry_conditions/-", "source_text": quote,
             "value": {"factor": "fundamental.trading_value", "operator": ">=",
                       "value": None, "source_text": quote}},
        ],
    })
    primary._interpreter_singleton._chat = lambda *_args, **_kwargs: json.dumps({
        "items": [{"compares": "volume", "average_days": None,
                   "multiple": None, "operator": None}],
    })
    prev = _rich_parsed()
    result = primary.run_primary_modification(utter, prev.model_dump())

    assert result is not None
    assert result["parsed"].model_dump() == prev.model_dump()
    assert any(quote in notice for notice in result["notices"])


def test_modify_volume_rejected_pair_keeps_independent_scalar_patch(monkeypatch):
    from strategy_conversation import primary

    quote = "최근 거래량도 너무 적지 않은"
    utter = f"ROE 대신 {quote} 조건으로 바꾸고 종목은 12개로"
    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.9,
        "patches": [
            {"op": "remove", "path": "/entry_conditions/0", "source_text": "ROE 대신"},
            {"op": "add", "path": "/entry_conditions/-", "source_text": quote,
             "value": {"factor": "fundamental.trading_value", "operator": ">=",
                       "value": None, "source_text": quote}},
            {"op": "replace", "path": "/portfolio/selection_count", "value": 12,
             "source_text": "종목은 12개"},
        ],
    })
    primary._interpreter_singleton._chat = lambda *_args, **_kwargs: json.dumps({
        "items": [{"compares": "volume", "average_days": None,
                   "multiple": None, "operator": None}],
    })
    prev = _rich_parsed()
    result = primary.run_primary_modification(utter, prev.model_dump())

    assert result is not None
    assert result["parsed"].max_positions == 12
    assert result["parsed"].entry_signals == prev.entry_signals
    assert result["parsed"].fundamental_filters == prev.fundamental_filters
    assert result["interpreter"]["patch_count"] == 1
    assert any(quote in notice for notice in result["notices"])


def test_modify_primary_clarify_returns_question_with_strategy_intact(monkeypatch):
    # 2026-07-17 사고 재현: "pbr이 뭐야?"가 수정 경로로 흘러 인터프리터가 CLARIFY로
    # 정확히 판단했는데, 폴백이 질문을 버리고 기존 수정 LLM이 무변경 전략을 반환해
    # 동일한 전략 요약만 재렌더링됐다. CLARIFY(패치 없음)+질문은 전략을 그대로 유지한
    # 채 clarification 채널로 전달돼야 한다.
    from strategy_conversation.primary import run_primary_modification

    _stub_modify_interpreter(monkeypatch, {
        "intent": "CLARIFY_STRATEGY", "status": "NEEDS_CLARIFICATION", "confidence": 0.9,
        "clarification_questions": [
            {"field": "", "question": "현재 전략 초안을 수정하시겠습니까? 아니면 PBR(주가순자산비율)에 대한 개념 설명을 원하시나요?"},
        ],
    })
    prev = _rich_parsed()
    result = run_primary_modification("pbr이 뭐야?", prev.model_dump())
    assert result is not None
    assert result["parsed"].model_dump() == prev.model_dump()  # 전략 무변경
    assert "PBR" in result["clarification_question"]
    assert result["interpreter"]["mode"] == "primary_modify_clarify"


def test_modify_primary_definition_question_answered_with_strategy_intact(monkeypatch):
    # 2026-07-17 사고 2차("pbr이 뭐야?"가 수정 경로로 오라우팅) — 인터프리터 LLM이
    # EXPLAIN_INDICATOR로 라벨하면 전략을 유지한 채 실제 설명(/query/general과 동일
    # 생성기)을 notices로 답한다(2026-07-19 교정 — "변경하지 않았어요" 안내만 주면
    # 질문이 답변되지 않음). 질문 판정은 LLM 라벨만 쓴다 — 과거의 결정적 cue
    # (is_definition_question, 원문 의도 분류)는 계약 위반이라 제거(2026-07-26).
    import api.intent_routes as intent_routes
    from strategy_conversation.primary import run_primary_modification

    _stub_modify_interpreter(monkeypatch, {
        "intent": "EXPLAIN_INDICATOR", "status": "READY", "confidence": 0.9,
    })
    monkeypatch.setattr(
        intent_routes, "generate_general_answer",
        lambda query, history=None: "PBR은 주가를 주당순자산으로 나눈 값으로, 낮을수록 장부가치 대비 저평가로 봅니다.",
    )
    prev = _rich_parsed()
    result = run_primary_modification("pbr이 뭐야?", prev.model_dump())
    assert result is not None
    assert result["parsed"].model_dump() == prev.model_dump()  # 전략 무변경
    assert any("주당순자산" in n for n in result["notices"])  # 실제 설명이 전달됨
    assert result["interpreter"]["mode"] == "primary_modify_explain"


def test_modify_primary_unsupported_label_gets_notice_not_llm_guess(monkeypatch):
    # 계약 전환(2026-07-26): 인터프리터가 질문을 unsupported_features로만 보고하면(라벨 드리프트)
    # 원문 cue로 질문 여부를 재해석하지 않는다 — LLM 라벨이 해석의 최종 권한이므로
    # 전략 유지+미반영 안내로 응답한다. 드리프트 자체는 프롬프트 규칙 10이 담당.
    import api.intent_routes as intent_routes
    from strategy_conversation.primary import run_primary_modification

    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "UNSUPPORTED", "confidence": 0.9,
        "unsupported_features": ["PBR 개념 설명 요청"],
    })
    def _must_not_call(query, history=None):
        raise AssertionError("EXPLAIN_INDICATOR 라벨 없이 설명 LLM이 호출됨")
    monkeypatch.setattr(intent_routes, "generate_general_answer", _must_not_call)
    prev = _rich_parsed()
    result = run_primary_modification("pbr이 뭐야?", prev.model_dump())
    assert result is not None
    assert result["parsed"].model_dump() == prev.model_dump()  # 전략 무변경
    assert any("넣지 못했어요" in n for n in result["notices"])
    assert result["interpreter"]["mode"] == "primary_modify_unsupported"


def test_modify_primary_unsupported_notice_does_not_quote_whole_utterance(monkeypatch):
    """인터프리터가 미지원 항목에 발화 전체를 담은 오라벨 — 그대로 인용하면 뜻이 통하지 않는다.

    "'어떻게 해야 할까?'은(는) 전략 조건으로 반영할 수 없어요"는 사용자에게 아무 뜻도
    주지 못한다. 조건 이름을 지목하지 않고 사실만 말한다(2026-07-31).
    """
    from strategy_conversation.primary import run_primary_modification

    _stub_modify_interpreter(monkeypatch, {
        "intent": "UNSUPPORTED_REQUEST", "status": "UNSUPPORTED", "confidence": 0.9,
        "unsupported_features": ["어떻게 해야 할까?"],
    })
    prev = _rich_parsed()
    result = run_primary_modification("어떻게 해야 할까?", prev.model_dump())
    assert result is not None
    assert result["parsed"].model_dump() == prev.model_dump()
    notice = " ".join(result["notices"])
    assert "어떻게 해야 할까" not in notice
    assert "해석하지 못했어요" in notice


def test_modify_primary_explain_indicator_falls_back_to_notice_without_llm(monkeypatch):
    # 프롬프트 1.2 계약(개념 질문=EXPLAIN_INDICATOR)에서 설명 LLM이 미가용이면
    # 침묵 대신 전략 유지+설명을 준비하지 못했다는 정직한 안내를 돌려준다.
    import api.intent_routes as intent_routes
    from strategy_conversation.primary import run_primary_modification

    _stub_modify_interpreter(monkeypatch, {
        "intent": "EXPLAIN_INDICATOR", "status": "READY", "confidence": 0.9,
    })
    monkeypatch.setattr(
        intent_routes, "generate_general_answer", lambda query, history=None: None,
    )
    prev = _rich_parsed()
    result = run_primary_modification("PBR이 뭐야?", prev.model_dump())
    assert result is not None
    assert result["parsed"].model_dump() == prev.model_dump()
    assert any("설명" in n for n in result["notices"])
    assert result["interpreter"]["mode"] == "primary_modify_explain"


def test_modify_primary_unsupported_condition_returns_notice(monkeypatch):
    # 정의형 질문이 아닌 진짜 미지원 개념 수정 요청(패치 없음+unsupported_features)은
    # 설명 LLM을 부르지 않고 전략 유지+미반영 안내를 돌려준다.
    import api.intent_routes as intent_routes
    from strategy_conversation.primary import run_primary_modification

    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "UNSUPPORTED", "confidence": 0.9,
        "unsupported_features": ["FCF"],
    })
    def _must_not_call(query, history=None):
        raise AssertionError("미지원 조건 요청에 설명 LLM이 호출됨")
    monkeypatch.setattr(intent_routes, "generate_general_answer", _must_not_call)
    prev = _rich_parsed()
    result = run_primary_modification("FCF 조건 추가해줘", prev.model_dump())
    assert result is not None
    assert result["parsed"].model_dump() == prev.model_dump()
    assert any("FCF" in n and "넣지 못했어요" in n for n in result["notices"])
    assert result["interpreter"]["mode"] == "primary_modify_unsupported"


def test_modify_primary_explicit_dates_from_patches(monkeypatch):
    # 수정 경로의 명시 날짜는 인터프리터 패치가 옮긴다(2026-07-26 계약 전환 — 이전에는
    # 결정적 추출이 최종 덮어썼다). 모델이 오늘 날짜를 몰라 '2025-12=미래'로 오판하던
    # 사고는 프롬프트 규칙 12 + build_user_prompt의 오늘 날짜 주입이 담당한다.
    from strategy_conversation.primary import run_primary_modification

    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.9,
        "patches": [
            {"op": "replace", "path": "/backtest/start_date", "value": "2020-01-01"},
            {"op": "replace", "path": "/backtest/end_date", "value": "2025-12-31"},
        ],
    })
    result = run_primary_modification(
        "백테스트를 2020년 1월부터 2025년 12월까지로 하고 진입 조건도 다듬어줘",
        _rich_parsed().model_dump(),
    )
    assert result is not None
    assert result["parsed"].backtest_start_date == "2020-01-01"
    assert result["parsed"].backtest_end_date == "2025-12-31"


def test_primary_parse_explicit_dates_from_llm(monkeypatch):
    """명시 날짜는 LLM이 backtest.start_date/end_date로 산출하고 컴파일러가 그대로 옮긴다.

    2026-07-26 계약 전환: 이전에는 원문 정규식 추출이 최종 진실이었다. 모델이 오늘 날짜를
    몰라 종료일을 미래로 오판하던 사고는 프롬프트 규칙 12 + 오늘 날짜 주입이 담당한다.
    """
    data = _full_intent_dict(
        backtest={"start_date": "2020-01-01", "end_date": "2025-12-31"},
    )
    result = _run_primary_with(
        monkeypatch, data, "PER 10 이하, 백테스트는 2020년 1월부터 2025년 12월까지"
    )
    assert result is not None
    assert result["parsed"].backtest_start_date == "2020-01-01"
    assert result["parsed"].backtest_end_date == "2025-12-31"


def test_user_prompt_includes_today_grounding():
    # 인터프리터 사용자 프롬프트에 오늘 날짜가 항상 주입된다(과거/미래 오판 방지).
    from datetime import date
    from strategy_conversation.interpreter.prompts import build_user_prompt

    today = date.today().isoformat()
    assert today in build_user_prompt("백테스트 2025년까지")
    assert today in build_user_prompt("백테스트 2025년까지", draft={"portfolio": {}})


def test_user_prompt_carries_pending_question_on_modify_turn():
    """[회귀 2026-07-31] 되묻기 답변("3억원")은 필드를 밝히지 않는다 — 어느 필드의 답인지는
    직전에 우리가 던진 질문이 정한다. 질문을 프롬프트에 싣지 않으면 귀속할 근거가 없어
    같은 질문을 다시 던지게 된다(초기자금 무한 되묻기)."""
    from strategy_conversation.interpreter.prompts import build_user_prompt

    question = "초기자금을 얼마로 변경할까요?"
    prompt = build_user_prompt("3억원", draft={"backtest": {}}, pending_question=question)
    assert question in prompt
    assert "답을 기다리는 질문" in prompt
    # 질문이 없는 턴은 문구가 붙지 않는다(기존 프롬프트 그대로).
    assert "답을 기다리는 질문" not in build_user_prompt("3억원", draft={"backtest": {}})
    # 초기 파스(초안 없음)는 되묻기 답변 턴이 아니다.
    assert "답을 기다리는 질문" not in build_user_prompt("3억원", pending_question=question)


def test_user_prompt_carries_coach_context_without_overriding_pending_question():
    from strategy_conversation.interpreter.prompts import build_user_prompt

    coach = "손절은 몇 퍼센트로 설정할까요?"
    prompt = build_user_prompt("10%", draft={"risk_management": {}},
                               previous_coach_text=coach)
    assert coach in prompt
    assert "코치 응답" in prompt
    assert "초안 값을 복사하지 말고" in prompt

    pending = "익절은 몇 퍼센트로 설정할까요?"
    prompt = build_user_prompt("10%", draft={"risk_management": {}},
                               pending_question=pending, previous_coach_text=coach)
    assert pending in prompt
    assert coach not in prompt


def test_free_input_fill_uses_an_empty_condition_slot_and_matches_all_signals():
    """The fill fixture must not claim a populated entry slot is missing."""
    import importlib.util
    from pathlib import Path

    qa_path = Path(__file__).resolve().parents[2] / "scripts" / "qa_free_input.py"
    spec = importlib.util.spec_from_file_location("qa_free_input_fixture", qa_path)
    qa = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(qa)
    qa.PREV = {
        "description": "20일 고점에서 매수하고 데드크로스에서 매도",
        "entry_signals": [{"indicator": "breakout", "lookback_period": 20}],
        "exit_signals": [{"indicator": "ma_crossover"}],
        "max_positions": 3,
    }

    entry_draft = qa._case_previous_parsed("fill", "entry")
    assert entry_draft["entry_signals"] == []
    assert "20일 고점" not in entry_draft["description"]
    assert entry_draft["exit_signals"] == qa.PREV["exit_signals"]
    assert qa.PREV["entry_signals"][0]["lookback_period"] == 20

    exit_draft = qa._case_previous_parsed("fill", "exit")
    assert exit_draft["exit_signals"] == []
    assert entry_draft["max_positions"] == qa.PREV["max_positions"]
    assert qa._case_previous_parsed("modify", "entry") == qa.PREV

    both = {"entry_signals": [
        {"indicator": "breakout", "lookback_period": 20},
        {"indicator": "breakout", "lookback_period": 60},
    ]}
    assert qa.sig_entry("breakout", lookback_period=60)(both)[0]

    sent = []
    qa.PREV_EXPLICIT = []
    qa.CASES = [("entry", "60일 신고가 뚫을때",
                 qa.sig_entry("breakout", lookback_period=60))]

    def fake_post(body):
        sent.append(body)
        parsed = dict(body["previous_parsed"])
        parsed["entry_signals"] = [{"indicator": "breakout", "lookback_period": 60}]
        return {"parsed": parsed}

    qa._post = fake_post
    assert qa.run("fill")[0][2] == "PASS"
    assert sent[0]["previous_parsed"]["entry_signals"] == []


def test_free_input_fill_questions_match_ui_slot_prompts():
    import importlib.util
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    qa_path = root / "scripts" / "qa_free_input.py"
    spec = importlib.util.spec_from_file_location("qa_free_input_questions", qa_path)
    qa = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(qa)
    slots = json.loads((root / "app" / "analytics" / "new" / "__fixtures__"
                        / "slot-prompts.json").read_text(encoding="utf-8"))["slots"]

    for slot, questions in qa.QUESTIONS.items():
        assert questions["fill"] == slots[slot]["question"], slot


def test_user_prompt_forbids_fabricated_value_for_valueless_answer():
    """[회귀 2026-08-10] 익절 질문이 걸린 상태에서 "리스크 관리"처럼 값 없는 발화가 오자
    9B가 초안의 손절 8을 복사해 take_profit=8 패치를 지어냈다. 값 없는 답은 패치 대신
    CLARIFY_STRATEGY로 질문을 유지하라는 계약이 프롬프트에 있어야 한다."""
    from strategy_conversation.interpreter.prompts import build_user_prompt

    question = "이제 익절 기준을 몇 %로 정할까요?"
    prompt = build_user_prompt("리스크 관리", draft={"risk_management": {}},
                               pending_question=question)
    assert "값을 지어내 패치하지 마세요" in prompt
    assert "초안의 다른 필드 값을 복사하지 말고" in prompt
    assert "CLARIFY_STRATEGY" in prompt
    # 질문이 걸려 있지 않은 수정 턴에는 이 규칙이 붙지 않는다(답변 귀속 규칙과 한 몸).
    assert "값을 지어내 패치하지 마세요" not in build_user_prompt(
        "리스크 관리", draft={"risk_management": {}})


def test_modify_primary_forwards_pending_question_to_interpreter(monkeypatch):
    """수정 레인이 질문을 인터프리터까지 전달하는지 — 배선이 끊기면 프롬프트만 고쳐도
    실제 호출에는 질문이 실리지 않는다."""
    from strategy_conversation import primary

    seen: dict = {}

    class _Interpreter:
        def interpret(self, user_input, draft=None, pending_question=None, on_stage=None, **kwargs):
            seen["pending_question"] = pending_question
            raise RuntimeError("stop")  # 해석 결과는 이 테스트의 관심사가 아니다

    monkeypatch.setattr(primary, "_get_interpreter", lambda _cls: _Interpreter())
    primary.run_primary_modification(
        "3억원", _rich_parsed().model_dump(),
        pending_question="초기자금을 얼마로 변경할까요?",
    )
    assert seen["pending_question"] == "초기자금을 얼마로 변경할까요?"


def test_modify_primary_forwards_coach_context_to_interpreter(monkeypatch):
    from strategy_conversation import primary

    seen = {}

    class _Interpreter:
        def interpret(self, user_input, draft=None, **kwargs):
            seen.update(kwargs)
            raise RuntimeError("stop")

    monkeypatch.setattr(primary, "_get_interpreter", lambda _cls: _Interpreter())
    primary.run_primary_modification(
        "10%", _rich_parsed().model_dump(),
        previous_coach_text="손절은 몇 퍼센트로 설정할까요?",
    )
    assert seen["previous_coach_text"] == "손절은 몇 퍼센트로 설정할까요?"


def test_modify_primary_clarify_without_questions_falls_back(monkeypatch):
    # CLARIFY인데 질문이 없으면 전달할 내용이 없으므로 기존대로 폴백한다.
    from strategy_conversation.primary import run_primary_modification

    _stub_modify_interpreter(monkeypatch, {
        "intent": "CLARIFY_STRATEGY", "status": "NEEDS_CLARIFICATION", "confidence": 0.9,
    })
    assert run_primary_modification("음 그게", _rich_parsed().model_dump()) is None


def test_modify_primary_invalid_patch_falls_back(monkeypatch):
    # 출처 인용은 실재하지만(게이트 통과) 경로가 스키마 밖인 패치 → PatchError → 폴백.
    # 값은 문자열이어야 한다 — 숫자 스칼라 값은 숫자 근거 규칙(2026-08-10)이 게이트에서
    # 먼저 거부해 이 테스트의 관심사(PatchError 폴백)에 도달하지 못한다.
    from strategy_conversation.primary import run_primary_modification

    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.95,
        "patches": [{"op": "replace", "path": "/없는경로/x", "value": "x",
                     "source_text": "수정해줘"}],
    })
    assert run_primary_modification("수정해줘", _rich_parsed().model_dump()) is None


def test_modify_primary_groundless_patch_keeps_strategy_with_notice(monkeypatch):
    # 인용도 수치도 없는 패치("수정해줘"에 임의 값 패치)는 환각으로 전량 거부 —
    # 레거시 원문 파서로 폴백하지 않고 전략 유지+미해석 안내로 응답한다(계약 전환).
    from strategy_conversation.primary import run_primary_modification

    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.95,
        "patches": [{"op": "replace", "path": "/risk_management/stop_loss", "value": 5}],
    })
    prev = _rich_parsed()
    result = run_primary_modification("수정해줘", prev.model_dump())
    assert result is not None
    assert result["parsed"].model_dump() == prev.model_dump()  # 전략 무변경
    assert any("해석하지 못해" in n for n in result["notices"])
    assert result["interpreter"]["mode"] == "primary_modify_rejected_patches"


def test_operator_token_drift_repaired():
    # 실측(2026-07-16, greedy 결정적): '"operator":">="' → '"operator">="' 붕괴
    broken = ('{"entry_conditions":[{"factor":"fundamental.roe_or_gpa","operator">="value":15},'
              '{"factor":"fundamental.per","operator"><=","value":10}]}')
    fixed = json.loads(extract_json_object(broken))
    assert fixed["entry_conditions"][0]["operator"] == ">="
    assert fixed["entry_conditions"][0]["value"] == 15
    assert fixed["entry_conditions"][1]["operator"] == "<="
    # 올바른 JSON에는 no-op(멱등)
    good = '{"operator":">=","value":15}'
    assert json.loads(extract_json_object(good)) == {"operator": ">=", "value": 15}
    # operator가 객체의 마지막 키여도 no-op이다(2026-09-18: 닫는 따옴표를 다음 키로 오인해
    # '"operator":">","}'로 깨뜨리던 결함 — 거래대금 비교 대상 대조 출력에서 드러남).
    last = '{"items":[{"compares":"own_average","operator":">"}]}'
    assert json.loads(extract_json_object(last)) == {
        "items": [{"compares": "own_average", "operator": ">"}]}


def test_missing_closing_brace_in_nested_patch_value_repaired():
    """[회귀 2026-07-31] 패치 값이 3단 중첩(패치 → 조건 객체 → parameters)이면 9B가 조건
    객체의 닫는 중괄호를 빠뜨린다(`}` 하나가 `]` 앞에서 누락). 1회 복구 요청에도 같은
    출력이 나와(2/2 재현) '데드크로스 나오면 팔아' 같은 청산 조건 답변이 전부 해석 실패로
    끝났다. 닫는 괄호 삽입만으로 설명되는 붕괴이므로 형식 정규화로 복구한다."""
    broken = (
        '{"intent":"MODIFY_STRATEGY","strategy":null,"patches":[{"op":"add",'
        '"path":"/exit_conditions/-","value":{"factor":"technical.ma_crossover",'
        '"operator":"crosses_below","parameters":{"short_period":1,"long_period":20},'
        '"source_text":"데드크로스 나오면 팔아"}],'
        '"unsupported_features":[],"clarification_questions":[]}'
    )
    fixed = json.loads(extract_json_object(broken))
    patch = fixed["patches"][0]
    assert patch["path"] == "/exit_conditions/-"
    assert patch["value"]["parameters"] == {"short_period": 1, "long_period": 20}
    assert fixed["unsupported_features"] == []


def test_missing_outer_brace_after_complete_patch_arrays_repaired():
    """A 9B reply ending after a complete question array keeps its PER patch."""
    broken = (
        '{"intent":"MODIFY_STRATEGY","strategy":null,"patches":['
        '{"op":"add","path":"/entry_conditions/-","value":'
        '{"factor":"fundamental.per","operator":"<=","value":10,'
        '"unit":"ratio","source_text":"per 10 이하인 저평가 종목"}}],'
        '"unsupported_features":[],"clarification_questions":[]'
    )
    fixed = json.loads(extract_json_object(broken))
    assert fixed["patches"][0]["value"]["value"] == 10
    assert fixed["clarification_questions"] == []


def test_bracket_repair_is_idempotent_and_does_not_overreach():
    """올바른 출력에는 손대지 않고, 삽입만으로 설명되지 않는 붕괴는 기존 실패 경로로 보낸다.

    절단(닫는 괄호가 아예 없음)은 max_tokens 문제라 조용히 완성하면 안 된다 —
    잘린 조건이 '사용자가 말하지 않은 전략'으로 둔갑한다."""
    good = '{"a":1,"b":[{"c":{"d":2}}]}'
    assert extract_json_object(good) == good
    with pytest.raises(ValueError):
        extract_json_object('{"a": [1,2')          # 절단
    with pytest.raises(ValueError):
        extract_json_object('"a": 1}')             # 여는 괄호 없음


# 2026-08-10 사고의 실제 첫 출력(끝 `}` 절단) — 익절 질문에 값 없는 답("리스크 관리")이
# 오자 9B가 초안의 손절 8을 복사한 take_profit 패치에 자기 의심 질문을 병행했다.
_TRUNCATED_SELF_DOUBT_OUTPUT = (
    '{"intent": "MODIFY_STRATEGY", "strategy": null, "patches": [{"op": "replace", '
    '"path": "/risk_management/take_profit", "value": 8.0, "source_text": "리스크 관리"}], '
    '"unsupported_features": [], "clarification_questions": [{"field": '
    '"risk_management.take_profit", "question": "리스크 관리가 익절 기준을 의미하는 '
    '것인가요?", "recommended_value": 8.0}]'
)


def test_salvage_clarification_questions_from_truncated_output():
    """깨진 원출력이라도 완결된 clarification_questions 배열은 형식 추출로 건진다."""
    from strategy_conversation.interpreter.output_repair import (
        salvage_clarification_questions,
    )

    salvaged = salvage_clarification_questions(_TRUNCATED_SELF_DOUBT_OUTPUT)
    assert len(salvaged) == 1
    assert salvaged[0]["field"] == "risk_management.take_profit"
    # 배열 자체가 잘렸거나 키가 없으면 빈 리스트(복원 포기 — 지어내지 않는다).
    assert salvage_clarification_questions('{"clarification_questions": [{"f') == []
    assert salvage_clarification_questions('{"patches": []}') == []


def test_repair_prompt_instructs_content_preservation():
    """수리 재요청은 형식만 고치고 내용(패치·질문)을 지우면 안 된다는 계약이 프롬프트에
    있어야 한다(2026-08-10: 수리본이 자기 의심 질문을 지워 환각 패치가 확정된 사고)."""
    from strategy_conversation.interpreter.output_repair import build_repair_prompt

    prompt = build_repair_prompt("리스크 관리", _TRUNCATED_SELF_DOUBT_OUTPUT, "err")
    assert "clarification_questions" in prompt
    assert "삭제하거나 바꾸지 마세요" in prompt


def test_complete_question_array_survives_outer_brace_repair():
    """[회귀 2026-08-10] 완결된 질문 배열은 바깥 중괄호 수리 후에도 보존된다."""
    from strategy_conversation.interpreter.llm_strategy_interpreter import (
        StrategyInterpreter,
    )

    outputs = [_TRUNCATED_SELF_DOUBT_OUTPUT]

    def fake_chat(system_prompt, user_message):
        return outputs.pop(0)

    interpreter = StrategyInterpreter(chat_fn=fake_chat, model="stub-model")
    result = interpreter.interpret(
        "리스크 관리", draft={"risk_management": {"stop_loss": 8.0}},
        pending_question="이제 익절 기준을 몇 %로 정할까요?",
    )
    assert result.repair_attempts == 0
    assert len(result.intent.patches) == 1
    questions = result.intent.clarification_questions
    assert len(questions) == 1
    assert questions[0].field == "risk_management.take_profit"


def test_repair_turn_restores_dropped_clarification_questions():
    """An unpaired trailing closer still uses regeneration and restores its question."""
    from strategy_conversation.interpreter.llm_strategy_interpreter import (
        StrategyInterpreter,
    )

    repaired_without_questions = (
        '{"intent": "MODIFY_STRATEGY", "strategy": null, "patches": [{"op": "replace", '
        '"path": "/risk_management/take_profit", "value": 8.0, "source_text": "리스크 관리"}], '
        '"unsupported_features": [], "clarification_questions": []}'
    )
    outputs = [_TRUNCATED_SELF_DOUBT_OUTPUT + "]", repaired_without_questions]

    def fake_chat(system_prompt, user_message):
        return outputs.pop(0)

    interpreter = StrategyInterpreter(chat_fn=fake_chat, model="stub-model")
    result = interpreter.interpret(
        "리스크 관리", draft={"risk_management": {"stop_loss": 8.0}},
        pending_question="이제 익절 기준을 몇 %로 정할까요?",
    )
    assert result.repair_attempts == 1
    assert len(result.intent.patches) == 1
    questions = result.intent.clarification_questions
    assert len(questions) == 1
    assert questions[0].field == "risk_management.take_profit"


def test_repair_turn_restores_dropped_unsupported_features():
    """[회귀 2026-09-20] 1차 출력이 시장 국면 필터를 배열로 내 스키마 검증에 걸렸고, 수리본이
    unsupported_features를 []로 비웠다 — "최근 3년 연속 배당을 지급한 기업만 선별하고"가
    안내 없이 사라졌다. 수리 성공 후 원출력의 미지원 목록을 결정적으로 되살려야 한다."""
    import json as _json

    phrase = "최근 3년 연속 배당을 지급한 기업만 선별하고"
    broken = _full_intent_dict(market_filter=[{"index": "KOSPI", "ma_period": 200}])
    broken["unsupported_features"] = [phrase]
    repaired = _full_intent_dict(market_filter={"index": "KOSPI", "ma_period": 200})
    repaired["unsupported_features"] = []
    outputs = [_json.dumps(broken, ensure_ascii=False), _json.dumps(repaired, ensure_ascii=False)]

    def fake_chat(system_prompt, user_message):
        return outputs.pop(0)

    result = StrategyInterpreter(chat_fn=fake_chat, model="stub-model").interpret(
        f"코스피 200일선 위에서 {phrase} PER 10 이하"
    )
    assert result.repair_attempts == 1
    assert result.intent.unsupported_features == [phrase]


# ─── JSON Patch / Draft ──────────────────────────────────────────────────────

def _spec() -> StrategySpec:
    return StrategyIntent.model_validate(_full_intent_dict()).strategy


def test_patch_replace_and_remove():
    spec = _spec()
    patched = apply_patches(spec, [
        PatchOp(op="replace", path="/portfolio/rebalance_frequency", value="quarterly"),
        PatchOp(op="remove", path="/risk_management/stop_loss"),
    ])
    assert patched.portfolio.rebalance_frequency == "quarterly"
    assert patched.risk_management.stop_loss is None
    # 원본 불변
    assert spec.portfolio.rebalance_frequency == "monthly"


def test_patch_array_operations():
    spec = _spec()
    patched = apply_patches(spec, [
        PatchOp(op="add", path="/entry_conditions/-",
                value={"factor": "fundamental.roe_or_gpa", "operator": ">=", "value": 15}),
    ])
    assert len(patched.entry_conditions) == 2
    patched2 = apply_patches(patched, [PatchOp(op="remove", path="/entry_conditions/0")])
    assert len(patched2.entry_conditions) == 1
    assert patched2.entry_conditions[0].factor == "fundamental.roe_or_gpa"


def test_patch_replace_on_append_position_accepted():
    # 실측 드리프트(2026-07-17): 추가 의도를 {"op":"replace","path":".../-"}로 출력 —
    # "-"는 배열 끝이라 의미가 유일하므로 append로 수용
    spec = _spec()
    patched = apply_patches(spec, [
        PatchOp(op="replace", path="/entry_conditions/-",
                value={"factor": "fundamental.pbr", "operator": "<=", "value": 1}),
    ])
    assert patched.entry_conditions[-1].factor == "fundamental.pbr"


def test_patch_factor_replacement_drops_stale_parameters():
    # 2026-07-31: factor만 필드 단위로 바꾸면 이전 지표의 파라미터가 그대로 남아
    # "'PER'에 알 수 없는 파라미터 short_period"로 검증이 실패했다. 이전 factor의
    # 파라미터는 새 factor에서 의미가 없으므로 registry 기준으로 떨어낸다.
    spec = StrategySpec.model_validate({
        "entry_conditions": [
            {"factor": "technical.ma_crossover", "operator": "crosses_above",
             "parameters": {"short_period": 20, "long_period": 60}},
        ],
        "exit_conditions": [
            {"factor": "technical.rsi", "operator": ">=", "value": 70,
             "parameters": {"period": 14}},
        ],
    })
    patched = apply_patches(spec, [
        PatchOp(op="replace", path="/entry_conditions/0/factor", value="fundamental.per"),
        PatchOp(op="replace", path="/entry_conditions/0/operator", value="<="),
        PatchOp(op="replace", path="/entry_conditions/0/value", value=50),
    ])
    assert patched.entry_conditions[0].parameters == {}
    # factor를 건드리지 않은 조건의 파라미터는 그대로 보존
    assert patched.exit_conditions[0].parameters == {"period": 14.0}


def test_patch_value_change_keeps_parameters():
    # factor가 그대로면 파라미터를 떨어내지 않는다(정리 조건은 factor 교체뿐)
    spec = StrategySpec.model_validate({
        "entry_conditions": [
            {"factor": "technical.rsi", "operator": "<=", "value": 30,
             "parameters": {"period": 14}},
        ],
    })
    patched = apply_patches(spec, [
        PatchOp(op="replace", path="/entry_conditions/0/value", value=25),
    ])
    assert patched.entry_conditions[0].parameters == {"period": 14.0}


def test_patch_invalid_path_rejected():
    with pytest.raises(PatchError):
        apply_patches(_spec(), [PatchOp(op="replace", path="/없는필드/x", value=1)])


def test_patch_schema_violation_rejected():
    # NASDAQ은 2026-08-25 US 레인 승격으로 유효한 시장이 됐다 — 여전히 스키마 밖인
    # 값으로 위반 거부 계약을 검증한다.
    with pytest.raises(PatchError):
        apply_patches(_spec(), [
            PatchOp(op="replace", path="/universe/markets", value=["NIKKEI225"]),
        ])


def test_draft_store_revision_and_patch():
    store = DraftStore()
    state = store.get_or_create("conv-1")
    state.replace_draft(_spec(), "PER 10 이하")
    assert state.revision == 1
    state.apply_patches(
        [PatchOp(op="replace", path="/portfolio/selection_count", value=5)], "5종목으로"
    )
    assert state.revision == 2
    assert state.current_strategy_draft.portfolio.selection_count == 5


# ─── 출력 복구 루프 (스텁 LLM) ───────────────────────────────────────────────

def test_interpreter_parses_valid_json():
    good = json.dumps(_full_intent_dict(), ensure_ascii=False)
    interp = StrategyInterpreter(chat_fn=lambda s, u: good, model="stub")
    # 입력은 스텁 출력이 채운 칸(KOSPI·PER·20종목·월간·손절 8%)을 모두 말한다 — "PER 10 이하"만
    # 주면 조건 인용이 입력 전체이면서 다른 칸도 채운 출력이 돼 형식 위반(재생성) 대상이다.
    result = interp.interpret("KOSPI에서 PER 10 이하 20종목을 매월 리밸런싱하고 손절 8%")
    assert result.intent.intent == "CREATE_STRATEGY"
    assert result.repair_attempts == 0


def test_interpreter_repairs_once_on_bad_output():
    good = json.dumps(_full_intent_dict(), ensure_ascii=False)
    calls = []

    def chat(system, user):
        calls.append(user)
        return "이건 JSON이 아닙니다" if len(calls) == 1 else good

    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret("PER 10 이하")
    assert result.repair_attempts == 1
    assert "잘못된 출력" in calls[1]  # 복구 요청에 실패 출력이 포함된다


def test_interpreter_fails_after_repair_budget():
    interp = StrategyInterpreter(chat_fn=lambda s, u: "no json here", model="stub")
    with pytest.raises(InterpreterError):
        interp.interpret("PER 10 이하")


# ─── 진행 단계 스트리밍 (섹션 키 감지) ───────────────────────────────────────

def _shape_ordered_raw() -> str:
    """운영 _OUTPUT_SHAPE와 같은 섹션 순서(universe→entry→exit→risk→portfolio→backtest)."""
    strategy = {
        "universe": {"markets": ["KOSPI"], "sectors": []},
        "entry_conditions": [
            {"factor": "fundamental.per", "operator": "<=", "value": 10,
             "source_text": "PER 10 이하"}
        ],
        "exit_conditions": [{"factor": "technical.rsi", "operator": ">=", "value": 70}],
        "risk_management": {"stop_loss": 8},
        "portfolio": {"selection_count": 20, "rebalance_frequency": "monthly"},
        "backtest": {},
    }
    return json.dumps({"intent": "CREATE_STRATEGY", "status": "READY",
                       "confidence": 0.9, "strategy": strategy}, ensure_ascii=False)


def test_streaming_stages_follow_generated_sections():
    """스트리밍 chat이 누적 출력을 주면 생성 중인 섹션 순서대로 단계가 한 번씩 알려진다."""
    raw = _shape_ordered_raw()

    def chat(system, user, *, max_tokens=None, on_chunk=None):
        if on_chunk is not None:
            for end in range(7, len(raw) + 7, 7):  # 마커가 조각 경계에 걸려도 누적이라 무관
                on_chunk(raw[:end])
        return raw

    stages: list[str] = []
    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret(
        "PER 10 이하", on_stage=stages.append)
    assert result.intent.intent == "CREATE_STRATEGY"
    # portfolio·backtest는 둘 다 'settings'로 묶이고 연속 중복은 한 번만 나간다.
    assert stages == ["universe", "entry", "exit", "risk", "settings"]


def test_on_stage_with_legacy_chat_fn_is_silently_disabled():
    """(system, user) 2-인자 스텁 chat은 on_chunk를 못 받는다 — TypeError 없이 해석은
    그대로 성공하고 단계만 알리지 않는다(테스트·QA 하니스 주입 계약 보존)."""
    raw = json.dumps(_full_intent_dict(), ensure_ascii=False)
    stages: list[str] = []
    result = StrategyInterpreter(chat_fn=lambda s, u: raw, model="stub").interpret(
        "PER 10 이하", on_stage=stages.append)
    assert result.intent.strategy is not None
    assert stages == []


def test_streaming_stages_not_emitted_in_modify_mode():
    """수정 턴 출력은 patches라 섹션 순서가 없다 — on_stage를 줘도 세부 단계는 안 나간다."""
    raw = json.dumps({"intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.9,
                      "strategy": None,
                      "patches": [{"op": "replace", "path": "/risk_management/stop_loss",
                                   "value": 5, "source_text": "손절 5%로"}]},
                     ensure_ascii=False)
    seen_chunks: list[str] = []

    def chat(system, user, *, max_tokens=None, on_chunk=None):
        if on_chunk is not None:
            seen_chunks.append(raw)
            on_chunk(raw)
        return raw

    stages: list[str] = []
    draft = _full_intent_dict()["strategy"]
    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret(
        "손절 5%로", draft=draft, on_stage=stages.append)
    assert result.intent.patches
    assert seen_chunks == []  # 수정 모드는 스트리밍 자체를 켜지 않는다
    assert stages == []


def test_extract_json_object_from_codefence():
    raw = "```json\n{\"a\": {\"b\": 1}}\n```"
    assert json.loads(extract_json_object(raw)) == {"a": {"b": 1}}


def test_llm_roundtrip_logged_to_console(capsys):
    # LLM 원본 응답을 dev 콘솔에서 눈으로 확인할 수 있어야 한다(사용자 요청 2026-07-17)
    good = json.dumps(_full_intent_dict(), ensure_ascii=False)
    StrategyInterpreter(chat_fn=lambda s, u: good, model="stub").interpret("PER 10 이하")
    out = capsys.readouterr().out
    assert "[LLM-INTERPRETER] ▶ 요청" in out and "PER 10 이하" in out
    assert "[LLM-INTERPRETER] ◀ 원본 응답" in out and '"CREATE_STRATEGY"' in out
    assert "[LLM-INTERPRETER] ✓ 해석" in out


def test_llm_response_logged_as_key_value_columns(capsys):
    # raw JSON 한 줄은 읽을 수 없다(사용자 요청 2026-07-29) — 응답을 key = value 컬럼으로 펼쳐 찍는다
    good = json.dumps(_full_intent_dict(), ensure_ascii=False)
    StrategyInterpreter(chat_fn=lambda s, u: good, model="stub").interpret("PER 10 이하")
    out = capsys.readouterr().out
    assert "\n  intent" in out and '= "CREATE_STRATEGY"' in out
    # 중첩 필드는 점 경로로, 목록 원소는 [i] 인덱스로 펼친다
    assert "strategy.universe.markets" in out
    assert "strategy.entry_conditions[0].factor" in out
    # 원본 한 줄 JSON 덤프는 더 이상 찍지 않는다
    assert f"◀ 원본 응답 {good}" not in out


def test_llm_repair_round_logged(capsys):
    good = json.dumps(_full_intent_dict(), ensure_ascii=False)
    calls = []

    def chat(system, user):
        calls.append(user)
        return "깨진 출력" if len(calls) == 1 else good

    StrategyInterpreter(chat_fn=chat, model="stub").interpret("PER 10 이하")
    out = capsys.readouterr().out
    assert "⟳ 복구 요청(1회차)" in out
    assert "◀ 복구 응답(1회차)" in out


# ─── Shadow 러너 ─────────────────────────────────────────────────────────────

def test_shadow_records_diff_and_writes_log(tmp_path, monkeypatch):
    from strategy_conversation import shadow
    from strategy_conversation.interpreter.llm_strategy_interpreter import InterpreterResult

    log_path = tmp_path / "shadow.jsonl"
    monkeypatch.setenv("STRATEGY_INTERPRETER_SHADOW_LOG", str(log_path))

    intent = StrategyIntent.model_validate(_full_intent_dict())

    class _StubInterpreter:
        def interpret(self, user_input, draft=None, on_stage=None, **kwargs):
            return InterpreterResult(
                intent=intent, raw_output="{}", repair_attempts=0,
                latency_ms=1.0, model_name="stub",
            )

    monkeypatch.setattr(shadow, "_get_interpreter", lambda: _StubInterpreter())

    legacy = {"universe": ["KOSPI200"], "max_positions": 10}
    record = shadow._run_shadow_sync("PER 10 이하", legacy, "req-test")
    assert record["validation_status"] == "READY"
    assert record["compiler_output"]["max_positions"] == 20
    assert record["field_diff"]["universe"] == {"legacy": ["KOSPI200"], "interpreter": ["KOSPI"]}
    assert log_path.exists()
    logged = json.loads(log_path.read_text().strip())
    assert logged["request_id"] == "req-test"


def test_shadow_disabled_by_default(monkeypatch):
    from strategy_conversation import shadow

    monkeypatch.delenv("STRATEGY_INTERPRETER_MODE", raising=False)
    assert not shadow.shadow_enabled()


# ─── 평가 지표 ───────────────────────────────────────────────────────────────

def test_metrics_false_assumption_and_missing_detection():
    from strategy_conversation.evaluation.metrics import aggregate, evaluate_case

    case = {
        "id": "c1", "category": "missing_value",
        "input": "영업이익률이 높은 기업",
        "expect": {"intent": "CREATE_STRATEGY",
                   "missing_value_factors": ["fundamental.operating_margin"]},
    }
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "fundamental.operating_margin", "operator": ">=",
                           "value": None}],
    ))
    _, report = run_validation(intent)
    outcome = {
        "intent_dump": intent.model_dump(),
        "report_dump": report.model_dump(),
        "latency_ms": 100, "repair_attempts": 0,
    }
    result = evaluate_case(case, outcome)
    assert result["checks"]["no_false_assumption"]
    assert result["checks"]["missing_detected"]
    summary = aggregate([result], [outcome])
    assert summary["false_assumption_rate"] == 0.0
    assert summary["missing_field_detection_recall"] == 1.0


# ─── ETF 유니버스 (2026-07-19) ────────────────────────────────────────────────


def test_etf_universe_markets_exclusive():
    """ETF는 주식 시장과 혼합하지 않는 독립 유니버스다 — LLM이 섞어 내도 단독 정규화."""
    intent = StrategyIntent.model_validate(_full_intent_dict(
        universe={"markets": ["KOSPI", "ETF"], "sectors": []},
        entry_conditions=[{"factor": "technical.rsi", "operator": "<=", "value": 30,
                           "source_text": "RSI 30 이하"}],
    ))
    assert intent.strategy.universe.markets == ["ETF"]


def test_etf_universe_rejects_fundamental_factor_with_alternative():
    """ETF × 기업 재무지표: 조용히 제거하지 않고 오류 + 기술 지표 대안 제안."""
    intent = StrategyIntent.model_validate(_full_intent_dict(
        universe={"markets": ["ETF"], "sectors": []},
    ))  # 기본 entry: fundamental.per
    _, report = run_validation(intent)
    assert any("재무지표" in e and "ETF" in e for e in report.errors)
    assert any("기술 지표" in f or "이동평균" in f for f in report.suggested_fixes)
    assert not report.is_valid


def test_etf_universe_accepts_technical_and_clears_sectors():
    """ETF + 기술 지표는 통과하고, 종목 섹터 분류는 비운다(테마는 etf_theme 담당)."""
    intent = StrategyIntent.model_validate(_full_intent_dict(
        universe={"markets": ["ETF"], "sectors": ["반도체"]},
        entry_conditions=[{"factor": "technical.rsi", "operator": "<=", "value": 30,
                           "source_text": "RSI 30 이하"}],
    ))
    validated, report = run_validation(intent)
    assert validated.strategy.universe.markets == ["ETF"]
    assert validated.strategy.universe.sectors == []
    # 드리프트로 sectors에 들어온 테마는 조용히 버리지 않고 etf_theme로 승격한다
    assert validated.strategy.universe.etf_theme == "반도체"
    assert not any("재무지표" in e for e in report.errors)


def test_applied_etf_theme_clears_contradicting_unsupported_notice(monkeypatch):
    """etf_theme으로 반영된 테마를 '미지원'으로 함께 안내하면 전략과 모순이다.

    실측 사고(2026-07-27): 모델이 '배당'을 etf_theme와 unsupported_features 양쪽에 넣어
    반영된 전략에 "'배당 조건'은 아직 지원되지 않아요" 안내가 붙었다.
    """
    data = _full_intent_dict(
        universe={"markets": ["ETF"], "sectors": [], "symbols": [], "etf_theme": "배당"},
        entry_conditions=[{"factor": "technical.ma_crossover", "operator": "crosses_above",
                           "value": None,
                           "parameters": {"short_period": 1, "long_period": 20}}],
    )
    data["unsupported_features"] = ["배당 조건"]
    result = _run_primary_with(monkeypatch, data, "배당 ETF 중 20일선 위에 있는 상품만")
    assert result is not None
    assert result["parsed"].etf_theme == "배당"
    # 반영된 테마를 "미지원"이라고 말하는 안내는 없어야 한다(전략과 모순). 반영 상태를 알리는
    # 안내는 허용한다(2026-10-14 최종 안내 조립).
    assert not any("배당" in n and "지원" in n and "반영됨" not in n for n in result["notices"]), result["notices"]


def test_output_shape_declares_etf_theme():
    """출력 형태에 etf_theme 키가 있어야 한다.

    실측 사고(2026-07-27): 형태 예시의 universe에 etf_theme이 없어 9B가 그 형태를 그대로
    베끼며 테마를 통째로 빠뜨렸다 — "반도체 ETF만 대상으로"가 전체 ETF(1,384종목) 전략이
    됐다. 규칙 문장(6-1)만으로는 형태 예시를 이기지 못한다.
    """
    from strategy_conversation.interpreter.prompts import build_system_prompt

    prompt = build_system_prompt()
    assert '"etf_theme"' in prompt


def test_output_shape_declares_crossover_parameters():
    """출력 형태에 parameters를 채운 크로스오버 조건이 있어야 한다.

    실측 사고(2026-07-30): 형태의 조건 예시가 재무 조건 하나뿐이라 parameters 키가
    아예 없었고, 9B가 규칙 5-3의 상세한 매핑(short_period=1/long_period=N)을 무시한 채
    1차 출력에서 parameters=null을 냈다. 그 결과 "20일선을 깨고 내려오면 매도"·"20일선이
    60일선을 골든크로스"에서 **사용자가 말한 기간이 사라지고** 시스템이 "단기 기간을
    몇으로 할까요?"라고 되물었다. etf_theme(2026-07-27)과 같은 실패 방식 —
    형태에 없는 키는 규칙 문장으로 이길 수 없다.
    """
    from strategy_conversation.interpreter.prompts import build_system_prompt

    prompt = build_system_prompt()
    assert '"parameters"' in prompt
    assert '"short_period"' in prompt and '"long_period"' in prompt


# 형태(_OUTPUT_SHAPE)에 구체적 객체로 등장하지만 **일부러 보여주지 않는** 필드와 그 이유.
# 여기에 없는 신규 필드는 형태에도 반드시 실어야 한다(아래 테스트가 강제).
_SHAPE_OMISSIONS: dict[str, dict[str, str]] = {
    "universe": {
        # 수정 전용 필드 — 새 전략 서술의 테마는 sectors로 들어가고(규칙 6-0-2), 이
        # 필드는 **기존 전략의 테마를 바꿀 때만** 쓴다. 그 턴에는 '현재 전략 초안'에
        # theme 키가 실려 들어가므로 형태에 없어도 모델이 경로를 안다(규칙 10-2).
        # 형태에 실으면 반대 사고가 난다: 생성 턴에 테마가 sectors 대신 여기로 가서
        # 해석 체인(지식그래프·검색)을 타지 못하고 표기만 남는다.
        "theme": "수정 전용(초안 에코로 전달) — 생성 턴에 채우면 sectors 해석 체인을 우회",
        # theme의 출처 축 표기(theme_catalog | company_related)를 검증기·체인이 채운다.
        # 모델이 낼 값이 아니고, 형태에 실으면 theme과 함께 생성 턴에 채워져 해석 체인을
        # 우회하는 같은 사고를 만든다.
        "theme_source": "시스템이 채우는 출처 축 — LLM 입력이 아니고 theme과 같은 우회 위험",
    },
    "risk_management": {
        # 엔진 미지원(동일비중만) — capability_validator가 오류로 잡는다. 형태에 실으면
        # 모델이 채우도록 유도해 매번 '지원되지 않습니다' 오류를 만든다.
        "max_position_weight": "엔진 미지원 — 노출하면 오류 출력을 유도",
    },
    "entry_conditions[]": {
        # LLM 입력이 아니라 _mark_missing_value가 계산하는 파생 필드.
        "value_source": "모델 validator가 계산 — LLM이 낼 값이 아님",
        # 규칙 2·예시 1이 가르치고, 없어도 정보가 사라지지 않는다 — 값 공백은 value=null이
        # 전달하고 추천값은 Registry(completeness_validator)가 독립적으로 공급한다.
        "recommended_value": "Registry가 독립 공급 — 누락돼도 정보 손실 없음",
        "requires_confirmation": "Registry가 독립 공급 — 누락돼도 정보 손실 없음",
        # 조건부 납입액(엔진 v16.21) — 전용 보조 판정(contribution_amount_check)이 채운다.
        # 형태에 싣는 안은 측정으로 기각(2026-09-21, 120B): 두 예시 조건 모두에 키+규칙 4줄이면
        # 적립 문장은 4/4 해석되지만 되묻기 하니스 fill이 회귀했고('2020년 1월부터 2024년
        # 12월까지'→end_date "2024-12-12-31", 프롬프트만 되돌린 A/B로 확인), 규칙을 줄이면
        # 해석이 1/4로 떨어졌다. 적립+매수 조건이 함께 나온 턴에만 필요한 칸이다.
        "buy_amount": "전용 보조 판정이 채움 — 형태에 실으면 되묻기 하니스 회귀(A/B 실측)",
        "buy_amount_mode": "전용 보조 판정이 채움 — buy_amount와 같은 이유",
    },
    "backtest": {
        # 현금 풀(엔진 v16.22) — 전용 보조 판정(cash_pool_check)과 칩이 채운다. 형태에 싣지 않는
        # 이유는 buy_amount와 같다(프롬프트 분량 회귀). 수정 턴 초안에서도 가린다 — 초안에 실리자
        # 되묻기 답의 귀속이 흔들렸다(primary._draft_for_interpreter).
        "cash_pool": "전용 보조 판정·칩이 채움 — 형태·초안 모두에서 가린다",
    },
    "clarification_questions[]": {
        "recommendation_reason": "선택적 서술 — 소비처가 존재할 때만 사용",
    },
}


def test_output_shape_objects_expose_all_live_fields():
    """형태에 **구체적 객체로** 등장하는 모델은 살아 있는 필드를 빠짐없이 보여줘야 한다.

    9B는 형태에 보인 객체의 키 집합을 '완전한 것'으로 취급한다 — 그 객체에 키가
    빠져 있으면 규칙 문장이 아무리 상세해도 채우지 않는다(2026-07-30 `parameters`
    사고, 2026-07-27 `etf_theme` 사고, 그리고 되묻기 `field` 사고까지 셋 다 같은 방식).
    반대로 `ranking: []`처럼 빈 배열로만 등장하는 곳은 잘못된 키 집합을 각인시키지
    않으므로 규칙·예시만으로도 동작한다 — 그래서 검사 대상은 '구체적 객체'뿐이다.

    이 테스트는 스키마에 필드를 추가하고 형태 갱신을 잊는 회귀를 잡는다. 일부러
    노출하지 않는 필드는 _SHAPE_OMISSIONS에 **이유와 함께** 등록해야 한다 —
    형태에서 빼는 것이 의식적 결정이 되도록 강제하는 것이 목적이다.
    """
    from strategy_conversation.interpreter import models as m
    from strategy_conversation.interpreter.prompts import _OUTPUT_SHAPE

    strategy = _OUTPUT_SHAPE["strategy"]

    def shown_keys(node) -> set:
        """형태 노드가 보여주는 키 집합(리스트면 모든 항목의 합집합)."""
        if isinstance(node, list):
            return set().union(*[set(i.keys()) for i in node if isinstance(i, dict)]) \
                if any(isinstance(i, dict) for i in node) else set()
        return set(node.keys()) if isinstance(node, dict) else set()

    targets = [
        ("universe", m.UniverseSpec, strategy["universe"]),
        ("portfolio", m.PortfolioSpec, strategy["portfolio"]),
        ("risk_management", m.RiskSpec, strategy["risk_management"]),
        ("backtest", m.BacktestSpec, strategy["backtest"]),
        ("entry_conditions[]", m.StrategyCondition, strategy["entry_conditions"]),
        ("clarification_questions[]", m.ClarificationQuestion,
         _OUTPUT_SHAPE["clarification_questions"]),
    ]

    for path, model, node in targets:
        shown = shown_keys(node)
        assert shown, f"{path}: 형태에 구체적 객체가 없다 — 검사 전제가 깨졌다"
        missing = set(model.model_fields) - shown - set(_SHAPE_OMISSIONS.get(path, {}))
        assert not missing, (
            f"{path}: 스키마 필드 {sorted(missing)}가 출력 형태에 없다. "
            "9B는 형태에 보인 키 집합을 완전한 것으로 취급하므로 이 필드는 채워지지 않는다 "
            "— 형태에 싣거나, 일부러 빼는 것이면 _SHAPE_OMISSIONS에 이유와 함께 등록할 것."
        )


def test_null_parameters_coerced_to_empty_dict():
    """parameters=null 드리프트는 형식 정규화한다(복구 재요청을 태우지 않는다).

    실측(2026-07-30): 9B가 기간 없는 조건에 parameters를 빈 dict가 아니라 null로 낸다.
    그대로 두면 dict_type ValidationError로 출력 전체가 버려져 LLM 재요청 1회(수 초)를
    무조건 태웠다. 없음의 표기 차이일 뿐이므로 결정론 코드가 흡수한다.
    """
    cond = StrategyCondition.model_validate({
        "factor": "technical.ma_crossover",
        "operator": "crosses_below",
        "parameters": None,
    })
    assert cond.parameters == {}


def test_output_shape_declares_clarification_question_field_key():
    """출력 형태의 clarification_questions에 "field" 키를 보여주는 예시가 있어야 한다.

    실측 사고(2026-07-30): dead-channel 정리에서 예시 1의 clarification_questions
    worked example("field":"strategy.entry_conditions[0].value" 포함)을 지웠는데,
    이 예시가 프롬프트 전체에서 ClarificationQuestion 객체 형태를 보여주는 유일한
    자리였다(형태의 clarification_questions는 원래도 빈 배열이라 형태 자체는 스키마를
    가르치지 못한다). 그 결과 9B가 되묻기 항목을 낼 때 필수 필드 "field"를 빠뜨렸고,
    StrategyIntent 검증 실패→복구도 실패→InterpreterError로 **전략 전체가 버려져**
    "20일 고점을 넘기는 날 매수" 같은 완전히 파싱 가능한 입력까지 빈 전략(interpretation_
    failed)으로 끝났다(기술분석 QA 게이트 20개 중 5개 치명). 형태에 "field" 키를 채운
    예시를 다시 실어야 한다 — parameters(FR-STR-019p)와 같은 교훈: 형태에 없는 키는
    규칙 문장으로 가르칠 수 없다.
    """
    from strategy_conversation.interpreter.prompts import build_system_prompt

    prompt = build_system_prompt()
    assert '"clarification_questions": [' in prompt or '"clarification_questions":[' in prompt
    shape_section = prompt.split("## 지원 지표")[0]
    assert '"field"' in shape_section


def test_clarification_question_missing_field_key_is_rejected():
    """ClarificationQuestion.field는 필수다 — 누락되면 스키마가 그대로 거부해야 한다.

    이 테스트가 통과한다는 것은 "field 누락"이 여전히 ValidationError를 일으킨다는
    뜻이다(모델이 필수인 이유) — 회귀를 막는 것은 위 테스트(형태에 예시가 있는지)의
    역할이고, 이 테스트는 그 전제(필수 필드라 관대화하면 안 된다)가 유지되는지 고정한다.
    """
    with pytest.raises(Exception):
        StrategyIntent.model_validate({
            "intent": "CREATE_STRATEGY",
            "strategy": {"entry_conditions": [], "exit_conditions": []},
            "clarification_questions": [{"question": "몇 %로 할까요?"}],
        })


def test_output_shape_omits_dead_channels():
    """LLM에게 status·missing_fields·assumptions를 요구하지 않는다(2026-07-30 정리).

    셋 다 파이프라인이 읽지 않는다 — 상태는 run_validation이 오류·누락으로 재판정하고
    (report.status), 누락 필드는 validate_completeness가 결정론으로 산출하며,
    assumptions는 어떤 소비자도 없다(recall 검사도 명시적으로 제외). 형태에 키가 있으면
    9B가 그 자리를 채우느라 출력 토큰만 쓰고, 조건을 서술로 흘릴 자리를 만든다.
    되살리려면 먼저 소비자를 만들 것.
    """
    from strategy_conversation.interpreter.prompts import build_system_prompt

    prompt = build_system_prompt()
    assert '"missing_fields"' not in prompt
    assert '"assumptions"' not in prompt
    assert '"status"' not in prompt
    # clarification_questions는 살아 있는 채널 — 수정·되묻기 답변 경로(primary.py)가 읽는다
    assert '"clarification_questions"' in prompt


def test_llm_missing_fields_are_ignored_by_validation():
    """LLM이 낸 missing_fields/status는 검증 리포트에 반영되지 않는다.

    이 검사가 깨지면 죽은 채널을 프롬프트에서 뺀 근거가 사라진 것이므로,
    프롬프트 정리를 되돌리기 전에 여기부터 확인한다.
    """
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "fundamental.per", "operator": "<=", "value": 10,
                           "source_text": "PER 10 이하"}],
        portfolio={"selection_count": 10, "rebalance_frequency": "monthly"},
    ) | {
        "status": "NEEDS_CLARIFICATION",
        "missing_fields": ["strategy.risk_management.stop_loss"],
        "assumptions": ["손절은 10%로 가정했습니다"],
    })
    _, report = run_validation(intent)

    assert report.status == "READY"
    assert "strategy.risk_management.stop_loss" not in report.missing_fields


def test_etf_theme_is_not_unsupported_and_compiles_to_etf_theme():
    """ETF 테마('반도체 종목 ETF')는 미지원 개념이 아니라 etf_theme로 컴파일된다.

    회귀: LLM이 'ETF의 산업별 구성(반도체) 확인 불가'로 unsupported_features에 넣어
    테마가 전략에서 통째로 빠지던 버그(어순상 인접 추출도 놓치는 케이스).
    """
    intent = StrategyIntent.model_validate(_full_intent_dict(
        universe={"markets": ["ETF"], "etf_theme": "반도체"},
        entry_conditions=[{"factor": "technical.rsi", "operator": "<=", "value": 30,
                           "source_text": "RSI 30 이하"}],
    ))
    validated, report = run_validation(intent)
    assert not report.unsupported_features
    assert report.is_valid
    parsed = compile_strategy(validated, report, "반도체 종목 ETF를 골라줘")
    assert parsed.universe == ["ETF"]
    assert parsed.etf_theme == "반도체"
    assert parsed.sector is None


# ─── 섹터 보정 후 인터프리터 질문/미지원 안내 정리(FR-STR-069 파싱 경로) ────────────

def test_prune_sector_question_when_deterministic_sector_filled():
    """결정적 섹터 보정(검색 그라운딩 학습분 포함)이 채운 업종 질문은 제거된다.

    '마운자로 관련주' — 인터프리터 LLM은 업종을 몰라 universe.sectors 질문을 냈지만,
    오버라이드가 섹터를 채웠으면 같은 걸 다시 되묻지 않는다(다른 질문은 유지)."""
    from engine.nl_parser import ParsedStrategy
    from strategy_conversation.interpreter.models import (
        ClarificationQuestion,
        ValidationReport,
    )
    from strategy_conversation.primary import _prune_clarifications_filled_by_overrides

    def make_report():
        return ValidationReport(clarification_questions=[
            ClarificationQuestion(field="strategy.universe.sectors",
                                  question="어떤 업종을 대상으로 할까요?"),
            ClarificationQuestion(field="strategy.portfolio.selection_count",
                                  question="몇 종목을 보유할까요?"),
        ])

    filled = ParsedStrategy.model_validate({
        "description": "마운자로 관련주 전략", "universe": ["KOSPI", "KOSDAQ"],
        "sector": "바이오/제약",
    })
    report = make_report()
    _prune_clarifications_filled_by_overrides(report, filled)
    assert [q.field for q in report.clarification_questions] == [
        "strategy.portfolio.selection_count"
    ]

    # 섹터 미해석이면 업종 질문은 그대로 남는다
    unfilled = ParsedStrategy.model_validate({
        "description": "마운자로 관련주 전략", "universe": ["KOSPI", "KOSDAQ"],
    })
    report2 = make_report()
    _prune_clarifications_filled_by_overrides(report2, unfilled)
    assert len(report2.clarification_questions) == 2


# ── 신규 상장(IPO) 유니버스 (FR-STR-073) ─────────────────────────────────────
# "2026년 신규 상장 종목" = 상장일이 그 구간에 속하는 종목 집합(코호트).

def _new_listing_intent(**universe_overrides):
    return StrategyIntent(**_full_intent_dict(universe={
        "markets": [], "sectors": [], "symbols": [], "etf_theme": None,
        "new_listing_only": True, **universe_overrides,
    }))


def test_new_listing_without_period_asks_instead_of_defaulting():
    # "신규 상장 종목"에는 시기가 없다 — 날짜를 조용히 확정하지 않고 묻는다.
    validated, report = run_validation(_new_listing_intent())
    assert "strategy.universe.listing_from" in report.missing_fields
    question = next(q for q in report.clarification_questions
                    if q.field == "strategy.universe.listing_from")
    assert "상장" in question.question
    assert not report.is_valid
    # 개념은 살아남고 구간은 비어 있다 — 이래야 다음 턴에 제한이 증발하지 않는다.
    assert validated.strategy.universe.new_listing_only is True
    assert validated.strategy.universe.listing_from is None


def test_new_listing_year_cohort_is_ready_and_compiles():
    intent = _new_listing_intent(listing_from="2026-01-01", listing_to="2026-12-31")
    validated, report = run_validation(intent)
    assert "strategy.universe.listing_from" not in report.missing_fields
    parsed = compile_strategy(validated, report, "2026년 신규 상장 종목 전략")
    assert parsed.new_listing_only is True
    assert (parsed.listing_from, parsed.listing_to) == ("2026-01-01", "2026-12-31")
    # 신규 상장은 대부분 코스닥이라 KOSPI200 기본값이면 유니버스가 비어 버린다.
    assert parsed.universe == ["KOSPI", "KOSDAQ"]


def test_listing_window_implies_the_concept():
    # 구간만 내고 개념 플래그를 빠뜨리는 드리프트는 형식 정규화로 복구한다.
    intent = StrategyIntent(**_full_intent_dict(universe={
        "markets": ["KOSDAQ"], "sectors": [], "listing_from": "2025-01-01",
    }))
    assert intent.strategy.universe.new_listing_only is True


def test_new_listing_counts_as_explicit_universe():
    # 사용자가 대상을 말했으므로 "어떤 시장을 대상으로 할까요?"를 다시 묻지 않는다.
    from strategy_conversation.response.provenance import explicit_fields_from_spec

    spec = _new_listing_intent().strategy
    assert "universe" in explicit_fields_from_spec(spec)


def test_new_listing_partial_compile_leaves_engine_field_unset():
    from strategy_conversation.compiler.strategy_compiler import compile_partial

    validated, report = run_validation(_new_listing_intent())
    parsed, _dropped, _pending = compile_partial(validated, report, "신규 상장 종목 전략")
    # 되묻는 중에는 엔진에 아무 구간도 넘어가지 않는다(무단 확정 금지).
    assert parsed.listing_from is None and parsed.listing_to is None
    # 개념은 보존돼 유니버스 슬롯이 채워진 것으로 판정된다.
    from engine import strategy_slots

    assert parsed.new_listing_only is True
    universe = next(s for s in strategy_slots.evaluate(
        parsed, explicit_fields=["universe"], require_explicit=True,
    ) if s.field == strategy_slots.UNIVERSE)
    assert universe.filled is True


def test_backtest_window_clamped_to_listing_cohort():
    # [회귀] 2026-07-29: "2026년 신규 상장 종목"이 기본 5년 창으로 2022년부터 백테스트됐다 —
    # 그 종목들이 존재하지도 않던 구간이다.
    from engine.nl_parser import enforce_strategy_minimums

    intent = _new_listing_intent(listing_from="2026-01-01", listing_to="2026-12-31")
    validated, report = run_validation(intent)
    parsed = compile_strategy(validated, report, "2026년 신규 상장 종목 전략")
    assert parsed.backtest_start_date is None      # 사용자가 검증 기간을 말하지 않았다
    notices = enforce_strategy_minimums(parsed)
    assert parsed.backtest_start_date == "2026-01-01"
    assert any("2026" in n and "시작일" in n for n in notices)


def test_backtest_window_not_clamped_when_user_starts_later():
    # 사용자가 상장 구간보다 늦게 시작하겠다고 했으면 그대로 둔다(하한만 방어).
    from engine.nl_parser import enforce_strategy_minimums

    intent = _new_listing_intent(listing_from="2026-01-01", listing_to="2026-12-31")
    validated, report = run_validation(intent)
    parsed = compile_strategy(validated, report, "2026년 신규 상장 종목 전략")
    parsed.backtest_start_date = "2026-04-01"
    enforce_strategy_minimums(parsed)
    assert parsed.backtest_start_date == "2026-04-01"


def test_etf_universe_rejects_new_listing_filter():
    intent = StrategyIntent(**_full_intent_dict(universe={
        "markets": ["ETF"], "sectors": [], "new_listing_only": True,
        "listing_from": "2026-01-01", "listing_to": "2026-12-31",
    }, entry_conditions=[
        {"factor": "technical.rsi", "operator": "<=", "value": 30},
    ]))
    validated, report = run_validation(intent)
    assert any("신규 상장" in f for f in report.unsupported_features)
    # 조용히 무시하지 않고 제거 사실이 알려진다.
    assert validated.strategy.universe.new_listing_only is False
    assert validated.strategy.universe.listing_from is None


def test_new_listing_survives_decompile_compile_roundtrip():
    from strategy_conversation.compiler.strategy_decompiler import decompile_strategy
    from strategy_conversation.interpreter.models import ValidationReport

    prev = _rich_parsed()
    prev.new_listing_only = True
    prev.listing_from = "2026-01-01"
    prev.listing_to = "2026-12-31"
    spec = decompile_strategy(prev)
    intent = StrategyIntent(intent="CREATE_STRATEGY", strategy=spec, confidence=1.0)
    roundtrip = compile_strategy(
        intent, ValidationReport(is_valid=True, status="READY"), prev.description
    )
    assert _strategy_content(roundtrip) == _strategy_content(prev)


def test_absent_condition_index_patches_promoted_to_add():
    """[회귀 2026-07-31] 초안의 exit_conditions가 비어 있는데 9B가
    `replace /exit_conditions/0/{factor,operator}`를 낸다 — 가리킬 대상이 없어 PatchError로
    폴백하면서 '볼린저밴드 상단 닿으면 매도' 같은 청산 조건 답변이 통째로 사라졌다.
    같은 인덱스를 겨냥한 필드 패치들을 조건 추가 하나로 합친다(값은 지어내지 않는다)."""
    from strategy_conversation.conversation.patch_applier import apply_patches

    spec = StrategyIntent.model_validate({
        "intent": "CREATE_STRATEGY", "status": "READY",
        "strategy": {
            "universe": {"markets": ["KOSPI"]},
            "entry_conditions": [{"factor": "technical.breakout", "operator": "crosses_above"}],
            "exit_conditions": [],
        },
    }).strategy
    out = apply_patches(spec, [
        PatchOp.model_validate({"op": "replace", "path": "/exit_conditions/0/factor",
                                "value": "technical.bollinger_bands",
                                "source_text": "볼린저밴드 상단 닿으면 매도"}),
        PatchOp.model_validate({"op": "replace", "path": "/exit_conditions/0/operator",
                                "value": "crosses_above"}),
    ])
    assert len(out.exit_conditions) == 1
    assert out.exit_conditions[0].factor == "technical.bollinger_bands"
    assert out.exit_conditions[0].operator == "crosses_above"
    # 진입 조건은 건드리지 않는다
    assert out.entry_conditions[0].factor == "technical.breakout"


def test_absent_condition_promotion_requires_factor():
    """조건의 정체(factor)가 없으면 승격하지 않는다 — 불완전한 조건을 만들어 검증을
    통과시키는 것이 조용한 오해석의 시작이다."""
    from strategy_conversation.conversation.patch_applier import PatchError, apply_patches

    spec = StrategyIntent.model_validate({
        "intent": "CREATE_STRATEGY", "status": "READY",
        "strategy": {"universe": {"markets": ["KOSPI"]},
                     "entry_conditions": [{"factor": "technical.rsi", "operator": "<=", "value": 30}],
                     "exit_conditions": []},
    }).strategy
    with pytest.raises(PatchError):
        apply_patches(spec, [PatchOp.model_validate(
            {"op": "replace", "path": "/exit_conditions/0/operator", "value": "crosses_above"})])


def test_absent_condition_promotion_does_not_swallow_another_invalid_group():
    """A valid promoted group must not hide an unrelated invalid patch."""
    spec = StrategySpec()
    patches = [
        PatchOp(op="replace", path="/entry_conditions/0/factor", value="fundamental.per"),
        PatchOp(op="replace", path="/entry_conditions/0/value", value=10),
        PatchOp(op="replace", path="/exit_conditions/0/value", value=70),
    ]
    with pytest.raises(PatchError):
        apply_patches(spec, patches)


def test_negative_condition_index_cannot_change_last_condition():
    """A negative JSON Pointer index must not select the last list item."""
    spec = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.per", "operator": "<=", "value": 10},
            {"factor": "fundamental.pbr", "operator": "<=", "value": 1},
        ],
    )).strategy
    with pytest.raises(PatchError):
        apply_patches(spec, [PatchOp(
            op="replace", path="/entry_conditions/-1/value", value=15,
        )])
    assert [c.value for c in spec.entry_conditions] == [10, 1]


def test_non_bucket_relative_period_becomes_explicit_dates():
    """[회귀 2026-07-31] period는 1y/3y/5y/full 넷뿐이라 '10년'을 뜻하는 "10y"가 오면
    Literal 검증에서 탈락해 패치가 통째로 폐기됐다("해석하지 못했어요" 2/2 재현).
    가장 가까운 버킷으로 올리면 사용자가 말한 적 없는 창이 되므로 명시 날짜로 바꾼다."""
    from datetime import date

    from strategy_conversation.interpreter.models import BacktestSpec

    spec = BacktestSpec.model_validate({"period": "10y"})
    assert spec.period is None
    assert spec.end_date == date.today().isoformat()
    assert spec.start_date.startswith(str(date.today().year - 10))
    # 버킷·표기 변형은 정본 값으로 정규화된다(창의 뜻이 같다).
    assert BacktestSpec.model_validate({"period": "all"}).period == "full"
    assert BacktestSpec.model_validate({"period": "5년"}).period == "5y"
    # 명시 날짜가 이미 있으면 건드리지 않는다.
    kept = BacktestSpec.model_validate({"period": "10y", "start_date": "2020-01-01"})
    assert kept.start_date == "2020-01-01"


def test_period_transcription_shape_is_normalized_deterministically():
    """[회귀 2026-09-07] 출력 형태 계약 — LLM은 기간을 "<N>y"/"<N>m"/"full"로 옮겨 적기만
    하고, 버킷 판정·날짜 변환은 코드가 한다. 구 규칙("넷뿐, 아니면 날짜를 계산하라")은
    9B·nemotron-120b 모두 안 지켜 "10년"을 합법 버킷 "full"로 뭉갰다(7회 중 6회)."""
    from datetime import date

    from strategy_conversation.interpreter.models import BacktestSpec
    from strategy_conversation.interpreter.prompts import PROMPT_VERSION, build_system_prompt

    today = date.today()
    # 버킷 밖 연·월·일수 → 길이가 보존된 명시 날짜 창("가장 가까운 버킷" 금지)
    for raw in ("10y", "10 years", "10년", 3650):
        spec = BacktestSpec.model_validate({"period": raw})
        assert spec.period is None, raw
        assert spec.start_date.startswith(str(today.year - 10)), raw
        assert spec.end_date == today.isoformat(), raw
    assert BacktestSpec.model_validate({"period": "18m"}).start_date is not None
    # 버킷과 그 표기 변형(달력일 근사 포함)은 정본 버킷 — 7년 초과 일수를 "full"로
    # 올리던 구 매핑은 폐기됐다.
    assert BacktestSpec.model_validate({"period": "3 years"}).period == "3y"
    assert BacktestSpec.model_validate({"period": 1100}).period == "3y"
    assert BacktestSpec.model_validate({"period": "the full period"}).period == "full"
    assert BacktestSpec.model_validate({"period": 3650}).period is None
    # 최소 기간(1년) 미만은 조용히 올리지 않고 값을 버린다(슬롯이 비어 되묻기로).
    assert BacktestSpec.model_validate({"period": "6m"}).period is None
    assert BacktestSpec.model_validate({"period": "6m"}).start_date is None
    # 프롬프트 계약: 옮겨 적기 형태를 알려 주고, 버킷 선택·날짜 산술을 LLM에 시키지 않는다.
    assert PROMPT_VERSION >= "5.0"
    prompt = build_system_prompt()
    assert '"10년"="10y"' in prompt
    assert "넷뿐" not in prompt
    assert "start_date=오늘-10년" not in prompt


def test_patch_provenance_accepts_quote_inside_condition_value():
    """[회귀 2026-07-31] 인용문(source_text)이 올 수 있는 자리는 둘이다 — 패치 자신과,
    조건을 통째로 넣는 패치의 값 안(StrategyCondition.source_text). 패치 쪽만 보면
    조건 객체 안에 인용한 패치가 '근거 없음'으로 거부된다. QA 실측: '데드크로스 나오면
    팔아'가 인용을 정확히 달고도 통째로 버려졌다(수치가 없어 수치 대조로도 못 구제)."""
    from strategy_conversation.primary import _input_number_candidates, _patch_provenance_supported
    from engine.nl_parser import _compact

    user_input = "데드크로스 나오면 팔아"
    patch = PatchOp.model_validate({
        "op": "add", "path": "/exit_conditions/-",
        "value": {"factor": "technical.ma_crossover", "operator": "crosses_below",
                  "parameters": {"short_period": 5, "long_period": 20},
                  "source_text": "데드크로스 나오면 팔아"},
    })
    assert _patch_provenance_supported(
        patch, _compact(user_input), _input_number_candidates(user_input)) is True

    # 지어낸 인용은 여전히 거부된다(게이트를 무력화한 것이 아니다).
    hallucinated = PatchOp.model_validate({
        "op": "add", "path": "/exit_conditions/-",
        "value": {"factor": "technical.rsi", "operator": ">=",
                  "source_text": "RSI 70 이상이면 매도"},
    })
    assert _patch_provenance_supported(
        hallucinated, _compact(user_input), _input_number_candidates(user_input)) is False


def test_quote_does_not_rescue_a_value_whose_magnitude_drifted():
    """[회귀 2026-08-02] 인용이 **수치 대조를 대신 통과시키면 안 된다.**

    실측: "1000억원"(1e11)에 9B가 `value=10000000000`(1e10, 10배 오차)와
    `source_text="1000억원"`을 함께 냈다. 인용은 입력에 실재하므로 ①에서 통과했고,
    100억이 조용히 확정됐다(수치 재요청 1회 후에도 같은 값). 인용문에 숫자가 있는데
    값과 자릿수가 어긋나면 그 인용은 근거가 아니라 값이 틀렸다는 증거다 —
    recall_validator가 인용문을 대조에서 제외하는 것과 같은 이유("3억원"→3천만원 사고).
    """
    drifted = PatchOp(op="replace", path="/backtest/initial_capital",
                      value=10_000_000_000, source_text="1000억원")
    correct = PatchOp(op="replace", path="/backtest/initial_capital",
                      value=100_000_000_000, source_text="1000억원")
    assert _provenance(drifted, "1000억원") is False
    assert _provenance(correct, "1000억원") is True

    # 인용이 조건 값 안에 있어도 같다(두 자리 모두 대조 대상).
    drifted_inside = PatchOp.model_validate({
        "op": "replace", "path": "/backtest/initial_capital",
        "value": {"value": 30_000_000, "source_text": "3억원"},
    })
    assert _provenance(drifted_inside, "3억원으로 해줘") is False


def test_invented_factor_slot_parameter_is_absorbed():
    """[회귀 2026-09-10] 지어낸 factor 이름 아래에 **우리 필드 이름**을 파라미터로 적어 오면
    이름을 쫓지 말고 키로 흡수한다.

    실측: 되묻기 답 '한 달 지나면 정리'에 factor='concept.time_based_exit',
    parameters={'hold_period_days': 21}이 나왔고, 이름이 Registry에 없어 조건이 통째로
    버려져 사용자가 말한 보유 기간이 사라졌다(안내는 '알 수 없는 청산 조건'). 이름은
    매번 달라지지만(time.days_held·concept.time_based_exit) 파라미터 키는 스키마 이름
    그대로라 표기 대조로 결정할 수 있다.
    """
    from strategy_conversation.interpreter.models import StrategySpec

    spec = StrategySpec.model_validate({"exit_conditions": [{
        "factor": "concept.time_based_exit", "operator": None, "value": None,
        "parameters": {"hold_period_days": 21}, "source_text": "한 달 지나면 정리",
    }]})
    assert spec.portfolio.hold_period_days == 21
    assert spec.exit_conditions == []

    # 경계: 지표 조건의 기간 파라미터는 슬롯 이름이 아니므로 그대로 남는다.
    kept = StrategySpec.model_validate({"exit_conditions": [{
        "factor": "technical.ma_crossover", "operator": "crosses_below", "value": None,
        "parameters": {"short_period": 1, "long_period": 20},
    }]})
    assert kept.portfolio.hold_period_days is None
    assert [c.factor for c in kept.exit_conditions] == ["technical.ma_crossover"]


def test_word_month_anchor_grounds_converted_patch_value():
    """[회귀 2026-09-10] '한 달'처럼 한글 수사로 말한 기간도 수치 앵커다.

    앵커가 없으면 그 수치를 환산한 패치(hold_period_days=21)가 '입력에 21이 없다'는
    이유로 환각 게이트에 거부돼 답이 통째로 사라진다('3개월'은 숫자가 있어 통과했다).
    """
    from strategy_conversation.primary import _patch_provenance_supported, _input_number_candidates
    from strategy_conversation.interpreter.models import PatchOp
    from engine.nl_parser import _compact

    text = "한 달 지나면 정리"
    patch = PatchOp.model_validate({
        "op": "add", "path": "/portfolio/hold_period_days", "value": 21,
        "source_text": text,
    })
    assert _patch_provenance_supported(patch, _compact(text), _input_number_candidates(text))
    # 경계: 입력에 없는 수치는 여전히 근거 없음이다.
    bogus = PatchOp.model_validate({
        "op": "add", "path": "/portfolio/hold_period_days", "value": 77,
        "source_text": text,
    })
    assert not _patch_provenance_supported(bogus, _compact(text), _input_number_candidates(text))


def test_initial_capital_transcription_is_converted_deterministically():
    """[회귀 2026-09-10] 금액은 **옮겨 적기**이고 환산은 결정론 코드가 한다.

    환산을 규칙으로 맡기던 시절 120B가 되묻기 답변 '2억5000만원'을 25000000(10배 축소)으로
    냈다(하니스 FAIL, 문장 안에서는 맞히고 금액만 던진 답변에서 틀렸다). 기간 표기를
    '<N>y'로 옮겨 적게 한 것(_normalize_period)과 같은 계약이다.
    """
    from strategy_conversation.interpreter.models import BacktestSpec

    def cap(v):
        return BacktestSpec(initial_capital=v).initial_capital

    assert cap("2억5000만원") == 250_000_000
    assert cap("2억 5천만원") == 250_000_000
    assert cap("1억2000만원") == 120_000_000
    assert cap("2억5백만원") == 205_000_000
    assert cap("3천만원") == 30_000_000
    assert cap("5000만원") == 50_000_000
    assert cap("2.5억") == 250_000_000
    assert cap("1조") == 1_000_000_000_000
    # 수사 없는 단위·한글 수사도 표기 변환 대상이다(옮겨 적기가 숫자를 쓴다는 보장은 없다).
    assert cap("천만원") == 10_000_000
    assert cap("오천만원") == 50_000_000
    assert cap("삼억") == 300_000_000
    assert cap("십억") == 1_000_000_000
    # 달러·맨숫자는 표기 그대로의 숫자다(시장 통화 해석은 엔진 몫).
    assert cap("$10,000") == 10_000
    assert cap("10K") == 10_000
    assert cap("$1 million") == 1_000_000
    assert cap("10000000") == 10_000_000
    assert cap(250_000_000) == 250_000_000
    # 풀 수 없는 표기는 값을 지어내지 않고 스키마 검증으로 넘긴다.
    with pytest.raises(Exception):
        cap("적당히")


def test_quote_rescue_survives_when_numbers_agree_or_are_absent():
    """자릿수 대조가 게이트를 좁히기만 해서는 안 된다 — 정상 인용은 그대로 통과한다."""
    # 숫자 없는 인용은 대조 대상이 아니다.
    assert _provenance(
        PatchOp(op="replace", path="/portfolio/rebalance_frequency", value="monthly",
                source_text="매월 리밸런싱으로"),
        "매월 리밸런싱으로 바꿔줘") is True
    # 부호는 보지 않는다(크기만 대조).
    assert _provenance(
        PatchOp(op="replace", path="/risk_management/stop_loss", value=8.0,
                source_text="손절 -8%"),
        "손절 -8%로 바꿔줘") is True
    # 값에 인용에 없는 숫자가 섞여 있어도(지표 기본 파라미터) 하나라도 맞으면 통과한다.
    rsi = PatchOp.model_validate({
        "op": "add", "path": "/entry_conditions/-",
        "value": {"factor": "technical.rsi", "operator": "<=", "value": 30,
                  "parameters": {"period": 14}, "source_text": "RSI 30 이하"},
    })
    assert _provenance(rsi, "RSI 30 이하면 사줘") is True
    # 단위 환산도 대조에 포함된다('50억' 인용 ↔ 억원 단위 값 50).
    trading_value = PatchOp.model_validate({
        "op": "add", "path": "/entry_conditions/-",
        "value": {"factor": "trading_value", "operator": ">=", "value": 50,
                  "unit": "억원", "source_text": "거래대금 50억"},
    })
    assert _provenance(trading_value, "거래대금 50억 이상") is True


def test_unit_convention_gap_is_not_treated_as_a_digit_error():
    """[회귀] 단위 환산의 관례 차이를 자릿수 오류로 오인하면 정상 패치가 거부된다.

    '최근 3개월'을 9B는 `lookback_days=90`(달력일)으로, 우리 환산표는 63(거래일)로 잡는다 —
    둘 다 옳고 어느 쪽인지는 의미 판단이다. 그래서 대조는 **10의 거듭제곱 배수** 어긋남
    (관례로 설명되지 않는 표기 오류)만 모순으로 본다.
    """
    from strategy_conversation.primary import _is_power_of_ten_apart

    ranking = PatchOp.model_validate({
        "op": "add", "path": "/ranking/-",
        "value": {"metric": "return", "lookback_days": 90},
        "source_text": "최근 3개월 수익률 상위",
    })
    assert _provenance(ranking, "최근 3개월 수익률 상위 매수") is True

    assert _is_power_of_ten_apart(1e10, 1e11) is True
    assert _is_power_of_ten_apart(30_000_000, 300_000_000) is True
    assert _is_power_of_ten_apart(90, 63) is False
    assert _is_power_of_ten_apart(8.0, 8.0) is False
    assert _is_power_of_ten_apart(0, 100) is False


# ── 수정 턴 provenance — 근거는 초안 State가 아니라 이번 턴의 패치 ─────────────────
# 2026-08-02 사고: 백테스트 기간만 답했는데 initial_capital이 '사용자 명시'로 올라가
# 초기 자금을 **묻지 않게 됐다**(기본값 1천만원 조용히 확정). 수정 턴의 spec은 이전 전략을
# 디컴파일한 초안 + 패치라 물질화 기본값이 이미 들어 있고, 값의 존재로 판정하면 사용자가
# 말한 적 없는 값이 명시가 된다. 실측 2/2 재현.

class _Patch:
    def __init__(self, path):
        self.path = path


def test_modify_provenance_counts_only_patched_settings():
    from strategy_conversation.response.provenance import explicit_fields_from_patches

    # 기간만 바꾼 턴 — 초기 자금은 근거가 없다.
    assert explicit_fields_from_patches([_Patch("/backtest/period")]) == ["backtest_period"]
    assert explicit_fields_from_patches([_Patch("/backtest/start_date")]) == ["backtest_period"]
    # 실제로 바꾼 설정은 그대로 잡는다.
    assert explicit_fields_from_patches(
        [_Patch("/backtest/initial_capital")]
    ) == ["initial_capital"]
    assert explicit_fields_from_patches([_Patch("/portfolio/selection_count")]) == ["max_positions"]
    assert explicit_fields_from_patches(
        [_Patch("/portfolio/rebalance_frequency")]
    ) == ["rebalancing"]
    # 인덱스가 붙은 경로도 같은 필드로 정규화된다.
    assert explicit_fields_from_patches([_Patch("/universe/markets/0")]) == ["universe"]


def test_modify_provenance_ignores_non_setting_patches():
    from strategy_conversation.response.provenance import explicit_fields_from_patches

    # 진입·청산·리스크는 provenance 게이트의 대상이 아니다(값의 존재가 곧 사용자 입력).
    assert explicit_fields_from_patches([
        _Patch("/entry_conditions/0/value"),
        _Patch("/risk_management/stop_loss"),
    ]) == []
    assert explicit_fields_from_patches(None) == []


def test_modify_provenance_keeps_previous_turn_echo():
    from strategy_conversation.primary import _modify_explicit_fields

    # 이번 턴에 침묵한 필드도 이전 턴 에코로 유지된다(누적 계약).
    assert _modify_explicit_fields(
        [_Patch("/backtest/period")], ["universe", "max_positions"],
    ) == ["universe", "max_positions", "backtest_period"]


def test_capital_over_limit_drops_its_explicit_provenance():
    """[회귀] 2026-08-02: 100조를 입력하면 값은 버려지는데 '사용자가 말했다'는 기록만
    남았다 — 되묻기 게이트가 되돌아온 기본값 1천만원을 사용자 확정으로 보고 그대로
    실행 가능 상태로 넘긴다. 설정하지 못했다는 안내를 읽고도 말한 적 없는 금액으로
    백테스트가 돌아가는 구멍이다.
    """
    from main import _drop_rejected_provenance

    result = {
        "explicit_fields": ["universe", "initial_capital", "backtest_period"],
        "field_states": {"초기 자본": {"value": "CONFIRMED"}},
        "reask_fields": ["initial_capital"],
    }
    _drop_rejected_provenance(result)
    assert result["explicit_fields"] == ["universe", "backtest_period"]
    # 파생 상태도 떼어낸 provenance로 다시 계산돼야 한다(직전 판정이 남으면 표시가 어긋난다).
    assert result["field_states"] is None
    # 내부 신호는 응답에 나가지 않는다.
    assert "reask_fields" not in result


def test_provenance_untouched_when_nothing_was_rejected():
    from main import _drop_rejected_provenance

    result = {"explicit_fields": ["universe"], "field_states": {"유니버스": {"value": "CONFIRMED"}}}
    _drop_rejected_provenance(result)
    assert result["explicit_fields"] == ["universe"]
    assert result["field_states"] == {"유니버스": {"value": "CONFIRMED"}}


def test_recall_gap_does_not_trigger_a_second_llm_call():
    """수치가 빠져도 재생성을 요청하지 않는다 — 재요청 폐지(2026-08-07).

    전수 실측: 재요청 62건 중 45건이 아무것도 고치지 못했고(47%는 1차와 바이트 동일 —
    temperature=0), 고친 17건도 진짜 구제 3건 대 훼손 3건이었다(정성 표현의 의도적
    되묻기를 유령 숫자로 덮어 PER≤1을 만든 실측). 품질은 본전인데 누적 2,445초를 썼다.
    대신 누락 목록은 1차 프롬프트의 체크리스트로 앞당겼다.

    탐지 자체는 남는다 — unreflected_numbers는 계속 채워져 진단과 '근거 없는 기간
    비우기'를 먹인다.
    """
    only = json.dumps(_full_intent_dict(
        entry_conditions=[{"factor": "fundamental.roe_or_gpa", "operator": ">=", "value": 10}],
    ), ensure_ascii=False)
    calls = []

    def chat(system, user):
        calls.append(user)
        return only

    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret(
        "ROE 10% 이상이면서 일평균 거래대금이 50억 원 이상인 종목 매수"
    )

    assert len(calls) == 1, "수치 누락으로 두 번째 호출을 하면 안 된다"
    assert result.repair_attempts == 0
    # 1차 프롬프트가 체크리스트를 실어 보냈다.
    assert "입력에 등장한 수치" in calls[0] and "50억" in calls[0]
    # 탐지는 살아 있다(진단·기간 비우기의 입력).
    assert result.unreflected_numbers == ["50억"]
    # 1차 해석은 그대로 살아남는다.
    assert result.intent.strategy.entry_conditions[0].factor == "fundamental.roe_or_gpa"


def test_schema_repair_retry_still_works():
    """스키마 복구 재시도는 그대로다 — 폐지한 것은 '수치 누락' 재요청뿐이다."""
    broken = "{ this is not json"
    fixed = json.dumps(_full_intent_dict(
        entry_conditions=[{"factor": "technical.rsi", "operator": "<=", "value": 30}],
    ), ensure_ascii=False)
    calls = []

    def chat(system, user):
        calls.append(user)
        return broken if len(calls) == 1 else fixed

    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret("RSI 30 이하에서 매수")

    assert len(calls) == 2
    assert result.repair_attempts == 1
    assert result.intent.strategy.entry_conditions[0].factor == "technical.rsi"


# ── 이동평균 기간·룩백 소실 방어(2026-08-18, 예시 QA 값 대조가 찾은 결함 5건) ─────

def _ma_intent(conditions, exits=None):
    return StrategyIntent.model_validate(
        _full_intent_dict(entry_conditions=conditions, exit_conditions=exits or []))


def test_two_named_ema_lines_keep_both_periods():
    """'20일 EMA가 60일 EMA 위에'에 9B가 short_period를 비운 채 `>`를 냈다(실측). 종전
    컴파일러는 그 상태로 mode=above를 씌워 60만 남겼고, 사용자가 말한 20일선이 사라진
    '가격 vs 60일 EMA' 전략이 조용히 나갔다(예시 22·26·80)."""
    from strategy_conversation.primary import _fill_deterministic_condition_params

    intent = _ma_intent([
        {"factor": "technical.ema", "operator": ">", "value": None,
         "parameters": {"short_period": None, "long_period": 60},
         "source_text": "20일 EMA가 60일 EMA 위에 있는"},
    ])
    _fill_deterministic_condition_params(intent)
    validated, report = run_validation(intent)
    parsed = compile_strategy(validated, report, "원문")
    assert [(s.short_period, s.long_period, s.mode) for s in parsed.entry_signals] == [(20, 60, "above")]


def test_single_named_line_drops_unnamed_period():
    """인용이 선 하나만 부르는데 파라미터에 인용에 없는 기간이 있으면 그 숫자는 사용자가
    말한 적 없는 값이다 — 실측: '20일 EMA 이탈 시 청산'에 {20,60}(옆 절의 60을 끌어옴).
    지어낸 값만 걷어내고 새 숫자를 만들지 않는다(연산자가 상태/교차를 이미 말한다)."""
    from strategy_conversation.primary import _fill_deterministic_condition_params

    intent = _ma_intent(
        [{"factor": "technical.ema", "operator": ">", "value": None,
          "parameters": {"short_period": 20, "long_period": 60},
          "source_text": "20일 EMA가 60일 EMA 위에 있고"}],
        [{"factor": "technical.ema", "operator": "<", "value": None,
          "parameters": {"short_period": 20, "long_period": 60},
          "source_text": "20일 EMA 이탈 시 청산하고"}],
    )
    _fill_deterministic_condition_params(intent)
    validated, report = run_validation(intent)
    parsed = compile_strategy(validated, report, "원문")
    assert [(s.short_period, s.long_period) for s in parsed.entry_signals] == [(20, 60)]
    assert [(s.long_period, s.mode) for s in parsed.exit_signals] == [(20, "below")]


def test_self_crossing_periods_are_repaired_to_price_cross():
    """선은 자기 자신과 교차할 수 없다 — {20,20}은 영원히 발화하지 않는 청산이다(실측
    '20일 EMA를 이탈하면 청산'). 선이 하나로 정리되면 상대는 종가이고, 그 사실은 기간이
    아니라 '선이 하나뿐'이라는 형태가 말한다(short_period=None)."""
    from strategy_conversation.primary import _fill_deterministic_condition_params

    intent = _ma_intent(
        [{"factor": "technical.ema", "operator": ">", "value": None,
          "parameters": {"short_period": 20, "long_period": 60},
          "source_text": "20일 EMA가 60일 EMA 위에 있는"}],
        [{"factor": "technical.ema", "operator": "crosses_below", "value": None,
          "parameters": {"short_period": 20, "long_period": 20},
          "source_text": "20일 EMA를 이탈하면 청산"}],
    )
    _fill_deterministic_condition_params(intent)
    validated, report = run_validation(intent)
    parsed = compile_strategy(validated, report, "원문")
    assert [(s.short_period, s.long_period) for s in parsed.exit_signals] == [(None, 20)]


def test_single_line_state_filter_is_left_alone():
    """기간이 하나뿐이고 지어낸 값도 없으면 손대지 않는다 — '가격이 20일 EMA 위' 상태
    필터(mode=above)가 교차 이벤트로 바뀌면 그것도 왜곡이다(가드의 경계)."""
    from strategy_conversation.primary import _fill_deterministic_condition_params

    intent = _ma_intent([
        {"factor": "technical.ema", "operator": ">", "value": None,
         "parameters": {"short_period": None, "long_period": 20},
         "source_text": "종가가 20일 EMA 위에 머무는"},
    ])
    _fill_deterministic_condition_params(intent)
    validated, report = run_validation(intent)
    parsed = compile_strategy(validated, report, "원문")
    assert [(s.long_period, s.mode) for s in parsed.entry_signals] == [(20, "above")]


def test_breakout_lookback_contradicting_quote_is_corrected():
    """인용이 기간을 명시했는데 파라미터가 다르면 파라미터가 틀린 것이다(수정 패치의
    `_quote_contradicts_value`와 같은 계약). 실측: 인용 '20일 신고가 돌파'에
    lookback_period=10 — 종전 가드는 값이 None일 때만 채워 그대로 통과시켰다(예시 18)."""
    from strategy_conversation.primary import _fill_deterministic_condition_params

    intent = _ma_intent([
        {"factor": "technical.breakout", "operator": "crosses_above", "value": None,
         "parameters": {"lookback_period": 10}, "source_text": "20일 신고가 돌파"},
    ])
    _fill_deterministic_condition_params(intent)
    validated, report = run_validation(intent)
    parsed = compile_strategy(validated, report, "원문")
    assert [s.lookback_period for s in parsed.entry_signals] == [20]


def test_single_line_ema_period_reaches_engine():
    """선이 하나인 EMA 조건의 기간은 long_period 칸에 담긴다 — 엔진 변환기가 `period`만
    읽어서 "가격이 60일 EMA 위"가 조용히 20일 EMA로 백테스트되던 자리(2026-08-18)."""
    from engine.nl_parser import TechnicalSignal
    from engine.strategy_converter import _tech_signal_to_condition

    params = _tech_signal_to_condition(
        TechnicalSignal(indicator="ema", signal_type="buy", long_period=60, mode="above")
    )["params"]
    assert params["period"] == 60 and params["mode"] == "above"


def test_two_ema_state_keeps_mode_and_both_periods():
    """'위에 있는'은 교차 시점이 아니라 **머무는 상태**다 — 두 기간을 살리면서 상태(mode)도
    지켜야 한다. 종전에는 둘 중 하나만 가능해(기간 보존=교차 / 상태 보존=선 하나 버림)
    어느 쪽이든 원문과 달랐다. 엔진 v16.0이 두 EMA 상태를 직접 평가한다."""
    intent = _ma_intent([
        {"factor": "technical.ema", "operator": ">", "value": None,
         "parameters": {"short_period": 20, "long_period": 60},
         "source_text": "20일 EMA가 60일 EMA 위에 있는"},
    ])
    validated, report = run_validation(intent)
    parsed = compile_strategy(validated, report, "원문")
    assert [(s.short_period, s.long_period, s.mode) for s in parsed.entry_signals] == [(20, 60, "above")]


def test_ema_quote_on_sma_factor_is_corrected():
    """엔진에서 ma_crossover는 단순이동평균(close_N_sma), ema는 EMA 컬럼을 쓴다 — 인용이
    EMA를 말하는데 factor가 ma_crossover면 지표가 바뀐 것이다(실측 예시 26: '종가가 20일
    EMA를 회복'이 SMA 크로스오버로 나갔다). 인용에 적힌 지표 이름을 그대로 따른다."""
    from strategy_conversation.primary import _fill_deterministic_condition_params

    intent = _ma_intent([
        {"factor": "technical.ma_crossover", "operator": "crosses_above", "value": None,
         "parameters": {"short_period": 1, "long_period": 20},
         "source_text": "종가가 20일 EMA를 회복한"},
    ])
    _fill_deterministic_condition_params(intent)
    validated, report = run_validation(intent)
    parsed = compile_strategy(validated, report, "원문")
    assert [(s.indicator, s.short_period, s.long_period) for s in parsed.entry_signals] == [("ema", 1, 20)]


def test_price_vs_ema_uses_short_period_one():
    """종가는 ma_crossover와 같은 표기(short_period=1)로 쓴다 — EMA의 최소값이 2였던 탓에
    이 정본 표기가 검증 오류가 되고, 안내도 질문도 없이 부분 컴파일로 조용히 흘렀다."""
    intent = _ma_intent([
        {"factor": "technical.ema", "operator": "crosses_above", "value": None,
         "parameters": {"short_period": 1, "long_period": 5},
         "source_text": "종가가 5일 EMA를 회복하는"},
    ])
    validated, report = run_validation(intent)
    assert report.status == "READY" and not report.errors
    parsed = compile_strategy(validated, report, "원문")
    assert [(s.short_period, s.long_period) for s in parsed.entry_signals] == [(1, 5)]


def test_ema_golden_cross_concept_lands_on_ema_leaf():
    """'EMA 데드크로스'는 EMA 두 선의 교차인데 개념 전개는 단순이동평균으로 간다
    (concept.dead_cross → technical.ma_crossover). 인용이 EMA를 지목하면 EMA 잎으로
    착지시키고, 개념 선언의 정본 기간(5/20)만 빈 자리에 옮겨 숫자는 바꾸지 않는다
    (잎 기본값 20/60으로 떨어지면 사용자가 말한 적 없는 기간이 된다) — 실측 예시 5건."""
    from strategy_conversation.primary import _fill_deterministic_condition_params

    intent = _ma_intent(
        [{"factor": "concept.golden_cross", "operator": None, "value": None,
          "parameters": {}, "source_text": "5일 EMA가 20일 EMA를 골든크로스하면"}],
        [{"factor": "concept.dead_cross", "operator": None, "value": None,
          "parameters": {}, "source_text": "EMA 데드크로스가 나오면 청산하고"}],
    )
    _fill_deterministic_condition_params(intent)
    validated, report = run_validation(intent)
    parsed = compile_strategy(validated, report, "원문")
    assert [(s.indicator, s.short_period, s.long_period) for s in parsed.entry_signals] == [("ema", 5, 20)]
    assert [(s.indicator, s.short_period, s.long_period) for s in parsed.exit_signals] == [("ema", 5, 20)]


def test_plain_golden_cross_stays_sma():
    """EMA를 말하지 않은 '골든크로스'는 종전대로 단순이동평균이다(가드의 경계)."""
    from strategy_conversation.primary import _fill_deterministic_condition_params

    intent = _ma_intent([
        {"factor": "concept.golden_cross", "operator": None, "value": None,
         "parameters": {}, "source_text": "골든크로스가 발생하면"},
    ])
    _fill_deterministic_condition_params(intent)
    validated, report = run_validation(intent)
    parsed = compile_strategy(validated, report, "원문")
    assert [s.indicator for s in parsed.entry_signals] == ["ma_crossover"]


# ── 입력 전체를 인용으로 단 조건 = 출력 형식 위반(2026-09-17) ─────────────────────
# 사고: 120B(temperature 0)가 아래 문장에 입력 **전체**를 source_text로 단
# ma_crossover(1,20) 매수 조건을 지어냈고, 슬롯 가드가 그 조건을 빼면서 "'<문장 전체>'는
# 이동평균 조건이 아니어서 매매 신호로 반영하지 않았어요"라는 안내를 냈다 — 사용자 문장을
# 통째로 되돌려주고, 말한 적 없는 내부 분류(이동평균)를 노출했다. 같은 턴의 조건 구절 나열은
# {"phrases": []}였다. 입력 전체는 조각이 아니므로(규칙 4) 의미 판정 없이 형식 위반으로
# 다룬다: 오류를 LLM에 되돌려 1회 재생성 → 그래도 남으면 인용 없이 조용히 뺀다.

_WHOLE_INPUT_SENTENCE = (
    "AI 관련주 중에서 최근 60일 수익률이 높은 5종목을 매달 갈아타고, -15% 손절하는 전략을 "
    "만들어 주세요. 최근 3년, 초기 자본 1000만원으로 백테스트해 주세요."
)
# 2026-09-17 13:30 인터프리터 원출력 그대로(backend/logs/agent_traces/2026-09-17.jsonl).
_WHOLE_INPUT_RAW_1330 = (
    '{"intent": "CREATE_STRATEGY", "strategy": {"name": null, "universe": {"markets": '
    '["KOSPI", "KOSDAQ"], "sectors": ["AI"], "symbols": [], "etf_theme": null, '
    '"new_listing_only": false, "listing_from": null, "listing_to": null}, '
    '"entry_conditions": [{"factor": "technical.ma_crossover", "operator": "crosses_above", '
    '"value": null, "parameters": {"short_period": 1, "long_period": 20}, "source_text": '
    '"AI 관련주 중에서 최근 60일 수익률이 높은 5종목을 매달 갈아타고, -15% 손절하는 전략을 '
    '만들어 주세요. 최근 3년, 초기 자본 1000만원으로 백테스트해 주세요."}], '
    '"exit_conditions": [], "entry_logic": "AND", "ranking": [{"metric": "return", '
    '"lookback_days": 60}], "portfolio": {"selection_count": 5, "selection_percent": null, '
    '"weighting": null, "rebalance_frequency": "monthly", "rebalance_method": null, '
    '"hold_period_days": null}, "risk_management": {"stop_loss": 15, "take_profit": null, '
    '"trailing_stop": null, "max_mdd_limit": null}, "backtest": {"period": "3y", '
    '"start_date": null, "end_date": null, "execution_timing": null, "initial_capital": '
    '"1000만원", "fee_rate": null, "slippage_rate": null, "sell_tax_rate": null}}, '
    '"patches": [], "unsupported_features": [], "clarification_questions": [{"field": '
    '"strategy.entry_conditions[0].factor", "question": "어떤 기술적 신호를 사용할까요? '
    '(예: 골든크로스, RSI 등)", "recommended_value": null}], "confidence": 0.7}'
)


def _whole_input_chat(regenerated: str):
    """인터프리터 호출은 기록하고, 조건 구절·기간 회수 호출은 13:30 실측 응답을 돌려준다."""
    from strategy_conversation.interpreter import condition_recall

    calls: list = []

    def chat(system, user, **_kw):
        from strategy_conversation.interpreter import parse_evidence
        if system == parse_evidence.build_system_prompt():
            return '{"conditions":{"phrases":[]},"backtest":{"quote":null,"period":null}}'
        if system == condition_recall.build_system_prompt():
            return '{"phrases": []}'
        if system == condition_recall.build_period_system_prompt():
            return '{"quote": null, "period": null}'
        if user.lstrip().startswith('{"utterance"'):
            # 보조 판정(인용 대조·의미 대조 등)은 요청 JSON에 utterance를 싣는다 — 판정 없음(fail-open)
            # 으로 답해 인터프리터 호출 횟수에 섞이지 않게 한다.
            return "{}"
        calls.append(user)
        return _WHOLE_INPUT_RAW_1330 if len(calls) == 1 else regenerated

    return chat, calls


def test_whole_input_quote_regenerates_once_then_drops_without_quoting(monkeypatch):
    """재생성본도 같은 위반이면 조건을 **안내 없이** 빼고 나머지 설정은 그대로 둔다."""
    import llm_backend
    from strategy_conversation import primary

    monkeypatch.setattr(llm_backend, "is_openrouter", lambda: False)
    monkeypatch.setenv("STRATEGY_CONDITION_RECALL", "on")
    chat, calls = _whole_input_chat(_WHOLE_INPUT_RAW_1330)
    monkeypatch.setattr(primary, "_interpreter_singleton",
                        StrategyInterpreter(chat_fn=chat, model="stub"))

    result = primary.run_primary_parse(_WHOLE_INPUT_SENTENCE)

    # 재생성 요청은 정확히 1회 — 오류 문구가 위반 필드를 짚는다.
    assert len(calls) == 2
    assert "strategy.entry_conditions[0].source_text" in calls[1]
    assert "입력 문장 전체" in calls[1]
    # 문장을 인용하는 안내·내부 분류 노출이 없다.
    joined = " ".join(result["notices"])
    assert "AI 관련주 중에서" not in joined and "이동평균" not in joined
    parsed = result["parsed"]
    assert parsed.entry_signals == [] and parsed.exit_signals == []
    # 사용자가 말한 설정은 전부 보존된다.
    assert (parsed.ranking_metric, parsed.ranking_lookback_days) == ("return", 60)
    assert parsed.stop_loss_pct == 15.0
    assert parsed.max_positions == 5
    assert parsed.rebalancing_period == "monthly"
    assert parsed.backtest_period == "3y"
    assert parsed.initial_capital == 10_000_000


def test_whole_input_quote_regeneration_output_is_used():
    """재생성본이 위반을 고치면 그 출력을 쓴다 — 원출력의 질문(지어낸 조건에 대한 것)은
    되살리지 않는다(스키마 수리의 질문 복원은 형식 위반 재생성에 적용하지 않는다)."""
    fixed = json.loads(_WHOLE_INPUT_RAW_1330)
    fixed["strategy"]["entry_conditions"] = []
    fixed["clarification_questions"] = []
    chat, calls = _whole_input_chat(json.dumps(fixed, ensure_ascii=False))

    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret(_WHOLE_INPUT_SENTENCE)

    assert len(calls) == 2 and result.repair_attempts == 1
    assert result.intent.strategy.entry_conditions == []
    assert result.intent.clarification_questions == []
    assert result.intent.strategy.risk_management.stop_loss == 15


def test_format_regeneration_keeps_unrelated_condition_from_first_output():
    user_input = "PER 10 이하, PBR 1 이하인 종목 10개"
    first = _full_intent_dict(entry_conditions=[
        {"factor": "fundamental.per", "operator": "<=", "value": 10,
         "source_text": user_input},
        {"factor": "fundamental.pbr", "operator": "<=", "value": 1,
         "source_text": "PBR 1 이하"},
    ])
    repaired = _full_intent_dict(entry_conditions=[
        {"factor": "fundamental.per", "operator": "<=", "value": 10,
         "source_text": "PER 10 이하"},
    ])
    outputs = iter((json.dumps(first, ensure_ascii=False),
                    json.dumps(repaired, ensure_ascii=False)))
    calls = []

    def chat(_system, user, **_kw):
        calls.append(user)
        return next(outputs)

    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret(user_input)

    assert len(calls) == 2
    assert {(c.factor, c.value) for c in result.intent.strategy.entry_conditions} == {
        ("fundamental.per", 10), ("fundamental.pbr", 1),
    }


def test_format_regeneration_does_not_union_changed_same_factor_condition():
    user_input = "PER 10 이하 또는 PER 20 이상인 종목 10개"
    first = _full_intent_dict(entry_conditions=[
        {"factor": "fundamental.per", "operator": "<=", "value": 10,
         "source_text": user_input},
        {"factor": "fundamental.per", "operator": ">=", "value": 20,
         "source_text": "PER 20 이상"},
    ], entry_logic="OR")
    repaired = _full_intent_dict(entry_conditions=[
        {"factor": "fundamental.per", "operator": "<=", "value": 10,
         "source_text": "PER 10 이하"},
        {"factor": "fundamental.per", "operator": ">=", "value": 25,
         "source_text": "PER 20 이상"},
    ], entry_logic="OR")
    outputs = iter((json.dumps(first, ensure_ascii=False),
                    json.dumps(repaired, ensure_ascii=False)))

    def chat(_system, _user, **_kw):
        return next(outputs)

    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret(user_input)

    assert [c.value for c in result.intent.strategy.entry_conditions] == [10, 20]
    assert result.repair_attempts == 1


def test_format_regeneration_does_not_erase_unrelated_ranking():
    user_input = "PER 10 이하 중 60일 수익률 상위 10종목"
    first = _full_intent_dict(
        entry_conditions=[{"factor": "fundamental.per", "operator": "<=", "value": 10,
                           "source_text": user_input}],
        ranking=[{"metric": "ranking.return", "lookback_days": 60}],
    )
    repaired = _full_intent_dict(
        entry_conditions=[{"factor": "fundamental.per", "operator": "<=", "value": 10,
                           "source_text": "PER 10 이하"}],
        ranking=[],
    )
    outputs = iter((json.dumps(first, ensure_ascii=False),
                    json.dumps(repaired, ensure_ascii=False)))

    def chat(_system, _user, **_kw):
        return next(outputs)

    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret(user_input)

    assert [r.lookback_days for r in result.intent.strategy.ranking] == [60]


@pytest.mark.parametrize("risk,missing_field", [
    ({"partial_take_profits": [{"profit_percent": -5, "sell_percent": 50}]},
     "strategy.risk_management.partial_take_profits.0"),
    ({"position_sizing": {"method": "kelly", "kelly_fraction": 2}},
     "strategy.risk_management.position_sizing.kelly_fraction"),
])
def test_invalid_nested_risk_value_does_not_abort_other_conditions(risk, missing_field):
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.per", "operator": "<=", "value": 10,
             "source_text": "PER 10 이하"},
            {"factor": "fundamental.pbr", "operator": "<=", "value": 1,
             "source_text": "PBR 1 이하"},
        ],
        risk_management=risk,
    ))

    validated, report = run_validation(intent)
    parsed, _, _ = compile_partial(validated, report, "원문")

    assert report.status == "NEEDS_CLARIFICATION"
    assert report.errors and missing_field in report.missing_fields
    assert {f.metric for f in parsed.fundamental_filters} == {"per", "pbr"}


@pytest.mark.parametrize("tranches", [
    {"count": 1, "step_percent": 5},
    {"count": 3, "step_percent": 50},
    {"levels": [{"drop_percent": 100, "buy_percent": None}]},
])
def test_invalid_tranche_value_does_not_abort_other_conditions(tranches):
    intent = StrategyIntent.model_validate(_full_intent_dict(
        backtest={"entry_tranches": tranches},
    ))

    validated, report = run_validation(intent)
    parsed, _, _ = compile_partial(validated, report, "원문")

    assert report.status == "NEEDS_CLARIFICATION"
    assert report.errors
    assert [f.metric for f in parsed.fundamental_filters] == ["per"]


def test_whole_input_quote_regeneration_schema_failure_keeps_original_output():
    """재생성본이 스키마를 깨도 턴을 해석 실패로 만들지 않는다 — 스키마가 유효했던 원출력으로
    진행하고(위반 조건은 primary 가드가 뺀다), 재시도는 더 하지 않는다."""
    chat, calls = _whole_input_chat("no json here")

    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret(_WHOLE_INPUT_SENTENCE)

    assert len(calls) == 2 and result.repair_attempts == 1
    assert result.intent.strategy.portfolio.selection_count == 5
    assert len(result.intent.strategy.entry_conditions) == 1  # 제거는 primary 가드 소관


def _misfiled_raw(condition: dict) -> str:
    return json.dumps({"schema_version": "1.0", "intent": "CREATE_STRATEGY",
                       "strategy": {"entry_conditions": [condition]}}, ensure_ascii=False)


_MISFILED_SENTENCE = "매월 100만 원씩 매수합니다. 종가가 200일 이동평균선 아래에 있으면 200만 원을 매수합니다."
_MISFILED_QUOTE = "종가가 200일 이동평균선 아래에 있으면 200만 원을 매수합니다"


def test_misfiled_trading_value_condition_regenerates_once():
    """2026-09-21 실측 120B: "종가가 200일 이동평균선 아래에 있으면 200만 원을 매수합니다"를 거래대금
    200억 조건으로 냈다 — 이동평균 조건이 통째로 사라지고 거짓 미지원 안내가 나갔다. 인용이 다른 지표를
    이름으로 부르는 거래대금 조건은 형식 위반으로 1회 재생성한다(오류 문구가 필드와 부른 지표를 짚는다)."""
    calls: list = []
    fixed = _misfiled_raw({"factor": "technical.ma_crossover", "operator": "<",
                           "parameters": {"short_period": 1, "long_period": 200},
                           "source_text": _MISFILED_QUOTE})

    def chat(_system, user, **_kw):
        calls.append(user)
        return _misfiled_raw({"factor": "fundamental.trading_value", "operator": ">=", "value": 200,
                              "unit": "억원", "source_text": _MISFILED_QUOTE}) if len(calls) == 1 else fixed

    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret(_MISFILED_SENTENCE)

    assert len(calls) == 2 and result.repair_attempts == 1
    assert "strategy.entry_conditions[0]" in calls[1] and "technical.ma_crossover" in calls[1]
    cond = result.intent.strategy.entry_conditions[0]
    assert (cond.factor, cond.parameters["long_period"]) == ("technical.ma_crossover", 200)


@pytest.mark.parametrize("quote", [
    "거래대금이 50억 원 이상인",                 # 거래대금을 이름으로 부른다 — 어긋나지 않았다
    "S&P500 ETF를 100만 원씩 매수합니다",          # 어떤 지표도 부르지 않는다 — 대조할 근거가 없다
])
def test_trading_value_condition_without_a_rival_indicator_is_not_regenerated(quote):
    calls: list = []

    def chat(_system, user, **_kw):
        calls.append(user)
        return _misfiled_raw({"factor": "fundamental.trading_value", "operator": ">=", "value": 50,
                              "unit": "억원", "source_text": quote})

    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret(f"{quote} 종목")

    assert len(calls) == 1 and result.repair_attempts == 0


def test_whole_input_quote_shares_the_single_repair_budget():
    """스키마 수리로 예산(1회)을 이미 썼으면 형식 위반 재생성을 추가로 요청하지 않는다."""
    calls: list = []

    def chat(system, user, **_kw):
        calls.append(user)
        return "이건 JSON이 아닙니다" if len(calls) == 1 else _WHOLE_INPUT_RAW_1330

    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret(_WHOLE_INPUT_SENTENCE)

    assert len(calls) == 2 and result.repair_attempts == 1


# ── 빈 UNSUPPORTED_REQUEST 라벨 재생성(2026-09-20) ──────────────────────────────
# 120B가 미지원 개념이 대부분인 퀀트 전략 서술(잔차 회귀·달러 중립 롱숏·변동성 타깃)에
# `{"intent": "UNSUPPORTED_REQUEST"}`만 내 턴이 "해석하지 못했어요"로 끝났다(temperature=0 재현).
_BARE_LABEL_SENTENCE = (
    "매일 각 종목의 지난 60영업일 일간 수익률을 시장수익률에 회귀시켜 잔차를 구하고 z-score로 "
    "표준화해 시그널로 쓴다. 시그널 상위 50종목을 동일가중 매수, 하위 50종목을 동일가중 매도하여 "
    "달러 중립 포트폴리오를 구성한다. 다음 날 시가에 체결하며, 편도 거래비용 15bp를 적용한다."
)
_BARE_LABEL_RAW = '{"intent": "UNSUPPORTED_REQUEST"}'
_BARE_LABEL_UNSUPPORTED = [
    "매일 각 종목의 지난 60영업일 일간 수익률을 시장수익률에 회귀시켜 잔차를 구하고 z-score로 "
    "표준화해 시그널로 쓴다",
    "하위 50종목을 동일가중 매도하여 달러 중립 포트폴리오를 구성한다",
]


def _bare_label_regenerated() -> str:
    """재생성 응답 — 2026-09-20 120B 실측 출력의 형태(옮길 수 있는 설정은 필드에, 나머지는 미지원에)."""
    return json.dumps({
        "intent": "CREATE_STRATEGY",
        "strategy": {
            "universe": {"markets": ["KOSPI", "KOSDAQ"]},
            "portfolio": {"selection_count": 50, "weighting": "equal",
                          "rebalance_frequency": "daily"},
            "backtest": {"execution_timing": "next_open", "fee_rate": 0.15},
        },
        "unsupported_features": _BARE_LABEL_UNSUPPORTED,
        "confidence": 0.9,
    }, ensure_ascii=False)


def _bare_label_chat(first: str, regenerated: str):
    from strategy_conversation.interpreter import (
        condition_recall, contribution_plan_check, liquidity_exclusion_check,
    )

    calls: list = []

    def chat(system, user, **_kw):
        from strategy_conversation.interpreter import parse_evidence
        if system == parse_evidence.build_system_prompt():
            return '{"conditions":{"phrases":[]},"backtest":{"quote":null,"period":null}}'
        if system == condition_recall.build_system_prompt():
            return '{"phrases": []}'
        if system == condition_recall.build_period_system_prompt():
            return '{"quote": null, "period": null}'
        # 미지원 보고가 남은 턴은 적립식 판정도 부른다(2026-09-21) — 이 문장에는 계획이 없다.
        if system == contribution_plan_check.build_system_prompt():
            return '{"plan": null, "rules": [], "cash_reserve": {"stated": false}, "max_buy": {"percent": null}}'
        # 미지원 보고가 남은 턴은 유동성 제외 대조도 부른다(2026-10-07) — 이 문장의 보고는 유동성이 아니다.
        if system == liquidity_exclusion_check.build_system_prompt():
            return json.dumps({"items": [{"kind": "other"}] * user.count(". 구절:")})
        if user.lstrip().startswith('{"utterance"'):
            # 보조 판정(인용 대조·의미 대조 등) — 판정 없음(fail-open)으로 답해 호출 횟수에 섞이지 않게 한다.
            return "{}"
        calls.append(user)
        return first if len(calls) == 1 else regenerated

    return chat, calls


def test_bare_unsupported_request_regenerates_once_and_turn_proceeds(monkeypatch):
    """빈 라벨은 오류를 LLM에 되돌려 1회 재생성하고, 재생성본으로 턴이 진행된다 —
    "해석하지 못했어요"(None) 대신 반영된 설정 + 미지원 안내가 나간다."""
    import llm_backend
    from strategy_conversation import primary

    monkeypatch.setattr(llm_backend, "is_openrouter", lambda: False)
    chat, calls = _bare_label_chat(_BARE_LABEL_RAW, _bare_label_regenerated())
    monkeypatch.setattr(primary, "_interpreter_singleton",
                        StrategyInterpreter(chat_fn=chat, model="stub"))

    result = primary.run_primary_parse(_BARE_LABEL_SENTENCE)

    assert len(calls) == 2
    assert "unsupported_features가 비어 있습니다" in calls[1]
    assert result is not None
    parsed = result["parsed"]
    assert parsed.rebalancing_period == "daily"
    assert parsed.max_positions == 50
    assert parsed.execution_timing == "next_open"
    assert any("지원하지 않아" in notice for notice in result["notices"])


def test_bare_unsupported_request_still_bare_after_regeneration_is_returned_as_is():
    """재생성본도 빈 라벨이면 더 요청하지 않고 그대로 돌려준다(기존 해석 실패 안내 경로)."""
    chat, calls = _bare_label_chat(_BARE_LABEL_RAW, _BARE_LABEL_RAW)

    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret(_BARE_LABEL_SENTENCE)

    assert len(calls) == 2 and result.repair_attempts == 1
    assert result.intent.intent == "UNSUPPORTED_REQUEST" and result.intent.strategy is None


def test_bare_unsupported_request_regeneration_schema_failure_keeps_original_output():
    """재생성본이 스키마를 깨도 예외로 끝내지 않는다 — 원출력(빈 라벨)으로 진행한다."""
    chat, calls = _bare_label_chat(_BARE_LABEL_RAW, "no json here")

    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret(_BARE_LABEL_SENTENCE)

    assert len(calls) == 2 and result.repair_attempts == 1
    assert result.intent.intent == "UNSUPPORTED_REQUEST"


def test_unsupported_request_with_reported_features_is_not_regenerated():
    """무엇이 안 되는지 적은 UNSUPPORTED_REQUEST(역할 밖 행위 거절 포함)는 위반이 아니다."""
    raw = '{"intent": "UNSUPPORTED_REQUEST", "unsupported_features": ["stock_recommendation"]}'
    chat, calls = _bare_label_chat(raw, _bare_label_regenerated())

    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret("요즘 뭐 사면 좋아요?")

    assert len(calls) == 1 and result.repair_attempts == 0
    assert result.intent.intent == "UNSUPPORTED_REQUEST"


def test_bare_unsupported_request_on_modify_turn_is_not_regenerated():
    """수정 턴(초안 있음)은 대상이 아니다 — 실측·검증한 범위는 생성 턴뿐이다."""
    chat, calls = _bare_label_chat(_BARE_LABEL_RAW, _bare_label_regenerated())

    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret(
        "달러 중립으로 바꿔줘", draft={"universe": {"markets": ["KOSPI"]}})

    assert len(calls) == 1 and result.repair_attempts == 0


# 2026-10-28 사고 원출력 그대로 — 캔버스 블록 문장을 첫 턴으로 보냈더니 초안 없이 수정 패치만 냈다.
_DRAFTLESS_PATCH_SENTENCE = "투자 대상을 KOSPI로 해줘"
_DRAFTLESS_PATCH_RAW = json.dumps({
    "intent": "MODIFY_STRATEGY",
    "strategy": None,
    "patches": [{"op": "replace", "path": "/universe/markets", "value": ["KOSPI"],
                 "source_text": "투자 대상을 KOSPI로 해줘"}],
    "unsupported_features": [],
    "clarification_questions": [],
    "confidence": 0.95,
}, ensure_ascii=False)
_DRAFTLESS_PATCH_REGENERATED = json.dumps({
    "intent": "CREATE_STRATEGY",
    "strategy": {"universe": {"markets": ["KOSPI"], "source_text": "투자 대상을 KOSPI로"}},
    "patches": [],
    "unsupported_features": [],
    "clarification_questions": [],
    "confidence": 0.9,
}, ensure_ascii=False)


def test_draftless_patch_on_create_turn_regenerates_once_as_create():
    """초안 없는 턴의 MODIFY+patches(strategy 없음)는 오류를 LLM에 되돌려 1회 재생성한다."""
    chat, calls = _bare_label_chat(_DRAFTLESS_PATCH_RAW, _DRAFTLESS_PATCH_REGENERATED)

    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret(_DRAFTLESS_PATCH_SENTENCE)

    assert len(calls) == 2 and result.repair_attempts == 1
    assert "현재 전략 초안'이 없습니다" in calls[1]
    assert result.intent.intent == "CREATE_STRATEGY"
    assert result.intent.strategy is not None
    assert result.intent.strategy.universe.markets == ["KOSPI"]


def test_draftless_patch_regeneration_turn_is_not_interpretation_failure(monkeypatch):
    """재생성본으로 턴이 이어진다 — "해석하지 못했어요"(None) 대신 투자 대상이 반영된 결과가 나온다."""
    import llm_backend
    from strategy_conversation import primary

    monkeypatch.setattr(llm_backend, "is_openrouter", lambda: False)
    chat, calls = _bare_label_chat(_DRAFTLESS_PATCH_RAW, _DRAFTLESS_PATCH_REGENERATED)
    monkeypatch.setattr(primary, "_interpreter_singleton",
                        StrategyInterpreter(chat_fn=chat, model="stub"))

    result = primary.run_primary_parse(_DRAFTLESS_PATCH_SENTENCE)

    assert len(calls) == 2
    assert result is not None
    assert result["parsed"].universe == ["KOSPI"]


def test_draftless_patch_still_draftless_after_regeneration_is_returned_as_is():
    """재생성본도 같은 모양이면 더 요청하지 않는다(기존 해석 실패 안내 경로)."""
    chat, calls = _bare_label_chat(_DRAFTLESS_PATCH_RAW, _DRAFTLESS_PATCH_RAW)

    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret(_DRAFTLESS_PATCH_SENTENCE)

    assert len(calls) == 2 and result.repair_attempts == 1
    assert result.intent.intent == "MODIFY_STRATEGY" and result.intent.strategy is None


def test_patches_on_modify_turn_with_draft_are_not_regenerated():
    """초안이 있는 수정 턴의 patches는 정상 출력이다."""
    chat, calls = _bare_label_chat(_DRAFTLESS_PATCH_RAW, _DRAFTLESS_PATCH_REGENERATED)

    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret(
        _DRAFTLESS_PATCH_SENTENCE, draft={"universe": {"markets": ["KOSDAQ"]}})

    assert len(calls) == 1 and result.repair_attempts == 0
    assert result.intent.intent == "MODIFY_STRATEGY"


def test_fabrication_guard_drops_whole_input_quote_silently():
    """가드 단독: 입력 전체 인용 조건은 안내 없이 빠지고, 정상 인용 조건은 남는다."""
    from strategy_conversation.primary import _drop_fabricated_conditions

    intent = StrategyIntent.model_validate(json.loads(_WHOLE_INPUT_RAW_1330))
    intent.strategy.entry_conditions.append(
        intent.strategy.entry_conditions[0].model_copy(
            update={"factor": "technical.rsi", "source_text": "최근 60일 수익률이 높은"}))
    # 표기만 다른 입력(공백·대소문자)도 같은 문장이다 — 판정은 정규화 후 문자열 동일성뿐.
    notices = _drop_fabricated_conditions(intent, " " + _WHOLE_INPUT_SENTENCE.lower() + " ")

    assert notices == []
    assert [c.factor for c in intent.strategy.entry_conditions] == ["technical.rsi"]


# ── 다른 슬롯의 문구로 만들어진 매매 신호 차단(2026-08-18, 예시 73) ─────────────
# 2026-09-17 이관: 판정 근거가 어휘 정규식(`_MA_VOCAB_RE`·`_OTHER_SLOT_VOCAB_RE`)에서 조건 인용
# 대조(LLM)로 바뀌었다 — "이 인용이 이 조건을 말하나"를 조건마다 yes/no/unclear로 받고, 분명한
# no만 뺀다. 같은 날 첫 이관("인용이 어느 칸에 관한 말인가")은 9B가 정당한 이동평균 청산을
# 손절로 분류해 예시 67의 청산 조건을 지웠다(4/4) — 칸 분류가 아니라 조건 중심 질문으로 교정.
# 아래 테스트는 LLM 응답을 스텁으로 주고(네트워크 없음) 결정론이 enum 값만으로 분기하는지 본다.

def _stub_quote_verdicts(user_input, intent, reply):
    """조건 인용 대조를 스텁 LLM 응답으로 돌린다 — 대상 선정·파싱·검증까지 실제 코드를 탄다."""
    from strategy_conversation.interpreter.quote_check import (
        _CONFIRM_SYSTEM, check_quotes, conditions_to_check,
    )

    targets = conditions_to_check(intent.strategy)
    def chat(system, _user, **_kwargs):
        if system == _CONFIRM_SYSTEM:
            return json.dumps({"items": [item for item in json.loads(reply)["items"]
                                         if item == {"expresses": "no", "describes": "other"}]})
        return reply
    return check_quotes(user_input, targets, chat)


def _items(*pairs):
    return json.dumps({"items": [{"expresses": e, "describes": d} for e, d in pairs]})


def test_ma_condition_quoting_another_slot_is_dropped_with_notice():
    """사고: "최대 보유 기간은 25거래일"을 인용으로 달고 이동평균 청산 조건이 만들어졌다 —
    사용자가 요청하지 않은 매도 규칙이 붙는다. 인용이 입력에 실재하므로 출처 대조는
    통과하고, 값 대조도 숫자만 보므로 통과한다. LLM이 인용이 그 조건을 말하지 않는다(no)고
    답하면 빼면서 **안내**한다(침묵 제거는 모순)."""
    from strategy_conversation.primary import _drop_fabricated_conditions

    user_input = ("5일 EMA가 20일 EMA를 골든크로스하면 진입하고, 최대 보유 기간은 "
                  "25거래일로 설정해 주세요.")
    intent = _ma_intent(
        [{"factor": "technical.ema", "operator": "crosses_above", "value": None,
          "parameters": {"short_period": 5, "long_period": 20},
          "source_text": "5일 EMA가 20일 EMA를 골든크로스하면"}],
        [{"factor": "technical.ma_crossover", "operator": "crosses_below", "value": None,
          "parameters": {"short_period": 1, "long_period": 20},
          "source_text": "최대 보유 기간은 25거래일"}],
    )
    verdicts = _stub_quote_verdicts(
        user_input, intent, _items(("yes", "moving_average"), ("no", "other")))
    notices = _drop_fabricated_conditions(intent, user_input, verdicts)

    assert intent.strategy.exit_conditions == []
    assert any("매도 신호의 근거로 확인되지 않아" in n for n in notices)
    assert len(intent.strategy.entry_conditions) == 1


def test_entry_ma_quote_repeated_as_exit_is_removed_without_false_notice():
    """Example 49: a valid MA entry quote in a fabricated exit is already reflected."""
    from strategy_conversation.primary import _drop_fabricated_conditions

    user_input = ("MACD 골든크로스가 발생하면서 종가가 20일 이동평균선 위에 있을 때만 "
                  "매수하고, MACD 데드크로스가 나오면 매도해 주세요.")
    intent = _ma_intent(
        [{"factor": "technical.ma_crossover", "operator": "crosses_above",
          "parameters": {"short_period": 1, "long_period": 20},
          "source_text": "종가가 20일 이동평균선 위에 있을 때"}],
        [{"factor": "technical.ma_crossover", "operator": "crosses_below",
          "parameters": {"short_period": 1, "long_period": 20},
          "source_text": "20일 이동평균선 위에 있을 때"}],
    )
    verdicts = _stub_quote_verdicts(
        user_input, intent, _items(("yes", "moving_average"), ("no", "other")))

    notices = _drop_fabricated_conditions(intent, user_input, verdicts)

    assert len(intent.strategy.entry_conditions) == 1
    assert intent.strategy.exit_conditions == []
    assert notices == []


def test_invented_ma_exit_is_removed_when_batch_quote_check_fails():
    """Example 49: two source-only checks reject an exit invented from an MA entry."""
    from strategy_conversation.interpreter import quote_check
    from strategy_conversation.primary import _drop_fabricated_conditions

    user_input = ("MACD 골든크로스와 종가가 20일 이동평균선 위일 때만 매수하고, "
                  "MACD 데드크로스면 매도해 주세요.")
    intent = _ma_intent(
        [{"factor": "technical.ma_crossover", "operator": ">",
          "parameters": {"short_period": 1, "long_period": 20},
          "source_text": "종가가 20일 이동평균선 위일 때"}],
        [{"factor": "technical.ma_crossover", "operator": "crosses_below",
          "parameters": {"short_period": 1, "long_period": 20},
          "source_text": "20일 이동평균선 이탈 시"}],
    )
    systems = []

    def chat(system, _user, **_kwargs):
        systems.append(system)
        if system in (quote_check._ROLE_SYSTEM, quote_check._ROLE_CONFIRM_SYSTEM):
            assert "20일 이동평균선 이탈 시" not in _user
            return _items(("no", "other"))
        return '{"items":[]}'  # the original two-item batch failed

    verdicts = quote_check.check_quotes(
        user_input, quote_check.conditions_to_check(intent.strategy), chat)
    notices = _drop_fabricated_conditions(intent, user_input, verdicts)

    assert systems.count(quote_check._ROLE_SYSTEM) == 1
    assert systems.count(quote_check._ROLE_CONFIRM_SYSTEM) == 1
    assert len(intent.strategy.entry_conditions) == 1
    assert intent.strategy.exit_conditions == []
    assert notices == []


def test_stop_loss_quote_with_leading_value_is_dropped_from_exit_conditions():
    """사고(2026-09-16, 재표본 3/3): "데드크로스가 나오거나 **-8% 손절 시 매도**하는 전략"에서
    인터프리터가 손절 -8%를 제 칸에 정상 반영하면서 **동시에** 그 구절을 인용한
    `ma_crossover(1,20)` 청산 조건을 하나 더 냈다 — 화면에는 사용자가 말한 적 없는
    "종가가 20일선 하향 이탈"이 매도 조건으로 떴다.

    종전 어휘 정규식은 '손절→숫자' 한 방향만 봐서 놓쳤다(어순 문제). 이관 후에는 LLM이
    "이 인용은 이 조건을 말하지 않는다"고 답한 것이 근거다 — 어순·표기와 무관하다."""
    from strategy_conversation.primary import _drop_fabricated_conditions

    user_input = ("전쟁 관련주 중에서 5일 이동평균선이 20일 이동평균선을 골든크로스하면 "
                  "매수하고, 데드크로스가 나오거나 -8% 손절 시 매도하는 전략을 만들어 주세요.")
    intent = _ma_intent(
        [{"factor": "technical.ma_crossover", "operator": "crosses_above", "value": None,
          "parameters": {"short_period": 5, "long_period": 20},
          "source_text": "5일 이동평균선이 20일 이동평균선을 골든크로스하면"}],
        [{"factor": "technical.ma_crossover", "operator": "crosses_below", "value": None,
          "parameters": {"short_period": 5, "long_period": 20},
          "source_text": "데드크로스가 나오거나"},
         {"factor": "technical.ma_crossover", "operator": "crosses_below", "value": None,
          "parameters": {"short_period": 1, "long_period": 20},
          "source_text": "-8% 손절 시 매도"}],
    )
    verdicts = _stub_quote_verdicts(user_input, intent, _items(
        ("yes", "moving_average"), ("yes", "moving_average"), ("no", "other")))
    notices = _drop_fabricated_conditions(intent, user_input, verdicts)

    # 데드크로스 청산은 살고, 손절 구절을 인용한 이중 생성분만 빠진다.
    assert [c.source_text for c in intent.strategy.exit_conditions] == ["데드크로스가 나오거나"]
    assert any("'-8% 손절 시 매도'는 매도 신호의 근거로 확인되지 않아" in n for n in notices)


def test_ma_exit_quoting_a_stop_loss_alongside_the_moving_average_survives():
    """가드의 경계 — "20일선 이탈 시 손절"은 손절 낱말이 있어도 이동평균 청산이다. LLM이
    "인용이 이 조건(종가가 20일 이동평균선을 아래로 교차하면 매도)을 말한다"고 답하면 남는다."""
    from strategy_conversation.primary import _drop_fabricated_conditions

    user_input = "20일선 이탈 시 손절하고 싶습니다. 최대 10종목으로 해주세요."
    intent = _ma_intent(
        [],
        [{"factor": "technical.ma_crossover", "operator": "crosses_below", "value": None,
          "parameters": {"short_period": 1, "long_period": 20},
          "source_text": "20일선 이탈 시 손절"}],
    )
    verdicts = _stub_quote_verdicts(user_input, intent, _items(("yes", "moving_average")))
    notices = _drop_fabricated_conditions(intent, user_input, verdicts)

    assert len(intent.strategy.exit_conditions) == 1 and notices == []


def test_qualitative_trend_mapping_survives_the_slot_guard():
    """'추세가 확실히 잡힌 종목만'처럼 정성 표현을 이동평균으로 매핑하는 것은 정당한
    해석이다(프롬프트 규칙 2) — 판단이 어렵다(unclear)는 답은 빼지 않는다. 자르면 이 가드가
    막으려던 조용한 소실을 스스로 일으킨다(가드의 경계, 실측 오탐)."""
    from strategy_conversation.primary import _drop_fabricated_conditions

    user_input = "추세가 확실히 잡힌 종목만 따라가고 싶습니다. 최대 10종목으로 해주세요."
    intent = _ma_intent([
        {"factor": "technical.ema", "operator": ">", "value": None,
         "parameters": {"short_period": 20, "long_period": 60},
         "source_text": "추세가 확실히 잡힌 종목만 따라가고"},
    ])
    verdicts = _stub_quote_verdicts(user_input, intent, _items(("unclear", "other")))
    notices = _drop_fabricated_conditions(intent, user_input, verdicts)

    assert len(intent.strategy.entry_conditions) == 1 and notices == []


def test_example67_dead_cross_exit_with_stop_loss_elsewhere_is_kept():
    """[회귀] 2026-09-17 9B 게이트 예시 67 "ETF 골든크로스 따라가기": 문장에 "손절 예시값 -8%"가
    함께 있을 때 칸 분류 질문은 "데드크로스가 나오면 매도"를 손절로 분류해 **실제 청산 조건을
    지웠다**(4/4). 조건 중심 질문에는 LLM이 yes로 답하고 조건이 남는다. 렌더링된 조건 문장이
    요청에 실리는지도 본다(조건을 보여주지 않으면 같은 오답이 난다)."""
    from strategy_conversation.interpreter.quote_check import check_quotes, conditions_to_check
    from strategy_conversation.primary import _drop_fabricated_conditions

    user_input = ("KODEX 200 같은 ETF에서 골든크로스가 나오면 매수하고 데드크로스가 나오면 매도, "
                  "손절 예시값 -8%로 설정해 주세요.")
    intent = _ma_intent(
        [{"factor": "concept.golden_cross", "operator": "crosses_above", "value": None,
          "source_text": "골든크로스가 나오면 매수"}],
        [{"factor": "technical.ma_crossover", "operator": "crosses_below", "value": None,
          "parameters": {"short_period": 5, "long_period": 20},
          "source_text": "데드크로스가 나오면 매도"}],
    )
    sent: list = []

    def chat(_system, user, **_kw):
        sent.append(user)
        return _items(("yes", "moving_average"), ("yes", "moving_average"))

    verdicts = check_quotes(user_input, conditions_to_check(intent.strategy), chat)
    notices = _drop_fabricated_conditions(intent, user_input, verdicts)

    assert "매도 — 5일 이동평균선이 20일 이동평균선을 아래로 교차하면" in sent[0]
    assert "매수 — 골든크로스" in sent[0]
    assert len(intent.strategy.exit_conditions) == 1 and notices == []


def test_example53_no_verdict_about_a_moving_average_quote_keeps_the_condition():
    """[회귀] 2026-09-19 120B 게이트 예시 53 "EMA 정배열 눌림 재진입": 조건 인용 대조의 no만으로
    조건을 빼서, 멀쩡한 "20일 EMA를 이탈하면 청산"과 "종가가 5일 EMA를 회복하는 시점"이
    "이동평균 조건이 아니어서"라는 **거짓 안내**와 함께 지워졌다(4회 중 2회 — 청산 규칙 통째
    소실). 트레이스 재생에서 120B의 거짓 no는 대부분 인용이 이동평균을 말한다(moving_average)는
    답과 함께 나왔다(세부 불일치 — 104건 중 17건 오제거). no이면서 인용이 다른 것(other — 설정
    문구)을 말한다고 답했을 때만 뺀다(재생 오제거 1/104)."""
    from strategy_conversation.primary import _drop_fabricated_conditions

    user_input = ("KOSDAQ에서 20일 EMA가 60일 EMA 위에 있는 정배열 상태에서 종가가 5일 EMA를 "
                  "회복하는 시점에 매수하고 싶습니다. 20일 EMA를 이탈하면 청산하고, 보유는 최대 "
                  "25거래일, 8종목, 손절 -6%로 부탁드립니다.")
    intent = _ma_intent(
        [{"factor": "technical.ema", "operator": ">", "value": None,
          "parameters": {"short_period": 20, "long_period": 60},
          "source_text": "20일 EMA가 60일 EMA 위에 있는 정배열 상태"},
         {"factor": "technical.ema", "operator": "crosses_above", "value": None,
          "parameters": {"short_period": 5, "long_period": 20},
          "source_text": "종가가 5일 EMA를 회복하는 시점"}],
        [{"factor": "technical.ema", "operator": "crosses_below", "value": None,
          "parameters": {"short_period": 1, "long_period": 20},
          "source_text": "20일 EMA를 이탈하면 청산"}],
    )
    verdicts = _stub_quote_verdicts(user_input, intent, _items(
        ("yes", "moving_average"), ("no", "moving_average"), ("no", "moving_average")))
    notices = _drop_fabricated_conditions(intent, user_input, verdicts)

    assert len(intent.strategy.entry_conditions) == 2
    assert [c.source_text for c in intent.strategy.exit_conditions] == ["20일 EMA를 이탈하면 청산"]
    assert notices == []

    # 인용이 신고가 돌파(교정 대상)·볼린저를 말한다는 no도 빼지 않는다
    for describes in ("new_high_breakout", "bollinger"):
        verdicts = _stub_quote_verdicts(user_input, intent, _items(
            ("yes", "moving_average"), ("no", describes), ("no", describes)))
        assert _drop_fabricated_conditions(intent, user_input, verdicts) == []


def test_fabricated_ma_conditions_quoting_holdings_and_stop_loss_are_dropped():
    """[회귀] 2026-09-17 AI 관련주 문장 — 설정 문구("5종목"·"-15% 손절")를 인용으로 단 지어낸
    이동평균 조건은 LLM이 no로 답하면 빠진다. 긴 인용은 따옴표로 되돌려주지 않는다(25자 상한)."""
    from strategy_conversation.primary import _drop_fabricated_conditions

    user_input = _WHOLE_INPUT_SENTENCE
    long_quote = "최근 60일 수익률이 높은 5종목을 매달 갈아타고, -15% 손절하는"
    intent = _ma_intent(
        [{"factor": "technical.ma_crossover", "operator": "crosses_above", "value": None,
          "parameters": {"short_period": 1, "long_period": 20}, "source_text": "5종목"}],
        [{"factor": "technical.ma_crossover", "operator": "crosses_below", "value": None,
          "parameters": {"short_period": 1, "long_period": 20}, "source_text": long_quote}],
    )
    verdicts = _stub_quote_verdicts(user_input, intent, _items(("no", "other"), ("no", "other")))
    notices = _drop_fabricated_conditions(intent, user_input, verdicts)

    assert intent.strategy.entry_conditions == [] and intent.strategy.exit_conditions == []
    assert any("'5종목'" in n for n in notices)
    assert not any(long_quote in n for n in notices)
    assert any("일부 표현은 매도 신호의 근거로 확인되지 않아" in n for n in notices)


def test_quote_check_failure_or_unclear_is_fail_open():
    """조건 인용 대조 실패(호출 오류·JSON 불성립·항목 수 불일치)는 **판정 없음**, enum 밖 값·
    unclear는 그 조건만 판정 없음이다 — 다른 설정 문구 가드도 신고가 교정도 동작하지 않고
    인터프리터 출력이 그대로 남는다. 어휘 정규식으로 되돌아가지 않는다(fail-open)."""
    from strategy_conversation.interpreter.quote_check import check_quotes, conditions_to_check
    from strategy_conversation.primary import (
        _drop_fabricated_conditions,
        _fill_deterministic_condition_params,
    )

    user_input = "박스 상단을 돌파하면 매수, 데드크로스가 나오거나 -8% 손절 시 매도"

    def _intent():
        return _ma_intent(
            [{"factor": "technical.ma_crossover", "operator": "crosses_above", "value": None,
              "source_text": "박스 상단을 돌파하면 매수"}],
            [{"factor": "technical.ma_crossover", "operator": "crosses_below", "value": None,
              "parameters": {"short_period": 1, "long_period": 20},
              "source_text": "-8% 손절 시 매도"}],
        )

    def _raises(*_a, **_k):
        raise OSError("upstream 502")

    probe = _intent()
    targets = conditions_to_check(probe.strategy)
    assert check_quotes(user_input, targets, _raises) is None
    assert check_quotes(user_input, targets, lambda *_a, **_k: "no json") is None
    assert check_quotes(user_input, targets, lambda *_a, **_k: _items(("no", "other"))) is None

    for reply in (None, _items(("maybe", "breakout"), ("unclear", "other"))):
        intent = _intent()
        verdicts = (None if reply is None else
                    check_quotes(user_input, conditions_to_check(intent.strategy),
                                 lambda *_a, _r=reply, **_k: _r))
        _fill_deterministic_condition_params(intent, verdicts)
        notices = _drop_fabricated_conditions(intent, user_input, verdicts)
        assert intent.strategy.entry_conditions[0].factor == "technical.ma_crossover"
        assert len(intent.strategy.exit_conditions) == 1 and notices == []


def test_quote_check_is_requested_only_for_moving_average_and_bollinger_conditions():
    """호출 범위: 판정이 결과를 바꿀 수 있는 조건(이동평균 계열·볼린저)만 묻는다.
    그런 조건이 없으면 호출이 없고, 수정 레인은 이번 턴에 새로 들어온 조건만 묻는다."""
    from strategy_conversation.primary import _check_condition_quotes

    sent: list = []

    def chat(_system, user, **_kw):
        sent.append(user)
        return _items(("yes", "moving_average"), ("yes", "bollinger"))

    intent = StrategyIntent.model_validate(_full_intent_dict(entry_conditions=[
        {"factor": "fundamental.per", "operator": "<=", "value": 10, "source_text": "PER 10 이하"},
        {"factor": "technical.ma_crossover", "operator": "crosses_above",
         "source_text": "골든크로스가 나오면"},
        {"factor": "technical.bollinger_bands", "operator": "crosses_below",
         "parameters": {"period": 20}, "source_text": "볼린저 하단에 닿으면"},
    ]))
    verdicts = _check_condition_quotes(
        intent, "PER 10 이하, 골든크로스가 나오면, 볼린저 하단에 닿으면", chat)
    assert len(sent) == 1 and len(verdicts) == 2
    body = sent[0].split("[조건]")[1]
    assert "PER 10 이하" not in body
    assert "종가가 20일 볼린저 밴드를 아래로 교차하면" in body

    per_only = StrategyIntent.model_validate(_full_intent_dict())
    assert _check_condition_quotes(per_only, "PER 10 이하", chat) is None
    # 수정 레인: only에 든 조건만 — 이월 조건은 다시 묻지 않는다.
    assert _check_condition_quotes(intent, "원문", chat,
                                   only=[intent.strategy.entry_conditions[0]]) is None
    assert len(sent) == 1
    # chat 핸들이 없는 주입 스텁은 판정 없음으로 진행한다.
    assert _check_condition_quotes(intent, "원문", None) is None


def test_primary_parse_drops_stop_loss_quoted_ma_exit_via_quote_check(monkeypatch):
    """A fabricated exit is removed after the quote check and its confirmation agree."""
    import llm_backend
    from strategy_conversation import primary
    from strategy_conversation.interpreter import condition_recall, quote_check

    monkeypatch.setattr(llm_backend, "is_openrouter", lambda: False)
    user_input = ("코스피에서 5일 이동평균선이 20일 이동평균선을 골든크로스하면 매수하고, "
                  "데드크로스가 나오거나 -8% 손절 시 매도하는 전략")
    raw = json.dumps(_full_intent_dict(
        entry_conditions=[{"factor": "technical.ma_crossover", "operator": "crosses_above",
                           "parameters": {"short_period": 5, "long_period": 20},
                           "source_text": "5일 이동평균선이 20일 이동평균선을 골든크로스하면"}],
        exit_conditions=[{"factor": "technical.ma_crossover", "operator": "crosses_below",
                          "parameters": {"short_period": 5, "long_period": 20},
                          "source_text": "데드크로스가 나오거나"},
                         {"factor": "technical.ma_crossover", "operator": "crosses_below",
                          "parameters": {"short_period": 1, "long_period": 20},
                          "source_text": "-8% 손절 시 매도"}],
        backtest={"period": "3y"},
    ), ensure_ascii=False)
    check_calls: list = []

    def chat(system, user, **_kw):
        if system == quote_check.build_system_prompt():
            check_calls.append(user)
            return _items(("yes", "moving_average"), ("yes", "moving_average"), ("no", "other"))
        if system == quote_check._CONFIRM_SYSTEM:
            check_calls.append(user)
            assert "1. 조건:" in user and "2. 조건:" not in user
            return _items(("no", "other"))
        from strategy_conversation.interpreter import parse_evidence
        if system == parse_evidence.build_system_prompt():
            return '{"conditions":{"phrases":[]},"backtest":{"quote":null,"period":null}}'
        if system == condition_recall.build_system_prompt():
            return '{"phrases": []}'
        return raw

    monkeypatch.setattr(primary, "_interpreter_singleton",
                        StrategyInterpreter(chat_fn=chat, model="stub"))
    result = primary.run_primary_parse(user_input)

    assert len(check_calls) == 2
    assert len(result["parsed"].exit_signals) == 1
    assert any("-8% 손절 시 매도" in n for n in result["notices"])
    assert result["parsed"].stop_loss_pct == 8.0


def test_single_condition_whole_input_quote_is_not_a_format_violation():
    """결정 (a): 입력 전체 인용이 형식 위반인 것은 **같은 출력이 다른 칸도 채웠을 때만**이다.
    조건 하나뿐인 입력("20일선을 돌파하면 매수")은 정당한 인용이 곧 입력 전체라 재생성하지
    않고, 가드도 빼지 않는다. 다른 칸(손절)이 함께 나오면 같은 인용이 위반이 된다."""
    from strategy_conversation.primary import _drop_fabricated_conditions

    user_input = "20일선을 돌파하면 매수"
    cond = {"factor": "technical.ma_crossover", "operator": "crosses_above",
            "parameters": {"short_period": 1, "long_period": 20}, "source_text": user_input}
    single = {"intent": "CREATE_STRATEGY", "confidence": 0.9,
              "strategy": {"entry_conditions": [cond]}}
    calls: list = []

    def chat(_system, user, **_kw):
        calls.append(user)
        return json.dumps(single, ensure_ascii=False)

    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret(user_input)
    assert len(calls) == 1 and result.repair_attempts == 0
    assert _drop_fabricated_conditions(result.intent, user_input) == []
    assert len(result.intent.strategy.entry_conditions) == 1

    multi = json.loads(json.dumps(single))
    multi["strategy"]["risk_management"] = {"stop_loss": 8}
    calls.clear()
    result = StrategyInterpreter(
        chat_fn=lambda _s, u, **_k: calls.append(u) or json.dumps(multi, ensure_ascii=False),
        model="stub",
    ).interpret(user_input)
    assert len(calls) == 2 and result.repair_attempts == 1
    _drop_fabricated_conditions(result.intent, user_input)
    assert result.intent.strategy.entry_conditions == []


def test_prompt_routes_average_trading_value_to_the_screening_lane():
    """기간 평균 거래대금은 스크리닝 레인(fundamental)이라는 프롬프트 계약.

    사고(2026-08-18): "최근 20일 평균 거래대금이 30억 원 이상인 종목만 대상으로 …
    20일 신고가 돌파가 나오면 진입"에서 9B가 거래대금을 technical.trading_value로
    냈다(temperature 0 재현). 두 '20일'이 겹칠 때만 재현되고 돌파 기간을 50일로 바꾸면
    정상이었다 — 숫자 충돌로 두 조건을 같은 계열로 묶은 것이다. technical 레인은 당일
    하루치 거래대금 트리거라 20일 평균 스크리닝과 백테스트 의미가 다르고, 진입 신호
    배지에 내부 이름('trading_value')이 그대로 노출되는 표시 사고로도 이어졌다.
    산문 규칙만으로는 고쳐지지 않아(실측) 같은 형태의 예시 4-8을 프롬프트에 넣었다.
    """
    from strategy_conversation.interpreter.prompts import PROMPT_VERSION, build_system_prompt

    assert PROMPT_VERSION >= "4.0"
    prompt = build_system_prompt()
    # 가르치는 자리는 예시 4-3의 입력이다 — 별도 예시를 덧붙였더니 프롬프트가 길어져
    # 무관한 예시의 보유기간이 흔들렸다(2026-08-18 실측). 기존 예시 안에 숫자 충돌을
    # 심어 토큰을 늘리지 않고 형태로 가르친다.
    assert "최근 60일 평균 거래대금이 50억 원 이상인 종목만" in prompt
    # 2026-09-18: '언제나'가 금액 없는 평균 대비 비교('거래대금이 30일 평균보다 높은')까지 끌고 가
    # 120B가 거래대금 배수 대신 fundamental로 냈다 — 금액이 붙은 경우로 한정한다.
    assert "금액이 붙은 기간 평균 거래대금은 fundamental.trading_value" in prompt
    # 레인을 가르는 기준: 당일 하루치만 technical.
    assert "당일 하루치" in prompt


def test_max_hold_period_reported_unsupported_is_recovered():
    """[회귀] 지원되는 보유 기간이 미지원으로 신고되고 슬롯은 빈 모순을 인용대로 되돌린다.

    사고(2026-08-18): "손절 -7%, 보유 기간 상한 40거래일을 추가해 주세요"에서 9B가
    portfolio.hold_period_days를 비운 채 unsupported_features=['최대 보유 기간 40거래일']을
    냈다 — 사용자가 말한 조건이 사라지는 동시에 **지원되는 개념을 "지원하지 않는다"고**
    안내하게 된다. 문장 끝에 올 때만 재현되고 앞으로 옮기면 정상이라 어휘 문제가 아니며,
    프롬프트 보강 3회(미지원 목록 구분·규칙 5 표기 추가·직접 부정문)로도 이 위치는 남았다.
    판정 입력은 LLM이 스스로 낸 짧은 문자열이다(§ 3-2, 신고가 룩백 '인용이 이긴다'와 같은 자리).
    """
    from strategy_conversation.interpreter.models import StrategyIntent
    from strategy_conversation.primary import (
        _fill_deterministic_condition_params,
        _hold_days_from_unsupported_feature,
    )

    # 술어: 상한/최대만 인식하고 하한·다른 슬롯 표현은 건드리지 않는다.
    assert _hold_days_from_unsupported_feature("최대 보유 기간 40거래일") == 40
    assert _hold_days_from_unsupported_feature("보유 기간 상한 40거래일") == 40
    assert _hold_days_from_unsupported_feature("최대 보유 기간 3개월") == 63
    # 상한 낱말이 없어도 보유 기간이다(예시 55 — 같은 사고가 '지원하지 않아 반영하지
    # 못했어요'라는 틀린 안내로 나갔다).
    assert _hold_days_from_unsupported_feature("15거래일 정도만 보유") == 15
    assert _hold_days_from_unsupported_feature("3개월쯤 들고 가기") == 63
    # 하한은 실제 미지원이므로 건드리지 않는다.
    assert _hold_days_from_unsupported_feature("최소 보유 기간 3개월") is None
    assert _hold_days_from_unsupported_feature("3개월 이상 보유") is None
    assert _hold_days_from_unsupported_feature("보유 종목 최대 10개") is None
    assert _hold_days_from_unsupported_feature("분할 매도") is None
    assert _hold_days_from_unsupported_feature("장중 매매") is None

    data = _full_intent_dict()
    data["strategy"]["portfolio"]["hold_period_days"] = None
    data["unsupported_features"] = ["최대 보유 기간 40거래일", "분할 매도"]
    intent = StrategyIntent.model_validate(data)
    _fill_deterministic_condition_params(intent)
    assert intent.strategy.portfolio.hold_period_days == 40
    assert intent.unsupported_features == ["분할 매도"]

    # 하한(진짜 미지원)은 그대로 미지원으로 남고 슬롯도 비어 있어야 한다.
    data = _full_intent_dict()
    data["strategy"]["portfolio"]["hold_period_days"] = None
    data["unsupported_features"] = ["최소 보유 기간 40거래일"]
    intent = StrategyIntent.model_validate(data)
    _fill_deterministic_condition_params(intent)
    assert intent.strategy.portfolio.hold_period_days is None
    assert intent.unsupported_features == ["최소 보유 기간 40거래일"]

    # 이미 채워진 슬롯은 덮어쓰지 않는다.
    data = _full_intent_dict()
    data["strategy"]["portfolio"]["hold_period_days"] = 21
    data["unsupported_features"] = ["최대 보유 기간 40거래일"]
    intent = StrategyIntent.model_validate(data)
    _fill_deterministic_condition_params(intent)
    assert intent.strategy.portfolio.hold_period_days == 21


def _recall_intent(entry_conditions):
    from strategy_conversation.interpreter.models import StrategyIntent

    data = _full_intent_dict()
    data["strategy"]["entry_conditions"] = entry_conditions
    data["strategy"]["exit_conditions"] = []
    return StrategyIntent.model_validate(data)


def _stub_chat(reply: str):
    def chat(system_prompt, user_message, **kwargs):  # noqa: ANN001
        return reply

    return chat


def test_condition_recall_restores_entry_breakout_when_exit_uses_same_indicator():
    """[2026-10-07 예시 34, 120B 3/8] 1차 해석이 매수 '10일 고가 돌파'를 통째로 빠뜨렸는데, 매도
    '10일 저가 이탈'이 같은 신고가 돌파 지표라 회수 패스가 '이미 있음'으로 건너뛰었다(별칭에도
    '고가 돌파'가 없었다). 매수 칸 기준으로 대조해 되살리고, 매도 구절은 매수로 되살리지 않는다.
    인용 속 기간(10일)은 회수 뒤에도 같은 규칙으로 읽는다."""
    from strategy_conversation.interpreter.condition_recall import recover_missing_conditions
    from strategy_conversation.primary import _explicit_breakout_lookback

    user_input = ("KOSPI200 종목 중 ADX가 23 이상인 종목만 거래하고 싶습니다. 진입은 10일 고가 돌파 "
                  "시점으로 하고, 청산은 ADX 20 하향 이탈 또는 10일 저가 이탈 중 먼저 발생하는 조건으로 해주세요.")
    intent = _recall_intent([{"factor": "technical.adx", "operator": ">=", "value": 23,
                              "source_text": "ADX가 23 이상"}])
    intent.strategy.exit_conditions = [
        type(intent.strategy.entry_conditions[0])(
            factor="technical.breakout", operator="crosses_below",
            parameters={"lookback_period": 10}, source_text="10일 저가 이탈"),
    ]
    recovered = recover_missing_conditions(intent, user_input, _stub_chat(
        '{"phrases":["ADX가 23 이상","진입은 10일 고가 돌파 시점으로",'
        '"청산은 ADX 20 하향 이탈 또는 10일 저가 이탈 중 먼저 발생하는"]}'))
    assert recovered == ["technical.breakout"]
    restored = intent.strategy.entry_conditions[-1]
    assert (restored.factor, restored.source_text) == ("technical.breakout", "진입은 10일 고가 돌파 시점으로")
    assert _explicit_breakout_lookback(restored.source_text) == 10
    assert len(intent.strategy.exit_conditions) == 1


def test_condition_recall_pass_restores_dropped_conditions():
    """[회귀] 1차 해석이 밀어낸 조건을 2차 대조 패스가 되살린다.

    사고(2026-08-18): "…매출 성장률이 양호하고 PBR이 과도하게 높지 않은 기업만…"에서 9B가
    PBR을 통째로 빠뜨렸다 — 조건에도, 되묻기에도, 미지원 목록에도 없는 **조용한 소실**이다.
    순서를 바꾸면 둘 다 나오고 PBR만 남기면 이번엔 시가총액(숫자 조건)이 빠지므로, 특정
    지표가 아니라 나열된 조건 중 하나가 밀리는 현상이다. 프롬프트 규칙 보강은 무효였고
    (다른 예시의 조건을 밀어내는 부작용까지), num_ctx 32768도 동일했다.

    2차 패스는 **차집합 판단을 LLM에 시키지 않는다** — 1차 출력을 보여주고 "빠진 것"을
    물었더니 `{"missing": []}`로 답했다(실측). LLM은 '조건을 말한 구절 나열'만 하고 대조는
    결정론이 한다. 되살리는 조건은 네 가드를 모두 통과해야 한다: 입력 에코, 지표를 이름으로
    부른 구절, 이미 쓰인 근거 제외, registry가 아는 factor. 값은 만들지 않는다(MISSING).
    """
    from strategy_conversation.interpreter.condition_recall import recover_missing_conditions

    user_input = (
        "KOSDAQ 중 시가총액 2000억 원 이상 종목에서 PBR이 과도하게 높지 않은 기업만, "
        "최근 거래대금이 30일 평균보다 높은 경우만 진입. 추세가 확실히 잡힌 종목만요."
    )
    base = [{"factor": "fundamental.market_cap", "operator": ">=", "value": 2000,
             "source_text": "시가총액 2000억 원 이상"}]

    # ① 빠진 조건을 되살린다 — 값은 지어내지 않고 MISSING(되묻기 레인이 질문한다).
    intent = _recall_intent(base)
    recovered = recover_missing_conditions(
        intent, user_input,
        _stub_chat('{"phrases":["시가총액 2000억 원 이상","PBR이 과도하게 높지 않은"]}'),
    )
    assert recovered == ["fundamental.pbr"]
    restored = intent.strategy.entry_conditions[-1]
    assert (restored.factor, restored.value, restored.value_source) == (
        "fundamental.pbr", None, "MISSING")

    # ② 정성 표현을 새 지표로 매핑하지 않는다(대조 패스는 해석하는 자리가 아니다).
    intent = _recall_intent(base)
    assert recover_missing_conditions(
        intent, user_input, _stub_chat('{"phrases":["추세가 확실히 잡힌 종목만"]}')) == []

    # ③ 입력에 없는 구절(환각)은 버린다.
    intent = _recall_intent(base)
    assert recover_missing_conditions(
        intent, user_input, _stub_chat('{"phrases":["ROE가 15% 이상인 기업"]}')) == []

    # ④ 이미 어떤 조건의 근거로 쓰인 구절은 빠진 것이 아니다 — 결정론 보정이 지표를 바꾼
    #    조건(거래대금 평균 대비 → 거래량 급증)을 원래 지표로 되살리면 같은 문구가 두 조건이 된다.
    intent = _recall_intent(base + [{
        "factor": "technical.volume_spike", "operator": "crosses_above", "value": None,
        "source_text": "최근 거래대금이 30일 평균보다 높은 경우"}])
    assert recover_missing_conditions(
        intent, user_input,
        _stub_chat('{"phrases":["최근 거래대금이 30일 평균보다 높은 경우"]}')) == []

    # ⑤ 형식이 깨진 응답은 조용히 포기한다(보조 그물이 턴을 깨지 않는다).
    intent = _recall_intent(base)
    assert recover_missing_conditions(intent, user_input, _stub_chat("no json")) == []
    assert len(intent.strategy.entry_conditions) == 1


def test_backtest_period_recall_restores_a_dropped_period():
    """[회귀] 1차 해석이 빠뜨린 백테스트 기간을 회수 패스가 되살린다.

    사고(2026-09-16): "…손절은 -8%, 최대 5종목, 최근 1년, 초기 자본 1000만원으로
    백테스트해 주세요"에서 인터프리터가 **기간만** 빠뜨려(period=null) 사용자가 이미
    말한 값을 되묻기로 다시 답해야 했다(같은 문장 API 재표본에서는 5y로 뒤바뀌기도 했다).

    조건 회수와 같은 계약이다 — 판정은 LLM, 결정론은 ① 출처 대조 ② 정본 표기 정규화
    ③ 덮어쓰기 금지만 한다.
    """
    from strategy_conversation.interpreter.condition_recall import recover_backtest_period
    from strategy_conversation.interpreter.models import StrategyIntent

    user_input = ("전쟁 관련주 중에서 5일선이 20일선을 골든크로스하면 매수해 주세요. "
                  "손절은 -8%, 최대 5종목, 최근 1년, 초기 자본 1000만원으로 백테스트해 주세요.")

    def _intent(period=None):
        data = _full_intent_dict()
        data["strategy"]["backtest"] = {"period": period}
        return StrategyIntent.model_validate(data)

    # ① 되살린다 — 옮겨 적은 표기를 결정론 정규화(BacktestSpec)가 정본 버킷으로 맞춘다.
    intent = _intent()
    assert recover_backtest_period(
        intent, user_input,
        _stub_chat('{"quote":"최근 1년","period":"1y"}')) == "1y"
    assert intent.strategy.backtest.period == "1y"

    # ② 이미 값이 있으면 절대 덮어쓰지 않는다(회수는 빈 칸을 채우는 그물이다).
    intent = _intent("3y")
    assert recover_backtest_period(
        intent, user_input, _stub_chat('{"quote":"최근 1년","period":"1y"}')) is None
    assert intent.strategy.backtest.period == "3y"

    # ③ 입력에 없는 인용(환각)은 버린다 — 조건 회수와 같은 출처 대조.
    intent = _intent()
    assert recover_backtest_period(
        intent, user_input, _stub_chat('{"quote":"최근 5년","period":"5y"}')) is None
    assert intent.strategy.backtest.period is None

    # ④ 인용이 없으면 대조할 수 없으므로 채우지 않는다(되묻기가 정상 동작).
    intent = _intent()
    assert recover_backtest_period(
        intent, user_input, _stub_chat('{"quote":null,"period":"1y"}')) is None

    # ⑤ 버킷 밖 기간은 결정론이 날짜 창으로 바꾼다(<N>y 옮겨 적기 계약).
    intent = _intent()
    long_input = "전쟁 관련주 전략을 10년 데이터로 백테스트해 주세요."
    filled = recover_backtest_period(
        intent, long_input, _stub_chat('{"quote":"10년 데이터","period":"10y"}'))
    assert filled and intent.strategy.backtest.start_date
    assert intent.strategy.backtest.period is None  # 버킷이 아니라 명시 창으로 착지

    # ⑥ 형식이 깨진 응답은 조용히 포기한다(보조 그물이 턴을 깨지 않는다).
    intent = _intent()
    assert recover_backtest_period(intent, user_input, _stub_chat("no json")) is None
    assert intent.strategy.backtest.period is None


def test_backtest_period_recall_does_not_swallow_a_hold_period():
    """보유 기간을 백테스트 창으로 삼지 않는다.

    1년 미만 표기는 `_normalize_period`가 버려서 지표 기간·랭킹 산정 기간은 애초에 새지
    않지만, **1년 이상인 보유 기간**("최대 보유 2년")은 그 하한을 통과한다. 프롬프트의
    제외 규칙을 모델이 어기면 그대로 백테스트 창이 되므로 길이를 대조해 막는다
    (판정은 두 숫자 비교뿐 — 원문도 어휘도 보지 않는다)."""
    from strategy_conversation.interpreter.condition_recall import recover_backtest_period
    from strategy_conversation.interpreter.models import StrategyIntent

    user_input = "전쟁 관련주를 골든크로스에 사고, 최대 보유 기간은 2년으로 해주세요."

    def _intent(hold_days):
        data = _full_intent_dict()
        data["strategy"]["backtest"] = {"period": None}
        data["strategy"]["portfolio"] = {"hold_period_days": hold_days}
        return StrategyIntent.model_validate(data)

    # 2년 보유(504거래일)와 같은 길이면 채우지 않는다 — 되묻기가 묻는다.
    intent = _intent(504)
    assert recover_backtest_period(
        intent, user_input, _stub_chat('{"quote":"최대 보유 기간은 2년","period":"2y"}')) is None
    assert intent.strategy.backtest.period is None
    assert intent.strategy.backtest.start_date is None

    # 길이가 다르면 정상적으로 채운다(짧은 보유 + 긴 백테스트 창은 흔한 조합이다).
    both = "전쟁 관련주를 골든크로스에 사고, 20거래일 보유, 최근 3년으로 돌려주세요."
    intent = _intent(20)
    assert recover_backtest_period(
        intent, both, _stub_chat('{"quote":"최근 3년","period":"3y"}')) == "3y"


def test_amount_threshold_reconciled_from_quote():
    """④ 금액 검산: 9B가 영어 단위를 억 환산 없이 옮기면 인용이 이긴다.

    실측(2026-08-26, /us 영어 전수 게이트 57·58): "$50 billion"→value 50(500이어야 함),
    "$100 million"→value 100(1이어야 함). 프롬프트 4.1의 명시 환산 예시로도 고정되지
    않아, breakout lookback과 같은 인용 대조(§ 3-2)로 결정론 교정한다.
    """
    from strategy_conversation.primary import _fill_deterministic_condition_params

    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.market_cap", "operator": ">=", "value": 50,
             "unit": "억원", "source_text": "market cap of $50 billion or more"},
            {"factor": "fundamental.trading_value", "operator": ">=", "value": 100,
             "unit": "억원", "source_text": "daily trading value of $100 million or more"},
        ],
    ))
    _fill_deterministic_condition_params(intent)
    conds = intent.strategy.entry_conditions
    assert conds[0].value == 500.0
    assert conds[1].value == 1.0


def test_amount_threshold_kr_jo_drift_reconciled():
    """④ 금액 검산(한국어): '1조'를 100000(10조)으로 내는 자릿수 드리프트도 같은 자리에서
    교정된다(2026-08-18 사고 — 같은 문장이 프롬프트가 바뀔 때마다 10000↔100000을 오갔다)."""
    from strategy_conversation.primary import _fill_deterministic_condition_params

    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.market_cap", "operator": ">=", "value": 100000,
             "unit": "억원", "source_text": "시가총액 1조 원 이상"},
        ],
    ))
    _fill_deterministic_condition_params(intent)
    assert intent.strategy.entry_conditions[0].value == 10000.0


def test_amount_guard_leaves_correct_and_ambiguous_values():
    """④ 금액 검산의 불개입 조건: 값이 이미 맞으면 그대로, 인용에 금액 표기가 둘이면
    어느 쪽이 임계값인지 표기만으로 결정할 수 없으므로 판정하지 않는다. 퍼센트 지표는
    억원 지표가 아니므로 대상 밖이다("ROE 10%"의 10을 금액으로 읽지 않는다)."""
    from strategy_conversation.primary import _fill_deterministic_condition_params

    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.market_cap", "operator": ">=", "value": 500,
             "unit": "억원", "source_text": "시가총액 500억 달러 이상"},
            {"factor": "fundamental.trading_value", "operator": ">=", "value": 3000,
             "unit": "억원", "source_text": "3000억 이상 3조 이하"},
            {"factor": "fundamental.roe_or_gpa", "operator": ">=", "value": 10,
             "unit": "percent", "source_text": "ROE of 10% or higher"},
        ],
    ))
    _fill_deterministic_condition_params(intent)
    conds = intent.strategy.entry_conditions
    assert conds[0].value == 500.0   # 이미 정답 — 무개입
    assert conds[1].value == 3000.0  # 표기 2개 — 무개입
    assert conds[2].value == 10.0    # 억원 지표 아님 — 무개입


def test_amount_guard_fills_missing_value_from_quote():
    """④ 금액 검산: 인용에 금액이 명시됐는데 value가 비면 채운다(breakout lookback과
    동형) — 사용자가 이미 말한 값을 되묻는 헛질문을 막는다."""
    from strategy_conversation.primary import _fill_deterministic_condition_params

    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.trading_value", "operator": ">=", "value": None,
             "unit": "억원", "source_text": "거래대금 5천만 달러 이상"},
        ],
    ))
    _fill_deterministic_condition_params(intent)
    assert intent.strategy.entry_conditions[0].value == 0.5


def test_risk_quote_condition_relocated_to_risk_slot():
    """④-2 리스크 인용 오배치: 손절 선언 인용을 든 조건은 리스크 슬롯으로 옮긴다.

    실측(2026-08-26, /us 영어 게이트 83): "Set the stop-loss example value to -9%" 인용이
    fundamental.trading_value>=9 조건으로 나가고 stop_loss는 비었다 — 손절이 거래대금
    임계로 둔갑. 인용 선두가 리스크 선언일 때만 옮기고(보수 조건), 빈 슬롯에만 넣는다.
    """
    from strategy_conversation.primary import _fill_deterministic_condition_params

    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.trading_value", "operator": ">=", "value": 9,
             "unit": "억원", "source_text": "Set the stop-loss example value to -9%."},
        ],
        risk_management={"stop_loss": None},
    ))
    _fill_deterministic_condition_params(intent)
    assert intent.strategy.entry_conditions == []
    assert intent.strategy.risk_management.stop_loss == 9.0

    # 선두가 리스크 선언이 아니면(조건 서술 뒤 리스크 덧붙음) 옮기지 않는다 — 오폭 방지.
    intent2 = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.trading_value", "operator": ">=", "value": 100,
             "unit": "억원", "source_text": "거래대금 100억 이상, 손절 9%"},
        ],
        risk_management={"stop_loss": None},
    ))
    _fill_deterministic_condition_params(intent2)
    assert len(intent2.strategy.entry_conditions) == 1


def test_hold_rescue_reads_english_unsupported_quote():
    """⑤ 보유기간 구제의 영어 판: LLM이 영어로 신고한 보유 기간도 슬롯으로 옮긴다
    (2026-08-26, /us 영어 게이트 77: "holds for only 15 trading days" 소실)."""
    from strategy_conversation.primary import _hold_days_from_unsupported_feature

    assert _hold_days_from_unsupported_feature("hold for 15 trading days") == 15
    assert _hold_days_from_unsupported_feature("holding period of 6 months") == 126
    # 하한(최소 보유)은 실제 미지원 — 뒤집어 넣지 않는다.
    assert _hold_days_from_unsupported_feature("hold at least 3 months") is None


def test_unresolvable_rebalance_cleared_not_crashing():
    """해석 불가 리밸런싱 주기는 오류 안내와 함께 필드를 비운다 — 부분 컴파일 생존.

    실측(2026-08-26, /us 영어 게이트 41): LLM이 "every 2 weeks"를 biweekly로 정확히
    옮겼지만 검증기가 오류만 내고 값을 남겨, 부분 컴파일이 ParsedStrategy Literal에서
    크래시해 해석 실패(빈 전략)로 둔갑했다. 2주≠2개월 — 비슷한 지원 값으로 조용히
    바꾸지 않는다(임의 값 확정 금지). 별칭('분기별' 등)은 종전대로 정규화된다.
    """
    intent = StrategyIntent.model_validate(_full_intent_dict(
        portfolio={"selection_count": 8, "rebalance_frequency": "biweekly"},
    ))
    validated, report = run_validation(intent)
    assert validated.strategy.portfolio.rebalance_frequency is None
    assert any("biweekly" in e for e in report.errors)
    # 부분 컴파일이 크래시 없이 전략 골격을 유지한다(빈 전략 둔갑 방지).
    from strategy_conversation.compiler.strategy_compiler import compile_partial

    parsed, dropped, pending = compile_partial(
        validated, report, "top 8 by return, re-rank every 2 weeks")
    assert parsed.max_positions == 8


def test_breakout_quote_reclassifies_bollinger_condition():
    """신고가/박스권 인용의 볼린저 오분류 교정(§ 3-2 인용 판독).

    실측(2026-08-26, /us 게이트 27·69 — 한·영 공통): "break above its 20-day high"·
    "박스 상단 돌파" 인용이 bollinger_bands로 나갔다. 밴드와 박스권은 다른 개념이다.
    LLM이 인용을 볼린저라고 답한 조건(정당한 볼린저 조건)은 건드리지 않는다(2026-09-17 어휘
    정규식에서 조건 인용 대조로 이관 — 스텁 LLM 응답).
    """
    from strategy_conversation.primary import _fill_deterministic_condition_params

    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "technical.bollinger_bands", "operator": "crosses_above",
             "value": None, "source_text": "buy when it breaks above its 20-day high"},
            {"factor": "technical.bollinger_bands", "operator": "crosses_below",
             "value": None, "parameters": {"period": 20},
             "source_text": "볼린저 하단에 닿으면 매수"},
        ],
    ))
    verdicts = _stub_quote_verdicts(
        "buy when it breaks above its 20-day high", intent,
        _items(("no", "new_high_breakout"), ("yes", "bollinger")))
    _fill_deterministic_condition_params(intent, verdicts)
    conds = intent.strategy.entry_conditions
    assert conds[0].factor == "technical.breakout"
    assert conds[0].parameters.get("lookback_period") == 20.0  # EN "20-day high" 환산
    assert conds[1].factor == "technical.bollinger_bands"  # 볼린저 어휘 → 불개입


def test_breakout_quote_reclassifies_ma_condition_without_ma_vocab():
    """같은 드리프트의 ma_crossover 착지(KR 27 재파싱 실측): LLM이 '박스 상단 돌파' 인용을
    신고가·박스권 돌파라고 답하면 breakout으로 되돌린다. '20일선 돌파'(이동평균)는 불개입."""
    from strategy_conversation.primary import _fill_deterministic_condition_params

    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "technical.ma_crossover", "operator": "crosses_above",
             "value": None, "source_text": "박스 상단을 돌파하면 매수"},
            {"factor": "technical.ma_crossover", "operator": "crosses_above",
             "value": None, "parameters": {"short_period": 1, "long_period": 20},
             "source_text": "종가가 20일선을 위로 돌파하면"},
        ],
    ))
    verdicts = _stub_quote_verdicts(
        "박스 상단을 돌파하면 매수", intent,
        _items(("no", "new_high_breakout"), ("yes", "moving_average")))
    _fill_deterministic_condition_params(intent, verdicts)
    conds = intent.strategy.entry_conditions
    assert conds[0].factor == "technical.breakout"
    assert conds[1].factor == "technical.ma_crossover"


def test_20_day_low_exit_is_breakout_not_moving_average():
    """Example 6: a 20-day low is a price channel, never a 20-day MA."""
    from strategy_conversation.primary import _fill_deterministic_condition_params

    user_input = ("KOSPI 종목 중 20일 고점을 넘기는 날 매수하고 "
                  "20일 저가 아래로 내려오면 매도해 주세요.")
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "technical.breakout", "operator": "crosses_above",
             "parameters": {"lookback_period": 20},
             "source_text": "20일 고점을 넘기는 날 매수"}],
        exit_conditions=[
            {"factor": "technical.ma_crossover", "operator": "crosses_below",
             "parameters": {"short_period": 1, "long_period": 20},
             "source_text": "20일 저가 아래로 내려오면 매도"}],
    ))
    # 매수 신고가 돌파도 인용 대조 대상이다(그 밖의 기술 신호, 2026-10-30) — 항목은 매수·매도 순.
    verdicts = _stub_quote_verdicts(
        user_input, intent, _items(("yes", "new_high_breakout"), ("no", "new_high_breakout")))
    _fill_deterministic_condition_params(intent, verdicts)
    validated, report = run_validation(intent)
    parsed, dropped, _pending = compile_partial(validated, report, user_input)

    assert not dropped
    assert [(signal.indicator, signal.signal_type, signal.lookback_period)
            for signal in parsed.exit_signals] == [("breakout", "sell", 20)]


def test_unsupported_consecutive_rise_does_not_become_approximate_ma():
    """Example 12: the interpreter's unsupported report wins over its substitute."""
    from strategy_conversation.primary import _fill_deterministic_condition_params

    data = _full_intent_dict(entry_conditions=[
        {"factor": "technical.trading_value_ratio", "operator": ">", "value": 1,
         "source_text": "최근 거래대금이 증가하고"},
        {"factor": "technical.ma_crossover", "operator": ">",
         "parameters": {"short_period": 1, "long_period": 5},
         "source_text": "주가가 5거래일 연속 상승한", "approximated": True},
    ])
    data["unsupported_features"] = ["주가가 5거래일 연속 상승한"]
    intent = StrategyIntent.model_validate(data)

    _fill_deterministic_condition_params(intent)

    assert [c.factor for c in intent.strategy.entry_conditions] == [
        "technical.trading_value_ratio"]
    assert intent.unsupported_features == ["주가가 5거래일 연속 상승한"]


def test_consecutive_rise_validates_and_compiles_as_own_signal():
    """Example 12: a five-day rise must reach the backtest as five close changes."""
    from engine.strategy_converter import to_backtest_request

    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "technical.consecutive_up", "operator": None, "value": None,
             "parameters": {"period": 5}, "source_text": "주가가 5거래일 연속 상승한"},
        ],
    ))
    validated, report = run_validation(intent)
    parsed, dropped, pending = compile_partial(validated, report, "주가가 5거래일 연속 상승한 종목 매수")

    assert not dropped and not pending
    assert [(s.indicator, s.period) for s in parsed.entry_signals] == [("consecutive_up", 5)]
    request = to_backtest_request(parsed, resolve_symbols=False)
    assert any(c["id"] == "consecutive_up" and c["params"]["period"] == 5
               for c in request["entry"]["conditions"])


def test_consecutive_rise_without_day_count_needs_clarification():
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "technical.consecutive_up", "operator": None, "value": None,
             "source_text": "주가가 연속 상승한"},
        ],
    ))
    _validated, report = run_validation(intent)

    assert any("parameters.period" in field for field in report.missing_fields)


def test_consecutive_fall_validates_and_compiles_as_own_signal():
    """엔진 v16.42: 'N거래일 연속 하락'은 연속 상승의 거울이 아니라 자기 신호로 백테스트까지 간다."""
    from engine.strategy_converter import to_backtest_request

    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "technical.consecutive_down", "operator": None, "value": None,
             "parameters": {"period": 3}, "source_text": "3거래일 연속 하락한"},
        ],
    ))
    validated, report = run_validation(intent)
    parsed, dropped, pending = compile_partial(validated, report, "3거래일 연속 하락한 종목 매수")

    assert not dropped and not pending
    assert [(s.indicator, s.period) for s in parsed.entry_signals] == [("consecutive_down", 3)]
    request = to_backtest_request(parsed, resolve_symbols=False)
    assert any(c["id"] == "consecutive_down" and c["params"]["period"] == 3
               for c in request["entry"]["conditions"])


def test_consecutive_fall_without_day_count_needs_clarification():
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "technical.consecutive_down", "operator": None, "value": None,
             "source_text": "연속 하락한"},
        ],
    ))
    _validated, report = run_validation(intent)

    assert any("parameters.period" in field for field in report.missing_fields)


def test_monthly_rebalance_cannot_recover_unstated_contribution_plan(monkeypatch):
    """Example 18: monthly rebalancing is not a monthly cash contribution."""
    from strategy_conversation import primary
    from strategy_conversation.interpreter import contribution_plan_check

    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.trading_value", "operator": ">=", "value": 30,
             "unit": "억원", "parameters": {"period": 20},
             "source_text": "최근 20일 평균 거래대금이 30억 원 이상인"}],
    ))
    monkeypatch.setattr(
        contribution_plan_check, "check_contribution_plan",
        lambda *_args, **_kwargs: contribution_plan_check.PlanVerdict(
            plan_quote="월간 리밸런싱", plan_period="monthly"),
    )

    primary._resolve_contribution_plan(
        intent, "최근 20일 평균 거래대금 30억 원 이상, 월간 리밸런싱", lambda *_a, **_k: "")
    _validated, report = run_validation(intent)

    assert intent.strategy.backtest.contribution_amount is None
    assert intent.strategy.backtest.contribution_period is None
    assert not any("정액 적립식" in feature for feature in report.unsupported_features)


def test_modify_primary_reports_unknown_symbol_name_instead_of_uninterpreted(monkeypatch):
    """[2026-08-29 회귀] 발화에 실재하는 종목명을 registry가 못 풀면(구 사명·미등록),
    환각 게이트가 패치를 버리고 "전략 변경으로 해석하지 못해"라고 답해 원인이 감춰졌다.
    분명히 종목을 말한 사용자에게는 **그 이름을 못 찾았다**고 알려야 한다(전략은 무변경).
    """
    from strategy_conversation.primary import run_primary_modification

    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.9,
        "patches": [{"op": "add", "path": "/universe/symbols/-",
                     "value": "없는회사이름입니다",
                     "source_text": "없는회사이름입니다 종목을 추가해줘"}],
    })
    prev = _rich_parsed().model_dump()
    result = run_primary_modification("없는회사이름입니다 종목을 추가해줘", prev)
    assert result is not None
    assert result["interpreter"]["mode"] == "primary_modify_rejected_patches"
    notice = " ".join(result["notices"])
    assert "없는회사이름입니다" in notice
    assert "해석하지 못해" not in notice
    # 전략은 임의로 바뀌지 않는다
    assert result["parsed"].target_symbols == _rich_parsed().target_symbols


def test_modify_primary_keeps_generic_notice_for_fabricated_symbol(monkeypatch):
    """발화에 없는 이름을 모델이 지어낸 경우는 여전히 환각이다 — 그 이름을 사용자에게
    되읽어 주면 안 되므로 일반 미해석 안내를 유지한다."""
    from strategy_conversation.primary import run_primary_modification

    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.9,
        "patches": [{"op": "add", "path": "/universe/symbols/-",
                     "value": "없는회사이름입니다", "source_text": "다른 예는 없어?"}],
    })
    result = run_primary_modification("다른 예는 없어?", _rich_parsed().model_dump())
    assert result is not None
    assert result["interpreter"]["mode"] == "primary_modify_rejected_patches"
    notice = " ".join(result["notices"])
    assert "없는회사이름입니다" not in notice
    assert "해석하지 못해" in notice


def test_modify_primary_adds_former_named_stock(monkeypatch):
    """구 사명으로 부른 종목 추가가 지정 종목 합집합으로 반영된다(2026-08-29 사고 경로)."""
    from strategy_conversation.primary import run_primary_modification

    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.9,
        "patches": [{"op": "add", "path": "/universe/symbols/-", "value": "제이콘텐트리",
                     "source_text": "제이콘텐트리 종목을 추가해줘"}],
    })
    prev = _rich_parsed().model_dump()
    prev["target_symbols"] = ["093320", "035760"]
    result = run_primary_modification("제이콘텐트리 종목을 추가해줘", prev)
    assert result is not None
    assert result["parsed"].target_symbols == ["093320", "035760", "036420"]


def test_renamed_symbol_notice_tells_user_the_name_changed(monkeypatch):
    """구 사명으로 종목을 담으면 **이름이 바뀌었다는 사실**을 알린다(2026-08-29 사용자 요청).
    요약 카드에는 현재 등록명만 뜨므로, 말하지 않으면 다른 종목이 담긴 것처럼 보인다."""
    from strategy_conversation.primary import run_primary_modification

    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.9,
        "patches": [{"op": "add", "path": "/universe/symbols/-", "value": "제이콘텐트리",
                     "source_text": "제이콘텐트리 추가 해줘"}],
    })
    prev = _rich_parsed().model_dump()
    prev["target_symbols"] = ["093320"]
    result = run_primary_modification("제이콘텐트리 추가 해줘", prev)
    assert result is not None
    assert result["parsed"].target_symbols == ["093320", "036420"]
    notice = " ".join(result["notices"])
    assert "제이콘텐트리" in notice and "콘텐트리중앙(036420)" in notice


def test_current_name_symbol_gets_no_rename_notice(monkeypatch):
    """현재 등록명으로 부른 종목에는 이름 변경 안내를 붙이지 않는다(불필요한 잡음 금지)."""
    from strategy_conversation.primary import run_primary_modification

    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "status": "READY", "confidence": 0.9,
        "patches": [{"op": "add", "path": "/universe/symbols/-", "value": "콘텐트리중앙",
                     "source_text": "콘텐트리중앙 추가 해줘"}],
    })
    prev = _rich_parsed().model_dump()
    prev["target_symbols"] = ["093320"]
    result = run_primary_modification("콘텐트리중앙 추가 해줘", prev)
    assert result is not None
    assert result["parsed"].target_symbols == ["093320", "036420"]
    assert not any("이름이 바뀐" in n for n in result["notices"])


def test_rename_notice_skips_symbols_pulled_in_by_theme_expansion():
    """테마·업종 전개로 따라 들어온 종목은 안내 대상이 아니다 — 사용자가 그 이름을
    부르지 않았으므로 설명할 것이 없다."""
    from strategy_conversation.primary import _renamed_symbol_notices

    # 사용자가 부른 이름이 아니라 코드로만 들어온 경우
    assert _renamed_symbol_notices(["036420"], ["036420"]) == []
    # 이름은 불렸지만 그 종목이 최종 유니버스에 없으면 알릴 것이 없다
    assert _renamed_symbol_notices(["제이콘텐트리"], ["005930"]) == []


# ─── 오실레이터 교차 연산자: 값 소실 없이 부등호로 정규화 (2026-09-02 KR 전수 QA 치명 1건) ──
# "청산은 ADX 20 하향 이탈"을 9B가 exit adx operator=crosses_below, value=null,
# parameters.lookback_period=20으로 냈다. 검증기는 허용 연산자 오류만 남기고, 컴파일러는
# 연산자·값을 조용히 버려 엔진 기본값(ADX ≥ 25 청산)으로 백테스트됐다 — 질문도 안내도
# 없이 말한 값이 반대 방향 기본값으로 바뀌는 침묵 왜곡.


def test_oscillator_cross_operator_normalized_to_comparison():
    intent = StrategyIntent.model_validate(_full_intent_dict(
        exit_conditions=[
            {"factor": "technical.adx", "operator": "crosses_below", "value": 20,
             "source_text": "ADX 20 하향 이탈"},
            {"factor": "technical.rsi", "operator": "crosses_above", "value": 70,
             "source_text": "RSI 70 상향 돌파"},
        ],
    ))
    validated, report = run_validation(intent)
    ops = {c.factor: c.operator for c in validated.strategy.exit_conditions}
    assert ops == {"technical.adx": "<", "technical.rsi": ">"}
    assert not any("허용되지 않습니다" in e for e in report.errors)
    parsed = compile_strategy(validated, report, "원문")
    adx = next(s for s in parsed.exit_signals if s.indicator == "adx")
    assert (adx.operator, adx.value) == ("<", 20.0)


def test_oscillator_cross_operator_without_value_asks_instead_of_defaulting():
    # 실측 형태 그대로: 값이 lookback_period로 새고 value는 null — 값을 묻고, 조건은
    # 값 대기로 제외된다(엔진 기본값 확정 금지).
    intent = StrategyIntent.model_validate(_full_intent_dict(
        exit_conditions=[
            {"factor": "technical.adx", "operator": "crosses_below", "value": None,
             "parameters": {"lookback_period": 20}, "source_text": "ADX 20 하향 이탈"},
        ],
    ))
    validated, report = run_validation(intent)
    assert not report.is_valid
    assert any("ADX" in q.question and "기준값" in q.question
               for q in report.clarification_questions)
    parsed, dropped, pending = compile_partial(validated, report, "원문")
    assert not any(s.indicator == "adx" for s in parsed.exit_signals)
    assert [p["role"] for p in pending] == ["exit"]
    assert "ADX" in dropped[0]


def test_compile_technical_refuses_valueless_oscillator_signal():
    from strategy_conversation.compiler.strategy_compiler import (
        StrategyCompileError, _compile_technical,
    )

    for op in (None, "crosses_below"):
        with pytest.raises(StrategyCompileError):
            _compile_technical(
                StrategyCondition(factor="technical.adx", operator=op, value=20), "adx", "sell"
            )
    with pytest.raises(StrategyCompileError):
        _compile_technical(
            StrategyCondition(factor="technical.adx", operator="<", value=None), "adx", "sell"
        )
    # 이벤트형(볼린저·MACD)은 교차 연산자가 정상 표현이다 — 회귀 없음
    sig = _compile_technical(
        StrategyCondition(factor="technical.bollinger_bands", operator="crosses_below",
                          value=None), "bollinger_bands", "buy",
    )
    assert sig.indicator == "bollinger_bands"


# ─── RSI 임계선 재돌파 반등 (2026-10-05 예시 "PER·RSI 반등 조건") ──
# "RSI가 30 아래로 내려갔다가 다시 올라오는"을 120B가 5회 중 4회 crosses_above + value=null
# (30은 parameters.period로 새거나 소실)로 냈다. 엔진에는 반등 모드(rsi mode rebound)가
# 있는데 인터프리터 레인에 자리가 없어 교차가 '>'로 정규화되거나 기준값을 되물었다.


def test_rsi_entry_cross_compiles_to_engine_rebound():
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "technical.rsi", "operator": "crosses_above", "value": 30,
             "source_text": "RSI가 30 아래로 내려갔다가 다시 올라오는"},
        ],
    ))
    validated, report = run_validation(intent)
    assert validated.strategy.entry_conditions[0].operator == "crosses_above"
    assert not any("허용되지 않습니다" in e for e in report.errors)
    parsed = compile_strategy(validated, report, "원문")
    rsi = next(s for s in parsed.entry_signals if s.indicator == "rsi")
    assert (rsi.mode, rsi.value, rsi.signal_type) == ("rebound", 30.0, "buy")


def test_rsi_exit_rebound_and_opposite_direction_cross():
    intent = StrategyIntent.model_validate(_full_intent_dict(
        exit_conditions=[
            {"factor": "technical.rsi", "operator": "crosses_below", "value": 70,
             "source_text": "RSI가 70 위에 있다가 다시 내려오면 매도"},
        ],
    ))
    validated, report = run_validation(intent)
    parsed = compile_strategy(validated, report, "원문")
    rsi = next(s for s in parsed.exit_signals if s.indicator == "rsi")
    assert (rsi.mode, rsi.value) == ("rebound", 70.0)
    # 매수 칸의 하향 교차는 반등으로 표현할 수 없다 — 같은 방향의 수준 비교(종전 정규화)
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "technical.rsi", "operator": "crosses_below", "value": 30,
             "source_text": "RSI 30 하향 돌파 시 매수"},
        ],
    ))
    validated, _ = run_validation(intent)
    assert validated.strategy.entry_conditions[0].operator == "<"


def test_rsi_rebound_cross_without_value_asks():
    # 사고 원출력 그대로: 값이 period로 새고 value는 null — 엔진 기본값 없이 기준값을 묻는다
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "technical.rsi", "operator": "crosses_above", "value": None,
             "parameters": {"period": 30},
             "source_text": "RSI가 30 아래로 내려갔다가 다시 올라오는"},
        ],
    ))
    validated, report = run_validation(intent)
    assert not report.is_valid
    assert any("RSI" in q.question for q in report.clarification_questions)
    # 허용 연산자에 교차가 더해져도 '연산자·값 없는 RSI'는 종전대로 기준값을 묻는다
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[{"factor": "technical.rsi", "operator": None, "value": None,
                           "source_text": "RSI가 낮은"}],
    ))
    _, report = run_validation(intent)
    assert any("RSI" in q.question for q in report.clarification_questions)


def test_rsi_rebound_decompile_roundtrip():
    from engine.nl_parser import TechnicalSignal
    from strategy_conversation.compiler.strategy_compiler import _compile_technical
    from strategy_conversation.compiler.strategy_decompiler import _decompile_technical

    for signal_type, op, value in (("buy", "crosses_above", 30.0), ("sell", "crosses_below", 70.0)):
        sig = TechnicalSignal(indicator="rsi", signal_type=signal_type, period=14,
                              operator="<=" if signal_type == "buy" else ">=", value=value,
                              mode="rebound")
        cond = _decompile_technical(sig)
        assert (cond.operator, cond.value) == (op, value)
        assert _compile_technical(cond, "rsi", signal_type) == sig


# ─── 2026-09-08 예시 81: 청산절이 매수 칸에 앉아 상향 돌파 매수로 뒤집힌 사고 ────────────
# LLM(120B)이 "20일선 이탈 시 청산"을 technical.ma_crossover crosses_below(1/20)으로
# entry_conditions에 냈다(트레이스 원본). 재배치 ③은 개념명만 봐 지나쳤고 컴파일러는
# 연산자를 읽지 않아 buy(상향 돌파)를 붙였다 — 세 층을 각각 회귀로 고정한다.

def test_leaf_dead_cross_in_entry_relocated_to_empty_exit():
    from strategy_conversation.primary import _fill_deterministic_condition_params

    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.roe_or_gpa", "operator": ">=", "value": 10,
             "source_text": "ROE 10% 이상"},
            {"factor": "technical.ma_crossover", "operator": "crosses_below",
             "parameters": {"short_period": 1, "long_period": 20},
             "source_text": "20일선 이탈 시 청산"},
        ],
    ))
    _fill_deterministic_condition_params(intent)
    assert [c.factor for c in intent.strategy.entry_conditions] == ["fundamental.roe_or_gpa"]
    moved = intent.strategy.exit_conditions
    assert [(c.factor, c.operator) for c in moved] == [("technical.ma_crossover", "crosses_below")]
    assert moved[0].parameters == {"short_period": 1, "long_period": 20}


def test_leaf_dead_cross_entry_with_buy_cue_stays():
    # 역발상 진입("20일선 아래로 내려오면 매수")은 옮기지 않는다 — 영어 인용도 같은 자리다
    # (해석 레인은 KR/US 공유). 표현 불가 판정은 검증기·컴파일러가 안내로 알린다.
    from strategy_conversation.primary import _fill_deterministic_condition_params

    for quote in ("20일선 아래로 내려오면 매수", "buy when price crosses below the 20-day MA"):
        intent = StrategyIntent.model_validate(_full_intent_dict(
            entry_conditions=[
                {"factor": "technical.ma_crossover", "operator": "crosses_below",
                 "parameters": {"short_period": 1, "long_period": 20}, "source_text": quote},
            ],
        ))
        _fill_deterministic_condition_params(intent)
        assert [c.factor for c in intent.strategy.entry_conditions] == ["technical.ma_crossover"]
        assert intent.strategy.exit_conditions == []


def test_leaf_dead_cross_entry_kept_when_exit_present():
    # 청산이 이미 있으면 배치가 모호하지 않다 — 진입을 건드리지 않는다(개념 규칙과 동일).
    from strategy_conversation.primary import _fill_deterministic_condition_params

    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "technical.ema", "operator": "crosses_below",
             "parameters": {"short_period": 5, "long_period": 20}, "source_text": "EMA 데드크로스"},
        ],
        exit_conditions=[
            {"factor": "technical.ma_crossover", "operator": "crosses_below",
             "parameters": {"short_period": 1, "long_period": 20}, "source_text": "20일선 이탈 시 매도"},
        ],
    ))
    _fill_deterministic_condition_params(intent)
    assert [c.factor for c in intent.strategy.entry_conditions] == ["technical.ema"]
    assert [c.factor for c in intent.strategy.exit_conditions] == ["technical.ma_crossover"]


def test_compile_technical_refuses_cross_direction_against_role():
    # 엔진은 이동평균·EMA·MACD의 교차 방향을 signal_type으로만 정한다 — 매수 칸의
    # crosses_below, 매도 칸의 crosses_above는 표현 불가이므로 조용히 뒤집지 않고 던진다.
    from strategy_conversation.compiler.strategy_compiler import _compile_technical

    ma = StrategyCondition(factor="technical.ma_crossover", operator="crosses_below",
                           parameters={"short_period": 1, "long_period": 20})
    with pytest.raises(StrategyCompileError):
        _compile_technical(ma, "ma_crossover", "buy")
    up = StrategyCondition(factor="technical.ema", operator="crosses_above",
                           parameters={"short_period": 5, "long_period": 20})
    with pytest.raises(StrategyCompileError):
        _compile_technical(up, "ema", "sell")
    with pytest.raises(StrategyCompileError):
        _compile_technical(StrategyCondition(factor="technical.macd", operator="crosses_below"),
                           "macd", "buy")
    # 역할과 맞는 방향은 종전대로 컴파일된다
    sell = _compile_technical(ma, "ma_crossover", "sell")
    assert (sell.signal_type, sell.short_period, sell.long_period) == ("sell", 1, 20)
    buy = _compile_technical(up, "ema", "buy")
    assert buy.signal_type == "buy"
    # 볼린저 하단 이탈 매수는 정상 표현이다(방향이 역할로 고정되지 않는 지표) — 회귀 없음
    _compile_technical(StrategyCondition(factor="technical.bollinger_bands",
                                         operator="crosses_below"), "bollinger_bands", "buy")


def test_validator_flags_cross_direction_against_role_for_partial_compile():
    # 검증기가 에러를 남기지 않으면 READY→전량 컴파일이 전략 전체를 던져 '해석 실패'로
    # 강등된다(청산 역할 규칙과 같은 이유). 에러 → 부분 컴파일이 그 조건만 제외+안내.
    intent = StrategyIntent.model_validate(_full_intent_dict(
        entry_conditions=[
            {"factor": "fundamental.per", "operator": "<=", "value": 10, "source_text": "PER 10 이하"},
            {"factor": "technical.ma_crossover", "operator": "crosses_below",
             "parameters": {"short_period": 1, "long_period": 20},
             "source_text": "20일선 아래로 내려오면 매수"},
        ],
    ))
    validated, report = run_validation(intent)
    assert not report.is_valid
    assert any("교차 방향" in e for e in report.errors)
    parsed, dropped, pending = compile_partial(validated, report, "테스트")
    assert [f.metric for f in parsed.fundamental_filters] == ["per"]
    assert parsed.entry_signals == []
    assert dropped == ["이동평균 크로스오버"]
    assert pending == []  # 값 문제가 아니라 표현 불가 — '값 대기'로 안내되지 않는다


def test_prompt_example_4_3_places_trailing_exit_clause_in_exit_conditions():
    """5.1 — 단계 서술('먼저 적용하고 → 그중') 예시에 청산절을 함께 실어 형태로 보인다.
    종전 예시는 청산절 없이 '세 조건 모두 entry_conditions'만 말해, 같은 문형 뒤에 붙은
    '20일선 이탈 시 청산'까지 entry로 따라 들어갔다(업종을 바꿔도 2/2 재현, 단계 문형만
    빼면 2/2 정상)."""
    from strategy_conversation.interpreter.prompts import PROMPT_VERSION, build_system_prompt

    assert PROMPT_VERSION >= "5.1"
    prompt = build_system_prompt()
    start = prompt.index("## 예시 4-3")
    section = prompt[start:prompt.index("## 예시 4-4")]
    assert "20일선 이탈 시 청산해 주세요" in section
    assert '"operator":"crosses_below"' in section
    assert '"source_text":"20일선 이탈 시 청산"' in section
    assert "exit_conditions에 둡니다" in section


def test_modify_primary_applies_fee_and_slippage_patches(monkeypatch):
    """2026-09-14: "슬리피지를 0.1%로 바꿔줘" 같은 수정 턴이 끝까지 값을 옮기는지 — 인터프리터
    패치(/backtest/fee_rate·slippage_rate) → 컴파일 → ParsedStrategy. 종전에는 결정적 보정이
    원문의 '슬리피지' 낱말만 보고 기본값 0.05로 되돌려 패치가 무효였다."""
    from strategy_conversation.primary import run_primary_modification

    utter = "수수료를 0.03%로, 슬리피지를 0.1%로 바꿔줘"
    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY",
        "status": "READY",
        "confidence": 0.95,
        "patches": [
            {"op": "replace", "path": "/backtest/fee_rate", "value": 0.03,
             "source_text": "수수료를 0.03%로"},
            {"op": "replace", "path": "/backtest/slippage_rate", "value": 0.1,
             "source_text": "슬리피지를 0.1%로 바꿔줘"},
        ],
    })
    prev = _rich_parsed()
    prev.fee_rate, prev.slippage_rate = 0.015, 0.05
    result = run_primary_modification(utter, prev.model_dump())
    assert result is not None
    parsed = result["parsed"]
    assert (parsed.fee_rate, parsed.slippage_rate) == (0.03, 0.1)
    # 나머지 필드는 보존
    assert parsed.stop_loss_pct == 8.0
    assert parsed.max_positions == 15


def test_explicit_fields_include_trading_costs_only_when_spoken():
    """2026-09-14: 전략 요약의 '거래 비용' 행은 사용자가 말한 항목만 보인다 — 근거는
    인터프리터 출력의 non-null(수수료·슬리피지 기본값은 컴파일러가 물질화하므로 값의
    존재로는 알 수 없다)."""
    from strategy_conversation.response.provenance import (
        explicit_fields_from_patches, explicit_fields_from_spec,
    )

    data = _full_intent_dict()
    data["strategy"]["backtest"].update({"fee_rate": 0.1, "sell_tax_rate": 0.0})
    spec = StrategyIntent.model_validate(data).strategy
    fields = explicit_fields_from_spec(spec)
    assert "fee_rate" in fields and "sell_tax_rate" in fields
    assert "slippage_rate" not in fields   # 말하지 않았다(null)

    assert explicit_fields_from_patches([
        {"op": "replace", "path": "/backtest/slippage_rate", "value": 0.1},
    ]) == ["slippage_rate"]


def test_sell_tax_rate_roundtrips_compile_decompile():
    from strategy_conversation.compiler.strategy_compiler import compile_strategy
    from strategy_conversation.compiler.strategy_decompiler import decompile_strategy
    from strategy_conversation.interpreter.models import ValidationReport

    prev = _rich_parsed()
    prev.sell_tax_rate = 0.0
    spec = decompile_strategy(prev)
    assert spec.backtest.sell_tax_rate == 0.0
    intent = StrategyIntent(intent="CREATE_STRATEGY", strategy=spec, confidence=1.0)
    roundtrip = compile_strategy(intent, ValidationReport(is_valid=True, status="READY"), prev.description)
    assert roundtrip.sell_tax_rate == 0.0
    # 말하지 않은 거래세는 기본값을 물질화하지 않는다(None=시행일 기준 법정 세율)
    assert _rich_parsed().sell_tax_rate is None


def test_parameter_validator_bounds_sell_tax_rate():
    from strategy_conversation.validation.parameter_validator import validate_parameters

    data = _full_intent_dict()
    data["strategy"]["backtest"]["sell_tax_rate"] = 25.0
    errors = validate_parameters(StrategyIntent.model_validate(data))
    assert any("거래세율" in e for e in errors)
    data["strategy"]["backtest"]["sell_tax_rate"] = 0.0
    assert not any("거래세율" in e for e in validate_parameters(StrategyIntent.model_validate(data)))


def test_prompt_does_not_contradict_supported_minimum_holding_period():
    from strategy_conversation.interpreter.prompts import _OUTPUT_SHAPE, build_system_prompt

    prompt = build_system_prompt()
    assert '최소 N거래일 보유→portfolio.min_hold_period_days="Nd"' in prompt
    assert '최대 N거래일 보유→portfolio.hold_period_days="Nd"' in prompt
    assert "'최소 N개월 보유'·'최소 보유" not in prompt
    portfolio_keys = list(_OUTPUT_SHAPE["strategy"]["portfolio"])
    assert portfolio_keys.index("min_hold_period_days") == portfolio_keys.index("hold_period_days") - 1


def test_modify_holding_day_copy_preserves_unrelated_patch():
    """A 9B month-length guess must not replace an explicitly stated day count."""
    first = {
        "intent": "MODIFY_STRATEGY", "strategy": None,
        "patches": [
            {"op": "replace", "path": "/portfolio/hold_period_days", "value": 21,
             "source_text": "20일 보유 후 청산"},
            {"op": "replace", "path": "/portfolio/selection_count", "value": 8,
             "source_text": "8개 종목"},
        ],
        "unsupported_features": [], "clarification_questions": [],
    }
    checked = {"items": [{"id": "1", "quote": "20일 보유 후 청산",
                          "number_text": "20", "unit": "day"}]}
    outputs = iter((json.dumps(first, ensure_ascii=False),
                    json.dumps(checked, ensure_ascii=False)))
    calls = []

    def chat(system, user, **_kwargs):
        calls.append((system, user))
        return next(outputs)

    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret(
        "20일 보유 후 청산, 8개 종목", draft=StrategySpec().model_dump(),
    )

    assert [(p.path, p.value) for p in result.intent.patches] == [
        ("/portfolio/hold_period_days", 20),
        ("/portfolio/selection_count", 8),
    ]
    assert len(calls) == 2


def test_modify_holding_day_check_skips_reflected_value():
    first = {
        "intent": "MODIFY_STRATEGY", "strategy": None,
        "patches": [{"op": "replace", "path": "/portfolio/hold_period_days",
                     "value": 20, "source_text": "20일 보유 후 청산"}],
    }
    calls = []

    def chat(system, user, **_kwargs):
        calls.append((system, user))
        return json.dumps(first, ensure_ascii=False)

    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret(
        "20일 보유 후 청산", draft=StrategySpec().model_dump(),
    )

    assert result.intent.patches[0].value == 20
    assert len(calls) == 1


def test_modify_holding_day_check_accepts_korean_unit_in_llm_output():
    from strategy_conversation.interpreter.holding_period_check import reconcile_holding_days

    intent = StrategyIntent.model_validate({
        "intent": "MODIFY_STRATEGY", "strategy": None,
        "patches": [{"op": "replace", "path": "/portfolio/hold_period_days",
                     "value": 21, "source_text": "20일 보유 후 청산"}],
    })
    verdict = {"items": [{"id": "1", "quote": "20일 보유 후 청산",
                          "number_text": "20", "unit": "일"}]}

    checked = reconcile_holding_days(
        intent, "20일 보유 후 청산",
        lambda *_args, **_kwargs: json.dumps(verdict, ensure_ascii=False),
    )

    assert checked.patches[0].value == 20


def test_modify_holding_day_check_keeps_minimum_and_maximum_identity():
    from strategy_conversation.interpreter.holding_period_check import reconcile_holding_days

    intent = StrategyIntent.model_validate({
        "intent": "MODIFY_STRATEGY", "strategy": None,
        "patches": [
            {"op": "replace", "path": "/portfolio/min_hold_period_days",
             "value": 11, "source_text": "최소 10일 보유"},
            {"op": "replace", "path": "/portfolio/hold_period_days",
             "value": 21, "source_text": "최대 20일 보유"},
            {"op": "replace", "path": "/portfolio/selection_count",
             "value": 8, "source_text": "8종목"},
        ],
    })
    verdict = {"items": [
        {"id": "2", "quote": "최대 20일 보유", "number_text": "20", "unit": "일"},
        {"id": "1", "quote": "최소 10일 보유", "number_text": "10", "unit": "일"},
    ]}

    checked = reconcile_holding_days(
        intent, "최소 10일 보유하고 최대 20일 보유, 8종목",
        lambda *_args, **_kwargs: json.dumps(verdict, ensure_ascii=False),
    )

    assert [(p.path, p.value) for p in checked.patches] == [
        ("/portfolio/min_hold_period_days", 10),
        ("/portfolio/hold_period_days", 20),
        ("/portfolio/selection_count", 8),
    ]


@pytest.mark.parametrize("verdict", [
    {"items": [{"id": "1", "quote": "한 달 후 청산", "number_text": "1", "unit": "month"}]},
    {"items": [{"id": "1", "quote": "20일 보유 후 청산", "number_text": "20", "unit": "unknown"}]},
    {"items": [{"id": "1", "quote": "20일 보유 후 청산", "number_text": "20", "unit": "day"},
               {"id": "1", "quote": "20일 보유 후 청산", "number_text": "20", "unit": "day"}]},
])
def test_modify_holding_day_check_fails_open(verdict):
    from strategy_conversation.interpreter.holding_period_check import reconcile_holding_days

    intent = StrategyIntent.model_validate({
        "intent": "MODIFY_STRATEGY", "strategy": None,
        "patches": [{"op": "replace", "path": "/portfolio/hold_period_days",
                     "value": 21, "source_text": "20일 보유 후 청산"}],
    })
    checked = reconcile_holding_days(
        intent, "20일 보유 후 청산",
        lambda *_args, **_kwargs: json.dumps(verdict, ensure_ascii=False),
    )

    assert checked is intent
    assert checked.patches[0].value == 21


def test_one_day_roc_passes_parameter_validation():
    # "하루 만에 5% 이상 하락" = ROC period=1 — 최솟값 2가 진입 조건을 통째로 지웠다(11-13 triage).
    from strategy_conversation.validation.parameter_validator import validate_parameters

    data = _full_intent_dict()
    data["strategy"]["entry_conditions"] = [{
        "factor": "technical.roc", "operator": "<=", "value": -5.0, "parameters": {"period": 1},
    }]
    errors = validate_parameters(StrategyIntent.model_validate(data))
    assert not any("ROC" in e for e in errors), errors


def test_null_take_profit_patch_records_decline():
    """'익절 안 함'을 /declined 없이 take_profit=null로만 낸 수정 패치도 거부로 기록한다
    (2026-11-13 가상 사용자 QA — 값도 거부도 없어 같은 익절 질문이 최대 6회 반복). 수정 LLM 원출력 형태."""
    from engine.nl_parser import ParsedStrategy
    from strategy_conversation.compiler.strategy_decompiler import decompile_strategy
    from strategy_conversation.interpreter.models import PatchOp

    draft = decompile_strategy(ParsedStrategy(description="저PBR", stop_loss_pct=5.0))
    patched = apply_patches(draft, [
        PatchOp(op="replace", path="/risk_management/take_profit", value=None,
                source_text="익절은 따로 설정 안 할게"),
        PatchOp(op="replace", path="/risk_management/stop_loss", value=5,
                source_text="SL 5%"),
    ])
    assert patched.declined == ["take_profit"]
    assert patched.risk_management.stop_loss == 5


def test_null_patch_without_quote_or_later_value_is_not_decline():
    """인용 없는 비움, 같은 턴에 값을 다시 넣은 비움은 거부가 아니다."""
    from engine.nl_parser import ParsedStrategy
    from strategy_conversation.compiler.strategy_decompiler import decompile_strategy
    from strategy_conversation.interpreter.models import PatchOp

    draft = decompile_strategy(ParsedStrategy(description="저PBR", stop_loss_pct=5.0))
    patched = apply_patches(draft, [
        PatchOp(op="replace", path="/risk_management/take_profit", value=None),
        PatchOp(op="replace", path="/risk_management/stop_loss", value=None,
                source_text="손절 바꿀게"),
        PatchOp(op="replace", path="/risk_management/stop_loss", value=7,
                source_text="7%로"),
    ])
    assert patched.declined == []


# 2026-11-13 가상 사용자 QA SU06 원출력 형태 — 연산자 패치와 값 패치를 한 객체로 합쳐 "value"가 두 번 나온다.
_DUPLICATE_KEY_SENTENCE = "PBR은 1배 아래로 해줘"
_DUPLICATE_KEY_RAW = (
    '{"intent": "MODIFY_STRATEGY", "strategy": null, "patches": ['
    '{"op": "replace", "path": "/entry_conditions/0/operator", "value": "<=", "value": 1, '
    '"source_text": "PBR은 1배 아래"}]}'
)
_DUPLICATE_KEY_REGENERATED = json.dumps({
    "intent": "MODIFY_STRATEGY", "strategy": None,
    "patches": [
        {"op": "replace", "path": "/entry_conditions/0/operator", "value": "<=",
         "source_text": "PBR은 1배 아래"},
        {"op": "replace", "path": "/entry_conditions/0/value", "value": 1,
         "source_text": "PBR은 1배 아래"},
    ],
}, ensure_ascii=False)
_DUPLICATE_KEY_DRAFT = {"entry_conditions": [{"factor": "fundamental.pbr", "operator": "<=", "value": 2}]}


def test_duplicate_key_patch_regenerates_once_and_splits_the_patch():
    """같은 키를 두 번 쓴 패치 객체는 형식 위반이다 — 뒤의 값만 남아 연산자 칸에 숫자가 들어가고 수정 전체가
    "해석하지 못했어요"로 끝났다. 어느 값이 어느 칸인지 정하지 않고 오류를 LLM에 되돌려 1회 재생성한다."""
    chat, calls = _bare_label_chat(_DUPLICATE_KEY_RAW, _DUPLICATE_KEY_REGENERATED)

    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret(
        _DUPLICATE_KEY_SENTENCE, draft=_DUPLICATE_KEY_DRAFT)

    assert len(calls) == 2 and result.repair_attempts == 1
    assert "같은 키가 두 번" in calls[1] and "/entry_conditions/0/operator" in calls[1]
    assert [(p.path, p.value) for p in result.intent.patches] == [
        ("/entry_conditions/0/operator", "<="), ("/entry_conditions/0/value", 1)]


def test_duplicate_key_patch_still_duplicated_after_regeneration_is_returned_as_is():
    """재생성본도 같은 모양이면 더 요청하지 않는다(기존 패치 거부 경로)."""
    chat, calls = _bare_label_chat(_DUPLICATE_KEY_RAW, _DUPLICATE_KEY_RAW)

    result = StrategyInterpreter(chat_fn=chat, model="stub").interpret(
        _DUPLICATE_KEY_SENTENCE, draft=_DUPLICATE_KEY_DRAFT)

    assert len(calls) == 2 and result.repair_attempts == 1


def test_append_then_edit_targets_one_condition():
    from strategy_conversation.conversation.patch_approval import PatchApproval

    spec = StrategyIntent.model_validate(_full_intent_dict()).strategy
    patches = [
        PatchOp(op="add", path="/entry_conditions/-",
                value={"factor": "RSI", "operator": "<", "value": 30}),
        PatchOp(op="replace", path="/entry_conditions/1/factor", value="RSI"),
        PatchOp(op="replace", path="/entry_conditions/1/value", value=20),
    ]
    approval = PatchApproval(spec, patches)
    selected, _ = approval.select(set())
    result = apply_patches(spec, selected)
    assert result == apply_patches(spec, patches)
    assert len(approval.condition_origins(result)) == 2
    assert patches[0].value["value"] == 30
    assert [(c.factor, c.operator, c.value) for c in result.entry_conditions] == [
        ("fundamental.per", "<=", 10), ("RSI", "<", 20),
    ]


def test_unknown_added_portfolio_field_rejected():
    with pytest.raises(PatchError, match="max_postions"):
        apply_patches(StrategySpec(), [PatchOp(op="add", path="/portfolio/max_postions", value=5)])


def test_factorless_quote_requires_clarification(monkeypatch):
    data = _full_intent_dict()
    data["strategy"]["entry_conditions"].append(
        {"factor": None, "operator": "<=", "value": 100, "source_text": "부채비율 100% 이하"})
    saved = StrategyIntent.model_validate(data).model_dump_json()
    intent, report = run_validation(StrategyIntent.model_validate_json(saved))
    assert [c.factor for c in intent.strategy.entry_conditions] == ["fundamental.per"]
    assert report.status == "NEEDS_CLARIFICATION"
    assert any("부채비율 100% 이하" in q.question for q in report.clarification_questions)
    response = _run_primary_with(
        monkeypatch, data, "KOSPI에서 PER 10 이하, 부채비율 100% 이하인 20종목 매월 리밸런싱, 손절 8%")
    assert "부채비율 100% 이하" in response["clarification_question"]
    assert [f.metric for f in response["parsed"].fundamental_filters] == ["per"]

    from strategy_conversation.primary import run_primary_modification
    answer = "부채비율로 해줘"
    _stub_modify_interpreter(monkeypatch, {
        "intent": "MODIFY_STRATEGY", "patches": [{
            "op": "add", "path": "/entry_conditions/-", "source_text": answer,
            "value": {"factor": "fundamental.debt_ratio", "operator": "<=", "value": None,
                      "unit": "percent", "source_text": "부채비율"},
        }], "clarification_questions": [{"field": "strategy.entry_conditions[1].value",
                                           "question": "부채비율 기준값은 얼마인가요?"}],
    })
    previous = response["parsed"]
    modified = run_primary_modification(
        answer, previous.model_dump(), pending_question=response["clarification_question"],
        pending_ask=response.get("pending_ask"), previous_explicit_fields=response["explicit_fields"])
    expected = previous.model_dump()
    expected["fundamental_filters"].append({"metric": "debt_ratio", "operator": "<=", "value": 100})
    assert modified["parsed"].model_dump() == expected


def test_add_parameter_key_to_dynamic_map():
    spec = StrategySpec(entry_conditions=[StrategyCondition(factor="RSI")])
    result = apply_patches(spec, [
        PatchOp(op="add", path="/entry_conditions/0/parameters/period", value=14),
    ])
    assert result.entry_conditions[0].parameters == {"period": 14}


def test_distant_condition_index_does_not_append():
    with pytest.raises(PatchError):
        apply_patches(StrategySpec(), [
            PatchOp(op="replace", path="/entry_conditions/99/factor", value="RSI"),
        ])


def test_factorless_quote_already_reported_as_unsupported():
    quote = "독자 점수 100 이상"
    data = _full_intent_dict(exit_conditions=[{"factor": None, "source_text": quote}])
    data["unsupported_features"] = [quote]
    _, report = run_validation(StrategyIntent.model_validate(data))
    assert quote in report.unsupported_features
    assert not any(quote in q.question for q in report.clarification_questions)


@pytest.mark.parametrize("remove_first", [False, True], ids=["entry-and-exit-rsi", "index-shift"])
def test_modify_changes_only_requested_fields(monkeypatch, remove_first):
    from strategy_conversation.primary import run_primary_modification

    from engine.nl_parser import ParsedStrategy

    previous = _rich_parsed().model_dump()
    previous["entry_signals"] = [
        {"indicator": "rsi", "signal_type": "buy", "period": 14, "operator": "<=", "value": 30},
    ]
    previous = ParsedStrategy.model_validate(previous)
    expected = previous.model_dump()
    expected["entry_signals"][0]["value"] = 20
    request = "매수 RSI 기준만 20으로 바꿔줘"
    patches = []
    if remove_first:
        patches.append({"op": "remove", "path": "/entry_conditions/0", "source_text": "ROE 조건을 빼고"})
        request = "ROE 조건을 빼고 " + request
        expected["fundamental_filters"].pop(0)
    idx = len(expected["fundamental_filters"])
    patches.append({"op": "replace", "path": f"/entry_conditions/{idx}/value",
                    "value": 20, "source_text": "매수 RSI 기준만 20으로"})
    _stub_modify_interpreter(monkeypatch, {"intent": "MODIFY_STRATEGY", "patches": patches})
    result = run_primary_modification(request, previous.model_dump())
    assert result["parsed"].model_dump() == expected


@pytest.mark.parametrize(("question", "answer", "factor"), [
    ("다른 질문", "부채비율로 해줘", "fundamental.debt_ratio"),
    ("‘부채비율 100% 이하’ 매수 조건에 사용할 지표는 무엇인가요?", "부채비율 80%로 해줘", "fundamental.debt_ratio"),
    ("‘부채비율 100% 이하’ 매수 조건에 사용할 지표는 무엇인가요?", "ROE로 해줘", "fundamental.roe_or_gpa"),
])
def test_old_operands_require_the_matching_answer(question, answer, factor):
    from strategy_conversation.primary import _restore_confirmed_operands

    quote = "부채비율 100% 이하"
    previous = _rich_parsed().model_copy(update={"description": quote})
    ask = {"question": f"‘{quote}’ 매수 조건에 사용할 지표는 무엇인가요?",
           "unresolved_condition": {"field": "entry_conditions", "source_text": quote,
                                    "operator": "<=", "value": 100}}
    intent = StrategyIntent(intent="MODIFY_STRATEGY", patches=[
        PatchOp(op="add", path="/entry_conditions/-", value={"factor": factor}, source_text=answer),
    ])
    assert _restore_confirmed_operands(intent, previous, StrategySpec(), ask, question, answer) is intent
