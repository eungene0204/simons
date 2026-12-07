"""Capability Validator — LLM이 추출한 지표/기능이 시스템에서 실행 가능한지 판정.

LLM이 이해하는 지표라고 해서 실행 가능한 것은 아니다. Registry가 최종 판정하며,
지원하지 않는 지표를 비슷한 지표로 조용히 대체하지 않는다 — 대체 후보가 있으면
suggested_fixes로 명시 제안만 한다(사용자 확인 필요).

부수 효과: 해석에 성공한 조건의 factor를 canonical ID로 정규화한다(컴파일 준비).
"""

from __future__ import annotations

import logging
import re
from typing import List, Tuple

import ui_language
from strategy_conversation.interpreter.models import StrategyIntent
from strategy_conversation.registry import capability_registry as caps
from strategy_conversation.registry.concept_ontology import (
    concept_spec,
    is_class_id,
    logger as ontology_logger,
)
from strategy_conversation.registry.indicator_registry import (
    RANKING_INGREDIENTS, REGISTRY, factor_ids_named_in, resolve, with_same_name_variants,
)

logger = logging.getLogger("strategy_interpreter.capability")

# 스키마 필드 경로 꼴의 factor(concept.time_based_exit·technical.beta …)는 LLM이 지어낸
# **내부 식별자**다 — 사용자 안내에 그대로 인용하면 쓴 적 없는 영문 경로가 화면에 나간다
# (잔여 미지원 안내의 field_path_rx와 같은 판정). 사람이 읽는 이름('미지의지표')은 그대로 쓴다.
_IDENTIFIER_FACTOR_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+$")
# 우리 네임스페이스를 접두로 단 표기도 식별자다("concept.없는개념" — 뒤가 한글이어도
# 'concept.'은 사용자가 쓴 말이 아니다). 목록은 우리 스키마의 이름들이다.
_INTERNAL_NAMESPACES = frozenset({
    "technical", "fundamental", "ranking", "concept", "class",
    "risk_management", "portfolio", "backtest", "time",
})


def _is_internal_factor_name(factor: str) -> bool:
    name = (factor or "").strip()
    if not name:
        return True
    if _IDENTIFIER_FACTOR_RE.match(name):
        return True
    return "." in name and name.split(".", 1)[0].strip().lower() in _INTERNAL_NAMESPACES

_COMPARISON_OPS = ("<", "<=", ">", ">=")
# 교차 연산자 → 같은 방향의 수준 비교(오실레이터 전용 정규화, 위 주석 참조)
_CROSS_TO_COMPARISON = {"crosses_above": ">", "crosses_below": "<"}


def _operator_notice_label(operator: str) -> str:
    """Render a validator operator for users without exposing internal enum names."""
    if operator == "crosses_above":
        return ui_language.msg("상향 돌파", "upward crossover")
    if operator == "crosses_below":
        return ui_language.msg("하향 돌파", "downward crossover")
    if operator in _COMPARISON_OPS:
        return operator
    return ui_language.msg("선택한 연산자", "the selected operator")

# 교차 방향이 역할(signal_type)로만 정해지는 지표 — 엔진 signals.py의 crossover(direction)이
# buy=golden/sell=dead로 고정한다. 매수 칸의 crosses_below는 표현 불가(컴파일러도 같은 판정).
_DIRECTIONAL_CROSS_LEAVES = frozenset({"technical.ma_crossover", "technical.ema", "technical.macd", "technical.breakout",
                                        "technical.volume_spike"})
_ROLE_CROSS_DIRECTION = {"진입": "crosses_above", "청산": "crosses_below"}
# 역할 고정 레거시 볼린저(매수=종가≤하단, 매도=종가≥상단)가 표현하는 방향 — 디컴파일 표기와 같다.
# 반대 방향('상단 돌파 매수'·'하단 닿으면 청산')은 밴드 지정 볼린저(v16.39)로만 표현된다.
_LEGACY_BOLLINGER_DIRECTION = {"진입": "crosses_below", "청산": "crosses_above"}


def _condition_identity(cond) -> tuple:
    """정규화가 끝난 조건의 **구조 동일성** 키 — 값이 None인 파라미터는 없는 것으로 본다."""
    params = tuple(sorted(
        (name, float(value) if isinstance(value, (int, float)) else str(value))
        for name, value in cond.parameters.items() if value is not None
    ))
    amount_mode = (cond.buy_amount_mode or "set") if cond.buy_amount is not None else None
    return (
        cond.factor, cond.operator, cond.value, cond.unit, params,
        cond.buy_amount, amount_mode,
    )


def _dedupe_identical_conditions(role: str, conditions: list) -> list:
    """같은 역할 안에서 정규화 결과가 **완전히 같은** 조건은 한 번만 남긴다(첫 항목 유지).

    9B 드리프트 실측(2026-08-18, 프롬프트 3.9): "5일 EMA가 20일 EMA를 위로 돌파할 때 매수…
    EMA 데드크로스가 나오면 청산"에서 청산을 두 조각으로 냈다 — 사용자가 말한
    `concept.dead_cross`(인용 'EMA 데드크로스가 나오면 청산하고')와, 진입 인용을 그대로 단
    `technical.ma_crossover crosses_below 1/20` 미러. 둘 다 각자 정당한 경로(개념 전개·
    인용 기반 EMA 착지·기간 교정)를 거쳐 `technical.ema crosses_below 5/20`이 되므로
    미러 가드(반대 방향은 보존)로는 걸러지지 않고, 요약 카드에 'EMA 데드크로스'가 두 줄로
    나갔다. 같은 조건의 반복은 의미가 0이라(AND/OR 어느 쪽이든 항등) 지우는 것이 정규화다
    — 원문을 읽지 않고 LLM 출력 두 조각의 구조만 대조한다(§ 3-1). 기간·연산자·값이 하나라도
    다르면 다른 신호이므로 남긴다(예: EMA 5/20 데드크로스와 20/60 데드크로스).
    """
    seen: set = set()
    kept = []
    for cond in conditions:
        key = _condition_identity(cond)
        if key in seen:
            ontology_logger.info(
                "동일 조건 중복 제거 | %s 조건 factor=%s operator=%s parameters=%s 원문=%r",
                role, cond.factor, cond.operator, cond.parameters, cond.source_text,
            )
            continue
        seen.add(key)
        kept.append(cond)
    return kept


def _drop_valueless_quote_twins(role: str, conditions: list) -> list:
    """같은 인용·같은 지표의 **값 있는** 조건이 있는 값 없는 조건은 그 조건의 껍데기다.

    120B 실측(2026-10-07 예시 46, 2/3): "RSI가 30 이하로 떨어졌다가 다시 반등하는"을
    `rsi crosses_above 30`(반등)과 값 없는 `rsi >=` 두 조각으로 냈다 — 사용자가 30을
    말했는데 "진입 조건의 RSI 기준값을 얼마로 할까요?"가 물어졌다. 값 없는 쪽은 같은 말을
    한 번 더 옮긴 조각이라 되물을 값이 없다. 판정은 LLM 출력 두 조각의 지표·인용 표기
    대조뿐이다(원문을 읽지 않는다). 인용이 한쪽에 포함돼도(조사·꼬리 차이) 같은 말로 본다.
    """
    def _quote(cond) -> str:
        return _compact_text(cond.source_text or "")

    # 4자 미만 인용은 우연 포함이 잦다(안내 레인 대조와 같은 하한).
    valued = [(cond.factor, _quote(cond)) for cond in conditions
              if cond.value is not None and len(_quote(cond)) >= 4]
    kept = []
    for cond in conditions:
        quote = _quote(cond)
        if cond.value is None and len(quote) >= 4 and any(
            factor == cond.factor and (quote in other or other in quote)
            for factor, other in valued
        ):
            ontology_logger.info(
                "값 없는 인용 쌍둥이 제거 | %s 조건 factor=%s operator=%s 원문=%r",
                role, cond.factor, cond.operator, cond.source_text,
            )
            continue
        kept.append(cond)
    return kept


def _compact_text(text: str) -> str:
    return re.sub(r"\s+", "", str(text or "")).lower()


_LOWER_OPERATORS = ("<", "<=")
_HIGHER_OPERATORS = (">", ">=")
# 조건 지표를 랭킹 자리에 낸 출력의 정본 랭킹 지표 — validate_capability의 랭킹 정규화와 거울
# 대조가 같은 표를 본다(랭킹만 먼저 정규화되면 같은 개념의 조건 껍데기가 거울로 안 잡힌다).
_RANKING_CANONICAL = {
    "technical.volatility": "ranking.volatility",
    "technical.relative_return": "ranking.relative_return",
}


def _ranking_id(metric: str) -> str:
    spec = resolve(metric)
    factor_id = spec.id if spec is not None else metric
    return _RANKING_CANONICAL.get(factor_id, factor_id)


def ranking_mirrored_by(cond, ranking):
    """값 없는 조건이 같은 표현을 담은 랭킹 항목의 거울이면 그 랭킹 항목을 돌려준다.

    입력은 둘 다 LLM 구조화 출력이다(사용자 원문을 읽지 않는다). 거울 조건: 비교 값이 없고,
    ① 같은 지표가 랭킹에 있으며 방향이 어긋나지 않거나(연산자 없음·랭킹 방향 미지정은 어긋남
    없음) ② 계열(class.*) 껍데기인데 인용이 이름으로 부른 지원 지표가 전부 랭킹에 있는 경우.
    합성 시그널 랭킹은 재료 지표(RANKING_INGREDIENTS)도 랭킹에 있는 것으로 본다 — 시그널의
    계산 과정을 풀어 말한 구절('EPS 데이터가 있는'·'초과수익률 시그널')은 그 랭킹의 거울이다.
    """
    if cond.value is not None:
        return None
    by_metric = {}
    for rank in ranking:
        by_metric.setdefault(_ranking_id(rank.metric), rank)
    rank = by_metric.get(_ranking_id(cond.factor))
    if rank is not None:
        if cond.operator in _LOWER_OPERATORS and rank.direction == "top":
            return None
        if cond.operator in _HIGHER_OPERATORS and rank.direction == "bottom":
            return None
        return rank
    if cond.operator is not None or not str(cond.factor).startswith("class."):
        return None
    # 계열(class.*) 껍데기 — 인용이 이름으로 부른 지원 지표가 전부 랭킹에 있으면 같은
    # 표현의 거울이다(120B 실측: '…종합한 품질 점수'가 품질 묶음 랭킹과 '어떤 퀄리티
    # 지표를 쓸까요?' 계열 질문 양쪽으로 나갔다). 인용↔레지스트리 대조, 원문 미사용.
    ranked = set(by_metric)
    for metric in by_metric:
        ranked |= RANKING_INGREDIENTS.get(metric, frozenset())
    named = {n for n in factor_ids_named_in(cond.source_text or "")
             if REGISTRY.get(n) is not None and REGISTRY[n].supported != "UNSUPPORTED"}
    # 부분 문자열 별칭('영업이익률' 안의 '영업이익')이 섞이므로 전부 포함 대신
    # 랭킹 지표 둘 이상을 부르면 거울로 본다.
    if named and (named <= ranked or len(named & ranked) >= 2):
        return next(iter(by_metric.values()))
    return None


