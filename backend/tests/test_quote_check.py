import json

import pytest

import cancellation
from strategy_conversation import primary
from strategy_conversation.interpreter import check_batch, quote_check
from strategy_conversation.interpreter.models import StrategyIntent


TEXT = (
    "KOSPI와 KOSDAQ 공통 유니버스에서 PBR 1.5배 이하, ROE 12% 이상이면서 "
    "최근 60거래일 수익률이 상위권이고 거래대금이 50억 원 이상인 종목만 "
    "12종목 동일 비중으로 담고 싶어요. 주간 리밸런싱, 20일선 이탈 시 청산, 손절 -8%로 구성해 주세요."
)


def intent_for(quote):
    return StrategyIntent.model_validate({"intent": "CREATE_STRATEGY", "strategy": {
        "universe": {"markets": ["KOSPI", "KOSDAQ"]},
        "exit_conditions": [{"factor": "technical.ma_crossover", "operator": "crosses_below",
                             "parameters": {"short_period": 1, "long_period": 20},
                             "source_text": quote}],
    }})


def response(expresses, describes):
    return json.dumps({"items": [{"expresses": expresses, "describes": describes}]})


@pytest.mark.parametrize("batched", [False, True])
@pytest.mark.parametrize("confirmation,removed", [
    (response("yes", "moving_average"), False),
    (response("no", "moving_average"), False),
    (response("unclear", "other"), False),
    (response("no", "other"), True),
    ('{"items": []}', False),
    (RuntimeError("checker unavailable"), False),
])
def test_ma_exit_removal_requires_independent_confirmation(batched, confirmation, removed):
    intent = intent_for("20일선 이탈 시 청산")
    if batched:
        intent.strategy.backtest.contribution_amount = 1000000
        intent.strategy.backtest.contribution_period = "monthly"
    calls = []

    def chat(system, user, **kwargs):
        calls.append((system, user))
        if len(calls) == 1:
            rejected = json.loads(response("no", "other"))
            if system == check_batch._SYSTEM:
                return json.dumps({"checks": {"quote": rejected}})
            return json.dumps(rejected)
        if isinstance(confirmation, Exception):
            raise confirmation
        return confirmation

    checked_chat = check_batch.prepare_chat(intent, TEXT, chat) if batched else chat
    verdicts = primary._check_condition_quotes(intent, TEXT, checked_chat)
    notices = primary._drop_fabricated_conditions(intent, TEXT, verdicts)
    assert bool(notices) is removed
    assert bool(intent.strategy.exit_conditions) is not removed
    # 제거가 확정되면 인용이 설정 문구인지 한 번 더 묻는다(답이 enum 밖이면 안내 유지).
    assert len(calls) == (3 if removed else 2)
    assert "종가가 20일 이동평균선을 아래로 교차하면" in calls[1][1]
    assert calls[0][0] != calls[1][0]


def test_fixed_stop_loss_fabricated_as_ma_is_still_removed():
    intent = intent_for("손절 -8%")
    verdicts = primary._check_condition_quotes(
        intent, TEXT, lambda *a, **k: response("no", "other"))
    assert primary._drop_fabricated_conditions(intent, TEXT, verdicts)
    assert intent.strategy.exit_conditions == []


def test_valid_ma_needs_no_confirmation():
    calls = []
    def chat(*args, **kwargs):
        calls.append(args)
        return response("yes", "moving_average")
    intent = intent_for("20일선 이탈 시 청산")
    verdicts = primary._check_condition_quotes(intent, TEXT, chat)
    assert primary._drop_fabricated_conditions(intent, TEXT, verdicts) == []
    assert len(calls) == 1


