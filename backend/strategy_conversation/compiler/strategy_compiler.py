"""Strategy Compiler — 검증 완료된 StrategyIntent를 내부 DSL(ParsedStrategy)로 변환.

ParsedStrategy(engine/nl_parser.py)가 백테스트 엔진이 소비하는 내부 DSL이다 —
별도 AST 계층을 두지 않고 직접 컴파일한다(기존 파이프라인·저장 포맷과 호환).

컴파일은 완전히 결정론적이다: 자연어를 다시 해석하지 않고, canonical ID 매핑·
연산자 변환·기본값 적용·엔진 입력 구성만 수행한다. 검증을 통과하지 못한
StrategyIntent는 컴파일을 거부한다(Fail Fast).
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Set, Tuple

import ui_language
from engine.nl_parser import (
    VolatilityTarget,
    CashPool,
    ContributionRule,
    EntryTranches,
    TrancheLevel,
    FundamentalFilter,
    MacroFilter,
    MarketRegime,
    ParsedStrategy,
    PartialTakeProfit,
    PositionSizing,
    TaaSpec,
    TechnicalSignal,
)
from strategy_conversation.interpreter.models import (
    StrategyCondition,
    StrategyIntent,
    ValidationReport,
)
from strategy_conversation.registry.concept_ontology import (
    logger as ontology_logger,
    natural_ranking_direction,
)
from strategy_conversation.registry import capability_registry as caps
from strategy_conversation.registry.indicator_registry import REGISTRY
from strategy_conversation.registry.universe_resolver import resolve_sectors, resolve_symbols

logger = logging.getLogger("strategy_interpreter.compiler")


class StrategyCompileError(ValueError):
    pass


# 밴드 지정 볼린저 개념 ID → 엔진 밴드(v16.39). 중심선 회복은 컴파일러가 따로 다룬다.
_BOLLINGER_BAND_FACTORS = {
    "technical.bollinger_upper_breakout": ("upper", "above"),
    "technical.bollinger_upper_fall": ("upper", "below"),
    "technical.bollinger_middle_up": ("middle", "above"),
    "technical.bollinger_middle_down": ("middle", "below"),
    "technical.bollinger_lower_touch": ("lower", "below"),
    "technical.bollinger_lower_rebound": ("lower", "above"),
}


def _compile_fundamental(cond: StrategyCondition, metric: str) -> FundamentalFilter:
    if cond.operator not in ("<", "<=", ">", ">=") or cond.value is None:
        raise StrategyCompileError(
            f"재무 조건 '{cond.factor}'에 연산자/임계값이 없습니다 (검증 누락?)"
        )
    period = cond.parameters.get("period") if metric == "trading_value" else None
    # 'N일 평균 거래대금'의 N(엔진 v16.14) — 말했을 때만 싣는다(없으면 엔진 기본 20일).
    return FundamentalFilter(
        metric=metric, operator=cond.operator, value=cond.value,
        period=int(period) if period else None,
    )


def _compile_technical(
    cond: StrategyCondition, indicator: str, signal_type: str
) -> TechnicalSignal:
    params = cond.parameters
    spec = REGISTRY.get(cond.factor)

    def _param(name: str) -> Optional[float]:
        value = params.get(name)
        if value is None and spec is not None:
            pspec = spec.parameters.get(name)
            value = pspec.default if pspec else None
        return value

    def _int_param(name: str) -> Optional[int]:
        value = _param(name)
        return int(value) if value is not None else None

    kwargs: dict = {"indicator": indicator, "signal_type": signal_type}
    if params.get("timeframe") in ("weekly", "monthly"):
        kwargs["timeframe"] = params["timeframe"]          # 다중 타임프레임(v16.29)
    if indicator.startswith("candle_"):
        return TechnicalSignal(**kwargs)                   # 캔들 패턴(v16.29): 파라미터 없음
    if indicator == "buy_at_start":
        # 시작일 매수(v16.45) — 매수 전용·파라미터 없음. 청산 칸에 앉으면 '시작일에 판다'는 뜻이 없다.
        if signal_type != "buy":
            raise StrategyCompileError("'시작일 매수'는 매수 조건으로만 쓸 수 있습니다")
        return TechnicalSignal(**kwargs)

    if indicator in ("ma_crossover", "ema", "macd", "rsi", "breakout") \
            and cond.operator in ("crosses_above", "crosses_below"):
        # 엔진은 이 지표들의 교차 방향을 signal_type으로만 정한다(buy=상향, sell=하향) —
        # 연산자를 읽지 않고 buy를 붙이면 매수 칸에 앉은 "20일선 이탈 시 청산"(crosses_below)이
        # 상향 돌파 매수로 조용히 뒤집힌다(2026-09-08 예시 81 실측). 표현할 수 없는 조합은
        # 오실레이터 임계값 누락과 같은 계약으로 컴파일 불가를 던져 제외+안내로 흐르게 한다.
        expected = "crosses_above" if signal_type == "buy" else "crosses_below"
        if cond.operator != expected:
            raise StrategyCompileError(
                f"'{cond.factor}' 조건의 교차 방향 '{cond.operator}'은(는) "
                f"{signal_type} 신호로 표현할 수 없습니다 ({expected}만 가능)"
            )

    if indicator in ("ma_crossover", "ema"):
        # 한 선만 주어졌으면 나머지 칸을 registry 기본값으로 채우지 않는다 — 사용자가
        # 말한 적 없는 두 번째 선이 생기고("20일 EMA 이탈"→20/60 교차), 기본값이 같은
        # 숫자면 자기 자신과 교차하는 영원히 발화하지 않는 조건이 된다(2026-08-18).
        # 상대가 종가라는 사실은 기간이 아니라 '선이 하나뿐'이라는 형태가 말한다.
        if params.get("short_period") is None and params.get("long_period") is not None:
            kwargs["short_period"] = None
            kwargs["long_period"] = _int_param("long_period")
        else:
            kwargs["short_period"] = _int_param("short_period")
            kwargs["long_period"] = _int_param("long_period")
        # 'ema >/<' 는 **종가와 EMA 하나**의 지속 상태 필터일 때만이다(registry notes).
        # LLM이 두 EMA의 기간을 모두 준 경우엔 두 선의 관계이므로 기간을 버리지 않는다 —
        # 종전에는 무조건 short_period를 지워서 "20일 EMA가 60일 EMA 위에 있는"이
        # "가격이 60일 EMA 위"라는 다른 전략으로 조용히 바뀌었다(2026-08-18 예시 QA 실측:
        # 예시 22·26·53·80). 판정 입력은 LLM이 실제로 채운 파라미터이지 registry 기본값이
        # 아니다 — 기본값(20/60)으로 판정하면 사용자가 말한 적 없는 두 번째 선이 생긴다.
        both_periods_given = (
            params.get("short_period") is not None and params.get("long_period") is not None
        )
        if cond.operator in (">", "<"):
            # 부등호는 **지속 상태**다(교차는 crosses_above/below). 두 기간이 다 주어지면
            # 두 선의 정배열/역배열 상태, 하나면 가격 vs 이동평균 상태 — 어느 쪽이든 mode로
            # 옮기고 기간은 버리지 않는다(엔진 v16.0이 두 EMA 상태를, v16.6이 두 SMA
            # 상태를 직접 평가한다).
            kwargs["mode"] = "above" if cond.operator == ">" else "below"
            if not both_periods_given:
                # SMA의 '가격 vs N일선'은 short_period=1(종가)이 정본 표기라 선을 버리지
                # 않는다 — EMA는 기간 하나를 period로 읽는 별도 경로가 있어 종전대로 비운다.
                kwargs["short_period"] = 1 if indicator == "ma_crossover" else None
                kwargs["long_period"] = _int_param("long_period") or _int_param("short_period")
    elif indicator == "macd":
        kwargs["mode"] = "crossover"
    elif indicator == "vwap":
        # 종가 vs N일 VWAP(v16.48) — 부등호=머무는 상태, crosses_*=교차 방향(역할과 독립).
        # 기간은 되묻기 대상이라 없으면 컴파일하지 않는다(값 대기 조건은 compile_partial이 먼저 거른다).
        if params.get("period") is None:
            raise StrategyCompileError(f"'{cond.factor}' 조건에 VWAP 기간이 없습니다 (검증 누락?)")
        kwargs["period"] = _int_param("period")
        if cond.operator in (">", "<"):
            kwargs["mode"] = "above" if cond.operator == ">" else "below"
        elif cond.operator in ("crosses_above", "crosses_below"):
            kwargs["cross"] = "above" if cond.operator == "crosses_above" else "below"
    elif indicator == "market_index_return":
        # 시장 지수 등락률(v16.52) — 지수·기간·연산자·값 모두 되묻기 대상이라 하나라도 없으면 컴파일하지 않는다
        # (값 대기 조건은 compile_partial이 먼저 거른다 — 여기 오면 검증 누락이다). 기본값으로 채우지 않는다.
        index = params.get("index")
        if index not in ("KOSPI", "KOSDAQ") or params.get("period") is None \
                or cond.operator not in ("<", "<=", ">", ">=") or cond.value is None:
            raise StrategyCompileError(
                f"'{cond.factor}' 조건에 지수·기간·연산자·값 중 빠진 것이 있습니다 (검증 누락?)")
        kwargs.update(index=index, period=_int_param("period"), operator=cond.operator, value=cond.value)
    elif indicator == "bollinger_bands":
        kwargs["period"] = _int_param("period")
        band = _BOLLINGER_BAND_FACTORS.get(cond.factor)
        if cond.factor == "technical.bollinger_middle_recovery":
            # 하단 터치 후 중심선 회복(v16.39) — 터치 인정 기간은 되묻기 대상이라 없으면 컴파일하지 않는다
            # (값 대기 조건은 compile_partial이 먼저 거른다 — 여기 오면 검증 누락이다).
            lookback = _int_param("touch_lookback")
            if lookback is None:
                raise StrategyCompileError(
                    f"'{cond.factor}' 조건에 하단 터치 인정 기간이 없습니다 (검증 누락?)")
            kwargs.update(band="middle", cross="above", touch_lookback=lookback)
        elif band is not None:
            # 밴드 지정(v16.39) — 밴드와 교차 방향을 개념 ID가 정한다(연산자는 읽지 않는다).
            kwargs.update(band=band[0], cross=band[1])
        else:
            # 역할 고정 레거시(매수=종가≤하단, 매도=종가≥상단) — 그 의미와 맞는 방향만 받는다.
            # 종전에는 연산자를 버려 '상단 돌파 매수'가 하단 매수로 조용히 뒤집혔다(2026-10-10).
            legacy = "crosses_below" if signal_type == "buy" else "crosses_above"
            if cond.operator is not None and cond.operator != legacy:
                raise StrategyCompileError(
                    f"'{cond.factor}' 조건의 방향 '{cond.operator}'은(는) {signal_type} 신호로 "
                    f"표현할 수 없습니다 (밴드를 지정한 볼린저 조건을 쓰세요)")
    elif indicator == "breakout":
        kwargs["lookback_period"] = _int_param("lookback_period")
        if cond.factor == "technical.breakout_low":
            kwargs["side"] = "low"                         # 신저가 돌파(v16.41) — 방향은 개념 ID가 정한다
        if params.get("price_basis") == "close":
            kwargs["price_basis"] = "close"                # 종가 기준 돌파(v16.44)
    elif indicator in ("ai_model", "ai_drop_model"):
        # 사용자가 준 값이 Registry 기본값(70)보다 항상 우선한다. _param을 먼저 부르면
        # 기본값이 채워져 cond.value가 영원히 무시된다 — "상승 확률 80% 이상"이 조용히
        # 70%로 백테스트되던 실측 버그(2026-07-26 A/B, 정규식 보정이 가리고 있었다).
        threshold = params.get("threshold")
        if threshold is None:
            threshold = cond.value
        if threshold is None:
            threshold = _param("threshold")
        kwargs["threshold"] = threshold
    elif indicator == "trading_value":
        kwargs["operator"] = cond.operator
        kwargs["value"] = cond.value
    elif indicator == "bollinger_squeeze":
        kwargs.update(period=_int_param("period"), lookback_period=_int_param("lookback_period"),
                      within_days=_int_param("within_days"))
    elif indicator in ("ma_rising", "ma_falling"):
        kwargs.update(period=_int_param("period"), days=_int_param("days"))
    else:
        # rsi/stochastic/cci/adx/williams_r/mfi/roc/volume_spike/bollinger_bands
        kwargs["period"] = _int_param("period")
        if indicator == "rsi" and cond.operator in ("crosses_above", "crosses_below"):
            # 임계선 재돌파 반등(엔진 mode rebound — 매수=상향, 매도=하향, 방향은 위에서 대조).
            # 엔진은 rebound에서 연산자를 읽지 않는다. 표기는 레거시 레인과 같은 '임계 이하/이상'.
            if cond.value is None:
                raise StrategyCompileError(
                    f"'{cond.factor}' 반등 조건에 임계값이 없습니다 (검증 누락?)"
                )
            kwargs["mode"] = "rebound"
            kwargs["operator"] = "<=" if signal_type == "buy" else ">="
            kwargs["value"] = cond.value
        elif cond.operator in ("<", "<=", ">", ">="):
            kwargs["operator"] = cond.operator
            kwargs["value"] = cond.value
        elif spec is not None and {"<", "<=", ">", ">="} <= set(spec.allowed_operators):
            # 임계값 비교만 지원하는 지표에 부등호·값이 없으면 엔진이 기본값(ADX ≥ 25 등)으로
            # 조용히 대체한다 — 사용자가 말한 값이 다른 값으로 백테스트되는 침묵 왜곡이다
            # (2026-09-02 실측: "ADX 20 하향 이탈" 청산이 ADX ≥ 25 청산으로). 재무 조건과
            # 같은 계약으로 컴파일 불가를 던져 부분 컴파일이 제외+안내로 흐르게 한다.
            raise StrategyCompileError(
                f"'{cond.factor}' 조건에 비교 연산자/임계값이 없습니다 (검증 누락?)"
            )
        if kwargs.get("operator") is not None and cond.value is None \
                and spec is not None and {"<", "<=", ">", ">="} <= set(spec.allowed_operators):
            raise StrategyCompileError(
                f"'{cond.factor}' 조건에 임계값이 없습니다 (검증 누락?)"
            )

    return TechnicalSignal(**kwargs)


def _compile_condition(cond: StrategyCondition, role: str):
    """단일 조건 → (대상 리스트 이름, 엔진 객체). 컴파일 불가면 StrategyCompileError."""
    spec = REGISTRY.get(cond.factor)
    if spec is None or spec.engine_binding is None:
        raise StrategyCompileError(f"엔진 연결 정보가 없는 지표입니다: {cond.factor}")
    kind, engine_key = spec.engine_binding
    if role == "entry" and cond.buy_amount is not None:
        # 조건부 납입액(v16.21) — 매매 신호가 아니라 그 회차 납입액을 정하는 규칙이다. 적립 일정이
        # 없는 요청의 금액 표기는 capability_validator가 이미 뗐다. 납입일 하루의 상태를 보는
        # 자리라 기술적 조건만 받는다(재무 필터는 엔진의 규칙 평가기가 읽지 않는다).
        if kind != "technical_signal":
            raise StrategyCompileError(
                f"'{cond.factor}'은(는) 납입액 규칙의 조건으로 쓸 수 없습니다 (기술적 조건만 가능)")
        return "contribution_rules", ContributionRule(
            signal=_compile_technical(cond, engine_key, "buy"),
            amount=cond.buy_amount, mode=cond.buy_amount_mode or "set")
    if role == "entry":
        if kind == "fundamental_filter":
            return "fundamental_filters", _compile_fundamental(cond, engine_key)
        if kind == "technical_signal":
            return "entry_signals", _compile_technical(cond, engine_key, "buy")
        raise StrategyCompileError(f"진입 조건으로 쓸 수 없는 지표입니다: {cond.factor}")
    if kind == "fundamental_filter":
        # 재무 지표 청산(엔진 v16.51) — 보유 종목의 재무 값이 기준을 넘으면 매도한다.
        return "exit_fundamental_filters", _compile_fundamental(cond, engine_key)
    if kind != "technical_signal":
        raise StrategyCompileError(
            f"'{cond.factor}'은(는) 청산 신호로 쓸 수 없습니다 (기술적·재무 조건만 가능)"
        )
    return "exit_signals", _compile_technical(cond, engine_key, "sell")


def _is_us_markets(markets: List[str]) -> bool:
    """시장 목록이 미국 유니버스인가(초기 자본 통화 판정 — strategy_slots와 동일 정본)."""
    from strategy_conversation.registry.capability_registry import US_MARKETS

    return bool(set(markets or []) & set(US_MARKETS))


def compile_strategy(
    intent: StrategyIntent,
    report: ValidationReport,
    user_input: str,
) -> ParsedStrategy:
    """검증 통과(READY) intent만 ParsedStrategy로 컴파일한다."""
    if not report.is_valid:
        raise StrategyCompileError(
            f"검증을 통과하지 않은 전략은 컴파일할 수 없습니다 (status={report.status})"
        )
    strategy = intent.strategy
    if strategy is None:
        raise StrategyCompileError("strategy가 없습니다")

    fundamental_filters: List[FundamentalFilter] = []
    entry_signals: List[TechnicalSignal] = []
    exit_signals: List[TechnicalSignal] = []
    buckets = {
        "fundamental_filters": fundamental_filters,
        "entry_signals": entry_signals,
        "exit_signals": exit_signals,
        "exit_fundamental_filters": [],
        "contribution_rules": [],
    }

    for cond in strategy.entry_conditions:
        name, compiled = _compile_condition(cond, "entry")
        buckets[name].append(compiled)
    for cond in strategy.exit_conditions:
        name, compiled = _compile_condition(cond, "exit")
        buckets[name].append(compiled)

    return _build_parsed(strategy, buckets, user_input)


# 검증 리포트의 조건 경로("strategy.entry_conditions[0].value")에서 (역할, 인덱스) 추출
_CONDITION_FIELD_RE = re.compile(r"strategy\.(entry_conditions|exit_conditions)\[(\d+)\]")
_CONDITION_PARAM_FIELD_RE = re.compile(
    r"strategy\.(entry_conditions|exit_conditions)\[(\d+)\]\.parameters\.(\w+)$"
)


def _param_has_registry_default(field: str, strategy) -> bool:
    """누락 필드가 '표준값이 있는 지표 파라미터'인지 판정한다.

    임계값(value)이 없는 조건은 전략의 의미 자체가 미정이므로 컴파일에서 제외한다.
    반면 이동평균 기간·신고가 룩백 같은 **계산 파라미터**는 Registry에 표준값이 있고
    `_compile_technical`이 그 값을 채운다 — 사용자가 명시한 신호("데드크로스에 청산")를
    기간을 안 말했다는 이유로 통째로 버리면 준 정보를 잃는다(A/B 실측 2026-07-26:
    ma_crossover 28건·breakout 9건이 이 경로로 소실). 되묻기 질문은 그대로 유지되므로
    사용자는 기간을 바꿀 수 있다.
    """
    m = _CONDITION_PARAM_FIELD_RE.search(field)
    if not m:
        return False
    conditions = getattr(strategy, m.group(1), None) or []
    index = int(m.group(2))
    if index >= len(conditions):
        return False
    spec = REGISTRY.get(conditions[index].factor)
    pspec = spec.parameters.get(m.group(3)) if spec else None
    return pspec is not None and pspec.default is not None


def _condition_label(cond: StrategyCondition) -> str:
    """되묻기·안내·요약에 쓰는 **사람이 읽는** 조건 라벨.

    Registry에 있는 팩터는 정본 표시명을 쓴다. 없는 팩터(LLM이 만들어 낸 미지원 지표)는
    표시명이 없는데, 내부 식별자를 그대로 쓰면 사용자에게 코드가 노출된다 — 2026-08-04
    실측: "'technical.beta' 조건은 값 확인 전까지 전략에 반영되지 않았어요." 이 경우
    사용자가 실제로 말한 표현(source_text)을 쓰고, 그것도 없으면 최소한 네임스페이스
    접두는 떼어낸다. 라벨이 source_text와 같아도 프론트 요약은 중복 표기하지 않는다
    (builderProgressPresentation.formatPendingCondition).
    """
    spec = REGISTRY.get(cond.factor)
    if spec:
        return spec.display_name
    source = (cond.source_text or "").strip()
    if source:
        return source
    # 분류(클래스) 발화 조건 — 내부 식별자(oscillator) 대신 한글 분류명을 쓴다
    from strategy_conversation.registry.concept_ontology import class_display_name

    cls_name = class_display_name(cond.factor)
    if cls_name:
        ontology_logger.info("분류 표시명 | %s → %s 지표", cond.factor, cls_name)
        return f"{cls_name} 지표"
    return str(cond.factor).rsplit(".", 1)[-1]


def compile_partial(
    intent: StrategyIntent,
    report: ValidationReport,
    user_input: str,
) -> Tuple[ParsedStrategy, List[str], List[Dict[str, Optional[str]]]]:
    """NEEDS_CLARIFICATION 초안에서 확정된 조건만으로 ParsedStrategy를 구성한다.

    누락값이 지적된(missing_fields) 조건과 미지원/컴파일 불가 조건은 기본값으로
    조용히 확정하지 않고 **제외**한다 — 제외 목록을 함께 반환해 호출부가 되묻기
    질문/안내로 명시한다(침묵 왜곡 방지). 검증 통과 전략이면 compile_strategy와 동일.

    세 번째 반환값은 값 미정으로 제외된 조건의 구조화 목록
    [{"role", "label", "source_text"}] — 라벨 문자열(dropped)만으로는 프론트가
    "이해했지만 값을 기다리는 조건"을 요약에 표시할 수 없다(빈 요약이 '이해 못함'으로
    읽히던 2026-08-03 사고). 컴파일 불가 드롭(미지원 배치)은 값의 문제가 아니므로
    여기 넣지 않는다.
    """
    strategy = intent.strategy
    if strategy is None:
        raise StrategyCompileError("strategy가 없습니다")

    pending: Set[Tuple[str, int]] = set()
    for field in report.missing_fields:
        m = _CONDITION_FIELD_RE.search(field)
        if m and not _param_has_registry_default(field, strategy):
            pending.add((m.group(1), int(m.group(2))))

    buckets = {"fundamental_filters": [], "entry_signals": [], "exit_signals": [],
               "exit_fundamental_filters": [], "contribution_rules": []}
    dropped: List[str] = []
    pending_conditions: List[Dict[str, Optional[str]]] = []
    for path, role, conditions in (
        ("entry_conditions", "entry", strategy.entry_conditions),
        ("exit_conditions", "exit", strategy.exit_conditions),
    ):
        for i, cond in enumerate(conditions):
            label = _condition_label(cond)
            if (path, i) in pending:
                dropped.append(label)
                pending_conditions.append(
                    {"role": role, "label": label, "source_text": cond.source_text}
                )
                continue
            try:
                name, compiled = _compile_condition(cond, role)
            except StrategyCompileError:
                dropped.append(label)
                continue
            buckets[name].append(compiled)

    # 시장 국면 필터(v16.14) — 기간·비율이 다 정해지기 전에는 엔진에 싣지 않는다(converter).
    # 개념은 parsed에 남겨 칩 답이 그 자리에 값을 채우게 하고, 값 대기 채널에 올려 "값 확인
    # 전까지 반영되지 않았어요"로 알린다(조용한 소실 금지 — 조건 값 대기와 같은 계약).
    mf = strategy.market_filter
    if mf is not None and not _market_regime_from_spec(mf).is_complete():
        dropped.append(MARKET_REGIME_LABEL)
        pending_conditions.append(
            {"role": "entry", "label": MARKET_REGIME_LABEL, "source_text": mf.source_text}
        )

    # 매크로 조건 필터(v16.31)도 같은 계약 — 시리즈·값·비율이 정해지기 전에는 값 대기로 올린다.
    _macro_models = [_macro_filter_from_spec(m) for m in strategy.macro_filters]
    _executable_macro = MacroFilter.executable(_macro_models)
    for _mf, _model in zip(strategy.macro_filters, _macro_models):
        if _model not in _executable_macro:
            dropped.append(MACRO_FILTER_LABEL)
            pending_conditions.append(
                {"role": "entry", "label": MACRO_FILTER_LABEL, "source_text": _mf.source_text}
            )

    # 목표 변동성(v16.25)도 같은 계약 — 목표 값이 정해지기 전에는 값 대기로 올린다.
    vt = strategy.volatility_target
    if vt is not None and vt.target_percent is None:
        dropped.append(VOL_TARGET_LABEL)
        pending_conditions.append(
            {"role": "entry", "label": VOL_TARGET_LABEL, "source_text": vt.source_text}
        )

    # 현금 하한(v16.22)도 같은 계약 — 수준이 정해지기 전에는 엔진에 싣지 않고 값 대기로 올린다.
    pool = strategy.backtest.cash_pool
    if pool is not None and not pool.is_complete():
        dropped.append(CASH_RESERVE_LABEL)
        pending_conditions.append({
            "role": "entry", "label": CASH_RESERVE_LABEL,
            "source_text": next(iter(pool.source_texts), None)})

    return _build_parsed(strategy, buckets, user_input), dropped, pending_conditions


# 값 대기 채널·안내에 쓰는 시장 국면 필터 표기(프론트 en.ts가 번역한다).
MARKET_REGIME_LABEL = "시장 국면 필터"
MACRO_FILTER_LABEL = "매크로 조건 필터"


def _macro_filter_from_spec(spec) -> MacroFilter:
    """MacroFilterSpec → 엔진 MacroFilter. 시리즈 id·연산자는 capability_validator가 정본화한 뒤다."""
    from engine.macro_data import MACRO_SERIES
    series = spec.series if spec.series in MACRO_SERIES else None
    mode = spec.mode if spec.mode in ("level", "change", "ma") else "level"
    op = spec.operator if spec.operator in ("<", "<=", ">", ">=", "crosses_above", "crosses_below") else None
    period = int(spec.period) if spec.period is not None and 2 <= int(spec.period) <= 500 else None
    exposure = spec.exposure_pct if spec.exposure_pct is not None and 0 <= spec.exposure_pct < 100 else None
    return MacroFilter(role=spec.role, series=series, mode=mode, operator=op, value=spec.value, period=period,
                       exposure_pct=exposure)
VOL_TARGET_LABEL = "목표 변동성"
CASH_RESERVE_LABEL = "현금 하한"


def _market_regime_from_spec(mf) -> MarketRegime:
    """MarketFilterSpec → 엔진 MarketRegime. 값 대기 판정(is_complete)의 정본은 엔진 모델이다."""
    return MarketRegime(
        index=mf.index, triggers=mf.triggers, ma_period=mf.ma_period,
        volatility_period=mf.volatility_period, volatility_multiple=mf.volatility_multiple,
        exposure_pct=mf.exposure_pct,
    )


def _rank_component_from_spec(rank) -> Optional[dict]:
    """RankingSpec 하나 → 엔진 구성 지표 {metric, direction, lookback_days} (FR-BT-061).

    metric은 검증기가 정본 id로 정규화한 뒤다. 방향은 사용자가 말했으면 그것, 아니면
    지표의 자연 방향(온톨로지 polarity)이다 — 엔진이 극성을 몰라도 되게 컴파일러가 확정한다.
    자연 방향이 없는 지표(시가총액 등 polarity none)는 엔진 기본값과 같은 top이다.
    등록되지 않은 metric(검증기가 제거했어야 할 항목)은 None — 임의 지표로 바꿔치지 않는다.
    """
    spec = REGISTRY.get(rank.metric)
    binding = spec.engine_binding if spec else None
    if binding is None:
        return None
    direction = rank.direction or natural_ranking_direction(rank.metric) or "top"
    lookback = rank.lookback_days if binding[0] == "ranking" else None
    comp = {"metric": binding[1], "direction": direction, "lookback_days": lookback}
    # 12-1 모멘텀·묶음 점수(v16.14) — 값이 있을 때만 싣는다(없으면 종전 구성 지표 그대로).
    if rank.skip_days and binding[1] == "return":
        comp["skip_days"] = int(rank.skip_days)
    if rank.group:
        comp["group"] = rank.group
    # 지표별 가중치(v16.24) — 말한 값만, 1은 동일 가중과 같으므로 싣지 않는다(해시 불변).
    if rank.weight is not None and rank.weight > 0 and rank.weight != 1:
        comp["weight"] = float(rank.weight)
    return comp


def _build_parsed(strategy, buckets: dict, user_input: str) -> ParsedStrategy:
    ranking_metric = None
    ranking_lookback = None
    ranking_direction = None
    ranking_quantile_groups = None
    ranking_components = None
    ranking_skip_days = None
    ranking_accumulation_days = None
    ranking_entry_delay_days = None
    ranking_expiry_days = None
    # 검증기(capability_validator)가 metric을 정본 id로 정규화하고 미지원 항목을 제거한 뒤다.
    # 등록되지 않은 metric이 남아 있으면 그 항목은 랭킹에서 뺀다 — 과거의 'return' 폴백은
    # 사용자가 말하지 않은 수익률 랭킹을 만들어냈다(2026-08-17 사고). 임의 보정 금지.
    ranks = []
    for rank in strategy.ranking:
        if REGISTRY.get(rank.metric) is None or REGISTRY.get(rank.metric).engine_binding is None:
            logger.warning("등록되지 않은 랭킹 지표를 건너뜀(검증기 누락?): %s", rank.metric)
            continue
        ranks.append(rank)
    if len(ranks) >= 2:
        # Distinct lookbacks of the same metric are distinct ranking components.
        # Collapse exact repeats to avoid counting one component twice.
        seen: Set[Tuple[Any, ...]] = set()
        ranking_components = []
        for rank in ranks:
            comp = _rank_component_from_spec(rank)
            key = (
                comp["metric"], comp["direction"], comp.get("lookback_days"),
                comp.get("skip_days"), comp.get("group"),
            )
            if key in seen:
                continue
            seen.add(key)
            ranking_components.append(comp)
        if len(ranking_components) >= 2:
            ranking_metric = "composite"
            ranking_quantile_groups = next(
                (r.quantile_groups for r in ranks if r.quantile_groups), None
            )
        else:
            # 중복 제거 후 1개 = 단일 랭킹으로 취급.
            ranks = ranks[:1]
            ranking_components = None
    if ranking_metric is None and ranks:
        rank = ranks[0]
        spec = REGISTRY.get(rank.metric)
        binding = spec.engine_binding
        if binding[0] == "fundamental_filter":
            ranking_metric = binding[1]
            # 방향을 사용자가 말하지 않았으면(rank.direction=None) 지표의 자연 방향을
            # 쓴다 — 엔진 기본값은 무조건 top이라, PER처럼 낮을수록 저평가인 지표에서
            # 침묵이 '가장 비싼 종목 선정'으로 뒤집힌다(온톨로지 polarity가 정본).
            # 자연 방향이 없는 지표(시가총액·배당성향 등 none)는 None으로 두어 기존
            # 동작을 유지한다 — 억지 방향을 만들지 않는다.
            direction = rank.direction or natural_ranking_direction(rank.metric)
            # top은 엔진 기본값이라 저장하지 않는다(방향 미지정 기존 전략의 해시 불변).
            ranking_direction = "bottom" if direction == "bottom" else None
            ontology_logger.info(
                "랭킹 방향 확정 | metric=%s 사용자명시=%s 최종=%s(저장=%s)",
                rank.metric, rank.direction or "없음(온톨로지 조회)",
                direction or "미정", ranking_direction,
            )
        else:
            # 가격 산출 랭킹 — 엔진 키는 binding[1]('return'/'volatility').
            ranking_metric = binding[1]
            ranking_lookback = rank.lookback_days
            if rank.skip_days and ranking_metric == "return":
                ranking_skip_days = int(rank.skip_days)
            if ranking_metric == "residual_reversal":
                # 개방 파라미터(v16.17, 사용자 결정 2026-09-20): 말하지 않은 값은 기본값(60/5)으로
                # 확정해 정본 DSL에 싣는다 — 조합마다 strategy_id가 달라야 한다. 허용 밖 값은
                # 싣지 않는다(검증기가 되묻는다 — 임의 값으로 바꿔치지 않는다).
                from engine import residual_factor as _rf

                def _allowed(value, default, choices):
                    if value is None:
                        return default
                    return int(value) if int(value) in choices else None

                ranking_lookback = _allowed(
                    rank.lookback_days, _rf.DEFAULT_LOOKBACK, _rf.REGRESSION_LOOKBACKS)
                ranking_accumulation_days = _allowed(
                    rank.accumulation_days, _rf.DEFAULT_ACCUMULATION, _rf.ACCUMULATION_DAYS)
            if ranking_metric == "pead":
                # 발표 자격 창(v16.19): 잔차 반전과 같은 계약 — 말하지 않은 값은 기본값(2·60)으로
                # 확정해 정본 DSL에 싣는다(조합마다 strategy_id가 달라야 한다). 범위 밖 값은
                # 싣지 않는다(검증기가 되묻는다 — 임의 값으로 바꿔치지 않는다).
                from engine import earnings_factor as _ef
                from strategy_conversation.registry.indicator_registry import resolve as _resolve

                _spec = _resolve("ranking.pead").parameters

                def _within(value, default, param):
                    if value is None:
                        return default
                    value = int(value)
                    return value if param.minimum <= value <= param.maximum else None

                ranking_entry_delay_days = _within(
                    rank.entry_delay_days, _ef.DEFAULT_ENTRY_DELAY_DAYS, _spec["entry_delay_days"])
                ranking_expiry_days = _within(
                    rank.expiry_days, _ef.DEFAULT_EXPIRY_DAYS, _spec["expiry_days"])
            # 방향은 재무 팩터 분기와 같은 계약 — 저변동성(lower_better)은 침묵이
            # '가장 출렁이는 종목 선정'으로 뒤집히지 않게 온톨로지가 bottom을 채운다.
            # return(higher_better)은 top이라 저장값 None 그대로다(기존 해시 불변).
            direction = rank.direction or natural_ranking_direction(rank.metric)
            if direction == "bottom":
                ranking_direction = "bottom"
            elif direction == "top" and ranking_metric == "volatility":
                # 변동성의 **엔진 기본 방향은 bottom**(backtest_engine 변동성 분기) —
                # 명시적 top을 None으로 접으면 엔진 기본에 삼켜져 고변동성 요청이
                # 저변동성으로 뒤집힌다. top도 저장한다(재무 분기의 None 규칙과 다른 이유).
                ranking_direction = "top"
            else:
                ranking_direction = None
        # 분위 그룹 비교(FR-BT-060) — 랭킹이 있어야만 성립하므로 여기서만 통과시킨다.
        ranking_quantile_groups = rank.quantile_groups

    # 업종·지정 종목은 LLM이 뽑은 표현('반도체', 'HBM', '삼성전자')을 registry가 정본 값으로
    # 해석한다 — 사용자 원문을 다시 읽지 않는다(nl_interpretation_contract § 3).
    sector_value, unresolved_sectors = resolve_sectors(strategy.universe.sectors)
    target_symbols, unresolved_symbols = resolve_symbols(strategy.universe.symbols)
    # 고정 배분(v16.28) — 종목 표기를 정본 코드로 옮기고, 지정 종목 목록에도 더한다(배분 대상이 곧 종목).
    target_weights = None
    if strategy.portfolio.target_weights:
        target_weights = {}
        for ref, pct in strategy.portfolio.target_weights.items():
            codes, missing = resolve_symbols([ref])
            if codes:
                target_weights[codes[0]] = float(pct)
                if codes[0] not in target_symbols:
                    target_symbols = list(target_symbols) + [codes[0]]
            else:
                unresolved_symbols = list(unresolved_symbols) + list(missing)
        target_weights = target_weights or None
    cash_asset_code = None
    if strategy.portfolio.cash_asset:
        codes, missing = resolve_symbols([strategy.portfolio.cash_asset])
        if codes:
            cash_asset_code = codes[0]
        else:
            unresolved_symbols = list(unresolved_symbols) + list(missing)
    # 전술 자산배분(v16.29) — 자산 표기를 코드로 옮기고 지정 종목에 합류, 선정=스케줄 랭킹.
    taa_spec = None
    if strategy.taa is not None:
        _lists = {}
        for _key in ("offensive", "defensive", "canary"):
            _codes = []
            for ref in getattr(strategy.taa, _key) or []:
                codes, missing = resolve_symbols([ref])
                if codes:
                    if codes[0] not in _codes:
                        _codes.append(codes[0])
                else:
                    unresolved_symbols = list(unresolved_symbols) + list(missing)
            _lists[_key] = _codes
        taa_spec = TaaSpec(model=strategy.taa.model, top_n=strategy.taa.top_n, **_lists)
        for code in taa_spec.symbols():
            if code not in target_symbols:
                target_symbols = list(target_symbols) + [code]
        ranking_metric = "taa"
    if unresolved_sectors or unresolved_symbols:
        # 조용한 소실 방지 — 되묻기/미지원 안내 채널은 상위(primary)가 소유한다.
        logger.info(
            "universe resolve miss | sectors=%s symbols=%s",
            unresolved_sectors, unresolved_symbols,
        )

    # ETF 유니버스의 테마/상품명은 LLM이 해석한 etf_theme만 쓴다(프롬프트 규칙 6-1).
    # 과거의 원문 결정적 추출 폴백(extract_etf_theme)은 사용자 원문을 정규식으로 읽는
    # 계약 위반이라 제거했다(2026-07-26, nl_interpretation_contract § 3) — LLM이 비우면
    # 테마 제한 없는 ETF 유니버스로 두고, 누락은 프롬프트·검증 레이어에서 개선한다.
    # 시장 미언급(markets=[])의 기본값은 **시스템이** 정한다. LLM이 기본값을 지어내면
    # "사용자가 실제로 말했나"(provenance)가 출력에서 지워져, 되묻기 게이트가 그 답을
    # 사용자 원문 정규식으로 복원하게 된다(계약 위반 — response/provenance.py 참조).
    # 값 자체는 종전과 동일하다: 섹터 제한이 있으면 양시장, 아니면 KOSPI200.
    # 신규 상장 종목은 대부분 코스닥에 들어오므로 KOSPI200(시총 상위 200) 기본값이면
    # 유니버스가 거의 비어 버린다 — 섹터 전략과 같은 이유로 양시장을 기본으로 둔다.
    new_listing_only = strategy.universe.new_listing_only
    listing_from = strategy.universe.listing_from
    listing_to = strategy.universe.listing_to
    # [축 구분, FR-STR-074 ⑩] 미국 분류 라벨은 sector(한국 정본)가 아니라 us_industry로
    # 간다 — 한국 섹터 검증기가 미국 라벨을 조용히 버리기 때문이다. 라벨로 인식된 표현은
    # 미해결 목록에서도 뺀다(되묻기·미지원 안내가 중복으로 나가지 않게).
    us_industry = None
    # 판정은 **시장** 기준이다(strategy_slots·nl_parser의 초기 자본 통화 판정과 동일) — 언어로만
    # 가르면 KR 레인에서 "S&P500에서 반도체"가 한국 섹터 정본(sector)으로 컴파일돼 엔진이
    # "한국 업종 분류는 미국 유니버스에 적용할 수 없습니다"로 실패한다(2026-09-03 감사).
    if ui_language.get_ui_language() == "en" or _is_us_markets(list(strategy.universe.markets)):
        from engine.universe_pit import us_industry_label

        for term in strategy.universe.sectors:
            label = us_industry_label(term)
            if label is not None:
                us_industry = label
                unresolved_sectors = [t for t in unresolved_sectors if t != term]
                break
        if _is_us_markets(list(strategy.universe.markets)):
            # 미국 유니버스에 한국 섹터 정본은 성립하지 않는다 — 라벨로 못 옮긴 표현은
            # 조용히 버리지 않고 미해결 목록에 남겨 상위(primary) 되묻기·안내 채널로 보낸다.
            for term in strategy.universe.sectors:
                if us_industry_label(term) is None and term not in unresolved_sectors:
                    unresolved_sectors.append(term)
            sector_value = None

    if ui_language.get_ui_language() == "en":
        # [지역 격리] /us 요청(표시 언어 en — 지역이 곧 언어, lib/geo/region)의 시장
        # 미언급 기본값은 S&P500이다(KR 기본 KOSPI200과 같은 '대형주·유동성 우선' 눈높이).
        # KR 기본값이 새면 미국 서비스가 한국 유니버스를 조립한다(2026-08-26 실측:
        # /us EN "AI-Related Stock Investment Strategy" → KR 66종목). 명시 지정은
        # 그대로 두고 — 한국 시장 명시는 capability validator가 거절한다.
        # 업종 필터가 있는데 시장을 말하지 않았으면 미국 **전체**가 기본이다 — S&P500을
        # 기본으로 두면 "airline stocks"가 지수 안의 3~4곳으로 조용히 좁혀진다(한국이
        # 섹터 전략에서 양시장을 기본으로 두는 것과 같은 이유, FR-STR-066 ③).
        markets = list(strategy.universe.markets) or (["US"] if us_industry else ["SP500"])
    else:
        # 시가총액 상위 N(v16.19)도 양시장이 기본이다 — KOSPI200이면 모집단이 200종목이라
        # '상위 500'이 성립하지 않고, 엔진은 지수 상위 N(200)을 먼저 써 사용자의 N을 덮는다
        # (2026-09-21 실측: 상위 500을 말했는데 유니버스 201종목).
        markets = list(strategy.universe.markets) or (
            ["KOSPI", "KOSDAQ"]
            if (sector_value or new_listing_only or strategy.universe.market_cap_top_n)
            else ["KOSPI200"]
        )
    etf_theme = strategy.universe.etf_theme if markets == ["ETF"] else None
    # 적립식은 지정 종목 전용인데, 국내 ETF 상품명은 종목 registry가 아니라 상품 키워드(etf_theme)
    # 로 착지한다("TIGER 미국S&P500"). 키워드가 상품 하나와 **정확히** 일치하면 그 상품이 곧 사 모을
    # 종목이다 — 승격하지 않으면 적립 계획이 성립하지 않아 매수 조건을 되묻는다(2026-09-21 실측).
    # 적립식에만 한정한다: 일반 전략의 단일 상품 유니버스 동작은 건드리지 않는다.
    if (etf_theme and not target_symbols
            and strategy.backtest.contribution_amount and strategy.backtest.contribution_period):
        from engine.universe_pit import resolve_single_etf_product

        _product = resolve_single_etf_product(etf_theme)
        if _product is not None:
            target_symbols = [_product["symbol"]]

    portfolio = strategy.portfolio
    risk = strategy.risk_management
    bt = strategy.backtest
    mf = strategy.market_filter

    return ParsedStrategy(
        description=user_input,
        universe=markets,
        sector=sector_value,
        us_industry=us_industry,
        # 출처 축 표기 — 분류로 확정된 유니버스이거나, 검증기가 이미 전개한 테마·회사
        # 앵커 집합이면 그 축을 남긴다(둘 다 아니면 체인이 채운다).
        universe_source=(
            "industry" if us_industry
            else (strategy.universe.theme_source if target_symbols else None)
        ),
        target_symbols=target_symbols,
        etf_theme=etf_theme,
        # 테마 출처는 지정 종목이 있을 때만 통과시킨다 — 이 필드는 "이 종목들이 어느
        # 테마에서 왔는가"라는 출처 표기이므로 종목 없이 표기만 남으면 거짓이 된다.
        # (표기를 종목 목록으로 바꾸는 것은 컴파일이 아니라 지식 조회 — primary의 테마 체인.)
        theme_universe=strategy.universe.theme if target_symbols else None,
        new_listing_only=new_listing_only,
        # 유니버스 사전 필터(v16.19) — 말한 값만 싣는다(기본값 확정 없음).
        universe_market_cap_top_n=strategy.universe.market_cap_top_n,
        # 업종 제외 필터(v16.24) — 검증기가 정본화한 목록(ParsedStrategy 검증기가 한 번 더 정본화).
        exclude_sectors=list(strategy.universe.exclude_sectors) or None,
        universe_liquidity_exclude_bottom_pct=strategy.universe.liquidity_exclude_bottom_percent,
        universe_liquidity_lookback_days=strategy.universe.liquidity_lookback_days,
        # 유니버스 사전 필터 확장(v16.32) — 시총 하위 분위 제외·적자기업 제외.
        universe_market_cap_exclude_bottom_pct=strategy.universe.market_cap_exclude_bottom_percent,
        universe_exclude_loss_making=strategy.universe.exclude_loss_making,
        # 소형주 멀티팩터 사전 필터(v16.57).
        universe_market_cap_keep_bottom_pct=strategy.universe.only_smallest_market_cap_percent,
        universe_exclude_quarterly_loss_making=strategy.universe.exclude_quarterly_loss_making,
        universe_exclude_foreign_companies=strategy.universe.exclude_foreign_companies,
        # 관리종목 제외(v16.59) — 말하지 않았거나 false면 None(정본 DSL에 키 없음, 기존 해시 불변).
        universe_exclude_administrative_issues=True if strategy.universe.exclude_administrative_issues else None,
        listing_from=listing_from,
        listing_to=listing_to,
        fundamental_filters=buckets["fundamental_filters"],
        entry_signals=buckets["entry_signals"],
        exit_signals=buckets["exit_signals"],
        exit_fundamental_filters=list(buckets.get("exit_fundamental_filters") or []),
        entry_logic=strategy.entry_logic,
        ranking_metric=ranking_metric,
        ranking_lookback_days=ranking_lookback,
        ranking_direction=ranking_direction,
        ranking_quantile_groups=ranking_quantile_groups,
        ranking_components=ranking_components,
        ranking_skip_days=ranking_skip_days,
        ranking_accumulation_days=ranking_accumulation_days,
        ranking_entry_delay_days=ranking_entry_delay_days,
        ranking_expiry_days=ranking_expiry_days,
        # 비중 방식(v16.14·v16.28) — 검증기가 정본 값으로 정규화한 뒤다(모르는 값은 검증기가 비웠다).
        allocation_type=(
            "schedule" if taa_spec is not None
            else portfolio.weighting if portfolio.weighting in caps.SUPPORTED_WEIGHTINGS else "equal"
        ),
        taa=taa_spec,
        allocation_lookback_days=(
            portfolio.weighting_lookback_days
            if portfolio.weighting in ("inverse_volatility",) + caps.OPTIMIZER_WEIGHTINGS else None
        ),
        target_weights=target_weights if portfolio.weighting == "fixed" else None,
        rebalance_threshold_pct=portfolio.rebalance_band_percent,
        min_holding_days=portfolio.min_hold_period_days,
        cash_asset=cash_asset_code,
        absolute_momentum_threshold_pct=portfolio.absolute_momentum_threshold_percent,
        stop_cooldown_days=risk.stop_cooldown_days,
        trailing_stop_activation_pct=risk.trailing_stop_activation,
        partial_take_profits=[
            PartialTakeProfit(profit_pct=p.profit_percent, sell_pct=p.sell_percent)
            for p in risk.partial_take_profits
        ],
        position_sizing=(PositionSizing(
            method=risk.position_sizing.method,
            risk_per_trade_pct=risk.position_sizing.risk_per_trade_percent,
            atr_period=risk.position_sizing.atr_period,
            atr_multiple=risk.position_sizing.atr_multiple,
            kelly_fraction=risk.position_sizing.kelly_fraction,
        ) if risk.position_sizing is not None else None),
        entry_limit_pct=bt.entry_limit_percent,
        volatility_breakout_k=bt.volatility_breakout_k,
        exit_limit_pct=bt.exit_limit_percent,
        entry_tranches=(EntryTranches(
            count=bt.entry_tranches.count, step_pct=bt.entry_tranches.step_percent,
            levels=[TrancheLevel(drop_pct=lv.drop_percent, size_pct=lv.buy_percent)
                    for lv in bt.entry_tranches.levels],
            first_pct=bt.entry_tranches.first_percent,
        ) if bt.entry_tranches is not None else None),
        slippage_model=("volume_impact" if bt.slippage_model == "volume_impact" else None),
        slippage_impact_coeff=bt.slippage_impact_coeff if bt.slippage_model == "volume_impact" else None,
        max_position_weight_pct=portfolio.max_weight_percent,
        max_sector_weight_pct=portfolio.max_sector_weight_percent,
        market_regime=_market_regime_from_spec(mf) if mf is not None else None,
        macro_filters=[_macro_filter_from_spec(m) for m in strategy.macro_filters],
        # 계절 필터·목표 변동성(v16.25) — 값 대기 판정은 ParsedStrategy 모델(is_complete)이 정본.
        seasonal_months=(list(strategy.seasonality.invest_months)
                         if strategy.seasonality is not None else None),
        volatility_target=(VolatilityTarget(target_pct=strategy.volatility_target.target_percent)
                           if strategy.volatility_target is not None else None),
        max_positions=portfolio.selection_count if portfolio.selection_count is not None else 10,
        # 위 줄이 기본값 10을 물질화하면서 출처가 지워진다 — 그 사실만 따로 남긴다.
        # 선정 범위 판정(engine/selection_scope.py)이 "사용자가 종목 수를 말했는가"를
        # 물어야 하는데, 값만으로는 '10이라고 말했다'와 '아무 말 없었다'가 같아 보인다.
        max_positions_explicit=portfolio.selection_count is not None,
        # 그룹당 보유 상한(FR-BT-060b) — 분위 그룹 모드에서 사용자가 말한 종목 수는
        # 그룹당 상한이다. selection_count는 사용자가 말했을 때만 non-null이므로
        # (LLM 계약: 지어내기 금지) 물질화 기본값(10)과 달리 provenance가 필요 없다.
        ranking_group_cap=(
            portfolio.selection_count if ranking_quantile_groups else None
        ),
        # 비율 선정 — 있으면 엔진이 max_positions(개수) 대신 후보 수 기준 비율로 선정한다.
        max_positions_pct=portfolio.selection_percent,
        hold_period_days=portfolio.hold_period_days,
        rebalancing_period=portfolio.rebalance_frequency or ("monthly" if taa_spec is not None else "none"),
        # 방식 미언급은 종전 동작(종목 교체)이다 — 되묻기 게이트가 provenance로 물으며,
        # 여기서 조용히 다른 값으로 확정하지 않는다(FR-BT-067).
        rebalance_method=portfolio.rebalance_method or "reconstitute",
        stop_loss_pct=risk.stop_loss,
        take_profit_pct=risk.take_profit,
        trailing_stop_pct=risk.trailing_stop,
        max_mdd_limit_pct=risk.max_mdd_limit,
        backtest_period=bt.period or "5y",
        backtest_start_date=bt.start_date,
        backtest_end_date=bt.end_date,
        execution_timing=bt.execution_timing or "next_open",
        # 초기 자본 기본값은 시장 통화를 따른다 — 엔진 숫자는 데이터 통화 그대로라
        # 미국 전략에 원화 기본(1천만)을 쓰면 $10,000,000이 된다(2026-08-26).
        # $10,000은 플랜 모달 FREE 모의 투자금과 정합(engine.nl_parser USD 체계).
        initial_capital=(
            bt.initial_capital if bt.initial_capital is not None
            else (10_000.0 if _is_us_markets(markets) else 10_000_000.0)
        ),
        fee_rate=bt.fee_rate if bt.fee_rate is not None else 0.015,
        slippage_rate=bt.slippage_rate if bt.slippage_rate is not None else 0.05,
        # 거래세는 기본값을 물질화하지 않는다 — None이 곧 '시행일 기준 법정 세율'이다.
        sell_tax_rate=bt.sell_tax_rate,
        # 정액 적립식(v16.20) — 기본값을 물질화하지 않는다(둘 다 말해야 적립식이다).
        contribution_amount=bt.contribution_amount,
        contribution_period=bt.contribution_period,
        # 정기 인출(v16.33) — 적립과 같은 계약(둘 다 말해야 인출이다). 비교 지수도 말했을 때만.
        withdrawal_amount=bt.withdrawal_amount,
        withdrawal_period=bt.withdrawal_period,
        benchmark=bt.benchmark,
        contribution_rules=list(buckets.get("contribution_rules") or []),
        cash_pool=CashPool(
            reserve_pct=bt.cash_pool.reserve_pct, reserve_amount=bt.cash_pool.reserve_amount,
            reserve_stated=bt.cash_pool.reserve_stated, max_buy_pct=bt.cash_pool.max_buy_pct,
        ) if bt.cash_pool is not None else None,
    )