def carry_approximation(cond, rank) -> None:
    """거울로 걷는 조건의 인용이 **다른 지표를 이름으로 불렀다면**(FCF Yield → FCF 마진 대체)
    그 사실을 랭킹 항목으로 옮긴다 — 조건이 사라지면 대체 안내(근사 반영)도 함께 사라져
    조용한 대체가 되기 때문이다. 인용↔factor 대조(LLM 출력끼리)이며 원문을 읽지 않는다."""
    if rank.approximated or not cond.source_text:
        return
    spec = resolve(cond.factor)
    named = factor_ids_named_in(cond.source_text)
    if spec is not None and named and spec.id not in with_same_name_variants(named):
        rank.approximated = True
        if not rank.source_text:
            rank.source_text = cond.source_text



# 산정 기간(lookback_days)이 의미 있는 가격 산출 랭킹 — 완결성 검증이 이 지표에만 산정 기간을
# 묻는다(completeness_validator ④-0). 재무 지표의 period(예: 3년 평균)는 거래일 산정 기간이
# 아니므로 옮기지 않는다.
_LOOKBACK_RANKING_METRICS = frozenset({
    "ranking.volatility", "ranking.return", "ranking.relative_return",
})


def carry_lookback(cond, rank) -> None:
    """거울로 걷는 조건이 산정 기간을 담고 있었다면 랭킹 항목으로 옮긴다.

    2026-09-20 실측(120B): '최근 60일 주가 변동성이 낮은'을 값 없는 조건(period=60)과 랭킹
    (기간 없음) 양쪽에 냈고, 거울 정리가 조건을 걷으며 60을 버려 "변동성 산정 기간을 며칠로
    할까요?"가 사용자가 이미 말한 값을 다시 물었다. 둘 다 LLM 구조화 출력이며 원문을 읽지
    않는다 — 조건→랭킹 이동 분기(아래 ranking 바인딩)와 같은 자리 배정이다.
    """
    if rank.lookback_days is not None or rank.metric not in _LOOKBACK_RANKING_METRICS:
        return
    lookback = cond.parameters.get("lookback_days") or cond.parameters.get("period")
    if lookback:
        rank.lookback_days = int(lookback)


def _us_etf_tickers_under_kr_etf_market(strategy) -> bool:
    """/us 요청에서 시장이 국내 'ETF' 하나뿐이고 지정 상품이 전부 미국 ETF인가(LLM 출력 대조)."""
    if ui_language.get_ui_language() != "en" or list(strategy.universe.markets) != ["ETF"]:
        return False
    symbols = [s.strip().upper() for s in strategy.universe.symbols if isinstance(s, str) and s.strip()]
    if not symbols:
        return False
    from engine.universe_pit import is_us_etf_symbol

    return all(is_us_etf_symbol(s) for s in symbols)


# 전략의 설정 칸 이름 — 조건 factor로 나오면 그 칸의 중복 기재다(validate_capability 참고).
_SETTING_SLOT_FACTORS = frozenset({"market_filter", "macro_filters", "seasonality", "volatility_target", "taa"})


def _restates_setting_slot(strategy, cond) -> bool:
    """조건이 같은 이름의 설정 칸에 이미 같은 인용으로 적힌 내용을 다시 적은 것인가."""
    def key(text):
        return "".join(str(text or "").split())
    slot = getattr(strategy, cond.factor, None)
    entries = slot if isinstance(slot, list) else [slot] if slot is not None else []
    quote = key(cond.source_text)
    return bool(quote) and any(key(getattr(e, "source_text", None)) == quote for e in entries)