@pytest.mark.parametrize("batched", [False, True])
@pytest.mark.parametrize("confirmation,removed", [("no", True), ("yes", False)])
def test_fabricated_ma_entry_from_exit_needs_independent_role_confirmation(
    batched, confirmation, removed,
):
    intent = intent_for("20일선 이탈 시 청산")
    intent.strategy.entry_conditions.append(intent.strategy.exit_conditions[0].model_copy(
        update={"operator": ">", "source_text": "20일선 위에 있는 동안"}))
    if batched:
        intent.strategy.backtest.contribution_amount = 1000000
        intent.strategy.backtest.contribution_period = "monthly"
    calls = []

    def chat(system, user, **kwargs):
        calls.append((system, user))
        if len(calls) == 1:
            quote_response = {"items": [
                {"expresses": "yes", "describes": "moving_average"},
                {"expresses": "yes", "describes": "moving_average"},
            ]}
            if system == check_batch._SYSTEM:
                for index, item in enumerate(quote_response["items"], 1):
                    item["id"] = f"quote:{index}"
                quote_response = {"checks": {"quote": quote_response}}
            return json.dumps(quote_response)
        return response(confirmation, "other" if confirmation == "no" else "moving_average")

    checked_chat = check_batch.prepare_chat(intent, TEXT, chat) if batched else chat
    verdicts = primary._check_condition_quotes(intent, TEXT, checked_chat)
    primary._drop_fabricated_conditions(intent, TEXT, verdicts)
    assert bool(intent.strategy.entry_conditions) is not removed
    assert len(intent.strategy.exit_conditions) == 1
    assert len(calls) == 3
    assert all("20일선 위에 있는 동안" not in user for _, user in calls[1:])


def test_literal_entry_and_exit_quotes_need_no_role_confirmation():
    text = "종가가 20일선 위에 있으면 매수하고 20일선 이탈 시 청산해 주세요."
    intent = intent_for("20일선 이탈 시 청산")
    intent.strategy.entry_conditions.append(intent.strategy.exit_conditions[0].model_copy(
        update={"operator": ">", "source_text": "20일선 위에 있으면 매수"}))
    calls = []

    def chat(system, user, **kwargs):
        calls.append(system)
        return json.dumps({"items": [
            {"expresses": "yes", "describes": "moving_average"},
            {"expresses": "yes", "describes": "moving_average"},
        ]})

    verdicts = primary._check_condition_quotes(intent, text, chat)
    assert primary._drop_fabricated_conditions(intent, text, verdicts) == []
    assert len(intent.strategy.entry_conditions) == len(intent.strategy.exit_conditions) == 1
    assert len(calls) == 1


def test_confirmation_propagates_cancellation():
    calls = []
    def chat(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            return response("no", "other")
        raise cancellation.OperationCancelled()
    with pytest.raises(cancellation.OperationCancelled):
        primary._check_condition_quotes(intent_for("20일선 이탈 시 청산"), TEXT, chat)


MARKET_TEXT = "매출 성장률 20% 이상인 KOSPI 종목을 매수하고, 120거래일 보유한 뒤 매도하고 싶습니다."


def market_cap_intent(quote, value=None):
    # 2026-10-28 속설 #29 트레이스: "KOSPI 종목"을 인용으로 단 값 없는 시총 조건을 지어냈다.
    return StrategyIntent.model_validate({"intent": "CREATE_STRATEGY", "strategy": {
        "universe": {"markets": ["KOSPI"]},
        "entry_conditions": [
            {"factor": "fundamental.revenue_growth", "operator": ">=", "value": 20.0,
             "unit": "percent", "source_text": "매출 성장률 20% 이상"},
            {"factor": "fundamental.market_cap", "operator": ">=", "value": value,
             "source_text": quote},
        ],
    }})


def test_market_name_fabricated_as_market_cap_is_removed_silently():
    intent = market_cap_intent("KOSPI 종목")
    calls = []

    def chat(system, user, **kwargs):
        calls.append((system, user))
        return response("no", "other")

    verdicts = primary._check_condition_quotes(intent, MARKET_TEXT, chat)
    notices = primary._drop_fabricated_conditions(intent, MARKET_TEXT, verdicts)
    assert notices == []
    assert [c.factor for c in intent.strategy.entry_conditions] == ["fundamental.revenue_growth"]
    assert len(calls) == 2  # 제거는 독립 재확인이 일치할 때만
    assert "시가총액(회사 규모)이 기준값 이상인 종목만" in calls[0][1]


@pytest.mark.parametrize("confirmation", [response("yes", "market_size"), RuntimeError("down")])
def test_market_cap_kept_without_confirmed_rejection(confirmation):
    intent = market_cap_intent("KOSPI 종목")
    calls = []

    def chat(system, user, **kwargs):
        calls.append(system)
        if len(calls) == 1:
            return response("no", "other")
        if isinstance(confirmation, Exception):
            raise confirmation
        return confirmation

    verdicts = primary._check_condition_quotes(intent, MARKET_TEXT, chat)
    primary._drop_fabricated_conditions(intent, MARKET_TEXT, verdicts)
    assert len(intent.strategy.entry_conditions) == 2


def test_small_cap_market_size_quote_is_kept():
    text = "소형주 중에서 매출 성장률 20% 이상인 종목을 매수하고 싶습니다."
    intent = market_cap_intent("소형주")
    intent.strategy.entry_conditions[1].operator = "<="
    calls = []

    def chat(system, user, **kwargs):
        calls.append(user)
        return response("yes", "market_size")

    verdicts = primary._check_condition_quotes(intent, text, chat)
    assert primary._drop_fabricated_conditions(intent, text, verdicts) == []
    assert len(intent.strategy.entry_conditions) == 2
    assert len(calls) == 1
    assert "기준값 이하인 종목만" in calls[0]


def test_market_cap_with_user_value_is_not_checked():
    intent = market_cap_intent("시가총액 5000억 이상", value=5000.0)
    assert quote_check.targets_for_intent(intent, MARKET_TEXT) == []


VALUE_TRAP_TEXT = (
    "KOSPI 종목 중 PER과 PBR이 낮은 편이면서 최근 60거래일 수익률도 양호한 종목을 함께 보고 싶습니다. "
    "너무 단순한 저평가 함정은 피하고 싶은 의도입니다. 월 1회 리밸런싱으로 상위 10종목을 유지하고, "
    "손절 -10%, 익절 +20%를 적용해 주세요."
)


def value_trap_intent():
    # 2026-11-28 예시 25 트레이스(nemotron-3.5-super-vl 2/2): 의도 문구를 인용으로 단 값 없는 ROE 조건.
    return StrategyIntent.model_validate({"intent": "CREATE_STRATEGY", "strategy": {
        "universe": {"markets": ["KOSPI"]},
        "entry_conditions": [
            {"factor": "fundamental.roe_or_gpa", "operator": ">=", "value": None,
             "unit": "percent", "source_text": "너무 단순한 저평가 함정은 피하고 싶은 의도"},
        ],
        "ranking": [{"metric": "fundamental.per", "direction": "bottom"},
                    {"metric": "fundamental.pbr", "direction": "bottom"}],
    }})


def test_valueless_fundamental_from_intent_phrase_is_removed_with_notice():
    intent = value_trap_intent()
    calls = []

    def chat(system, user, **kwargs):
        calls.append(user)
        return response("no", "other")

    verdicts = primary._check_condition_quotes(intent, VALUE_TRAP_TEXT, chat)
    notices = primary._drop_fabricated_conditions(intent, VALUE_TRAP_TEXT, verdicts)
    assert intent.strategy.entry_conditions == []
    assert "ROE(자기자본이익률)이(가) 기준값 이상인 종목만" in calls[0]
    assert len([c for c in calls if "[조건]" in c]) == 2  # 제거는 독립 재확인이 일치할 때만
    assert notices == ["'너무 단순한 저평가 함정은 피하고 싶은 의도'은(는) 구체적인 조건으로 확인되지 않아 "
                       "ROE(자기자본이익률) 조건을 추가하지 않았어요."]
    from strategy_conversation.response.output_guard import guard_text
    assert guard_text(notices[0]) == notices[0]


@pytest.mark.parametrize("confirmation", [response("yes", "other"), RuntimeError("down")])
def test_valueless_fundamental_kept_without_confirmed_rejection(confirmation):
    intent = value_trap_intent()
    calls = []

    def chat(system, user, **kwargs):
        calls.append(system)
        if len(calls) == 1:
            return response("no", "other")
        if isinstance(confirmation, Exception):
            raise confirmation
        return confirmation

    verdicts = primary._check_condition_quotes(intent, VALUE_TRAP_TEXT, chat)
    primary._drop_fabricated_conditions(intent, VALUE_TRAP_TEXT, verdicts)
    assert len(intent.strategy.entry_conditions) == 1


def test_valueless_fundamental_checked_only_on_create_and_valued_skipped():
    intent = value_trap_intent()
    cond = intent.strategy.entry_conditions[0]
    assert quote_check.targets_for_intent(intent, VALUE_TRAP_TEXT) == [(cond, "entry_conditions")]
    assert quote_check.targets_for_intent(intent, VALUE_TRAP_TEXT, only=[cond]) == []
    cond.value = 10.0
    assert quote_check.targets_for_intent(intent, VALUE_TRAP_TEXT) == []


def hold_quote_intent(hold_days):
    # 2026-10-28 속설 #29 트레이스: 보유 기간 구절로 120일 이동평균 매수 조건을 지어냈다.
    return StrategyIntent.model_validate({"intent": "CREATE_STRATEGY", "strategy": {
        "universe": {"markets": ["KOSPI"]},
        "entry_conditions": [
            {"factor": "fundamental.revenue_growth", "operator": ">=", "value": 20.0,
             "unit": "percent", "source_text": "매출 성장률 20% 이상"},
            {"factor": "technical.ma_crossover", "operator": "crosses_above",
             "parameters": {"short_period": 1, "long_period": 120},
             "source_text": "120거래일 보유한 뒤 매도"},
        ],
        "portfolio": {"hold_period_days": hold_days},
    }})


def kind_chat(kind):
    calls = []

    def chat(system, user, **kwargs):
        calls.append(system)
        if system == quote_check._KIND_SYSTEM:
            return json.dumps({"items": [{"kind": kind}]})
        return response("no", "other")
    return chat, calls


@pytest.mark.parametrize("hold_days,kind,noticed", [
    (120, "hold_period", False),   # 구절이 보유 기간 칸에 반영됨 — 안내는 거짓 딱지
    (None, "hold_period", True),   # 칸이 비었으면 사용자의 말이 어디에도 없다 — 안내
    (120, "signal", True),
    (120, "unclear", True),
])
def test_setting_phrase_notice_only_when_slot_unfilled(hold_days, kind, noticed):
    intent = hold_quote_intent(hold_days)
    chat, calls = kind_chat(kind)
    verdicts = primary._check_condition_quotes(intent, MARKET_TEXT, chat)
    notices = primary._drop_fabricated_conditions(intent, MARKET_TEXT, verdicts)
    assert [c.factor for c in intent.strategy.entry_conditions] == ["fundamental.revenue_growth"]
    assert bool(notices) is noticed
    assert calls.count(quote_check._KIND_SYSTEM) == 1


def test_modify_turn_does_not_classify_settings():
    intent = hold_quote_intent(120)
    chat, calls = kind_chat("hold_period")
    only = [intent.strategy.entry_conditions[1]]
    verdicts = primary._check_condition_quotes(intent, MARKET_TEXT, chat, only=only)
    assert primary._drop_fabricated_conditions(intent, MARKET_TEXT, verdicts, only=only)
    assert quote_check._KIND_SYSTEM not in calls


SHIP_TEXT = "조선 업종 중 영업이익 성장률이 20% 이상인 종목을 매수하고, 60거래일 보유한 뒤 매도하는 전략"


def buy_at_start_intent(quote):
    # 2026-10-29 트레이스(nemotron-3.5-super): 필터만 말한 문장에 인용 "매수"로 시작일 매수를 지어냈다.
    return StrategyIntent.model_validate({"intent": "CREATE_STRATEGY", "strategy": {
        "universe": {"markets": ["KOSPI", "KOSDAQ"], "sectors": ["조선"]},
        "entry_conditions": [
            {"factor": "fundamental.operating_income_growth", "operator": ">=", "value": 20.0,
             "unit": "percent", "source_text": "영업이익 성장률이 20% 이상"},
            {"factor": "technical.buy_at_start", "source_text": quote},
        ],
        "portfolio": {"hold_period_days": 63},
    }})


def test_fabricated_buy_at_start_is_removed_silently():
    intent = buy_at_start_intent("매수")
    calls = []

    def chat(system, user, **kwargs):
        calls.append((system, user))
        return response("no", "other")

    verdicts = primary._check_condition_quotes(intent, SHIP_TEXT, chat)
    notices = primary._drop_fabricated_conditions(intent, SHIP_TEXT, verdicts)
    assert notices == []
    assert [c.factor for c in intent.strategy.entry_conditions] == ["fundamental.operating_income_growth"]
    assert "백테스트 시작일에 한 번 매수하고 계속 보유" in calls[0][1]


def test_requested_buy_at_start_is_kept():
    text = "KB금융, 신한지주 2종목을 시작일에 바로 매수하고 끝까지 보유하는 전략"
    intent = StrategyIntent.model_validate({"intent": "CREATE_STRATEGY", "strategy": {
        "universe": {"markets": ["KOSPI"]},
        "entry_conditions": [{"factor": "technical.buy_at_start", "source_text": "시작일에 바로 매수"}],
    }})
    verdicts = primary._check_condition_quotes(intent, text, lambda *a, **k: response("yes", "other"))
    primary._drop_fabricated_conditions(intent, text, verdicts)
    assert [c.factor for c in intent.strategy.entry_conditions] == ["technical.buy_at_start"]


SEMI_TEXT = ("반도체 후공정 관련주 중 영업이익 성장률이 30% 이상인 종목을 매수하고, "
             "분기마다 리밸런싱해 조건에서 벗어난 종목은 매도하는 전략")


def fabricated_signal_intent(factor, quote, parameters=None):
    # 2026-10-30 트레이스(nemotron-3.5-super-vl): 재무 필터만 말한 문장에 형태 견본의 '필터 + 신호'를 흉내 내
    # MACD 골든크로스(인용 "매수")·종가 63거래일 연속 상승(인용 = 리밸런싱 구절)을 지어냈다(거래 0회).
    return StrategyIntent.model_validate({"intent": "CREATE_STRATEGY", "strategy": {
        "universe": {"markets": ["KOSPI", "KOSDAQ"], "sectors": ["반도체 후공정"]},
        "entry_conditions": [
            {"factor": "fundamental.operating_income_growth", "operator": ">=", "value": 30.0,
             "unit": "percent", "source_text": "영업이익 성장률이 30% 이상인"},
            {"factor": factor, "parameters": parameters, "source_text": quote},
        ],
        "portfolio": {"rebalance_frequency": "quarterly"},
    }})


@pytest.mark.parametrize("factor,quote,parameters,kind", [
    ("concept.macd_golden_cross", "매수", None, "signal"),
    ("technical.consecutive_up", "분기마다 리밸런싱해 조건에서 벗어난 종목은 매도하는 전략",
     {"period": 63}, "rebalance"),
])
def test_fabricated_generic_signal_is_removed_silently(factor, quote, parameters, kind):
    intent = fabricated_signal_intent(factor, quote, parameters)
    calls = []

    def chat(system, user, **kwargs):
        calls.append((system, user))
        if system == quote_check._KIND_SYSTEM:
            return json.dumps({"items": [{"kind": kind}]})
        return response("no", "other")

    verdicts = primary._check_condition_quotes(intent, SEMI_TEXT, chat)
    notices = primary._drop_fabricated_conditions(intent, SEMI_TEXT, verdicts)
    assert notices == []
    assert [c.factor for c in intent.strategy.entry_conditions] == ["fundamental.operating_income_growth"]


def test_fabricated_sole_generic_signal_still_notices():
    # 남은 매수 기준이 없으면 사용자의 말이 어디에도 안 들어간 것이라 알린다.
    text = "코스피 종목 중 거래가 활발할 때 매수하는 전략"
    intent = StrategyIntent.model_validate({"intent": "CREATE_STRATEGY", "strategy": {
        "entry_conditions": [{"factor": "concept.macd_golden_cross", "source_text": "거래가 활발할 때 매수"}],
    }})

    def chat(system, user, **kwargs):
        if system == quote_check._KIND_SYSTEM:
            return json.dumps({"items": [{"kind": "signal"}]})
        return response("no", "other")

    verdicts = primary._check_condition_quotes(intent, text, chat)
    notices = primary._drop_fabricated_conditions(intent, text, verdicts)
    assert intent.strategy.entry_conditions == []
    assert len(notices) == 1


@pytest.mark.parametrize("confirmation", [
    response("yes", "other"), response("unclear", "other"), RuntimeError("checker unavailable"),
])
def test_generic_signal_kept_without_confirmed_rejection(confirmation):
    intent = fabricated_signal_intent("concept.macd_golden_cross", "매수")
    calls = []

    def chat(system, user, **kwargs):
        calls.append(system)
        if len(calls) == 1:
            return response("no", "other")
        if isinstance(confirmation, Exception):
            raise confirmation
        return confirmation

    verdicts = primary._check_condition_quotes(intent, SEMI_TEXT, chat)
    primary._drop_fabricated_conditions(intent, SEMI_TEXT, verdicts)
    assert [c.factor for c in intent.strategy.entry_conditions] == [
        "fundamental.operating_income_growth", "concept.macd_golden_cross"]


def test_generic_signal_is_not_a_required_verdict():
    # 판정 실패·unclear로 정상 MACD·RSI 조건이 보류 질문이 되면 안 된다 — 확인된 거절만 뺀다.
    from strategy_conversation.interpreter.required_checks import RequiredChecks

    intent = fabricated_signal_intent("concept.macd_golden_cross", "매수")
    quotes, _trading = RequiredChecks().conditions(intent, SEMI_TEXT)
    assert quotes == []
    assert [c.factor for c, _ in quote_check.targets_for_intent(intent, SEMI_TEXT)] == [
        "concept.macd_golden_cross"]


def test_generic_signal_rendered_in_plain_words():
    intent = StrategyIntent.model_validate({"intent": "CREATE_STRATEGY", "strategy": {
        "entry_conditions": [{"factor": "technical.consecutive_up", "parameters": {"period": 5},
                              "source_text": "5거래일 연속 상승하면"},
                             {"factor": "concept.macd_golden_cross", "source_text": "MACD 골든크로스"}],
    }})
    up, macd = intent.strategy.entry_conditions
    assert quote_check.render_condition(up, "entry_conditions") == "매수 — 종가 연속 상승(period=5) 신호가 나오면"
    assert quote_check.render_condition(macd, "entry_conditions") == "매수 — MACD 골든크로스 신호가 나오면"


def test_valued_indicators_are_not_generic_signals():
    # 기준값을 갖는 지표·미등록 개념은 대상이 아니다(재생 픽스처: 초과수익률 필터·보유 기간 청산).
    for factor in ("technical.rsi", "technical.relative_return", "concept.time_based_exit", "fundamental.per"):
        assert not quote_check.is_generic_signal(factor)