def validate_capability(intent: StrategyIntent, universe_findings=None) -> Tuple[List[str], List[str], List[str], List[str]]:
    """(errors, warnings, unsupported_features, suggested_fixes)를 반환한다.

    intent.strategy의 조건 factor를 canonical ID로 제자리 정규화한다.
    """
    errors: List[str] = []
    warnings: List[str] = []
    unsupported: List[str] = []
    fixes: List[str] = []

    strategy = intent.strategy
    if strategy is None:
        return errors, warnings, unsupported, fixes

    for role, attr in (("진입", "entry_conditions"), ("청산", "exit_conditions")):
        conditions = getattr(strategy, attr)
        kept = []
        for cond in conditions:
            if cond.factor in _SETTING_SLOT_FACTORS and _restates_setting_slot(strategy, cond):
                # 설정 칸 이름을 factor로 쓴 조건 = 같은 내용을 이미 채운 설정 칸의 중복 기재다
                # (LLM 출력 형식 위반). 2026-11-26 재현: '코스피 지수가 200일 이동평균선 위에 있을
                # 때만'을 market_filter 칸에 바르게 적고 진입 조건에도 factor="market_filter"로 한 번
                # 더 적어 "알 수 없는 지표" 안내가 붙었다(macro_filters도 같은 모양, 11-25).
                # 판정은 factor 표기와, 그 칸이 **같은 인용**으로 채워졌는지뿐이다(LLM 출력끼리의 동일성) —
                # 칸이 비었거나 인용이 다르면(다른 시장 조건일 수 있다) 종전대로 오류로 남긴다.
                ontology_logger.info(
                    "설정 칸 중복 조건 제거 | %s 조건 factor=%s 원문=%r", role, cond.factor, cond.source_text,
                )
                continue
            concept = concept_spec(cond.factor)
            if concept is not None and concept.expansion:
                # 합성 개념 결정적 전개(Phase C, 프롬프트 3.0) — LLM은 관용 표현을
                # 개념 ID로만 착지시키고(골든크로스 → concept.golden_cross), 연산자·
                # 정본 기간(5/20)의 조립은 여기서 선언대로 물질화한다. 연산자는 선언이
                # 정본이라 LLM 출력을 덮어쓰고(골든크로스는 crosses_above다 — 드리프트
                # 정규화), 파라미터는 **사용자가 말한 값이 우선**이며 빈 자리만 채운다.
                # 전개 후에는 일반 잎 경로(canonical 정규화·지원 판정)로 계속 간다.
                exp = concept.expansion
                before = (cond.operator, dict(cond.parameters))
                cond.factor = exp["factor"]
                if exp.get("operator"):
                    cond.operator = exp["operator"]
                for pname, pvalue in (exp.get("default_parameters") or {}).items():
                    if cond.parameters.get(pname) is None:
                        cond.parameters[pname] = pvalue
                # 전개 대상 잎에 선언되지 않은 파라미터는 개념 계약 밖이다 — 정리한다.
                # 단 값이 엔진 고정값(fixed_parameters, 예: MACD 12/26/9)과 다르면
                # 사용자가 커스텀 기간을 말한 것이므로 조용히 버리지 않고 안내한다
                # (침묵 왜곡 방지). 고정값과 같으면 의미 손실이 0이라 안내하지 않는다
                # (9B가 고정 기본값을 습관적으로 echo하는 드리프트 — 2.7부터 실측).
                target_spec = REGISTRY.get(exp["factor"])
                allowed_params = set(target_spec.parameters) if target_spec else set()
                allowed_params.update(caps.STRING_CONDITION_PARAMS)   # timeframe 등 문자열 파라미터(v16.29)
                fixed = concept.fixed_parameters or {}
                custom_dropped = False
                for pname in [p for p in cond.parameters if p not in allowed_params]:
                    pvalue = cond.parameters.pop(pname)
                    if pvalue is not None and fixed.get(pname) != pvalue:
                        custom_dropped = True
                if custom_dropped:
                    warnings.append(
                        f"'{concept.name}'의 기간은 커스텀이 지원되지 않아 표준 설정으로 "
                        "실행됩니다 — 말씀하신 기간 값은 반영되지 않았어요."
                    )
                ontology_logger.info(
                    "개념 전개 | %s 조건 %s(%s) → factor=%s operator=%s(LLM=%s) "
                    "parameters=%s(LLM=%s) 커스텀기간드롭=%s",
                    role, concept.name, concept.id, cond.factor, cond.operator,
                    before[0], cond.parameters, before[1], custom_dropped,
                )
            if is_class_id(cond.factor):
                # 분류(클래스) 발화 — 사용자가 "모멘텀 지표 하나"처럼 계열만 말해
                # LLM이 온톨로지 분류 ID를 낸 조건(프롬프트 2.9 계약). 오류·미지원이
                # 아니라 **선택 대기**다: completeness_validator가 구체 지표 되묻기를
                # 만들고, compile_partial이 pending_conditions로 제외한다.
                ontology_logger.info(
                    "분류 발화 통과(선택 대기) | %s 조건 factor=%s 원문=%r",
                    role, cond.factor, cond.source_text,
                )
                kept.append(cond)
                continue
            spec = resolve(cond.factor)
            if spec is None:
                # 안내에는 **사용자 표현**을 담는다 — LLM이 지어낸 내부 식별자
                # (concept.time_based_exit 등)를 그대로 인용하면 사용자가 쓴 적 없는
                # 영문 필드 경로가 화면에 나간다(내부명 노출 금지, 레드팀 QA 20-5 —
                # 미지원 랭킹 기준과 같은 계약). 식별자는 로그에만 남긴다.
                quoted = (cond.source_text or "").strip()
                label = quoted or (
                    ui_language.msg("알 수 없는 지표", "an unrecognized indicator")
                    if _is_internal_factor_name(cond.factor) else cond.factor
                )
                unsupported.append(label)
                errors.append(f"{role} 조건 '{label}'은(는) 알 수 없는 지표입니다")
                ontology_logger.info(
                    "미해석 factor | %s 조건 factor=%s 원문=%r", role, cond.factor, cond.source_text,
                )
                kept.append(cond)
                continue
            cond.factor = spec.id
            # 다중 타임프레임(v16.29) — 표기 변형을 정본(weekly/monthly)으로, 일봉은 파라미터 제거.
            if "timeframe" in cond.parameters:
                _tf_raw = cond.parameters.get("timeframe")
                _tf = caps.normalize_timeframe(_tf_raw)
                # 시장 지수 등락률(v16.52)은 지수 일봉 등락률이라 봉 단위를 바꾸지 않는다(기간 N이 그 역할).
                if _tf in ("weekly", "monthly") and spec.category == "technical" \
                        and spec.id != "technical.market_index_return":
                    cond.parameters["timeframe"] = _tf
                else:
                    cond.parameters.pop("timeframe", None)
                    if _tf is None and _tf_raw not in (None, ""):
                        unsupported.append(f"타임프레임 '{_tf_raw}'")
            # 시장 지수 등락률(v16.52)의 기준 지수 — LLM 출력 표기를 정본(KOSPI·KOSDAQ)으로 맞춘다. 다른 지표의
            # index 칸과 정본이 아닌 값은 지운다(지수 칸이 비면 completeness가 지수를 되묻는다).
            if "index" in cond.parameters:
                _index = caps.normalize_market_index(cond.parameters.get("index"))
                if _index is not None and spec.id == "technical.market_index_return":
                    cond.parameters["index"] = _index
                else:
                    cond.parameters.pop("index", None)
            # 종가 기준 돌파(v16.44) — 돌파 조건의 "close"만 남긴다. 고가·저가 기준은 값 없음이 정본이다.
            if "price_basis" in cond.parameters and not (
                    cond.parameters.get("price_basis") == "close"
                    and spec.id in ("technical.breakout", "technical.breakout_low")):
                cond.parameters.pop("price_basis", None)
            if spec.id in ("fundamental.trading_value", "technical.trading_value") \
                    and cond.value is None and cond.parameters.get("period") is not None:
                # 금액 없이 평균 기간만 실린 거래대금 조건은 '자기 N일 평균과 비교'의 옛 자리다
                # (실측 2026-09-16, '최근 거래대금이 30일 평균보다 높은' → trading_value
                # period=30 value=null). 금액 임계 지표는 기간 파라미터를 쓰지 않으므로 정본인
                # 거래대금 배수(v16.13)로 지표만 옮긴다 — 값·기간·연산자는 그대로이고 표기만
                # 보고 결정하는 정규화다(원문을 읽지 않는다). 금액이 인용에 있으면 앞 단계
                # (primary ④ 금액 검산)가 value를 채워 이 분기에 오지 않는다.
                ontology_logger.info(
                    "거래대금 배수 정본 착지 | %s 조건 %s(period=%s) → trading_value_ratio 원문=%r",
                    role, spec.id, cond.parameters.get("period"), cond.source_text,
                )
                spec = resolve("technical.trading_value_ratio")
                cond.factor = spec.id
            if spec.engine_binding is not None and spec.engine_binding[0] == "ranking":
                # 4B 드리프트 실측(2026-07-16): 랭킹을 ranking 배열과 entry 조건에 중복
                # 출력 — 랭킹은 조건이 아니라 선정 방식이므로 ranking 배열로 이동/중복 제거
                # (구조 정규화, 의미 변경 없음)
                if not strategy.ranking:
                    from strategy_conversation.interpreter.models import RankingSpec
                    lookback = cond.parameters.get("lookback_days") or cond.parameters.get("period")
                    strategy.ranking.append(RankingSpec(
                        metric=spec.id,
                        lookback_days=int(lookback) if lookback else None,
                        source_text=cond.source_text,
                    ))
                # 백분위 드리프트 실측(2026-08-10, '변동성 하위 10%만 편입'): LLM이 편입
                # 비율을 portfolio.selection_percent가 아니라 랭킹 조건의 value(unit
                # percentile)로 실어 보낸다 — 조건은 여기서 이동·소거되므로 그대로 두면
                # 사용자가 말한 편입 규모가 조용히 사라진다. unit이 백분위임이 명시된
                # 값만, 편입 규모가 비어 있을 때만 selection_percent로 옮긴다(자리
                # 배정이지 재해석이 아니다). 맨 값(unit 없음)은 연환산 % 임계값과 구별할
                # 수 없어 옮기지 않는다.
                if (
                    cond.value is not None
                    and str(cond.unit or "").strip().lower() == "percentile"
                    and strategy.portfolio.selection_percent is None
                    and strategy.portfolio.selection_count is None
                ):
                    strategy.portfolio.selection_percent = float(cond.value)
                continue
            kept.append(cond)
            if spec.supported == "UNSUPPORTED":
                unsupported.append(spec.display_name)
                errors.append(
                    f"{role} 조건 '{spec.display_name}'은(는) 현재 데이터 파이프라인/엔진에서 지원되지 않습니다"
                )
                if spec.alternatives:
                    alt_names = ", ".join(
                        REGISTRY[a].display_name for a in spec.alternatives if a in REGISTRY
                    )
                    fixes.append(
                        f"'{spec.display_name}' 대신 {alt_names} 조건으로 변경할 수 있습니다 (사용자 확인 필요)"
                    )
                continue
            if role == "청산" and spec.engine_binding is not None \
                    and spec.engine_binding[0] != "technical_signal":
                mirrors_entry = any(
                    c.factor == spec.id for c in strategy.entry_conditions
                )
                if (mirrors_entry and not (cond.source_text or "").strip()
                        and cond.value_source != "USER_CONFIRMED"):
                    # 진입에 이미 있는 팩터를 원문 근거(source_text) 없이 복제한 청산은
                    # 9B 미러 드리프트다(2026-08-05 사고: 손절 -8%를 roe_or_gpa<=-100 청산으로
                    # 미러링) — 새 정보가 없으므로 안내 없이 정규화로 제거한다. 안내를 내면 진입에
                    # 정상 반영된 같은 지표가 "반영하지 못했어요"로 읽힌다(같은 날 실측 혼란).
                    # 이전 턴에서 확정돼 되돌아온 조건(디컴파일 = USER_CONFIRMED)은 인용이 없어도
                    # 사용자가 확정한 청산이다 — 지우면 수정 턴마다 재무 청산이 조용히 사라진다.
                    kept.pop()
                    continue
                if spec.engine_binding[0] != "fundamental_filter":
                    # 컴파일러의 청산 역할 규칙(기술적·재무 조건만, v16.51)을 검증 단계에서 미리
                    # 지적한다. 에러가 없으면 READY→전량 컴파일이 StrategyCompileError로 전략
                    # 전체를 던져 "해석 실패"로 강등된다 — 에러면 부분 컴파일이 이 조건만 제외하고
                    # 나머지 전략을 살린 뒤 '반영하지 못했어요' 안내가 붙는다.
                    errors.append(
                        f"청산 조건 '{spec.display_name}'은(는) 청산 신호로 쓸 수 없습니다 "
                        "(기술적·재무 조건만 가능)"
                    )
                    continue
                # 재무 지표 청산(엔진 v16.51)은 아래 일반 검증(값·단위·유니버스 호환)을 그대로 탄다.
            # PARTIALLY_SUPPORTED(재무 지표 전반)에 대한 사전 커버리지 경고는 내지 않는다 —
            # 모든 재무 전략에 매번 붙는 블랭킷 노이즈였고(사고 2026-07-17), 실측 커버리지는
            # 백테스트 시점의 데이터 커버리지 로그(engine/data_coverage.py, FR-BT-016)가 정본.
            # 임계값 비교만 허용하는 지표(RSI·ADX·CCI 등 오실레이터)에 9B가 교차 연산자를
            # 낸다("ADX 20 하향 이탈" → crosses_below, 2026-09-02 전수 QA 실측). 재무 지표의
            # 교차 연산자는 종전대로 오류다(기술 지표 전용 정규화). 프롬프트
            # 5-5가 지시하는 표현은 부등호이고 엔진도 수준 비교만 표현하므로, 교차 방향을
            # 같은 방향의 부등호로 정규화한다(LLM 출력 표기 정규화 — 원문을 읽지 않는다).
            # 종전엔 여기서 오류만 남기고 컴파일러가 연산자·값을 조용히 버려 엔진 기본값
            # (ADX ≥ 25)으로 백테스트됐다 — 사용자가 말한 값이 반대 방향 기본값으로 바뀐다.
            # 교차 지표의 기간 칸 표기 흔들림(2026-11-09: OBV에 lookback_period) — 키 이름만 맞춘다.
            if spec.id == "technical.volume_spike" and "lookback_period" in cond.parameters:
                cond.parameters.setdefault("period", cond.parameters.pop("lookback_period"))
            if spec.id == "technical.volume_spike" and cond.value is not None:
                # 배수가 실린 거래량 조건('평소보다 1.5배')의 정본은 v16.10부터 거래량 배수
                # 지표(technical.volume_ratio, 당일 거래량 ÷ 직전 N일 평균)다. LLM이 옛 자리
                # (volume_spike + value)에 내면 지표만 옮긴다 — 값·기간은 그대로이고 표기만
                # 보고 결정하는 정규화다(원문을 읽지 않는다). 연산자가 없으면 '이상'.
                ontology_logger.info(
                    "거래량 배수 정본 착지 | %s 조건 volume_spike(value=%s) → volume_ratio 원문=%r",
                    role, cond.value, cond.source_text,
                )
                spec = resolve("technical.volume_ratio")
                cond.factor = spec.id
                if cond.operator not in _COMPARISON_OPS:
                    cond.operator = ">="
            elif spec.id == "technical.volume_spike" and cond.operator in _COMPARISON_OPS:
                # 값 없는 부등호('거래대금이 늘어난' → volume_spike '>')는 배수가 아니라 근사
                # 표기 드리프트다 — 연산자만 걷는다(OBV 교차에는 연산자가 없다). 종전엔 이
                # 연산자가 '허용되지 않는 연산자' 오류로 조건을 통째로 탈락시켰다.
                cond.operator = None
            if spec.category == "technical" and spec.allowed_operators == _COMPARISON_OPS \
                    and cond.operator in _CROSS_TO_COMPARISON:
                cond.operator = _CROSS_TO_COMPARISON[cond.operator]
            # RSI 교차는 역할과 같은 방향일 때만 임계선 재돌파 반등(엔진 mode rebound — 매수=
            # 재상향, 매도=재하향)이다. 반대 방향('RSI 70 상향 돌파 시 매도')은 반등으로 표현할 수
            # 없으므로 종전(09-02)대로 같은 방향의 수준 비교로 정규화한다 — 연산자 토큰과 역할만 본다.
            if spec.id == "technical.rsi" and cond.operator in _CROSS_TO_COMPARISON \
                    and cond.operator != _ROLE_CROSS_DIRECTION.get(role):
                cond.operator = _CROSS_TO_COMPARISON[cond.operator]
            if cond.operator is not None and spec.allowed_operators \
                    and cond.operator not in spec.allowed_operators:
                errors.append(ui_language.msg(
                    "'{name}'에 연산자 '{operator}'은(는) 허용되지 않습니다 (허용: {allowed})",
                    "The operator '{operator}' is not supported for '{name}' (allowed: {allowed})",
                    name=spec.display_name,
                    operator=_operator_notice_label(cond.operator),
                    allowed=", ".join(_operator_notice_label(op) for op in spec.allowed_operators),
                ))
            # 교차 방향과 역할의 모순 — 엔진은 이동평균·EMA·MACD의 교차 방향을 signal_type으로만
            # 정한다(매수=상향, 매도=하향). 매수 칸의 crosses_below·매도 칸의 crosses_above는
            # 표현할 수 없고, 종전 컴파일러는 연산자를 읽지 않아 "20일선 이탈 시 청산"이 매수
            # 칸에 앉으면 상향 돌파 매수로 조용히 뒤집혔다(2026-09-08 예시 81 실측). 위 청산
            # 역할 규칙과 같은 이유로 검증 단계에서 에러를 남긴다 — READY→전량 컴파일이
            # 전략 전체를 던지지 않고 부분 컴파일이 이 조건만 제외+안내로 흐르게.
            expected_cross = _ROLE_CROSS_DIRECTION.get(role)
            if spec.id in _DIRECTIONAL_CROSS_LEAVES and expected_cross is not None \
                    and cond.operator in ("crosses_above", "crosses_below") \
                    and cond.operator != expected_cross:
                errors.append(
                    f"{role} 조건 '{spec.display_name}'의 교차 방향 "
                    f"'{_operator_notice_label(cond.operator)}'은(는) {role} 신호로 표현할 수 없습니다 "
                    f"({role}은 {_operator_notice_label(expected_cross)}만 가능)"
                )
            # 볼린저(2026-10-10) — 레거시 표기의 반대 방향은 컴파일러가 거부한다(종전에는 연산자를
            # 버려 정반대로 백테스트됐다). 밴드 지정 볼린저(v16.39)는 방향을 개념 ID가 담는다.
            # 위 규칙과 같은 이유로 검증 단계에서 에러를 남겨 그 조건만 제외+안내로 흐르게 한다.
            legacy_cross = _LEGACY_BOLLINGER_DIRECTION.get(role)
            if spec.id == "technical.bollinger_bands" and legacy_cross is not None \
                    and cond.operator in ("crosses_above", "crosses_below") \
                    and cond.operator != legacy_cross:
                errors.append(
                    f"{role} 조건 '{spec.display_name}'의 교차 방향 "
                    f"'{_operator_notice_label(cond.operator)}'은(는) "
                    f"밴드를 지정하지 않으면 표현할 수 없습니다"
                )
        setattr(strategy, attr, _drop_valueless_quote_twins(
            role, _dedupe_identical_conditions(role, kept)))

    kept_ranking = []
    # 같은 표현을 랭킹과 unsupported_features 양쪽에 낸 모순 출력(LLM ↔ LLM 표기 대조) —
    # 모델 스스로 표현할 수 없다고 한 개념이므로 랭킹을 만들지 않는다. 2026-09-19 실측:
    # '최근 3개월 실적 추정치 상향'이 미지원 보고와 동시에 시장 대비 수익률 랭킹으로 들어가
    # 사용자가 말하지 않은 선정 기준이 생겼다.
    _unsupported_quotes = {_compact_text(f) for f in (intent.unsupported_features or [])}
    for rank in strategy.ranking:
        if rank.source_text and _compact_text(rank.source_text) in _unsupported_quotes:
            continue
        spec = resolve(rank.metric)
        # 인용이 **미지원 개념만** 이름으로 부르는데 다른 지원 지표를 랭킹에 넣은 바꿔치기
        # (인용↔factor 대조 — 조건의 _substituted_factor와 같은 레인, LLM 출력끼리 비교).
        # 2026-09-19 실측 120B 2/3: '최근 3개월 실적 추정치 상향 여부' 인용으로 시장 대비
        # 수익률 랭킹을 만들고 미지원 보고도 하지 않았다 — 근사 안내로 넘길 대상이 아니라
        # 사용자가 말하지 않은 선정 기준이므로 제거하고 미지원으로 알린다.
        named = factor_ids_named_in(rank.source_text or "")
        if named and spec is not None and spec.id not in named and all(
            REGISTRY.get(n) is not None and REGISTRY[n].supported == "UNSUPPORTED" for n in named
        ):
            unsupported.append(rank.source_text)
            continue
        if spec is not None and spec.id in _RANKING_CANONICAL:
            # 조건 지표(technical.relative_return·technical.volatility)를 랭킹 자리에 낸 출력은
            # 랭킹 정본(ranking.relative_return — v16.10 종목 수익률 − 자기 시장 지수 순위 /
            # ranking.volatility — 저변동성 랭킹)으로 옮긴다(2026-09-14~19 실측: '최근 60일 변동성이
            # 낮은 종목'이 알 수 없는 랭킹 기준으로 버려졌다). 표기만 보고 옮기는 LLM 출력 정규화다.
            spec = resolve(_RANKING_CANONICAL[spec.id])
        # 랭킹 가능 지표: ranking.*(모멘텀) + fundamental.*(재무 팩터 랭킹, 2026-08-03 —
        # as-of 재무 컬럼 순위 선정). trading_value는 파케이 컬럼이 아니라 엔진 즉석 계산이라
        # 랭킹 수집 경로에 없어 제외한다(engine.nl_parser.RankingMetricLiteral과 동일 계약).
        rankable = (
            spec is not None and spec.engine_binding is not None
            and (spec.engine_binding[0] == "ranking"
                 or (spec.engine_binding[0] == "fundamental_filter"
                     and spec.engine_binding[1] != "trading_value"))
        )
        if not rankable:
            # 미지원 랭킹 항목은 **제거**한다(진입 조건의 kept와 같은 계약) — 남겨 두면
            # 컴파일러가 모르는 지표를 임의 지표로 바꿔치는 폴백을 타서 사용자가 말하지
            # 않은 랭킹이 생긴다(2026-08-17 'composite_score' → 수익률 랭킹 둔갑 사고).
            # 미지원 보고에는 LLM이 지어낸 내부 식별자(metric 원문)를 담지 않는다 —
            # 그 문자열이 안내문에 그대로 노출됐다(내부명 노출 금지, 레드팀 QA 20-5).
            # 사용자 표현(source_text)이 있으면 그것을, 없으면 평이한 일반 표기를 쓴다.
            # 인용이 없으면: 레지스트리가 아는 미지원 개념은 그 표시명으로, 모르는 이름은 —
            # 1차가 이미 미지원 보고를 냈으면 그 보고가 같은 표현을 다룬다(2026-09-19 실측:
            # '실적 추정치 상향'이 보고와 '알 수 없는 랭킹 기준' 두 번 나갔다) — 일반 표기로.
            if rank.source_text:
                unsupported.append(rank.source_text)
            elif spec is not None and spec.supported == "UNSUPPORTED":
                unsupported.append(spec.display_name)
            elif not intent.unsupported_features:
                unsupported.append(
                    ui_language.msg("알 수 없는 랭킹 기준", "an unrecognized ranking metric"))
            errors.append(ui_language.msg(
                "랭킹 기준 '{name}'은(는) 지원되지 않습니다 "
                "(지원: 기간 수익률 랭킹, 재무 지표 랭킹 — 예: 영업이익률 상위, 여러 지표 순위 합산)",
                "The ranking metric '{name}' isn't supported "
                "(supported: period-return ranking and fundamental rankings — e.g. top operating "
                "margin, or a combined rank across several metrics)",
                name=rank.source_text or ui_language.msg("알 수 없는 지표", "an unrecognized metric"),
            ))
            continue
        rank.metric = spec.id
        kept_ranking.append(rank)
    strategy.ranking = kept_ranking

    # 랭킹으로 이미 표현된 지표를 **값 없는** 매수 조건으로 한 번 더 낸 껍데기
    # (2026-09-19 실측 120B: 품질 점수 5개 지표가 랭킹과 값 없는 조건 양쪽에 나와 "ROE 기준값을
    # 얼마로?"가 먼저 물어졌다. 같은 날 '낮은/높은' 방향 연산자(<=·>=)만 달고 값이 없는 껍데기는
    # 거울로 못 잡아 "EV/EBITDA 기준값을 얼마로?"가 물어졌다). 비교할 값이 없는 조건은 조건이
    # 아니고 개념은 랭킹이 보존한다 — 청산 미러 가드(_drop_mirrored_valueless_exits)와 같은
    # 구조 정리다.
    if kept_ranking:
        kept_conditions = []
        for c in strategy.entry_conditions:
            mirrored = ranking_mirrored_by(c, kept_ranking)
            if mirrored is None:
                kept_conditions.append(c)
                continue
            carry_approximation(c, mirrored)
            carry_lookback(c, mirrored)
        strategy.entry_conditions = kept_conditions

    # /us 요청의 '미국 ETF 티커 + 시장 ETF' — 120B는 "미국 반도체 ETF인 SOXX"·"SPY, QQQ, DIA, IWM 네 가지
    # 지수 ETF"에서 상품은 symbols에 정확히 적고, 낱말 'ETF'를 국내 ETF 시장 코드로 한 번 더 적는다
    # (2026-10-10 실측: US 게이트 ETF 예시 8건이 전부 이 형태로 '미국 시장 전용' 거절 → KOSPI200 표시).
    # 함께 적힌 상품이 **전부 미국 ETF 마스터**에 있으면 그 'ETF'는 국내 시장 요청이 아니라 상품 수식이다 —
    # 프롬프트 계약(티커는 상품 지정, markets는 비움)과 같은 형태로 맞춘다. 판정 입력은 LLM이 뽑은
    # 티커의 종목 사전 대조뿐이다(원문을 읽지 않는다). 국내 종목이 섞이거나 상품이 없으면 종전대로 거절.
    if _us_etf_tickers_under_kr_etf_market(strategy):
        logger.info("미국 ETF 티커의 시장 'ETF' 정규화 | symbols=%s etf_theme=%s → markets=[]",
                    strategy.universe.symbols, strategy.universe.etf_theme)
        strategy.universe.markets = []
        # 티커 앞의 설명구('반도체 ETF')는 테마가 아니라 그 상품의 수식이다(프롬프트 규칙 6).
        strategy.universe.etf_theme = None

    # 유니버스별 팩터 검증 — ETF는 여러 기업을 묶은 상품이라 기업 재무지표를 조건으로 쓸
    # 수 없다(engine/universe_capabilities와 동일 계약). 조용히 제거하지 않고 오류+대안
    # 제안으로 사용자 확인을 받는다. 거래대금(trading_value)은 가격·거래량 파생이라 허용.
    if set(strategy.universe.markets) & {"ETF", "US_ETF"}:
        etf_conflicts: List[str] = []
        for role, attr in (("진입", "entry_conditions"), ("청산", "exit_conditions")):
            for cond in getattr(strategy, attr):
                if (cond.factor.startswith("fundamental.")
                        and cond.factor != "fundamental.trading_value"):
                    spec = resolve(cond.factor)
                    name = spec.display_name if spec else cond.factor
                    etf_conflicts.append(name)
                    unsupported.append(f"ETF 유니버스 × {name}")
                    errors.append(
                        f"ETF는 여러 종목을 묶은 상품이라 {role} 조건 '{name}'"
                        f"(기업 재무지표)을 사용할 수 없습니다"
                    )
        # 재무 팩터 랭킹도 같은 이유로 ETF에서 성립하지 않는다 — 조건 검사와 동일하게
        # 오류+제거(컴파일에 흘려보내지 않는다)+대안 제시.
        for rank in strategy.ranking:
            if rank.metric.startswith("fundamental."):
                spec = resolve(rank.metric)
                name = spec.display_name if spec else rank.metric
                etf_conflicts.append(name)
                unsupported.append(f"ETF 유니버스 × {name} 랭킹")
                errors.append(
                    f"ETF는 여러 종목을 묶은 상품이라 '{name}' 랭킹(기업 재무지표)을 "
                    "사용할 수 없습니다"
                )
        # 잔차 반전 시그널(v16.17)도 ETF에서 성립하지 않는다 — 회귀 설명변수인 소속 섹터가 없어
        # 전 종목이 NaN(후보 0)이 된다. 0거래 백테스트로 흘려보내지 않고 오류+제거+안내한다.
        for rank in strategy.ranking:
            if rank.metric == "ranking.residual_reversal":
                name = resolve(rank.metric).display_name
                etf_conflicts.append(name)
                unsupported.append(f"ETF 유니버스 × {name}")
                errors.append(
                    f"ETF는 소속 섹터가 없어 '{name}'(시장·섹터 회귀 잔차)을 사용할 수 없습니다"
                )
            # 실적 서프라이즈 시그널(v16.19)도 같다 — ETF는 기업 분기 실적이 없어 전 종목이
            # NaN(후보 0)이 된다. 0거래 백테스트로 흘려보내지 않고 오류+제거+안내한다.
            if rank.metric == "ranking.pead":
                name = resolve(rank.metric).display_name
                etf_conflicts.append(name)
                unsupported.append(f"ETF 유니버스 × {name}")
                errors.append(
                    f"ETF는 기업의 분기 실적이 없어 '{name}'(실적 발표 서프라이즈)을 "
                    "사용할 수 없습니다"
                )
        strategy.ranking = [
            r for r in strategy.ranking
            if not r.metric.startswith("fundamental.")
            and r.metric not in ("ranking.residual_reversal", "ranking.pead")
        ]
        if etf_conflicts:
            fixes.append(
                "이동평균·RSI·MACD·모멘텀 등 가격·기술 지표 조건으로 변경할 수 있습니다 "
                "(사용자 확인 필요)"
            )
        if strategy.universe.new_listing_only:
            # ETF 마스터에는 상장일이 없고, '신규 상장 ETF'는 IPO와 성격이 다르다 —
            # 조용히 무시하지 않고 명시적 미지원으로 알린다.
            unsupported.append("ETF 유니버스 × 신규 상장 종목")
            errors.append("ETF 유니버스에는 신규 상장(IPO) 제한을 적용할 수 없습니다")
            strategy.universe.new_listing_only = False
            strategy.universe.listing_from = None
            strategy.universe.listing_to = None
        if strategy.universe.sectors:
            # ETF엔 종목 업종 분류가 적용되지 않는다 — 테마는 상품명 키워드(etf_theme)가
            # 담당한다. LLM이 테마를 sectors에 넣는 드리프트가 있으면 조용히 버리지 않고
            # etf_theme로 승격한 뒤 sectors를 비운다(컴파일 단계 오폭 방지).
            if not strategy.universe.etf_theme:
                strategy.universe.etf_theme = strategy.universe.sectors[0]
            strategy.universe.sectors = []

    # ── 미국 시장 제약 (US 레인 Phase 2, 2026-08-25) ──
    # 엔진 US 레인이 지원하지 않는 조합을 컴파일 전에 명시적으로 걸러 되묻기/안내로
    # 보낸다 — 조용히 제거하지 않는다(엔진에서 늦게 터지면 원인 설명이 어려워진다).
    #
    # [지역 격리, 2026-08-26] /us 요청(표시 언어 en — 지역이 곧 언어)은 미국 시장
    # 전용이다: ① 한국 시장 명시는 거절 안내(조용한 제거 금지 — 접근 불가를 알린다)
    # ② 시장 미언급도 미국 문맥으로 보고 아래 US 제약·테마 전개를 적용한다(컴파일
    # 기본값도 S&P500 — strategy_compiler). markets를 여기서 채우지는 않는다 —
    # provenance(explicit_fields_from_spec)가 '사용자 명시'로 오인한다.
    _en_region = ui_language.get_ui_language() == "en"
    _kr_markets_named = set(strategy.universe.markets) - set(caps.US_MARKETS)
    if _en_region and _kr_markets_named:
        errors.append(ui_language.msg(
            "이 서비스는 미국 시장 전용입니다 — 한국 시장(코스피·코스닥·국내 ETF) "
            "백테스트는 한국 서비스에서 이용할 수 있어요. 미국 유니버스(S&P500·"
            "나스닥100·나스닥·다우·미국 전체·미국 ETF) 중 하나로 진행해 주세요.",
            "This service covers US markets only — Korean markets (KOSPI, KOSDAQ, "
            "Korean ETFs) are available on the Korean service. Please choose a US "
            "universe: S&P 500, Nasdaq-100, Nasdaq, Dow 30, the entire US market, "
            "or US ETFs.",
        ))
    _us_markets = set(strategy.universe.markets) & set(caps.US_MARKETS)
    if _us_markets or (_en_region and not strategy.universe.markets):
        _kr_markets = set(strategy.universe.markets) - set(caps.US_MARKETS)
        if _kr_markets:
            # US 블록의 안내는 ui_language.msg로 — errors는 되묻기 문장에 이어 붙거나 목록이
            # 섞여 나가므로 프론트 사전(정확 일치)으로는 옮길 수 없다(위 지역 거절과 같은 레인).
            errors.append(ui_language.msg(
                "한국 시장과 미국 시장은 한 전략에서 혼합할 수 없습니다 — "
                "어느 시장으로 백테스트할지 선택해 주세요",
                "Korean and US markets can't be mixed in one strategy — "
                "please choose which market to backtest",
            ))
        # 시장 대비 초과수익률(technical.relative_return)은 한국 지수(코스피·코스닥) 시계열로만
        # 계산된다 — 미국 지수 시계열은 아직 수집하지 않는다(별도 과제). 조용히 제거하면
        # 엔진이 NaN 조건으로 0거래를 내므로, ETF×재무 랭킹과 같은 계약으로 오류+제거+안내한다.
        for _role, _attr in (("진입", "entry_conditions"), ("청산", "exit_conditions")):
            _kept_conds = []
            for _cond in getattr(strategy, _attr):
                if _cond.factor == "technical.market_index_return":
                    # 시장 지수 등락률(v16.52)은 코스피·코스닥 지수 조건이다 — 미국 종목 거래일과 맞추지 않는다.
                    unsupported.append("미국 시장 × 시장 지수 등락률")
                    errors.append(ui_language.msg(
                        "미국 시장에서는 {role} 조건 '시장 지수 등락률'을 사용할 수 없습니다 "
                        "(코스피·코스닥 지수 조건은 한국 시장 전용)",
                        "The {role} condition 'market index change' isn't available for US markets "
                        "(KOSPI/KOSDAQ index conditions are Korea-only)",
                        role=ui_language.msg(_role, "entry" if _role == "진입" else "exit"),
                    ))
                    continue
                if _cond.factor != "technical.relative_return":
                    _kept_conds.append(_cond)
                    continue
                _spec = resolve(_cond.factor)
                _name = _spec.display_name if _spec else _cond.factor
                unsupported.append(f"미국 시장 × {_name}")
                errors.append(ui_language.msg(
                    "미국 시장에서는 {role} 조건 '{name}'을(를) 아직 사용할 수 없습니다 "
                    "(미국 지수 시계열 미수집) — 기간 수익률 랭킹 등으로 바꿔 주세요",
                    "The {role} condition '{name}' isn't available for US markets yet "
                    "(US index history isn't collected) — try a period-return ranking instead",
                    role=ui_language.msg(_role, "entry" if _role == "진입" else "exit"), name=_name,
                ))
            setattr(strategy, _attr, _kept_conds)
        _kept_ranks = []
        for _rank in strategy.ranking:
            _rspec = resolve(_rank.metric)
            if _rspec is None or _rspec.id not in ("ranking.relative_return",
                                                   "ranking.residual_reversal",
                                                   "ranking.pead"):
                _kept_ranks.append(_rank)
                continue
            unsupported.append(f"미국 시장 × {_rspec.display_name}")
            errors.append(ui_language.msg(
                "미국 시장에서는 '{name}'을(를) 아직 사용할 수 없습니다 "
                "(미국 지수 시계열 미수집) — 기간 수익률 랭킹으로 바꿔 주세요",
                "'{name}' isn't available for US markets yet "
                "(US index history isn't collected) — try a period-return ranking instead",
                name=_rspec.display_name,
            ))
        strategy.ranking = _kept_ranks
        if len(_us_markets) > 1:
            errors.append(ui_language.msg(
                "미국 시장/지수는 한 전략에 하나만 지정할 수 있습니다 "
                "(S&P500·나스닥100·나스닥·다우·미국 전체·미국 ETF 중 하나)",
                "Only one US market or index can be set per strategy "
                "(S&P 500, Nasdaq-100, Nasdaq, Dow 30, the entire US market, or US ETFs)",
            ))
        if strategy.universe.sectors:
            # 미국 테마 카탈로그(registry) 해석 — 카탈로그 정본 테마는 '테마 유래 지정
            # 종목'으로 전개한다(구성 티커 → universe.symbols, 출처는 theme 표기 계약).
            # 카탈로그 밖 테마만 명시적 미지원 안내(조용한 제거 금지).
            from engine.universe_pit import (
                resolve_us_company_related,
                resolve_us_theme,
                us_industry_label,
            )

            _kept_sectors: List[str] = []
            _us_theme_resolved = False
            for _sector_term in strategy.universe.sectors:
                # [축 순서] 분류(정본) → 카탈로그·시드 테마 → 공시 학습. 업종 이름이면
                # 업종 분류가 답한다 — 시드의 산업형 테마는 표본 수준이라 실측에서
                # 'airlines' 4곳 vs 분류 18곳이었다. 분류는 유니버스 **필터**이므로
                # 종목으로 전개하지 않고 표현을 남겨 컴파일러가 us_industry로 옮긴다.
                if us_industry_label(_sector_term) is not None:
                    _kept_sectors.append(_sector_term)
                    continue
                # 테마 축이 비면 회사 앵커 축('X 관련주')을 본다 — **학습분 결정론
                # 조회만** 한다(그라운딩 검색은 해석 체인 소관이다. 검증기는 네트워크·
                # LLM을 부르지 않는다). 이미 아는 집합까지 미지원으로 알리면 모순이다.
                _theme = resolve_us_theme(_sector_term)
                _axis = "theme_catalog"
                if _theme is None:
                    _theme = resolve_us_company_related(_sector_term)
                    _axis = "company_related"
                if _theme is None:
                    _kept_sectors.append(_sector_term)
                    continue
                _us_theme_resolved = True
                _theme_name, _theme_symbols = _theme
                for _sym in _theme_symbols:
                    if _sym not in strategy.universe.symbols:
                        strategy.universe.symbols.append(_sym)
                if not strategy.universe.theme:
                    strategy.universe.theme = _theme_name
                    strategy.universe.theme_source = _axis
            if _us_theme_resolved:
                # 상류(한국 테마 전개)가 같은 테마어를 한국 종목으로 먼저 확장했을 수 있다
                # ("크립토" → 미국 6티커 + 한국 61코드 실측, 2026-08-26). 미국 시장 문맥의
                # 테마에서 한국 코드(숫자 시작)는 시스템이 넣은 잘못된 시장의 전개이지
                # 사용자 지정이 아니므로 제거한다 — 두면 한·미 혼합으로 엔진이 거절한다.
                _kr_expanded = [s for s in strategy.universe.symbols
                                if str(s)[:1].isdigit()]
                if _kr_expanded:
                    strategy.universe.symbols = [
                        s for s in strategy.universe.symbols if not str(s)[:1].isdigit()
                    ]
                    warnings.append(ui_language.msg(
                        "미국 테마 유니버스에서 한국 종목 전개 {n}건을 제외했습니다(미국 시장 전략).",
                        "Excluded {n} Korean stocks expanded from the theme (US market strategy).",
                        n=len(_kr_expanded),
                    ))
            strategy.universe.sectors = _kept_sectors
            # 분류 라벨은 필터로 살아남는다 — 미지원 안내 대상은 '분류도 테마도 아닌' 표현뿐.
            _unknown_sectors = [t for t in _kept_sectors if us_industry_label(t) is None]
            if _unknown_sectors:
                unsupported.append("미국 유니버스 × 업종 필터")
                errors.append(ui_language.msg(
                    "미국 유니버스의 업종/테마 필터 중 카탈로그에 없는 항목은 아직 "
                    "지원되지 않습니다: {items}",
                    "Industry/theme filters not in the US catalog aren't supported yet: {items}",
                    items=", ".join(_unknown_sectors),
                ))
                strategy.universe.sectors = [
                    t for t in _kept_sectors if us_industry_label(t) is not None
                ]
        if strategy.universe.new_listing_only:
            unsupported.append("미국 유니버스 × 신규 상장 종목")
            errors.append(ui_language.msg(
                "미국 유니버스에는 신규 상장(IPO) 제한을 아직 적용할 수 없습니다",
                "A new-listing (IPO) filter can't be applied to US universes yet",
            ))
            strategy.universe.new_listing_only = False
            strategy.universe.listing_from = None
            strategy.universe.listing_to = None
        # AI 예측 신호는 한국 시장 데이터로 학습된 모델 — 미국 유니버스에서 미지원
        # (engine/backtest_engine.py US 분기의 거절과 동일 계약, 여기서 먼저 안내).
        _ai_used = [
            cond for attr in ("entry_conditions", "exit_conditions")
            for cond in getattr(strategy, attr)
            if cond.factor in ("technical.ai_model", "technical.ai_drop_model")
        ]
        if _ai_used:
            unsupported.append("미국 유니버스 × AI 예측 신호")
            errors.append(ui_language.msg(
                "AI 예측 신호는 한국 시장 데이터로 학습된 모델이라 "
                "미국 유니버스에서는 사용할 수 없습니다",
                "The AI prediction signal is a model trained on Korean market data "
                "and isn't available for US universes",
            ))
            strategy.entry_conditions = [
                c for c in strategy.entry_conditions
                if c.factor not in ("technical.ai_model", "technical.ai_drop_model")
            ]
            strategy.exit_conditions = [
                c for c in strategy.exit_conditions
                if c.factor not in ("technical.ai_model", "technical.ai_drop_model")
            ]

    # 유니버스 섹터 — 정본 섹터명 화이트리스트로 판정(조용한 왜곡 방지).
    # [축 구분, FR-STR-074 ⑩] 이 화이트리스트는 **한국 섹터 정본**이다 — 미국 문맥에서는
    # 위 US 블록이 이미 분류/테마를 갈라 두었으므로 여기서 다시 재단하지 않는다(미국
    # 분류 라벨 'Airlines'가 "지원 섹터 목록에 없습니다"로 거절되던 경로).
    if strategy.universe.sectors and not (_us_markets or (_en_region and not strategy.universe.markets)):
        from engine.universe_pit import expand_legacy_sector

        normalized_sectors: List[str] = []
        for sector in strategy.universe.sectors:
            # 분할 전 구 묶음명('증권/보험')은 신규 두 섹터로 펴서 통과시킨다 —
            # 저장된 전략이 미지원 섹터로 판정돼 유니버스를 잃지 않도록.
            canonical = expand_legacy_sector(sector)
            if not canonical:
                unsupported.append(f"섹터 '{sector}'")
                errors.append(f"'{sector}'은(는) 지원 섹터 목록에 없습니다")
                if universe_findings is not None:
                    universe_findings.append({"term": sector, "field": "strategy.universe.sectors",
                        "reason_code": "KR_SECTOR_NOT_IN_CATALOG", "stage": "capability",
                        "message": errors[-1], "feature": unsupported[-1]})
                continue
            normalized_sectors.extend(c for c in canonical if c not in normalized_sectors)
        strategy.universe.sectors = normalized_sectors

    # 업종 제외(v16.24) — 같은 정본 화이트리스트. 못 푼 표현은 조용히 버리지 않고 미지원으로
    # 알린다(오류는 아니다 — 제외 하나가 안 풀려도 나머지 전략은 유효하다). ETF·미국 유니버스에는
    # 한국 업종 분류가 없어 전부 미지원.
    if strategy.universe.exclude_sectors:
        from engine.universe_pit import expand_legacy_sector

        _kr_context = not (_us_markets or (_en_region and not strategy.universe.markets)
                           or "ETF" in strategy.universe.markets)
        normalized_exclusions: List[str] = []
        for term in strategy.universe.exclude_sectors:
            canonical = expand_legacy_sector(term) if _kr_context else ()
            if not canonical:
                unsupported.append(f"'{term}' 업종 제외")
                continue
            normalized_exclusions.extend(c for c in canonical if c not in normalized_exclusions)
        strategy.universe.exclude_sectors = normalized_exclusions

    # 적자기업 제외(v16.32) — 손익계산서가 있는 주식 유니버스에서만 성립한다. ETF에는 없다.
    # 값은 세 가지 기준 중 하나여야 한다 — 모델이 다른 말을 내면 임의로 고쳐 확정하지 않고
    # 미지원으로 알린다(말하지 않은 기준을 시스템이 정하지 않는다).
    if strategy.universe.exclude_loss_making is not None:
        mode = str(strategy.universe.exclude_loss_making).strip().lower()
        etf_only = bool(strategy.universe.markets) and all(
            m in ("ETF", "US_ETF") for m in strategy.universe.markets
        )
        if mode not in ("net", "operating", "both"):
            unsupported.append(f"적자기업 제외 기준 '{strategy.universe.exclude_loss_making}'")
            strategy.universe.exclude_loss_making = None
        elif etf_only:
            unsupported.append("ETF 유니버스의 적자기업 제외")
            strategy.universe.exclude_loss_making = None
        else:
            strategy.universe.exclude_loss_making = mode

    # 소형주 멀티팩터 사전 필터(v16.57) — 한국 주식 유니버스 전용(분기 손익·해외기업 명단이 국내 데이터).
    # 값이 정해진 기준 밖이면 임의로 고쳐 확정하지 않고 미지원으로 알린다(위 적자기업 제외와 같은 계약).
    _stock_kr = not (_us_markets or (_en_region and not strategy.universe.markets)
                     or "ETF" in strategy.universe.markets)
    if strategy.universe.only_smallest_market_cap_percent is not None:
        pct = strategy.universe.only_smallest_market_cap_percent
        if not (0 < float(pct) < 100):
            unsupported.append(f"시가총액 하위 {pct:g}%만 남기기")
            strategy.universe.only_smallest_market_cap_percent = None
    if strategy.universe.exclude_quarterly_loss_making is not None:
        mode = str(strategy.universe.exclude_quarterly_loss_making).strip().lower()
        if mode not in ("net", "operating", "both"):
            unsupported.append(f"분기 적자기업 제외 기준 '{strategy.universe.exclude_quarterly_loss_making}'")
            strategy.universe.exclude_quarterly_loss_making = None
        elif not _stock_kr:
            unsupported.append("한국 주식이 아닌 유니버스의 분기 적자기업 제외")
            strategy.universe.exclude_quarterly_loss_making = None
        else:
            strategy.universe.exclude_quarterly_loss_making = mode
    if strategy.universe.exclude_foreign_companies is not None:
        mode = str(strategy.universe.exclude_foreign_companies).strip().lower()
        if mode not in ("china", "all"):
            unsupported.append(f"해외기업 제외 기준 '{strategy.universe.exclude_foreign_companies}'")
            strategy.universe.exclude_foreign_companies = None
        elif not _stock_kr:
            unsupported.append("한국 주식이 아닌 유니버스의 해외기업 제외")
            strategy.universe.exclude_foreign_companies = None
        else:
            strategy.universe.exclude_foreign_companies = mode
    if strategy.universe.exclude_administrative_issues is not None and not _stock_kr:
        if strategy.universe.exclude_administrative_issues:   # false(제외 안 함)는 알릴 것이 없다
            unsupported.append("한국 주식이 아닌 유니버스의 관리종목 제외")
        strategy.universe.exclude_administrative_issues = None

    # 포트폴리오 기능
    if strategy.portfolio.weighting is not None:
        raw_weighting = strategy.portfolio.weighting
        weighting = caps.normalize_weighting(raw_weighting)
        if weighting is None:
            unsupported.append(f"비중 방식 '{raw_weighting}'")
            errors.append(
                f"비중 방식 '{raw_weighting}'은(는) 지원되지 않습니다 "
                "(지원: 동일 비중, 변동성 역비중, 시가총액 비중, 최소 분산, 리스크 패리티, 최대 샤프, 최소 CVaR, 고정 비중)"
            )
            strategy.portfolio.weighting = None
        else:
            strategy.portfolio.weighting = weighting
        if strategy.portfolio.weighting not in ("inverse_volatility",) + caps.OPTIMIZER_WEIGHTINGS:
            strategy.portfolio.weighting_lookback_days = None
        if strategy.portfolio.weighting != "fixed" and strategy.portfolio.target_weights:
            # 비중을 종목별로 말했으면 방식은 고정 배분이다(표기 정규화 — 값이 방식을 정한다).
            strategy.portfolio.weighting = "fixed"
    else:
        strategy.portfolio.weighting_lookback_days = None
        if strategy.portfolio.target_weights:
            strategy.portfolio.weighting = "fixed"

    # 전술 자산배분(v16.29) — 모델 표기 정본화, 모르는 모델은 미지원으로 알리고 뺀다.
    _taa = strategy.taa
    if _taa is not None:
        _m = str(_taa.model or "").strip().lower().replace("-", "")
        _m = {"vaa": "vaa", "daa": "daa", "paa": "paa", "vigilant": "vaa", "defensive": "daa", "protective": "paa"}.get(_m)
        if _m is None:
            unsupported.append(_taa.source_text or f"전술 자산배분 모델 '{_taa.model}'")
            strategy.taa = None
        else:
            _taa.model = _m
            # 자산 표기를 코드로 찾지 못하면 컴파일러는 그 자산만 빼고 지나간다 — 전략의 자산 구성이
            # 말없이 바뀌므로 여기서 알린다(입력은 LLM이 뽑은 상품명, registry 대조).
            from strategy_conversation.registry.universe_resolver import resolve_symbols
            for _key in ("offensive", "defensive", "canary"):
                for _ref in getattr(_taa, _key) or []:
                    if not resolve_symbols([_ref])[0] and _ref not in unsupported:
                        unsupported.append(_ref)

    # 지정가·분할 매수(v16.28)는 다음 날 체결에서만 뜻이 있다 — 당일 종가 체결과 함께 오면 알리고 뺀다.
    _bt = strategy.backtest
    if _bt.execution_timing == "current_close" and (
            _bt.entry_limit_percent is not None or _bt.exit_limit_percent is not None
            or _bt.entry_tranches is not None or _bt.volatility_breakout_k is not None):
        # 체결 시점 칸은 사용자가 말하지 않아도 LLM이 채운 실측이 있다(2026-11-09: 지정가 요청에 current_close).
        # 체결 시점을 위해 지정가를 지우면 말한 주문이 사라지므로, 주문을 살리고 체결 시점을 알린다.
        warnings.append(ui_language.msg(
            "지정가·분할 매수·변동성 돌파는 시가 기준 체결로만 계산할 수 있어 체결 시점을 다음 날로 두었어요",
            "Limit orders, tranche entries and volatility breakouts can only be computed with open-based execution, "
            "so execution was set to the next day",
        ))
        _bt.execution_timing = None
    # ParsedStrategy는 0 < k <= 2만 받는다 — 범위 밖 값이 조립 예외로 전략 전체를 던지지 않게 먼저 거른다.
    if _bt.volatility_breakout_k is not None and not 0 < _bt.volatility_breakout_k <= 2:
        errors.append(ui_language.msg(
            "변동성 돌파 계수 {k:g}은(는) 0 초과 2 이하여야 합니다",
            "The volatility breakout factor {k:g} must be above 0 and at most 2",
            k=_bt.volatility_breakout_k,
        ))
        _bt.volatility_breakout_k = None
    # 분할 매수 사다리(v16.36) 범위 — 값이 다 있을 때만 본다(빈 값은 완결성 검증기가 되묻는다).
    # 하락 폭 0~100% 미만, 각 비중 0% 초과 100% 이하. 첫 매수 + 추가 매수 합이 100%를 넘는 것은
    # 허용한다 — '처음에 100% 사고 -15%에 10% 더'는 사용자가 정한 규칙이고, 엔진은 추가 매수를
    # 남은 현금 안에서만 체결한다(longonly·현금 공유, 빚 없음). 종전 합 ≤ 100% 규칙이 사용자의
    # '100% 사자' 답을 거부해 같은 질문이 되풀이됐다(2026-09-28).
    # 안내 문구에 '분할 매수'를 쓰지 않는다 — 규제 출력 가드가 문장째 지운다.
    _tr = _bt.entry_tranches
    if _tr is not None and _tr.levels and all(
            lv.drop_percent is not None and lv.buy_percent is not None for lv in _tr.levels):
        _first = _tr.first_percent
        if (any(not (0 < lv.drop_percent < 100) or not (0 < lv.buy_percent <= 100) for lv in _tr.levels)
                or (_first is not None and not (0 < _first <= 100))):
            errors.append(ui_language.msg(
                "하락 시 추가 매수는 하락 폭이 0~100% 사이, 매수 비중이 0% 초과 100% 이하여야 합니다 — "
                "이 추가 매수 설정은 적용하지 않았어요",
                "Add-on buys need a drop between 0% and 100% and a share above 0% and up to 100% — "
                "this add-on plan was not applied",
            ))
            _bt.entry_tranches = None
    if _bt.slippage_model is not None and str(_bt.slippage_model).strip().lower() not in (
            "volume_impact", "volume-impact", "volumeimpact", "impact"):
        unsupported.append(f"슬리피지 모델 '{_bt.slippage_model}'")
        _bt.slippage_model = None
        _bt.slippage_impact_coeff = None
    elif _bt.slippage_model is not None:
        _bt.slippage_model = "volume_impact"

    # 잔차 반전 시그널(v16.17)은 단독 랭킹 전용이다 — 엔진의 복합 순위 합산 구성 지표가 아니다.
    # 다른 순위 기준과 함께 오면 시그널 쪽을 빼고 알린다(조용한 합산·조용한 소실 둘 다 금지).
    for _standalone in ("ranking.residual_reversal", "ranking.pead"):
        if len(strategy.ranking) >= 2 and any(
                r.metric == _standalone for r in strategy.ranking):
            _standalone_name = resolve(_standalone).display_name
            unsupported.append(f"복합 순위 × {_standalone_name}")
            errors.append(ui_language.msg(
                "'{name}'은(는) 다른 순위 기준과 합산할 수 없습니다 — 단독 순위 기준으로만 지원됩니다",
                "'{name}' can't be combined with other ranking criteria — it is only supported "
                "as a standalone ranking",
                name=_standalone_name,
            ))
            strategy.ranking = [r for r in strategy.ranking if r.metric != _standalone]

    # 12-1 모멘텀 제외 기간(v16.14)은 수익률 랭킹에서만 성립한다 — 다른 지표에 붙은 값은
    # 표현할 자리가 없으므로 오류로 알리고 버린다(조용한 적용·조용한 소실 둘 다 금지).
    for rank in strategy.ranking:
        if rank.skip_days is not None and rank.metric != "ranking.return":
            errors.append(ui_language.msg(
                "최근 기간 제외는 수익률 랭킹에서만 지원됩니다",
                "Excluding the most recent period is only supported for return rankings",
            ))
            rank.skip_days = None

    # 시장 국면 필터(v16.14) — 한국 지수(KOSPI·KOSDAQ)만 지원한다. 미국 전략의 지수 국면은
    # 지수 시계열 파이프라인이 아직 없어 미지원으로 알린다(조용한 제거 금지).
    mf = strategy.market_filter
    if mf is not None:
        if set(strategy.universe.markets) & set(caps.US_MARKETS) or ui_language.get_ui_language() == "en":
            unsupported.append(mf.source_text or ui_language.msg(
                "시장 지수 이동평균 필터", "a market-index moving-average filter"))
            errors.append(ui_language.msg(
                "미국 지수 기준 시장 국면 필터는 아직 지원되지 않습니다",
                "A market regime filter on US indexes isn't supported yet",
            ))
            strategy.market_filter = None
        elif mf.exposure_pct is not None and mf.exposure_pct >= 100:
            # 100%는 '줄이지 않음'이라 필터가 아니다 — 값을 비워 되묻는다.
            mf.exposure_pct = None

    # 매크로 조건 필터(v16.31) — 시리즈 표기를 정본 id로, 연산자 표기를 부등호로 정규화한다. 모르는 시리즈는
    # 미지원으로 알리고 뺀다. 애매한 '금리' 계열 표기는 시리즈를 비워 두어 완결성 검증이 되묻는다.
    from engine.macro_data import normalize_series as _norm_series
    _kept_macro = []
    for _m in strategy.macro_filters:
        raw = str(_m.series or "").strip()
        sid = _norm_series(raw)
        generic_rate = raw.replace(" ", "").lower() in (
            "금리", "기준금리", "국채금리", "채권금리", "interestrate", "rate", "rates", "interestrates", "bondyield", "yield")
        if sid is None and raw and not generic_rate:
            unsupported.append(_m.source_text or ui_language.msg(f"매크로 지표 '{raw}'", f"macro series '{raw}'"))
            if _m.role is None:
                continue
        _m.series = sid
        _m.operator = {"above": ">", "below": "<",
                       "over": ">", "under": "<"}.get(str(_m.operator or "").strip(), _m.operator)
        # Existing reduction filters retain their level semantics; regime events do not.
        if _m.role is None:
            _m.operator = {"crosses_above": ">", "crosses_below": "<"}.get(_m.operator, _m.operator)
        if _m.operator not in (None, "<", "<=", ">", ">=", "crosses_above", "crosses_below"):
            _m.operator = None
        if _m.role is not None:
            _m.exposure_pct = None
        if _m.mode not in ("level", "change", "ma"):
            _m.mode = "level"
        if _m.exposure_pct is not None and _m.exposure_pct >= 100:
            _m.exposure_pct = None       # 100%는 '줄이지 않음'이라 필터가 아니다 — 되묻는다
        _kept_macro.append(_m)
    strategy.macro_filters = _kept_macro

    # 계절 필터(v16.25) — 달이 하나도 안 남았거나 12달 전부면 필터가 아니다(조용히 버리지 않고 알린다).
    season = strategy.seasonality
    if season is not None and (not season.invest_months or len(season.invest_months) >= 12):
        unsupported.append(season.source_text or ui_language.msg("계절 필터", "a seasonal filter"))
        strategy.seasonality = None
    # 목표 변동성(v16.25) — 0 이하·100% 이상은 뜻이 없어 값을 비워 되묻는다.
    vt = strategy.volatility_target
    if vt is not None and vt.target_percent is not None and not (0 < vt.target_percent < 100):
        vt.target_percent = None

    if strategy.portfolio.rebalance_frequency is not None:
        freq = caps.normalize_rebalance_frequency(strategy.portfolio.rebalance_frequency)
        if freq is None:
            errors.append(
                f"리밸런싱 주기 '{strategy.portfolio.rebalance_frequency}'을(를) 해석할 수 없습니다 "
                f"(지원: {', '.join(caps.SUPPORTED_REBALANCE_FREQUENCIES)})"
            )
            # 오류만 내고 값을 두면 부분 컴파일이 ParsedStrategy Literal에서 크래시해
            # 해석 실패(빈 전략)로 둔갑한다(2026-08-26 실측, /us 영어 게이트 41 —
            # "every 2 weeks"→"biweekly"). 위 오류가 안내를 담당하므로 조용한 소실이
            # 아니다. 비슷한 지원 값으로 바꿔치지는 않는다(2주≠2개월).
            strategy.portfolio.rebalance_frequency = None
        else:
            strategy.portfolio.rebalance_frequency = freq

    if strategy.portfolio.rebalance_method is not None \
            and strategy.portfolio.rebalance_method not in caps.SUPPORTED_REBALANCE_METHODS:
        errors.append(
            f"리밸런싱 방식 '{strategy.portfolio.rebalance_method}'을(를) 해석할 수 없습니다 "
            f"(지원: 종목 교체(reconstitute), 비중 조정(weights_only))"
        )
        # 주기와 같은 계약 — 값을 남기면 부분 컴파일이 ParsedStrategy Literal에서 크래시해
        # 해석 실패(빈 전략)로 둔갑한다. 오류가 안내를 담당하므로 조용한 소실이 아니다.
        strategy.portfolio.rebalance_method = None

    # 정액 적립식(v16.20) — 주기 표기는 리밸런싱 주기와 같은 표로 정규화한다('없음'은 주기가 아니다).
    bt = strategy.backtest
    if bt.contribution_period is not None:
        period = caps.normalize_rebalance_frequency(bt.contribution_period)
        if period is None or period == "none":
            errors.append(
                f"납입 주기 '{bt.contribution_period}'을(를) 해석할 수 없습니다 "
                f"(지원: {', '.join(f for f in caps.SUPPORTED_REBALANCE_FREQUENCIES if f != 'none')})"
            )
            # 값을 남기면 부분 컴파일이 ParsedStrategy Literal에서 크래시한다 — 비우면
            # completeness_validator가 주기를 되묻는다(조용한 소실 아님).
            bt.contribution_period = None
        else:
            bt.contribution_period = period
    # 정기 인출(v16.33) — 주기 표기는 납입과 같은 표로 정규화한다.
    if bt.withdrawal_period is not None:
        period = caps.normalize_rebalance_frequency(bt.withdrawal_period)
        if period is None or period == "none":
            errors.append(
                f"인출 주기 '{bt.withdrawal_period}'을(를) 해석할 수 없습니다 "
                f"(지원: {', '.join(f for f in caps.SUPPORTED_REBALANCE_FREQUENCIES if f != 'none')})"
            )
            bt.withdrawal_period = None
        else:
            bt.withdrawal_period = period
    # 비교 지수(v16.33) — 정본 id 표에 없는 표기는 값을 버리고 알린다(기본 지수로 계산된다).
    if bt.benchmark is not None:
        from backtest_engine import BacktestEngine as _BE
        _choice = _BE.resolve_benchmark_choice(bt.benchmark)
        _canon = str(bt.benchmark).strip().lower().replace(" ", "").replace("_", "").replace("-", "")
        if _choice is None or _canon not in _BE.BENCHMARK_CHOICES:
            errors.append(
                f"비교 지수 '{bt.benchmark}'을(를) 해석할 수 없습니다 "
                f"(지원: {', '.join(_BE.BENCHMARK_CHOICES)})"
            )
            bt.benchmark = None
        else:
            bt.benchmark = _canon
    # 적립식은 지정 종목을 조건 없이 사 모으는 방식만 계산한다(engine/contributions.py) — 조건·랭킹·
    # 손절과 섞이면 엔진이 거절하므로, 적립 설정을 빼고 무엇이 빠졌는지 알린다(조용한 제거 금지).
    # 조건부 납입액(v16.21): 매수 금액이 붙은 진입 조건(buy_amount)은 매매 조건이 아니라 **그 회차
    # 납입액을 정하는 규칙**이라 적립식과 함께 쓸 수 있다 — 금액이 없는 진입 조건만 '섞인 요청'이다.
    _has_plan = bt.contribution_amount is not None or bt.contribution_period is not None
    if _has_plan:
        # 시작일 매수는 제한이 아니라 계획과 함께 있어도 말한 조건을 잃지 않는다(LLM 출력 factor만 본다).
        # 값 없는 조건·근사 신고가 덧붙은 말인지는 primary._resolve_filler_conditions(LLM)가 먼저 가렸다 —
        # 여기까지 남은 조건은 사용자의 조건이므로 '섞인 요청'으로 안내한다.
        strategy.entry_conditions = [
            c for c in strategy.entry_conditions
            if c.buy_amount is not None or c.factor != "technical.buy_at_start"
        ]
        # 금액이 붙었는데 납입액 규칙이 될 수 없는 조건(기술적 조건이 아님)은 걷는다 — 120B는
        # "매월 100만 원씩 매수"(기본 납입 그 자체)나 "보유 현금의 10% 이내"를 거래대금 조건으로
        # 지어내 금액을 붙인다(2026-09-21 실측 2/3). 기본 납입액을 되풀이한 것(같은 금액·set)은
        # 이미 일정으로 반영됐으니 조용히, 그 밖은 사용자 표현으로 알린다.
        _kept_entries = []
        for _cond in strategy.entry_conditions:
            _spec = resolve(_cond.factor) if _cond.buy_amount is not None else None
            _is_rule = (_spec is not None and _spec.engine_binding is not None
                        and _spec.engine_binding[0] == "technical_signal")
            # 납입액 규칙은 **납입일 하루의 상태**를 본다 — 교차 '사건'(crosses_above/below)은 한 달에
            # 하루 보는 자리에서 뜻이 없고, 120B는 "200일선 아래에 있으면"을 상향 돌파로 옮기기도 한다
            # (2026-09-21 실측 1/4). 조용히 틀린 규칙으로 돌리지 않고 빼고 알린다.
            if _is_rule and _cond.operator in ("crosses_above", "crosses_below"):
                _is_rule = False
            if _cond.buy_amount is None or _is_rule:
                _kept_entries.append(_cond)
                continue
            if not (_cond.buy_amount == bt.contribution_amount
                    and (_cond.buy_amount_mode or "set") == "set"):
                unsupported.append((_cond.source_text or "").strip() or ui_language.msg(
                    "조건별 매수 금액", "a conditional buy amount"))
        strategy.entry_conditions = _kept_entries
    _rule_entries = [c for c in strategy.entry_conditions if c.buy_amount is not None]
    _plain_entries = [c for c in strategy.entry_conditions if c.buy_amount is None]
    if _has_plan and _rule_entries and _plain_entries:
        # 납입액 규칙이 있는 적립식에서 금액 없는 진입 조건은 계산할 자리가 없다(적립식은 매매 조건을
        # 받지 않는다) — 적립 계획을 버리지 않고 그 조건을 빼고 알린다.
        for _cond in _plain_entries:
            unsupported.append((_cond.source_text or "").strip() or ui_language.msg(
                "적립식의 매수 조건", "an entry condition in a contribution plan"))
        strategy.entry_conditions = _rule_entries
        _plain_entries = []
    if not _has_plan and len(_plain_entries) != len(strategy.entry_conditions):
        # 적립 일정 없이 조건별 매수 금액만 말한 요청 — 엔진은 조건 충족 시 '정해진 금액' 매수를
        # 계산하지 못한다(비중 기반). 금액 표기를 떼고 알린다(조용한 제거 금지).
        unsupported.append(ui_language.msg(
            "조건별 매수 금액 지정", "fixed buy amounts per condition"))
        for _cond in strategy.entry_conditions:
            _cond.buy_amount = None
            _cond.buy_amount_mode = None
    if _has_plan and (
        _plain_entries or strategy.exit_conditions or strategy.ranking
        or any(v is not None for v in (
            strategy.risk_management.stop_loss, strategy.risk_management.take_profit,
            strategy.risk_management.trailing_stop, strategy.portfolio.hold_period_days))
    ):
        unsupported.append(ui_language.msg(
            "매수·매도 조건이 있는 전략의 정액 적립식", "dollar-cost averaging combined with trading conditions"))
        errors.append(ui_language.msg(
            "정액 적립식은 지정한 종목을 조건 없이 사 모으는 방식만 지원합니다 — 매수·매도 조건, 랭킹, "
            "손절·익절·보유 기간과는 함께 쓸 수 없어 적립 설정을 제외했습니다",
            "Dollar-cost averaging only supports unconditionally accumulating designated symbols — it can't be "
            "combined with entry/exit conditions, ranking, stop-loss/take-profit or a holding period, so the "
            "contribution settings were left out",
        ))
        bt.contribution_amount = None
        bt.contribution_period = None
        for _cond in strategy.entry_conditions:
            _cond.buy_amount = None
            _cond.buy_amount_mode = None
    # 현금 풀(v16.22)은 적립 계획 위에서만 뜻이 있다 — 계획이 없으면(처음부터 없었거나 위에서 빠졌으면)
    # 설정을 빼고 사용자 표현으로 알린다(조용한 제거 금지).
    if bt.cash_pool is not None and bt.contribution_amount is None and bt.contribution_period is None:
        unsupported.extend(bt.cash_pool.source_texts or [ui_language.msg(
            "보유 현금 기준 매수 제한", "cash-based buy limits")])
        bt.cash_pool = None

    # 정기 인출(v16.33)도 같은 현금흐름 장부라 매매 조건과 섞일 수 없다 — 적립과 같은 계약으로
    # 인출 설정을 빼고 알린다(조용한 제거 금지). 현금 풀과도 함께 쓸 수 없다.
    _has_withdrawal = bt.withdrawal_amount is not None or bt.withdrawal_period is not None
    if _has_withdrawal and (
        strategy.entry_conditions or strategy.exit_conditions or strategy.ranking
        or any(v is not None for v in (
            strategy.risk_management.stop_loss, strategy.risk_management.take_profit,
            strategy.risk_management.trailing_stop, strategy.portfolio.hold_period_days))
    ):
        unsupported.append(ui_language.msg(
            "매수·매도 조건이 있는 전략의 정기 인출", "periodic withdrawals combined with trading conditions"))
        errors.append(ui_language.msg(
            "정기 인출은 지정한 종목을 조건 없이 보유하는 방식에서만 계산합니다 — 매수·매도 조건, 랭킹, "
            "손절·익절·보유 기간과는 함께 쓸 수 없어 인출 설정을 제외했습니다",
            "Periodic withdrawals are only simulated for unconditionally held designated symbols — they can't be "
            "combined with entry/exit conditions, ranking, stop-loss/take-profit or a holding period, so the "
            "withdrawal settings were left out",
        ))
        bt.withdrawal_amount = None
        bt.withdrawal_period = None
    elif _has_withdrawal and bt.cash_pool is not None:
        unsupported.append(ui_language.msg(
            "보유 현금 매수 방식과 함께 쓰는 정기 인출", "withdrawals combined with cash-pool buying"))
        errors.append(ui_language.msg(
            "정기 인출은 보유 현금에서 꺼내 사는 방식(현금 풀)과 함께 쓸 수 없어 인출 설정을 제외했습니다",
            "Periodic withdrawals can't be combined with cash-pool buying, so the withdrawal settings were left out",
        ))
        bt.withdrawal_amount = None
        bt.withdrawal_period = None

    if strategy.backtest.period is not None \
            and strategy.backtest.period not in caps.SUPPORTED_BACKTEST_PERIODS:
        errors.append(f"백테스트 기간 '{strategy.backtest.period}'은(는) 지원되지 않습니다")

    if strategy.risk_management.max_position_weight is not None:
        unsupported.append("종목당 최대 비중 제한")
        errors.append("종목당 최대 비중 제한은 아직 엔진에서 지원되지 않습니다 (동일비중만 지원)")

    return errors, warnings, unsupported, fixes
