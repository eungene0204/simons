"""Primary Mode (Phase 2) — LLM Interpreter를 초기 파스의 기본 경로로 승격.

STRATEGY_INTERPRETER_MODE=primary일 때 main.py 초기 파스가 이 모듈을 먼저 시도한다.
None은 실패 보고다 — 호출부는 규칙 파서로 재해석하지 않고 되묻기(interpretation_failed)로
끝낸다(계약 § 8 "폴백은 자연어 재해석이 아니라 실패 보고", 1c 폴백 차단, 2026-07-26):
  - LLM 호출/JSON 복구 실패
  - 전략 파이프라인 대상이 아닌 intent(비전략·설명·추천 요청 — 상류 분류기 소관)
  - strategy 본문 없음 / 컴파일 실패
LLM 서버 연결 장애는 None으로 삼키지 않고 던진다(main의 503 경로 소관).

READY면 전체 컴파일, NEEDS_CLARIFICATION이면 **미확정 조건을 제외한 부분 컴파일**
(조용한 기본값 확정 금지) + 되묻기 질문·추천값 칩을 기존 clarification 채널로 전달.
칩 텍스트("영업이익률 10% 이상")는 클릭 시 일반 수정 메시지로 재전송되어 기존
modify 경로(결정적 병합)가 조건을 채운다 — condition_builder와 동일한 무상태 패턴.

수정(modify) 경로는 Phase 2에서 기존 하이브리드를 유지한다(QA 실측 26/26 경로 보존,
대화 상태는 기존 아키텍처대로 프론트의 previous_parsed가 소유).
"""

from __future__ import annotations

import concurrent.futures
import difflib
import contextvars
import logging
import math
import re
from typing import Any, Callable, Dict, Iterable, List, Optional

import ui_language
from engine import strategy_slots
from observability.agent_trace import observed_call, replay_dependency
from strategy_conversation.response.notice_assembly import (
    assemble_sector_notices, inherit_resolution, initial_validation_notices, remember_resolution,
    notice_context, finalize_user_response,
)
from strategy_conversation import config
from strategy_conversation.conversation.change_log import changed_field_names
from strategy_conversation.interpreter.llm_strategy_interpreter import _log_llm
from strategy_conversation.interpreter import quote_check
from strategy_conversation.interpreter.patch_scope_check import is_risk_clear_patch
from strategy_conversation.interpreter.decisions import (
    approve_legacy_patches, bind_conditions, current_log, decision_session, digest, record,
)
from strategy_conversation.conversation.patch_approval import PatchApproval, committed_delta
from strategy_conversation.interpreter.required_checks import policy as required_policy, note as required_note
from strategy_conversation.interpreter.models import StrategyCondition, StrategyIntent, ValidationReport
from strategy_conversation.registry.indicator_registry import REGISTRY, resolve

logger = logging.getLogger("strategy_interpreter.primary")

_STRATEGY_INTENTS = ("CREATE_STRATEGY", "MODIFY_STRATEGY", "CLARIFY_STRATEGY")


def primary_enabled() -> bool:
    return ui_language.get_ui_language() != "en" or config.interpreter_mode() == "primary"


def _prune_clarifications_filled_by_overrides(
    report: ValidationReport, parsed: Any
) -> None:
    """결정적 보정(_apply_prompt_overrides)이 채운 조건의 되묻기 질문을 제거한다(제자리).

    완결성 검증은 인터프리터 LLM이 낸 intent(보정 전)에 대해 돌기 때문에, LLM이 '흑자
    기업'을 빠뜨렸다가 _apply_prompt_overrides가 eps>0 필터로 결정적으로 되살린 경우
    parsed에는 진입 조건이 있는데도 "어떤 조건으로 종목을 선택할까요?" 질문이 남는다 —
    확정된 완성 전략을 다시 되묻는 사고. 보정 후 parsed가 실제로 채운 조건 질문만 지운다.
    """
    if not report.clarification_questions:
        return
    has_entry = bool(
        getattr(parsed, "entry_signals", None)
        or getattr(parsed, "fundamental_filters", None)
        or getattr(parsed, "ranking_metric", None)
        or getattr(parsed, "target_symbols", None)
    )
    rebal = getattr(parsed, "rebalancing_period", None)
    has_exit = bool(
        getattr(parsed, "exit_signals", None)
        or getattr(parsed, "exit_fundamental_filters", None)
        or getattr(parsed, "hold_period_days", None)
        or (rebal and rebal != "none")
        or getattr(parsed, "stop_loss_pct", None)
        or getattr(parsed, "take_profit_pct", None)
        or getattr(parsed, "trailing_stop_pct", None)
    )
    filled_fields = set()
    if has_entry:
        filled_fields.add("strategy.entry_conditions")
    if has_exit:
        filled_fields.add("strategy.exit_conditions")
    # 결정적 섹터 보정(_extract_sector — 지식그래프·검색 그라운딩 학습분 포함)이 업종을
    # 채웠으면 인터프리터의 업종 질문은 이미 답이 있다("마운자로 관련주" — LLM은 모르지만
    # 검색 학습으로 해석된 테마를 다시 되묻는 사고 방지).
    if getattr(parsed, "sector", None):
        filled_fields.add("strategy.universe.sectors")
    if filled_fields:
        report.clarification_questions = [
            q for q in report.clarification_questions if q.field not in filled_fields
        ]


# 이동평균 크로스 기간 질문 병합 — 사용자 결정(2026-07-26): "골든크로스로 매수해줘"처럼
# 기간 미지정 크로스는 조용한 기본값 확정 대신 **옵션을 보여주며 되묻는다**. completeness가
# 내는 파라미터별 질문(단기/장기 각각)을 조건당 1개 질문으로 병합하고, 칩은 조건 전체를
# 담아 무상태 재전송 가능하게 만든다(condition_builder 칩 패턴 — "골든크로스(5일/20일)
# 발생 시 매수"는 재전송 시 수치 대조·결정적 추출 모두 통과하는 정본 표기).
_CROSS_PERIOD_FIELD_RE = re.compile(
    r"^strategy\.(entry|exit)_conditions\[(\d+)\]\.parameters\.(short_period|long_period)$"
)
_CROSS_PERIOD_OPTIONS = ((5, 20), (20, 60), (60, 120))
# 볼린저 하단 터치 인정 기간 되묻기(v16.39) — 칩은 engine.strategy_slots 정본 표.
_BOLLINGER_TOUCH_FIELD_RE = re.compile(
    r"^strategy\.(entry|exit)_conditions\[(\d+)\]\.parameters\.touch_lookback$"
)
# VWAP 기간 되묻기(v16.48) — 칩은 engine.strategy_slots 정본 표.
_PERIOD_FIELD_RE = re.compile(
    r"^strategy\.(entry|exit)_conditions\[(\d+)\]\.parameters\.period$"
)


# 시장 지수 등락률(v16.52)의 지수·임계값 되묻기 칸.
_MARKET_INDEX_FIELD_RE = re.compile(
    r"^strategy\.(entry|exit)_conditions\[(\d+)\]\.parameters\.index$"
)
_CONDITION_VALUE_FIELD_RE = re.compile(
    r"^strategy\.(entry|exit)_conditions\[(\d+)\]\.value$"
)


def _market_index_return_chips(kind: str, role: str, cond: Any) -> List[str]:
    """시장 지수 등락률 되묻기 칩 — kind(index|period|value) 칸만 비고 나머지가 정해졌을 때만 조건 전체 칩."""
    params = cond.parameters or {}
    index = params.get("index")
    period = params.get("period")
    op, value = cond.operator, cond.value
    known_index = index in strategy_slots.MARKET_INDEX_NAMES
    known_period = isinstance(period, (int, float)) and float(period).is_integer() and period >= 1
    known_op = op in ("<", "<=", ">", ">=")
    if kind == "index" and known_period and known_op and value is not None:
        return [strategy_slots.market_index_return_chip(role, i, int(period), op, value)
                for i in strategy_slots.MARKET_INDEX_NAMES]
    if kind == "period" and known_index and known_op and value is not None:
        return [strategy_slots.market_index_return_chip(role, index, n, op, value)
                for n in strategy_slots.MARKET_INDEX_PERIOD_OPTIONS]
    if kind == "value" and known_index and known_period and op in ("<", "<="):
        # 하락 폭 칩(-3·-5·-7%)만 — 상승 쪽 값 칩은 정하지 않았다(무칩, 자유 답).
        return [strategy_slots.market_index_return_chip(role, index, int(period), op, v)
                for v in strategy_slots.MARKET_INDEX_DROP_OPTIONS]
    return []


def _cross_period_chip(role: str, short: int, long: int) -> str:
    if role == "entry":
        return f"골든크로스({short}일/{long}일) 발생 시 매수"
    return f"데드크로스({short}일/{long}일) 발생 시 매도"


def _new_listing_period_chips() -> List[str]:
    """신규 상장 대상 시기 되묻기 칩(FR-STR-073) — 최근 연도 코호트 + 상대 기간.

    사용자 어휘 그대로라 그대로 재전송하면 인터프리터가 상장 구간으로 해석한다.
    연도는 오늘 기준으로 만든다(해가 바뀌면 칩도 따라간다).
    """
    from datetime import date

    year = date.today().year
    return [f"{year}년 상장", f"{year - 1}년 상장", "최근 1년 내 상장", "최근 3년 내 상장"]


# 시총 밴드('중형주')의 상한 칩 후보(억원) — 2조·3조·5조. 하한 추천값(5000억)보다 커야
# 빈 구간이 확정되지 않는다.
_MARKET_CAP_BAND_UPPER_OPTIONS = (20000, 30000, 50000)


def _market_cap_amount(value: int) -> str:
    """시총 칩의 금액 표기 — 1조 단위로 떨어지면 '{N}조', 아니면 '{N}억원'.

    두 표기 모두 칩 결속(_apply_prompt_overrides의 시총 패턴: (조)?(억)?)이 읽는 정본이다.
    """
    if value >= 10000 and value % 10000 == 0:
        return f"{value // 10000}조"
    return f"{value:g}억원"


def _has_market_cap_bound(strategy: Any, operator_prefix: str) -> bool:
    """전략의 진입 조건에 주어진 방향(">=" / "<=")의 시가총액 조건이 있는가 — 밴드 판정."""
    if strategy is None:
        return False
    return any(
        cond.factor == "fundamental.market_cap"
        and (cond.operator or "").startswith(operator_prefix[:1])
        for cond in strategy.entry_conditions
    )


def _numeric_options(recommended: Any, *alternates: int) -> List[int]:
    """추천값을 맨 앞에 둔 중복 없는 선택지. 추천값이 수치가 아니면 대안만 쓴다."""
    values: List[int] = []
    if isinstance(recommended, (int, float)) and not isinstance(recommended, bool):
        values.append(int(recommended))
    for alt in alternates:
        if alt not in values:
            values.append(alt)
    return values


# 조건(entry/exit)이 아닌 슬롯 질문의 칩 — 되묻기에 결속을 붙이기 위한 정본 표기.
#
# 인터프리터는 이 슬롯들에도 recommended_value를 제대로 낸다(종목 수 10, 리밸런싱
# monthly, 손절 8 …). 그런데 칩 생성이 **조건 임계값 질문에만** 있어서 그 추천값이
# 전부 버려졌고, 칩이 0개면 _pending_ask_payload가 None을 낸다 — 즉 포트폴리오·리스크·
# 청산 질문은 구조적으로 영원히 결속되지 않았다(2026-07-31 실측: 고정 파이프라인 경로
# 결속 0/7턴). 그 구멍을 메운다.
#
# **표기는 _bind_chips(=_apply_prompt_overrides) 결속이 실증된 것만 쓴다** — 결속되지
# 않는 칩은 발행 시점에 탈락해 사용자에게 보이지도 않으므로(칩=값 결속 계약), 지어낸
# 문구를 넣으면 이 수정이 무효가 된다. 회귀는 test_slot_clarification_chips가 잡는다.
# topic은 engine.strategy_slots.SLOT_LABELS와 맞춘다 — 물질화 기본값과 같은 값을 가리키는
# 칩을 확정 칩(§ 7 CONFIRM)으로 살리는 _confirm_target이 이 라벨로 필드를 찾는다.
_SLOT_CHIP_BUILDERS: Dict[str, Any] = {
    "strategy.portfolio.selection_count": (
        "최대 보유",
        lambda rec: [f"최대 {n}종목" for n in _numeric_options(rec, 5, 20)],
    ),
    "strategy.portfolio.rebalance_frequency": (
        "리밸런싱",
        lambda rec: ["매월 리밸런싱", "분기 리밸런싱", "매년 리밸런싱"],
    ),
    # 랭킹 산정 기간(strategy.ranking[0].lookback_days)은 이 표에 없다 — 칩 문구가
    # 랭킹 지표에 따라 다르므로(변동성/수익률) _clarification_items가 직접 만든다
    # (2026-08-10, 모멘텀도 되묻기 합류).
    "strategy.portfolio.hold_period_days": (
        "보유 기간",
        lambda rec: [f"{n}일 보유" for n in _numeric_options(rec, 20, 60)],
    ),
    "strategy.risk_management.stop_loss": (
        "손절",
        lambda rec: [f"손절 -{n}%" for n in _numeric_options(rec, 5, 15)],
    ),
    "strategy.risk_management.take_profit": (
        "익절",
        lambda rec: [f"익절 {n}%" for n in _numeric_options(rec, 20, 30)],
    ),
    "strategy.risk_management.trailing_stop": (
        "트레일링 스탑",
        lambda rec: [f"트레일링 스탑 {n}%" for n in _numeric_options(rec, 10, 15)],
    ),
    # 청산 규칙 부재 — 회전 방식 자체를 고르는 질문이라 성격이 다른 선택지를 함께 낸다.
    "strategy.exit_conditions": (
        "청산",
        lambda rec: ["매월 리밸런싱", "분기 리밸런싱", "20일 보유", "손절 -10%"],
    ),
}


def _clarification_items(
    report: ValidationReport, intent: StrategyIntent
) -> List[Dict[str, Any]]:
    """검증 리포트의 질문들을 **질문 단위** 항목 [{question, chips, topic, metric}]으로 만든다.

    한 턴에 한 질문(2026-08-03 사용자 결정)의 재료 — 첫 항목만 이번 턴에 나가고 나머지는
    pending_ask.queue로 이월된다(칩 결속은 표면화 시점에 계산). metric은 조건 임계값
    질문의 엔진 지표 키 — 답이 이미 반영된 항목을 큐 소비 시 건너뛰는 판정에 쓴다.
    """
    if not report.clarification_questions:
        return []
    items: List[Dict[str, Any]] = []
    strategy = intent.strategy
    conditions_by_field: Dict[str, Any] = {}
    if strategy is not None:
        for path, conds in (("entry_conditions", strategy.entry_conditions),
                            ("exit_conditions", strategy.exit_conditions)):
            for i, cond in enumerate(conds):
                conditions_by_field[f"strategy.{path}[{i}].value"] = cond
                conditions_by_field[f"strategy.{path}[{i}]"] = cond
    coalesced_cross_roles: List[str] = []
    for q in report.clarification_questions:
        # field는 None일 수 있다(가리킬 필드가 없는 질문 — ClarificationQuestion 주석).
        cross_match = _CROSS_PERIOD_FIELD_RE.match(q.field or "")
        if cross_match:
            role, idx = cross_match.group(1), cross_match.group(2)
            cond = conditions_by_field.get(f"strategy.{role}_conditions[{idx}]")
            if cond is not None and cond.factor == "technical.ma_crossover":
                if role not in coalesced_cross_roles:
                    coalesced_cross_roles.append(role)
                continue  # 파라미터별 질문은 아래에서 병합 질문 1개로 대체
        line = q.question
        if q.recommended_value is not None and q.recommendation_reason:
            line += f" ({q.recommendation_reason})"
        chips: List[str] = []
        topic: Optional[str] = None
        metric: Optional[str] = None
        # 조건 임계값 질문 → "영업이익률 10% 이상" 칩(수정 메시지로 재전송 가능한 형태)
        cond = conditions_by_field.get(q.field)
        index_match = _MARKET_INDEX_FIELD_RE.fullmatch(q.field or "")
        period_match = _PERIOD_FIELD_RE.fullmatch(q.field or "")
        value_match = _CONDITION_VALUE_FIELD_RE.fullmatch(q.field or "")
        mir_match = index_match or period_match or value_match
        mir_cond = (conditions_by_field.get(f"strategy.{mir_match.group(1)}_conditions[{mir_match.group(2)}]")
                    if mir_match else None)
        if mir_cond is not None and mir_cond.factor == "technical.market_index_return":
            # 시장 지수 등락률(v16.52, 2026-11-24 사용자 결정) — 지수·기간·하락 폭 칩. 칩은 조건 전체를 담으므로
            # 묻는 칸 말고 나머지가 다 정해졌을 때만 낸다(빈 칸을 칩이 지어내지 않는다 — 아니면 무칩).
            kind = "index" if index_match else "period" if period_match else "value"
            chips.extend(_market_index_return_chips(kind, mir_match.group(1), mir_cond))
        elif cond is not None and cond.factor == "technical.volume_ratio":
            # 배수 없는 '거래량 급증'의 배수 되묻기(2026-10-22 사용자 결정: 1.5·2·3배 칩). 칩은 기본
            # 기간(20일) 신호를 결속한다 — 다른 평균 기간을 말했으면 칩이 그 기간을 잃으므로 무칩.
            role = "entry" if (q.field or "").startswith("strategy.entry_") else "exit"
            if (cond.parameters or {}).get("period") in (None, 20, 20.0):
                chips.extend(strategy_slots.volume_ratio_chip(role, m)
                             for m in strategy_slots.VOLUME_RATIO_OPTIONS)
        elif cond is not None and q.recommended_value is not None:
            spec = REGISTRY.get(cond.factor)
            if spec is not None:
                unit = {"percent": "%", "ratio": "배", "억원": "억원"}.get(spec.value_type or "", "")
                direction = "이하" if (cond.operator or "").startswith("<") else "이상"
                # display_name의 괄호 설명은 칩에서 제거해 수정 파서 어휘와 맞춘다
                name = spec.display_name.split("(")[0]
                if cond.factor == "fundamental.market_cap" and direction == "이하":
                    if _has_market_cap_bound(strategy, ">="):
                        # 시총 **밴드**('중형주' = 하한+상한) — 상한 칩이 하한 추천값
                        # (5000억)과 같거나 작으면 빈 구간이 확정된다. 하한보다 큰
                        # 후보만 제시한다(2026-09-14, 표기는 결속 정본 '{N}조 이하').
                        chips.extend(
                            f"{name} {_market_cap_amount(v)} {direction}"
                            for v in _MARKET_CAP_BAND_UPPER_OPTIONS
                        )
                    else:
                        # 시총 상한 되묻기('소형주' 등 시총 규모 표현) — 작은 시총 후보를
                        # 여러 개 제시해 사용자가 고른다(2026-08-11 사용자 지시). 표기는
                        # 기존 단일 칩과 동일한 정본 형태라 결속(_bind_chips →
                        # _apply_prompt_overrides 시총 패턴)이 그대로 성립한다.
                        chips.extend(
                            f"{name} {v:g}{unit} {direction}"
                            for v in _numeric_options(q.recommended_value, 1000, 3000)
                        )
                elif cond.factor == "fundamental.market_cap" and _has_market_cap_bound(strategy, "<="):
                    # 밴드의 하한 — 우리 예시가 쓰는 중형주 하한 후보(3000억·5000억·1조).
                    chips.extend(
                        f"{name} {_market_cap_amount(v)} {direction}"
                        for v in _numeric_options(q.recommended_value, 3000, 10000)
                    )
                else:
                    chips.append(f"{name} {q.recommended_value:g}{unit} {direction}")
                if spec.engine_binding is not None and spec.engine_binding[0] == "fundamental_filter":
                    metric = spec.engine_binding[1]
        elif q.field == "strategy.universe.listing_from":
            # 신규 상장 대상 시기(FR-STR-073) — 사용자 어휘 그대로 되보낼 수 있는 칩.
            chips.extend(_new_listing_period_chips())
        elif _RANKING_LOOKBACK_FIELD_RE.fullmatch(q.field or ""):
            # 랭킹 산정 기간 칩 — 문구가 랭킹 지표에 따라 다르다(변동성/수익률 —
            # 모멘텀도 되묻기, 2026-08-10 사용자 지시 "60일 강제 금지"). 정본 표기는
            # _apply_prompt_overrides의 '{라벨}산정기간N일' 에코 인식과 쌍이다(칩=값 결속).
            # 복합 순위 합산(FR-BT-063)은 자리가 [0]이 아닐 수 있다 — 자리 인덱스로 찾는다.
            _rank_idx = int(_RANKING_LOOKBACK_FIELD_RE.fullmatch(q.field).group(1))
            rank_metric = (
                strategy.ranking[_rank_idx].metric
                if strategy is not None and len(strategy.ranking) > _rank_idx else None
            )
            chip_label = "변동성" if rank_metric == "ranking.volatility" else "수익률"
            alternates = (120, 200) if rank_metric == "ranking.volatility" else (20, 120)
            # 잔차 반전 시그널(v16.17)의 회귀 기간 질문은 무칩이다 — '수익률 산정 기간 N일' 칩은
            # 다른 지표의 값 결속이고 허용값(60·120·250)과도 맞지 않는다.
            if rank_metric != "ranking.residual_reversal":
                chips.extend(
                    f"{chip_label} 산정 기간 {n}일"
                    for n in _numeric_options(q.recommended_value, *alternates)
                )
            topic = "매수 조건"
        elif _BOLLINGER_TOUCH_FIELD_RE.fullmatch(q.field or ""):
            # 볼린저 하단 터치 인정 기간(v16.39, 2026-10-10 사용자 결정: 되묻기 + 5·10·20거래일 칩).
            # 칩은 기본 기간(20일) 볼린저 신호를 결속한다 — 사용자가 다른 볼린저 기간을 말했으면
            # 칩이 그 기간을 잃으므로 무칩으로 묻는다(자유 서술 답은 답변 판정이 받는다).
            touch_match = _BOLLINGER_TOUCH_FIELD_RE.fullmatch(q.field)
            role = touch_match.group(1)
            touch_cond = conditions_by_field.get(f"strategy.{role}_conditions[{touch_match.group(2)}]")
            period = (touch_cond.parameters or {}).get("period") if touch_cond is not None else None
            if period in (None, 20, 20.0):
                chips.extend(strategy_slots.bollinger_touch_chip(role, n)
                             for n in strategy_slots.BOLLINGER_TOUCH_LOOKBACK_OPTIONS)
        elif _PERIOD_FIELD_RE.fullmatch(q.field or ""):
            # VWAP 기간(v16.48, 2026-11-06 사용자 결정: 되묻기 + 5·20·60거래일 칩). 칩은 조건의 역할과
            # 모양(교차 방향·머무는 상태)을 그대로 담는다 — 연산자가 없으면 모양을 지어내지 않고 무칩.
            period_match = _PERIOD_FIELD_RE.fullmatch(q.field)
            role = period_match.group(1)
            period_cond = conditions_by_field.get(f"strategy.{role}_conditions[{period_match.group(2)}]")
            if period_cond is not None and period_cond.factor == "technical.vwap" \
                    and period_cond.operator in ("crosses_above", "crosses_below", ">", "<"):
                chips.extend(strategy_slots.vwap_period_chip(role, period_cond.operator, n)
                             for n in strategy_slots.VWAP_PERIOD_OPTIONS)
        elif q.field == "strategy.market_filter.exposure_pct":
            # 시장 국면 약세일 투자 비중(v16.14) — 정본 표의 칩(값 결속은 발행 시 확정).
            chips.extend(strategy_slots.MARKET_REGIME_EXPOSURE_CHIP_VALUES)
        elif q.field == "strategy.market_filter.ma_period":
            chips.extend(strategy_slots.MARKET_REGIME_MA_CHIP_VALUES)
        elif q.field == "strategy.market_filter.volatility_multiple":
            chips.extend(strategy_slots.MARKET_REGIME_VOL_MULTIPLE_CHIP_VALUES)
        elif q.field == "strategy.portfolio.weighting_lookback_days":
            chips.extend(strategy_slots.ALLOCATION_LOOKBACK_CHIP_VALUES)
        elif q.field == "strategy.backtest.cash_pool.reserve_pct":
            # 현금 하한(v16.22) — 정본 표의 칩(초기 자본의 10·20·30%).
            chips.extend(strategy_slots.CASH_RESERVE_CHIP_VALUES)
        slot_item = False
        if q.field in _SLOT_CHIP_BUILDERS:
            # 조건이 아닌 슬롯(포트폴리오·리스크·청산) 질문의 칩과 topic.
            slot_topic, build = _SLOT_CHIP_BUILDERS[q.field]
            chips.extend(build(q.recommended_value))
            topic = slot_topic
            # 슬롯 질문 표식 — 이월 큐에 싣지 않기 위한 판정(아래 큐 구성 참조).
            slot_item = True
        # direction: 같은 지표의 하한·상한이 함께 열린 밴드('중형주')에서 큐 소비가
        # 한쪽 답만 보고 다른 쪽 질문을 건너뛰지 않게 하는 표식(_next_ask_from_queue).
        items.append({"question": line, "chips": chips, "topic": topic,
                      "metric": metric, "slot": slot_item,
                      "direction": (cond.operator or "")[:1] if cond is not None else None})
    for role in coalesced_cross_roles:
        role_label = ui_language.msg("매수(진입)", "buy (entry)") if role == "entry" \
            else ui_language.msg("매도(청산)", "sell (exit)")
        items.append({
            "question": ui_language.msg(
                "{role} 이동평균 크로스의 기간(단기/장기)은 몇 일로 할까요? "
                "(일반적으로 20일/60일을 많이 사용합니다)",
                "What short/long periods (in days) should the {role} moving-average cross use? "
                "(20/60 days is common)",
                role=role_label,
            ),
            "chips": [_cross_period_chip(role, s, l) for s, l in _CROSS_PERIOD_OPTIONS],
            "topic": None, "metric": None,
        })
    return items


def _build_clarification(
    report: ValidationReport, intent: StrategyIntent
) -> tuple[Optional[str], Optional[List[str]], Optional[str]]:
    """검증 리포트의 질문들을 기존 clarification 채널(질문 텍스트 + 칩)로 변환한다.

    반환: (질문 텍스트, 칩, topic). topic은 칩이 어느 슬롯의 것인지 — pending_ask의
    확정 판정(_confirm_target)이 쓴다. 조건 임계값 칩은 슬롯이 아니므로 None이다.
    병합 규칙(항목 분해 전과 동일): 조건 임계값·상장 시기·크로스 칩은 전부 합치고,
    슬롯 칩은 그때까지 칩이 없을 때 **첫 슬롯 것만** 싣는다(topic 하나 계약 —
    여러 슬롯 칩을 섞으면 확정 판정(_confirm_target)이 엉뚱한 필드를 보게 된다).
    """
    items = _clarification_items(report, intent)
    if not items:
        return None, None, None
    chips: List[str] = []
    slot_topic: Optional[str] = None
    for item in items:
        if item["topic"] is None:
            chips.extend(item["chips"])
        elif not chips and slot_topic is None and item["chips"]:
            chips.extend(item["chips"])
            slot_topic = item["topic"]
    return "\n".join(i["question"] for i in items), (chips or None), slot_topic


def _modify_clarification(
    report: ValidationReport, intent: StrategyIntent, prev: Any
) -> tuple[Optional[str], Optional[List[str]], Optional[Dict[str, Any]]]:
    """수정 경로의 되묻기 — 질문·칩에 결속(pending_ask)을 덧붙인다.

    수정 경로의 되묻기 세 곳(CLARIFY_STRATEGY·자기 의심 패치·패치 값 미확정)은 전부
    질문과 칩만 내보내고 결속을 내지 않았다. 그래서 "이전 결정을 고치려다 흐름이
    깨진다"는 증상이 났다 — 되묻기에 답해도 그 답이 어느 질문의 답인지 근거가 없다.

    칩 목록은 **줄이지 않는다**(초기 파스 경로와 다른 점). 여기 칩은 이미 사용자에게
    노출돼 온 것이라, 결속 실패를 이유로 지우면 오늘 동작하던 선택지가 사라진다.
    결속된 칩만 pending_ask에 실리고, 결속 안 된 칩 클릭은 지금처럼 수정 LLM이 받는다.
    """
    from observability import span
    from observability.agent_trace import ask_binding_gate

    question, chips, topic = _build_clarification(report, intent)
    ask = _pending_ask_payload(question, chips, topic, prev)
    # 초기 파스와 같은 게이트 판정을 남긴다 — 이 span이 없으면 Trace에서 수정 턴의
    # 결속 유무를 세지 못한다(실측: create 7턴만 게이트가 잡히고 modify 7턴은 공백).
    gate = ask_binding_gate(
        question=question, priority="modify_unapplied", chips_offered=chips,
        pending_ask=ask, planner_mode_primary=config.dag_planner_mode() == "primary",
        planner_ran=False, lane="modify",
    )
    if gate["gate"] != "no_question":
        with span("Ask 결속", "state", inputs={"question": question},
                  metadata={"ask_gate": gate["gate"], "lane": "modify"}) as _trace:
            _trace.output(**gate)
        if not gate["bound"]:
            _log_llm("🔗 결속 소실(수정)", (
                f"gate={gate['gate']} 칩={gate['chips_bound']}/{gate['chips_offered']}"
            ))
    return question, chips, ask


def _reattach_open_question(
    pending_ask: Optional[Dict[str, Any]], pending_question: Optional[str],
    parsed: Any = None,
) -> Dict[str, Any]:
    """미반영 안내(notices-only) 응답에 직전 열린 질문을 되붙인다(2026-08-02 감사 #3 #7).

    설명·미지원·전량 거부 턴은 전략 무변경 + notices만 내보내는데, 프론트는 마지막
    메시지의 clarification만 렌더하므로 답을 기다리던 질문("익절은?")이 화면에서
    사라졌다 — FR-SA-015(부가 발화의 되묻기 보존)와 같은 증상의 파스 레인판.
    에코된 pending_ask/pending_question을 그대로 되돌려줄 뿐 새 판정은 없다.

    질문만 에코된 경우(프론트 게이트가 물은 슬롯 질문에는 백엔드 pending_ask가 없다)
    그 슬롯의 **정본 칩도 함께** 되붙인다(2026-08-29 사고). 질문만 돌려주면 우선순위
    마커(modify_unapplied) 때문에 프론트가 자기 게이트의 칩 있는 같은 질문 대신 이
    무칩 사본을 그려, 선택지 박스가 사라지고 채팅 입력창만 남는다 — 되묻기를 지우지
    않으려고 만든 되붙이기가 되묻기의 선택지를 지운 셈이다.
    슬롯 판정은 우리가 발행한 정본 문구의 정확 일치이고(slot_for_question), 칩은 슬롯
    SOT의 하드코딩 정본을 발행 시점에 결속해 나간다(칩=값 결속 계약).
    """
    if isinstance(pending_ask, dict) and pending_ask.get("question"):
        return {
            "clarification_question": pending_ask["question"],
            "clarification_suggestions": list(pending_ask.get("chips") or []) or None,
            "pending_ask": pending_ask,
            # 무변경 되묻기 공통 마커 — 프론트 설정 게이트가 질문을 삼키지 못하게.
            "clarification_priority": "modify_unapplied",
        }
    if pending_question and str(pending_question).strip():
        question = str(pending_question)
        field = strategy_slots.slot_for_question(question)
        chips = strategy_slots.suggestions_for_field(
            field, universe=getattr(parsed, "universe", None), parsed=parsed,
        )
        ask = _pending_ask_payload(
            question, chips or None, strategy_slots.SLOT_LABELS.get(field or ""), parsed,
        )
        reattached: Dict[str, Any] = {
            "clarification_question": question,
            "clarification_priority": "modify_unapplied",
        }
        if ask is not None:
            reattached["clarification_suggestions"] = ask["chips"]
            reattached["pending_ask"] = ask
        return reattached
    return {}


def _capability_conflict_clarification(
    report: Any, patched_spec: Any, draft_spec: Any, prev: Any
) -> tuple[Optional[str], Optional[List[str]], Optional[Dict[str, Any]]]:
    """패치 적용 후 검증 **오류**의 되묻기 — 검증기 문구를 그대로 전달한다(2026-08-02 감사 #3 #1).

    종전에는 검증 오류가 나면 레인 전체가 폴백(None)해 llm_first에서는
    "해석하지 못했어요"로 끝났다 — 해석은 성공했고 검증이 거부한 것인데 실패 원인이
    위장되고, capability validator가 만든 정확한 안내("ETF는 PER 사용 불가")는 사용자에게
    영영 도달하지 않았다(코스피+PER → ETF 전환이 아예 불가능). 여기서는 전략을 그대로
    두고 **검증기 오류 문장을 질문으로** 내보낸다 — 새 판정을 만들지 않는다.

    칩은 유니버스 변경 턴에만 만든다: 충돌 항목명은 unsupported_features의
    "<유니버스> × <이름>" 표기(검증기 출력)에서 오고, 목표 유니버스는 패치된 State에서
    온다 — 사용자 원문을 다시 읽지 않는다. 유니버스가 그대로인 오류(기존 ETF 전략에
    재무 조건 추가 등)는 제거 칩이 성립하지 않으므로 질문만 낸다.
    """
    errors = [e for e in (report.errors or []) if str(e).strip()]
    if not errors:
        return None, None, None
    question = " ".join(str(e) for e in errors[:2])
    question += " 기존 전략은 그대로 두었어요. 어떻게 할까요?"

    chips: List[str] = []
    markets_changed = list(patched_spec.universe.markets) != list(draft_spec.universe.markets)
    if markets_changed and patched_spec.universe.markets:
        market_label = "/".join(patched_spec.universe.markets)
        seen = set()
        for feature in report.unsupported_features or []:
            # 검증기 표기 "ETF 유니버스 × PER(주가수익비율)"에서 항목명만 취한다.
            if " × " not in str(feature):
                continue
            name = str(feature).split(" × ", 1)[1].strip()
            if not name or name in seen:
                continue
            seen.add(name)
            chips.append(f"{name} 조건을 빼고 {market_label}로 바꿔줘")
    # pending_ask는 내지 않는다(실측 2026-08-02): 이 칩은 "제거+전환" 복합 의미인데
    # 결속 프로브가 결정적으로 추출 가능한 절반(유니버스 전환)만 보고 결속시켜, 클릭이
    # 칩 답변 결정론 레인으로 가 PER 제거 없이 ETF만 적용됐다(부분 적용 — 충돌 재발).
    # pending_ask 없이 내보내면 클릭이 수정 인터프리터(LLM 레인)로 가고,
    # pending_question 에코가 맥락을 준다 — 복합 의미의 실행자는 LLM뿐이다.
    return question, chips or None, None


# 랭킹 산정 기간 되묻기 필드(strategy.ranking[i].lookback_days) — 복합 순위 합산(FR-BT-063)
# 은 가격 산출 지표가 [0]이 아닌 자리에 올 수 있어 인덱스를 자리로 인식한다.
# 판정 입력은 검증기가 낸 필드 경로 문자열이다(원문을 읽지 않는다).
_RANKING_LOOKBACK_FIELD_RE = re.compile(r"strategy\.ranking\[(\d+)\]\.lookback_days")

# 점 없는 내부 필드명(fee_rate·max_sector_weight_percent 등)을 담은 미지원 보고는 안내하지
# 않는다(2026-09-20 실측): 120B는 값을 정확히 채워 놓고도 "편도 거래비용 15bp 적용(수수료는
# fee_rate 로 처리되나 편도/이중 구분 미지원)"처럼 **반영했다는 사실을 적으면서** 미지원
# 목록에 넣는다. 그대로 내보내면 반영된 설정에 "반영하지 못했어요"가 붙고, 내부 식별자가
# 사용자 화면에 노출된다(레드팀 QA 20-5 — 점 있는 경로는 field_path_rx가 이미 막는다).
# 판정 입력은 LLM 출력 문자열뿐이다(원문을 읽지 않는다).
_INTERNAL_FIELD_NAME_RE = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+){1,}\b")


def field_name_matcher() -> "re.Pattern[str]":
    """위 판정에 쓰는 정규식(회귀 테스트 진입점)."""
    return _INTERNAL_FIELD_NAME_RE


# 잔여 미지원 안내에서 지목 인용할 수 있는 항목명 길이 상한(2026-08-12 사용자 결정).
# 초과 조각(정성 표현 등 발화 반 토막)은 이름을 인용하지 않고 일반 문구로 안내한다 —
# 레드팀 실측 3-4: "'퇴직금 굴려야 하는데 절대 잃으면 안 되는 돈이라 최대한
# 보수적으로' 조건은…"처럼 자기 말을 되돌려받는 안내 방지.
_QUOTED_FEATURE_MAX_LEN = 25

# 인터프리터가 unsupported_features에 내부 식별자(strategy_evaluation 등)를 그대로 담는
# 실측 드리프트 — 사용자 안내 문구에 내부명이 노출되지 않게 치환한다(레드팀 QA 20-5).
_INTERNAL_FEATURE_LABELS = {
    "strategy_evaluation": "전략 우열 평가",
    "strategy_recommendation": "전략 추천",
    "stock_recommendation": "종목 추천",
    "market_forecast": "시장 전망",
}
# 역할 밖 행위 보고 표기 — UNSUPPORTED_REQUEST 라벨 강등 판정에서 이 표기는 '구체
# 미지원 개념'으로 치지 않는다(추천·전망 거절은 라벨대로 유지). 내부 식별자와 그
# 평이화 라벨 양쪽 표기를 담는다(입력이 LLM 출력이므로 표기 대조는 결정론 소관).
_ROLE_BOUNDARY_FEATURE_KEYS = frozenset(
    _compact_token for pair in _INTERNAL_FEATURE_LABELS.items() for _compact_token in (
        pair[0].replace("_", ""), pair[1].replace(" ", ""),
    )
)


def _reportable_unsupported_features(features: List[str]) -> bool:
    """역할 밖 행위(추천·전망·우열)가 아닌 구체 미지원 개념 보고가 하나라도 있는가."""
    from engine.nl_parser import _compact

    return any(
        f and _compact(str(f)).replace("_", "") not in _ROLE_BOUNDARY_FEATURE_KEYS
        for f in features or []
    )


def _reported_features_echo_input(features: List[str], user_input: str) -> bool:
    """인터프리터가 미지원 항목에 발화 전체를 그대로 담았는지(오라벨 감지).

    입력은 LLM 출력과 사용자 입력의 **대조**다 — 표기를 지우고 같은 문자열인지만 본다.
    원문의 의미를 읽지 않으므로 해석이 아니다(계약 § 3-1 (b), 수치 대조와 같은 형태).
    """
    from strategy_conversation.interpreter.output_repair import echoes_whole_input

    return any(echoes_whole_input(f, user_input) for f in features)


def _substituted_factor(cond: Any, spec: Any, registry: Any) -> bool:
    """조건의 인용이 **다른 지표를 이름으로 부르고 있는가**(대체 감지, 신고 누락 대비).

    입력은 둘 다 LLM 출력이다 — 인용(source_text)과 그 조건의 factor. 인용이 이름으로
    부른 지표(registry.factor_ids_named_in)에 실제 factor가 없으면, 모델이 사용자가
    말한 지표 대신 다른 지표를 넣은 것이다("ROIC 15% 이상" → fundamental.roe_or_gpa,
    "거래대금이 평소보다 늘어난" → technical.volume_spike). 프롬프트가 금지해도 일어나며,
    그때 모델은 approximated 신고도 하지 않는다 — 신고에만 기대면 **가장 위험한 대체**가
    조용히 지나간다. 인용이 어떤 지표도 이름으로 부르지 않으면(정성 표현) 판정하지 않는다.
    같은 이름을 공유하는 변형('거래대금' → 금액 임계·평균 대비 배수)은 대체가 아니다.
    """
    if spec is None:
        return False
    named = registry.factor_ids_named_in(cond.source_text or "")
    # The bare amount alias is a component of the exact comparison factor. A
    # percentage-growth factor is not equivalent when the prior amount is <= 0.
    if spec.id == "fundamental.operating_income_yoy_direction" or (
            spec.id == "fundamental.operating_income_growth_yoy" and (cond.value or 0) > 0):
        named.discard("fundamental.ebit")
    return bool(named) and spec.id not in registry.with_same_name_variants(named)


def _preparing_notice(report: Any) -> List[str]:
    """데이터 적재 대기 지표(indicator_registry.DATA_PENDING_METRICS) 안내 — '준비 중'.

    미지원 안내와 문구를 나눈다: 이쪽은 기능·해석이 끝났고 과거 데이터만 채우면 되는
    항목이라 곧 쓸 수 있고, 미지원은 계획이 없는 개념이다(2026-09-20 사용자 지시).
    """
    features = list(getattr(report, "preparing_features", None) or [])
    if not features:
        return []
    return [ui_language.msg(
        "'{items}'은(는) 아직 준비 중인 기능이라 이번 전략에는 반영하지 못했어요. "
        "데이터 준비가 끝나면 사용하실 수 있어요.",
        "'{items}' is still being prepared, so it was not applied to this strategy. "
        "It will be available once the data is ready.",
        items=", ".join(features),
    )]


def _queued_ask_text(pending_ask: Optional[Dict[str, Any]]) -> str:
    """이월 큐에 실린 질문·칩 문구 — 우리가 낸 글이라 '이미 다룬 조건' 대조의 재료다.

    칩도 포함한다: 현금 하한 질문("현금을 얼마나 남겨 둘까요?")은 라벨을 문장에 담지 않고
    칩("현금 하한 초기 자본의 10%")에만 담아, 질문만 대조하면 큐에 실린 항목이 미반영으로
    안내됐다(2026-09-22 사용자 보고)."""
    return " ".join(
        " ".join([str(q.get("question") or "")] + [str(c) for c in (q.get("chips") or [])])
        for q in ((pending_ask or {}).get("queue") or [])
    )


def pending_value_notices(
    dropped: List[str], pending_conditions: Optional[List[Dict[str, Any]]], *,
    clarification_question: Optional[str], pending_ask: Optional[Dict[str, Any]],
    notices: List[str], clarification_suggestions: Optional[List[str]] = None,
) -> List[str]:
    """제외됐지만 질문·큐·기존 안내가 다루지 않는 조건의 안내 문구(값 미정 / 컴파일 불가로 나눔).

    이월 큐(queue)에 실린 질문은 "다음 턴에 물을 예정"이므로 다룬 것으로 친다 — 안 그러면 한 턴에
    한 질문 분할이 뒤 질문의 조건마다 미반영 안내를 만든다. 지금 질문의 칩도 우리가 낸 글이다
    (현금 하한 질문은 라벨을 칩에만 담는다).
    """
    out: List[str] = []
    unexplained_drops = [d for d in dropped if d not in " ".join(
        [clarification_question or "", _queued_ask_text(pending_ask)]
        + [str(c) for c in (clarification_suggestions or [])] + notices
    )]
    # dropped는 원인이 둘 섞여 있다 — ① 값 미정(pending_conditions에도 실린다) ②
    # 컴파일 불가(미지원 지표·역할 불가). 한 문구로 묶으면 ②에까지 "값 확인 전까지"가
    # 붙어 **값을 주면 해결될 것처럼** 읽힌다(2026-08-04 실측: 지원되지 않는 '베타'에
    # "값 확인 전까지 반영되지 않았어요"가 붙었다). 원인별로 나눠 정직하게 쓴다.
    # 값 대기 안내는 **사용자가 한 말**(source_text)로 인용한다 — 라벨은 내부 표기라 사용자
    # 문장에 없는 말('현금 하한'·'시장 국면 필터')이 "말씀하신 조건"처럼 나간다(2026-09-22
    # 사용자 보고). 인용이 없는 항목만 라벨로 알린다.
    pending_quotes = {
        (p or {}).get("label"): (p or {}).get("source_text")
        for p in reversed(pending_conditions or [])
    }
    value_pending_drops = [d for d in unexplained_drops if d in pending_quotes]
    uncompilable_drops = [d for d in unexplained_drops if d not in pending_quotes]
    if value_pending_drops:
        quoted = ", ".join(
            (pending_quotes.get(d) or "").strip() or d for d in value_pending_drops)
        out.append(f"'{quoted}' 조건은 값 확인 전까지 전략에 반영되지 않았어요.")
    if uncompilable_drops:
        # 왜 반영 못했는지(미지원 지표 등)는 결정론 게이트의 미지원 개념 안내가 담당한다 —
        # 여기서는 '어느 표현이 빠졌는지'만 알린다(조용한 누락 방지).
        out.append(
            f"'{', '.join(uncompilable_drops)}' 조건은 전략에 반영하지 못했어요."
        )
    return out


def _approximation_notices(strategy: Any, *, pending: bool = False) -> List[str]:
    """근사·대체 반영 조건의 사용자 안내 문구 목록.

    pending=True는 값 대기로 아직 전략에 들어가지 않은 근사 조건용이다 — 값을 정하는 턴(칩 결속)은
    근사 신고를 싣지 않으므로 되묻는 턴에 "반영할 예정"으로 알린다(VWAP 기간 되묻기, 2026-11-06).

    두 근거를 함께 쓴다: ① LLM이 자기 출력에 적은 approximated 신고(정성 표현까지 닿지만
    정직에 의존한다) ② 인용↔factor 대조로 잡은 지표 대체(_substituted_factor — 신고가
    없어도 잡히지만 인용이 지표를 이름으로 부를 때만 성립한다). 어느 쪽도 사용자 원문을
    읽지 않는다(계약 § 3-2 — 입력이 LLM 출력이고 표기만 보면 결정 가능하다).

    검증을 통과해 **전략에 남은** 조건만 본다: 미지원으로 걷힌 조건은 근사가 아니라
    미반영이고, 그쪽은 잔여 미지원 안내가 담당한다. 인용이 길면(자기 말 반 토막을
    되돌려받는 안내 방지, _QUOTED_FEATURE_MAX_LEN) 지표 이름만으로 알린다."""
    if strategy is None:
        return []
    from strategy_conversation.registry import indicator_registry

    notices: List[str] = []
    seen: set = set()
    # 랭킹 항목도 같은 신고 채널이다 — '시장보다 덜 떨어진 종목'은 시장지수 시계열이
    # 없어 기간 수익률 랭킹으로 근사되며, 그 사실을 알리지 않으면 조용한 대체가 된다.
    approximated_rankings = [
        (rank.metric, rank.source_text)
        for rank in getattr(strategy, "ranking", [])
        if getattr(rank, "approximated", False)
    ]
    items = [(cond.factor, cond.source_text, cond)
             for cond in list(strategy.entry_conditions) + list(strategy.exit_conditions)]
    items += [(metric, source_text, None) for metric, source_text in approximated_rankings]
    for factor, source_text, cond in items:
        # 계열(class.*) 껍데기는 어떤 지표로도 반영되지 않은 자리다 — 지표 선택 되묻기가 맡는다.
        # 근사 신고가 붙어 있어도 "가깝게 반영했어요"는 거짓이고, 라벨이 없어 내부 식별자
        # (class.fundamental)가 그대로 화면에 나간다(2026-09-21 실측 9B).
        if str(factor).startswith("class."):
            continue
        spec = indicator_registry.resolve(factor)
        if cond is not None and not (
            getattr(cond, "approximated", False)
            or _substituted_factor(cond, spec, indicator_registry)
        ):
            continue
        label = spec.display_name if spec is not None else factor
        quote = (source_text or "").strip()
        key = (quote, label)
        if not label or key in seen:
            continue
        seen.add(key)
        if pending:
            notices.append(ui_language.msg(
                "'{quote}'은(는) 정확히 표현할 수 없어 {label}(으)로 가깝게 반영할 예정이에요. "
                "전략 요약을 확인해 주세요.",
                "'{quote}' cannot be expressed exactly, so it will be approximated with "
                "{label}. Please check the strategy summary.",
                quote=quote if quote and len(quote) <= _QUOTED_FEATURE_MAX_LEN else label, label=label,
            ))
        elif quote and len(quote) <= _QUOTED_FEATURE_MAX_LEN:
            notices.append(ui_language.msg(
                "'{quote}'은(는) 정확히 표현할 수 없어 {label}(으)로 가깝게 반영했어요. "
                "전략 요약을 확인해 주세요.",
                "'{quote}' cannot be expressed exactly, so it was approximated with "
                "{label}. Please check the strategy summary.",
                quote=quote, label=label,
            ))
        else:
            notices.append(ui_language.msg(
                "말씀하신 조건 중 일부는 정확히 표현할 수 없어 {label}(으)로 가깝게 "
                "반영했어요. 전략 요약을 확인해 주세요.",
                "Some of the conditions you mentioned cannot be expressed exactly, so "
                "they were approximated with {label}. Please check the strategy summary.",
                label=label,
            ))
    return notices


def _covered_by_source_texts(feature: str, source_texts: Iterable[str]) -> bool:
    """미지원 보고 항목이 **이미 반영된 조건의 사용자 표현**을 통째로 담고 있는가.

    같은 표현을 조건으로도 내고 unsupported_features에도 넣는 이중 기입은 프롬프트 4-1이
    금지하지만 LLM은 종종 어긴다 — 그러면 요약 카드에 반영된 조건이 "지원하지 않아
    반영하지 못했어요"라는 거짓 안내를 함께 받는다. 판정은 표기 포함 대조뿐이다
    (LLM 출력 ↔ LLM 출력 — 원문을 읽지 않는다). 포함 방향은 값-대기 대조와 같다:
    보고 조각이 조건의 인용을 **감쌀 때만** 같은 표현으로 본다 — 반대 방향까지 보면
    "평소보다 3배"(조건에 담을 수 없는 배수)가 그 조건의 긴 인용에 삼켜진다.
    """
    from engine.nl_parser import _compact

    compact_feature = _compact(feature or "")
    if not compact_feature:
        return False
    for raw in source_texts:
        text = _compact(str(raw or ""))
        if len(text) >= 4 and text in compact_feature:
            return True
    return False


def _covered_by_risk_values(feature: str, parsed: Any) -> bool:
    """미지원 보고 항목이 **이미 반영된 리스크 슬롯의 라벨+값**을 담고 있는가.

    "20일선 이탈 또는 손절 -8% 도달 시 청산"을 LLM이 청산 조건과 unsupported_features로
    쪼개 내면(2026-09-14 실측 1/3), 손절은 risk_management에 반영됐는데 "'손절 -8% 도달 시
    청산' 조건은 지원하지 않아"가 함께 나간다. 판정은 LLM 보고 문자열 ↔ 컴파일된 리스크
    값의 표기 포함 대조뿐이다(원문을 읽지 않는다). 값이 없는 슬롯은 대조하지 않는다.
    """
    from engine.nl_parser import _compact

    compact_feature = _compact(feature or "")
    if not compact_feature or parsed is None:
        return False
    slots = (("손절", getattr(parsed, "stop_loss_pct", None)),
             ("익절", getattr(parsed, "take_profit_pct", None)),
             ("트레일링", getattr(parsed, "trailing_stop_pct", None)))
    for label, value in slots:
        if not value:
            continue
        magnitude = f"{abs(float(value)):g}"
        for token in (f"{label}-{magnitude}%", f"{label}{magnitude}%", f"{label}+{magnitude}%"):
            if _compact(token) in compact_feature:
                return True
    return False


def _covered_by_approximated_texts(feature: str, conditions: Iterable[Any]) -> bool:
    """미지원 보고 항목이 **근사 반영된 조건의 인용문 안에 들어 있는가**(반대 방향 대조).

    사고(2026-09-13, '큰 폭으로 하락한 뒤 반등 신호가 있을 때만 진입'): LLM이 문장 전체를
    RSI 조건(approximated=true)으로 반영하고 같은 문장의 조각 '큰 폭으로 하락한 뒤'를
    unsupported_features에 이중 기입 → "RSI로 가깝게 반영했어요"와 "지원하지 않아 반영하지
    못했어요"가 한 응답에. _covered_by_source_texts는 보고 조각이 인용을 감쌀 때만
    잡으므로 이 모양(조각 ⊂ 인용)은 새어 나갔다.

    반대 방향을 모든 조건에 열면 "평소보다 3배"(조건에 담을 수 없는 배수)처럼 긴 인용에
    포함된 진짜 미지원 보고까지 삼켜진다 — 그래서 **approximated 신고가 붙은 조건에
    한정**한다: 근사 안내가 이미 "그 문장은 가깝게 반영했다"고 알리는 이상, 같은 문장의
    일부를 미지원이라고 다시 말하는 것은 모순이다. 판정 입력은 LLM 출력끼리의 표기
    포함 대조뿐이다(원문을 읽지 않는다). 4자 미만 조각은 우연 일치가 잦아 제외한다.
    """
    from engine.nl_parser import _compact

    compact_feature = _compact(feature or "")
    if len(compact_feature) < 4:
        return False
    for cond in conditions:
        if not getattr(cond, "approximated", False):
            continue
        text = _compact(str(getattr(cond, "source_text", "") or ""))
        if text and compact_feature in text:
            return True
    return False


def _covered_by_pending_texts(feature: str, pending_conditions: Optional[List[dict]]) -> bool:
    """LLM 미지원 보고 항목이 값-대기 조건의 사용자 표현(source_text)을 담고 있는가.

    값-대기 채널의 중복 제외를 라벨로만 하면 부족하다 — LLM이 unsupported_features에
    같은 조건을 사용자 표현("매출 성장률이 양호하고")으로 이중 기입하면 라벨
    ("매출액증가율")과 표기가 달라 새고, 값 확인을 기다리는 조건이 "지원하지 않아 반영
    못했어요"라는 거짓 안내를 받는다(실측 2026-08-14). 판정은 표기 포함 대조뿐이다
    (LLM 출력 ↔ 자기 응답 채널 — 원문을 읽지 않는다). 4자 미만 조각은 우연 일치가
    잦아 제외한다.
    """
    return _covered_by_source_texts(
        feature, [str((p or {}).get("source_text") or "") for p in (pending_conditions or [])]
    )


def _drop_fragments_wrapping_others(features: List[str]) -> List[str]:
    """보고 조각이 **다른 보고 조각을 통째로 감싸면** 긴 쪽을 버린다(짧은 쪽이 개념 자체).

    LLM이 같은 미지원 개념을 "ATR 기반 리스크 패리티"와 "상위 20개 종목에 ATR 기반 리스크
    패리티"처럼 두 조각으로 보고하면 안내가 "'A, 상위 20개 종목에 A' 조건은"으로 같은 말을
    두 번 되돌려준다(2026-09-19 실측). 판정은 LLM 출력 ↔ LLM 출력의 표기 포함 대조뿐이다
    (원문을 읽지 않는다) — 감싸이는 쪽이 4자 미만이면 우연 일치라 보지 않는다.
    """
    from engine.nl_parser import _compact

    compact = [_compact(f or "") for f in features]
    return [
        f for i, f in enumerate(features)
        if not any(
            j != i and len(c) >= 4 and c in compact[i] and c != compact[i]
            for j, c in enumerate(compact)
        )
    ]


def _humanize_features(features: List[str]) -> List[str]:
    """내부 식별자(strategy_evaluation 등)·미지원 개념 ID(volatility 등)만 사람이 읽는
    라벨로 치환한다. 그 외(FCF·technical.beta 등)는 기존 표기를 그대로 둔다 — 매핑에 없는
    토큰까지 뭉뚱그린 표현으로 바꾸면 정보가 사라진다(레드팀 QA 20-5는 매핑된 이름만 대상).

    개념 ID 치환은 2026-09-10 이관분이다 — 종전에는 결정론 게이트가 같은 개념을 한국어로
    안내했기에 ID 보고를 버렸지만, 게이트가 꺼진 지금은 버리면 안내가 사라진다."""
    from engine.nl_parser import _UNSUPPORTED_CONCEPT_LABELS

    def _label(f: str) -> str:
        if f in _INTERNAL_FEATURE_LABELS:
            return _INTERNAL_FEATURE_LABELS[f]
        return _UNSUPPORTED_CONCEPT_LABELS.get(str(f).strip().lower(), f)

    return list(dict.fromkeys(_label(f) for f in dict.fromkeys(features)))


def _concept_expressed(feature: str, expressed: set) -> bool:
    """보고 항목이 가리키는 미지원-후보 개념을 전략이 이미 표현했는가.

    판정 입력은 LLM이 보고한 라벨 문자열이다(concepts_covered_by_pending과 같은 계약 —
    사용자 원문을 읽지 않는다). expressed는 컴파일된 전략에서 산출한 개념 이름 집합이다."""
    if not expressed:
        return False
    from engine.nl_parser import _UNSUPPORTED_CONCEPT_RE, _compact

    compact = _compact(str(feature or ""))
    if not compact:
        return False
    return any(name in expressed and rx.search(compact)
               for name, rx in _UNSUPPORTED_CONCEPT_RE)


# ── 수정 패치 환각 게이트(출처 대조) ──────────────────────────────────────────
# "다른 예는 없어?"라는 후속 질문에 인터프리터가 손절·리밸런싱·백테스트 날짜 패치를
# 지어내 전략을 임의 변형한 실측 사고(레드팀 QA 20-3) 방지. 판정은 해석이 아니라
# **대조**다(nl_interpretation_contract § 3-1) — 과거의 필드별 한국어 어휘 목록 스캔은
# 계약이 금지한 발화 어휘 스캔이라 폐기했다(2026-07-26). 남은 판정 근거 셋:
#   ① 출처 인용 대조 — LLM이 patch.source_text로 인용한 원문 조각이 실제 입력에
#      존재하는지 표기 정규화(_compact) 후 문자열 포함으로 확인한다. 어휘도 의미도
#      판단하지 않는다 — LLM의 출처 주장(인용)이 실재하는지만 본다. 단, 인용문에 숫자가
#      있는데 패치 값과 자릿수가 어긋나면 인용은 근거가 아니라 오류의 증거이므로
#      통과시키지 않는다(_quote_contradicts_value — 인용 ↔ 값, 둘 다 LLM 출력이다).
#   ② 수치 대조 — 패치 값의 숫자가 입력의 숫자 표기(단위 환산 포함)와 일치하면
#      근거 있음(recall_validator와 같은 § 3-1 대조).
#   ③ 지정 종목 — 해석 가능성(§ 3-2 지식 조회): 마스터에 없는 이름은 환각.


def _patch_value_numbers(value: Any) -> set:
    """패치가 **실제로 넣는** 숫자. 인용문(source_text)의 숫자는 세지 않는다.

    인용문은 사용자 원문 조각이라 언제나 입력의 숫자를 포함한다 — 값에 남겨 두면 값이
    틀려도 인용이 대신 대조를 통과시킨다(recall_validator._reflected_numbers가 같은
    이유로 인용을 제외한다. 실측 2026-08-02: `{value: 30000000, source_text: "3억원"}`의
    인용에서 3이 잡혀 3천만원이 '입력과 일치'로 통과했다).
    """
    from strategy_conversation.validation.recall_validator import _collect_numbers

    acc: set = set()
    _collect_numbers(_without_quotes(value), acc)
    return acc


def _without_quotes(value: Any) -> Any:
    """값 트리에서 인용문(`source_text`)만 걷어낸다(수치 대조용 — 원본 불변)."""
    if isinstance(value, dict):
        return {k: _without_quotes(v) for k, v in value.items() if k != "source_text"}
    if isinstance(value, (list, tuple)):
        return [_without_quotes(item) for item in value]
    return value


def _is_power_of_ten_apart(a: float, b: float) -> bool:
    """두 수가 10의 거듭제곱 배수만큼(≠1배) 어긋나는가 — 자릿수 오류의 표식."""
    if a == 0 or b == 0:
        return False
    ratio = abs(a) / abs(b)
    if ratio < 1:
        ratio = 1 / ratio
    exponent = round(math.log10(ratio))
    return exponent >= 1 and abs(ratio - 10 ** exponent) < ratio * 1e-9


def _quote_contradicts_value(quote: Optional[str], value: Any) -> bool:
    """LLM이 단 인용문의 숫자와 패치 값이 **자릿수만큼** 어긋나는가.

    입력을 해석하지 않는다 — **LLM 자신의 출력 두 조각(인용문 ↔ 값)을 대조**할 뿐이다.
    숫자가 없는 인용("데드크로스 나오면 팔아")은 대조 대상이 아니므로 False(모순 아님).
    값에 숫자가 여럿이면(조건 객체의 기본 파라미터 등) 하나라도 맞으면 모순이 아니다 —
    "RSI 30 이하"의 `{value: 30, parameters: {period: 14}}`에서 14는 인용에 없는 게 정상이다.
    (값 안의 `source_text`는 _patch_value_numbers가 이미 제외한다 — 그대로 두면 인용이
    자기 자신과 대조돼 이 검사가 영구히 침묵한다.)

    **10의 거듭제곱 배수로 좁히는 이유**: 단위 환산에는 하나로 정해지지 않은 관례가
    있다. "최근 3개월"을 9B가 `lookback_days=90`(달력일)으로, 우리 환산표는 63(거래일)로
    잡는 식이다 — 둘 다 옳고 어느 쪽인지는 의미 판단이라 여기서 하지 않는다. 반면 10배·
    100배 어긋남은 관례 차이로 설명되지 않는 표기 오류다(실측 두 건 모두 정확히 10배:
    "1000억원"→1e10, "3억원"→3e7).
    """
    from strategy_conversation.validation.recall_validator import _candidates, _input_anchors

    quote_numbers: set = set()
    for _label, anchor, unit in _input_anchors(quote or ""):
        quote_numbers |= _candidates(anchor, unit)
    if not quote_numbers:
        return False
    patch_numbers = _patch_value_numbers(value)
    if not patch_numbers:
        return False
    if any(abs(abs(p) - abs(c)) < 1e-6 for p in patch_numbers for c in quote_numbers):
        return False  # 그대로 맞는 숫자가 있으면 모순이 아니다
    return any(
        _is_power_of_ten_apart(p, c) for p in patch_numbers for c in quote_numbers
    )


def _input_number_candidates(user_input: str) -> set:
    """입력의 숫자 앵커와 그 단위 환산 후보 집합(§ 3-1 — 표기 변환일 뿐 의미 판단 아님)."""
    from strategy_conversation.validation.recall_validator import _candidates, _input_anchors

    out: set = set()
    for _label, value, unit in _input_anchors(user_input):
        out |= _candidates(value, unit)
    return out


def _patch_provenance_supported(patch, compact_input: str, input_numbers: set) -> bool:
    tokens = [t for t in patch.path.split("/") if t]
    # 지정 종목은 열린 집합이라 인용·수치로 판정하지 않는다 — **해석 가능성**으로 거른다
    # (§ 3-2 지식 조회): 마스터에 없는 이름을 LLM이 지어냈으면 거부, 실재 종목이면 통과.
    if "symbols" in tokens:
        values = patch.value if isinstance(patch.value, list) else [patch.value]
        values = [v for v in values if isinstance(v, str) and v.strip()]
        if not values:
            return True  # 지정 해제(빈 배열)는 값 검증 대상이 아니다
        from strategy_conversation.registry.universe_resolver import resolve_symbols

        codes, unresolved = resolve_symbols(values)
        return bool(codes) and not unresolved
    from engine.nl_parser import _compact

    # ① 출처 인용 대조: 인용문이 입력에 실재하면 근거 있음.
    #    인용은 **두 자리** 중 하나에 온다 — 패치 자신(PatchOp.source_text)과, 조건을 통째로
    #    넣는 패치의 값 안(StrategyCondition.source_text). 둘 다 스키마가 인정하는 자리라
    #    모델이 어디에 쓸지는 정해져 있지 않다. 패치 쪽만 보면 조건 객체 안에 인용한
    #    패치가 근거 없음으로 거부된다 — '데드크로스 나오면 팔아'가 인용을 정확히 달고도
    #    통째로 버려지던 2026-07-31 QA 실측이 이것이다(수치가 없어 ②도 못 구제한다).
    quotes = [patch.source_text]
    if isinstance(patch.value, dict):
        quotes.append(patch.value.get("source_text"))
    for raw_quote in quotes:
        quote = _compact(raw_quote) if raw_quote else ""
        if not quote or quote not in compact_input:
            continue
        # 인용이 **수치 대조를 대신 통과시키지는 않는다**(2026-08-02). 인용문에 숫자가
        # 있는데 패치 값의 숫자와 자릿수가 어긋나면, 그 인용은 값의 근거가 아니라 값이
        # 틀렸다는 증거다 — 실측: "1000억원"(1e11)에 9B가 `value=10000000000`(1e10, 10배
        # 오차) + `source_text="1000억원"`을 냈고, 인용이 실재해 여기서 통과해 100억이
        # 조용히 확정됐다(재요청 1회 후에도 같은 값). recall_validator._reflected_numbers가
        # 인용문을 대조에서 제외하는 것과 같은 이유이며(같은 유형의 "3억원"→3천만원 사고),
        # 그 교훈이 이 게이트에는 적용돼 있지 않았다.
        if _quote_contradicts_value(raw_quote, patch.value):
            continue
        # 숫자 스칼라 패치는 숫자의 출처가 있어야 한다(2026-08-10 실측: 익절 질문에
        # "리스크 관리"라는 값 없는 발화가 오자 9B가 초안의 손절 8을 복사해
        # take_profit=8.0을 냈고, 발화 전체를 인용으로 달아 여기서 통과했다 — 숫자
        # 없는 인용은 숫자 값의 근거가 될 수 없다). 인용에 숫자가 없으면 ② 수치
        # 대조(입력 숫자, 단위 환산 포함)로 넘긴다. 조건 객체(dict) 값의 내장 기본
        # 파라미터(5/20일선 등)는 대상이 아니다 — 그 경우는 인용 실재만으로 충분하다
        # ('데드크로스 나오면 팔아' 2026-07-31 구제 유지).
        if (isinstance(patch.value, (int, float)) and not isinstance(patch.value, bool)
                and not re.search(r"\d", quote)):
            continue
        return True
    # ② 수치 대조: 패치 값의 숫자가 입력 숫자(단위 환산 포함)에 나타나면 근거 있음.
    #    크기만 대조한다(부호 무시 — recall_validator와 동일, 어느 필드의 값인지는 판단하지 않음).
    patch_numbers = _patch_value_numbers(patch.value)
    if patch_numbers and any(
        any(abs(abs(p) - abs(c)) < 1e-6 for c in input_numbers) for p in patch_numbers
    ):
        return True
    # 인용도 수치도 근거가 없으면 환각으로 거부한다. LLM이 인용을 아예 생략한
    # 무수치 패치도 거부 대상이다 — 프롬프트가 인용을 계약으로 요구한다(규칙 10).
    return False


def _unresolvable_symbol_names(rejected_patches: List[Any], compact_input: str) -> List[str]:
    """거부된 종목 패치 값 중 **발화에 그대로 등장하는데 registry가 못 푼** 이름 목록.

    환각(모델이 지어낸 이름)과 registry 공백(구 사명·미등록·오타)을 가르는 판정이다.
    값이 사용자 발화에 실재하면 지어낸 이름일 수 없다 — 인용 대조(§ 3-1)이지 의미
    해석이 아니다. 이름을 임의로 다른 종목으로 바꾸지 않고, 못 찾았다는 사실만 알린다.
    """
    from engine.nl_parser import _compact
    from strategy_conversation.registry.universe_resolver import resolve_symbols

    names: List[str] = []
    for patch in rejected_patches:
        if "symbols" not in [t for t in patch.path.split("/") if t]:
            continue
        values = [
            v for v in (patch.value if isinstance(patch.value, list) else [patch.value])
            if isinstance(v, str) and v.strip()
        ]
        if not values:
            continue
        _codes, unresolved = resolve_symbols(values)
        for name in unresolved:
            compact_name = _compact(name)
            if compact_name and compact_name in compact_input and name not in names:
                names.append(name)
    return names


def _renamed_symbol_notices(symbol_terms: Iterable[Any], target_symbols: List[str]) -> List[str]:
    """구 사명으로 담긴 종목의 **이름이 바뀌었다는 사실**을 알리는 안내 문구.

    사용자가 부른 이름과 화면에 뜨는 이름이 다르면, 이유를 말해 주지 않는 한 엉뚱한
    종목이 담긴 것처럼 보인다(사용자 요청, 2026-08-29). 정본 표기로 조용히 바꿔치기하지
    않고 바뀐 사실을 드러낸다. 입력은 LLM이 종목명으로 낸 짧은 문자열이며, 구 사명 판정과
    현재 등록명 조회는 registry 소관이다(계약 § 3-2).

    테마·업종 전개로 따라 들어온 종목은 대상이 아니다 — 사용자가 그 이름을 부르지 않았다.
    """
    from stock_analysis.symbol_resolver import former_name_symbol, resolve_by_symbol

    notices: List[str] = []
    seen: set[str] = set()
    for term in symbol_terms or []:
        if not isinstance(term, str) or not term.strip():
            continue
        code = former_name_symbol(term.strip())
        if code is None or code not in target_symbols or code in seen:
            continue
        current = observed_call("stock_analysis.symbol_resolver.resolve_by_symbol", resolve_by_symbol, code)
        if current is None or current.name == term.strip():
            continue
        seen.add(code)
        notices.append(
            f"'{term.strip()}'의 현재 이름은 '{current.name}({code})'이에요 — "
            "이름이 바뀐 종목이라 바뀐 이름으로 담았어요."
        )
    return notices


_CONDITION_LIST_FIELDS = ("entry_conditions", "exit_conditions")


def _patch_group_key(path: str) -> Optional[str]:
    """같은 조건 객체를 겨냥한 형제 패치를 묶는 그룹 키(`/entry_conditions/0`).

    조건 객체의 **필드**를 가리키는 경로일 때만 키를 낸다 — 조건 자체를 통째로
    교체·삭제하는 경로(`/entry_conditions/0`)나 다른 슬롯(`/portfolio/...`)은 None이라
    개별 판정된다(그룹을 슬롯 단위로 넓히면 무관한 필드까지 근거를 나눠 갖는다).
    """
    tokens = [t for t in path.split("/") if t]
    if len(tokens) >= 3 and tokens[0] in _CONDITION_LIST_FIELDS and tokens[1].isdigit():
        return f"/{tokens[0]}/{tokens[1]}"
    return None


def _explicit_breakout_lookback(text: Optional[str]) -> Optional[int]:
    """고점 돌파/저가 이탈 조건의 source_text(LLM이 인용한 조각)에서 기준 기간(거래일)을
    추출한다. 없으면 None.

    입력은 LLM 출력(source_text)이지 사용자 원문이 아니다 — 범위가 LLM이 이미 '이 조건의
    출처'라고 판정한 짧은 인용으로 한정되므로 § 3-2 지식 조회에 해당한다(2026-07-26 원문
    폴백 제거). '52주'는 거래일로 환산(52주=252, N주=N×5), 'N일'은 그대로, 단위 없는 '52'만
    1년(252). 기간 언급이 아예 없으면(예: 그냥 '신고가 돌파') None — 조용한 기본값 확정
    금지 원칙에 따라 되묻기에 맡긴다.
    """
    if not text:
        return None
    from engine.nl_parser import _compact

    match = re.search(r"(\d+)\s*(주|일)?\s*(?:신고가|최고가|고가|고점|저점|저가)", _compact(text))
    if match is None:
        # 영어 인용(2026-08-26, /us 영어 레인): "20-day high"·"52-week high".
        match = re.search(r"(\d+)[- ]?(week|day)s?\s+(?:high|low)", text, re.IGNORECASE)
        if match is None:
            return None
        value = int(match.group(1))
        if match.group(2).lower() == "week":
            return value * 5 if value < 52 else 252
        return value
    value = int(match.group(1))
    unit = match.group(2)
    if unit == "주":
        return value * 5 if value < 52 else 252
    if unit == "일":
        return value
    return 252 if value == 52 else value


# 영어 인용도 읽는다(2026-08-26 /us 자유입력 실측: "the 5-day line crosses above the
# 20-day line" 인용에서 기간 복원 불발 → 1/5 오배치 통과). compact 인용은 공백이 없다
# ("5-dayline"). 'day' 뒤 이동평균 어휘를 요구해 "20-day high"(신고가) 기간은 집지 않는다.
_MA_PERIOD_IN_QUOTE_RE = re.compile(
    r"(\d+)(?:일(?:선|이평선?|이동평균선?|ema|지수이동평균)"
    r"|-?day(?:line|sma|ema|movingaverage|ma(?![a-z])))")


def _quotes_ema(text: Optional[str]) -> bool:
    """조건의 인용이 EMA(지수이동평균)를 지목하는지. 인용은 LLM 출력이다(§ 3-2)."""
    if not text:
        return False
    from engine.nl_parser import _compact

    return any(cue in _compact(text) for cue in ("ema", "지수이동평균"))


def _explicit_ma_periods(text: Optional[str]) -> List[int]:
    """이동평균 조건의 source_text(LLM 인용)에서 명시된 기간을 오름차순으로 뽑는다.

    입력은 사용자 원문이 아니라 LLM이 '이 조건의 출처'라고 인용한 짧은 조각이다
    (`_explicit_breakout_lookback`과 같은 § 3-2 지식 조회). 단위 어휘('일선'·'일 EMA')에
    바로 붙은 숫자만 읽으므로 옆 절의 수치를 집지 않는다.
    """
    if not text:
        return []
    from engine.nl_parser import _compact

    return sorted({int(x) for x in _MA_PERIOD_IN_QUOTE_RE.findall(_compact(text))})


# 인용 선두의 손절/익절 선언 — "Set the stop-loss (example value) to -9%"·"손절 -9%".
# 선두 정박(match)이라 조건 서술 뒤에 리스크가 덧붙은 인용은 잡지 않는다(오폭 방지).
_SL_QUOTE_RE = re.compile(
    r"^\s*(?:set\s+)?(?:the\s+)?(?:stop[- ]?loss|손절)[^%]{0,40}?(\d+(?:\.\d+)?)\s*%",
    re.IGNORECASE)
_TP_QUOTE_RE = re.compile(
    r"^\s*(?:set\s+)?(?:the\s+)?(?:take[- ]?profit|익절)[^%]{0,40}?(\d+(?:\.\d+)?)\s*%",
    re.IGNORECASE)

_AMOUNT_TOKEN_RE = re.compile(
    r"(?P<jo>\d+(?:\.\d+)?)\s*조(?:\s*(?P<joeok>\d+(?:\.\d+)?)\s*억)?"
    r"|(?P<eok>\d+(?:\.\d+)?)\s*억"
    r"|(?P<cheonman>\d+(?:\.\d+)?)\s*천만"
    r"|(?P<baekman>\d+(?:\.\d+)?)\s*백만"
    r"|(?P<man>\d+(?:\.\d+)?)\s*만"
    r"|\$?\s*(?P<en>\d+(?:\.\d+)?)\s*(?P<mag>trillion|billion|million)\b",
    re.IGNORECASE,
)


def _explicit_amount_eok(text: Optional[str]) -> Optional[float]:
    """금액 조건의 source_text(LLM 인용)에서 금액 표기 하나를 억 단위로 환산한다.

    입력은 사용자 원문이 아니라 LLM이 '이 조건의 출처'라고 인용한 짧은 조각이다
    (`_explicit_breakout_lookback`과 같은 § 3-2). 산술은 자릿수 환산뿐이다:
    조=1만억, 천만=0.1억, 만=0.0001억, million=0.01억, billion=10억, trillion=1만억
    (통화 불문 — 엔진이 억 단위 × 데이터 통화로 비교한다). 표기가 없거나 둘 이상이면
    None — 어느 표기가 이 조건의 임계값인지는 표기만으로 결정할 수 없다.
    """
    if not text:
        return None
    found: List[float] = []
    for m in _AMOUNT_TOKEN_RE.finditer(text.replace(",", "")):
        if m.group("jo") is not None:
            found.append(float(m.group("jo")) * 10000.0
                         + (float(m.group("joeok")) if m.group("joeok") else 0.0))
        elif m.group("eok") is not None:
            found.append(float(m.group("eok")))
        elif m.group("cheonman") is not None:
            found.append(float(m.group("cheonman")) * 0.1)
        elif m.group("baekman") is not None:
            found.append(float(m.group("baekman")) * 0.01)
        elif m.group("man") is not None:
            found.append(float(m.group("man")) * 0.0001)
        else:
            mult = {"trillion": 10000.0, "billion": 10.0,
                    "million": 0.01}[m.group("mag").lower()]
            found.append(float(m.group("en")) * mult)
    if len(found) != 1:
        return None
    return found[0]


# 시총 규모 라벨 → 시가총액 조건 방향(정본 매핑). 값은 항상 null — 시스템이 임계값을 되묻는다.
# '대형주'는 없다(프롬프트 규칙 6: KOSPI200 지수 매핑을 LLM이 낸다).
_SIZE_CLASS_BOUNDS: Dict[str, tuple] = {
    "소형주": ("<=",),
    "중소형주": ("<=",),
    "중형주": (">=", "<="),
}


def _normalize_size_class_labels(intent: StrategyIntent) -> None:
    """LLM이 섹터·미지원 채널에 낸 시총 규모 라벨('중형주')을 시가총액 조건으로 옮긴다.

    입력은 사용자 원문이 아니라 LLM이 뽑은 짧은 라벨(universe.sectors·unsupported_features)
    이다 — 섹터 registry와 같은 § 3-2 지식 조회다. 프롬프트 규칙 2-1이 1차 방어이지만
    120B 레인이 "KOSPI 중형주 유니버스"의 '중형주'를 unsupported_features(5.8)·sectors(5.7)에
    내는 드리프트를 실측했다(2026-09-14: 예시 '현금흐름 개선 기업 집중형'이 "'중형주' 조건은
    지원하지 않아" 안내로 나감). 이미 같은 방향의 시가총액 조건이 있으면(범위를 말한
    "3000억 이상 2조 이하 중형주") 라벨만 걷어낸다 — 조건은 그대로.
    """
    strategy = intent.strategy
    if strategy is None:
        return
    from engine.nl_parser import _compact

    def _bounds_of(label: Any) -> Optional[tuple]:
        return _SIZE_CLASS_BOUNDS.get(_compact(str(label or "")))

    labels: List[str] = []
    kept_sectors: List[str] = []
    for sector in strategy.universe.sectors:
        (labels if _bounds_of(sector) else kept_sectors).append(sector)
    kept_features: List[str] = []
    for feature in intent.unsupported_features:
        (labels if _bounds_of(feature) else kept_features).append(feature)
    if not labels:
        return
    strategy.universe.sectors = kept_sectors
    intent.unsupported_features = kept_features
    existing = {
        (cond.operator or "")[:1]
        for cond in strategy.entry_conditions
        if (resolve(cond.factor) or type("_", (), {"id": None})).id == "fundamental.market_cap"
    }
    for label in labels:
        for operator in _bounds_of(label) or ():
            if operator[:1] in existing:
                continue
            existing.add(operator[:1])
            strategy.entry_conditions.append(StrategyCondition(
                factor="fundamental.market_cap", operator=operator, value=None,
                unit="억원", value_source="MISSING", source_text=str(label),
            ))
    _log_llm("✓ 규모 라벨 정규화", f"{labels} → 시가총액 조건({sorted(existing)})")


def _dedupe_relative_return_against_ranking(intent: StrategyIntent, user_input: str = "") -> List[str]:
    """'시장 대비 수익률 상위'가 랭킹과 조건(technical.relative_return)에 **이중으로** 실리면
    조건 쪽을 걷어내고 어디로 반영됐는지 알린다.

    120B 레인은 프롬프트 규칙·지표 notes로도 이 이중 생성을 멈추지 않았다(2026-09-14 실측
    6/6: 값 0이면 사용자가 말하지 않은 '시장보다 강한' 필터가 생기고, 값 null이면 "시장 대비
    초과수익률 기준값을 얼마로 할까요?"라는 엉뚱한 되묻기가 나갔다). 판정은 LLM 출력의
    구조 대조뿐이다 — 같은 산정 기간의 수익률 랭킹이 있고 조건 값이 0 또는 null일 때만
    중복으로 본다(값이 다르면 별도 조건).

    **매도 슬롯도 본다(2026-09-15)** — prod 레인 실측 4/4: "시장 대비 수익률 상위 5종목을
    매월 교체"가 랭킹으로 정상 반영되고도 `relative_return > 0` **청산** 조건을 함께 냈다.
    그대로 두면 "시장을 이기면 판다"는, 사용자가 말한 적 없고 뜻도 뒤집힌 매도 규칙이 된다.
    단 매도 슬롯에서는 **방향이 뒤집힌 것만** 중복으로 본다 — '시장보다 못하면 매도'(`<`)는
    사용자가 실제로 말할 수 있는 청산 조건이라 살린다(검증기의 교차 방향×역할 모순과 같은 계약).
    """
    strategy = intent.strategy
    if strategy is None or not strategy.ranking:
        return []
    _RANK_IDS = ("ranking.return", "ranking.relative_return", "technical.relative_return")
    matched = [(rank, spec) for rank, spec in
               ((rank, resolve(rank.metric)) for rank in strategy.ranking)
               if spec is not None and spec.id in _RANK_IDS]
    if not matched:
        return []
    lookbacks = {rank.lookback_days for rank, _spec in matched}
    # 안내 문구는 랭킹 정본별로 고정한다 — display_name을 그대로 꽂으면 영어 응답에 한국어
    # 라벨이 새고, '기간 수익률 랭킹'에 문구를 박아 두면 시장 대비 랭킹으로 반영하고도
    # 다른 지표로 반영했다고 알리게 된다(v16.10에서 랭킹 정본이 둘이 됐다).
    # 랭킹 칸의 'relative_return'(접두어 없음)은 resolve가 조건 지표(technical.*)로 돌려준다 —
    # 정본 랭킹 ID로 옮겨야 시장 대비 랭킹을 '기간 수익률 랭킹'으로 안내하지 않는다
    # (2026-10-07 예시 34 실측). 검증기 랭킹 정규화와 같은 표를 쓴다.
    from strategy_conversation.validation.capability_validator import _ranking_id

    _rank_id = _ranking_id(matched[0][0].metric)
    from engine.nl_parser import _compact

    notices: List[str] = []

    def _reflected_notice(quote: str) -> str:
        if _rank_id == "ranking.relative_return":
            return ui_language.msg(
                "'{quote}'은(는) 시장 대비 초과수익률 랭킹으로 반영했어요.",
                "'{quote}' was reflected as the excess-return-vs-market ranking.", quote=quote)
        return ui_language.msg(
            "'{quote}'은(는) 기간 수익률 랭킹으로 반영했어요.",
            "'{quote}' was reflected as the period-return ranking.", quote=quote)

    def _prune(conditions: List[Any], role: str) -> List[Any]:
        kept: List[Any] = []
        for cond in conditions:
            spec = resolve(cond.factor)
            period = (cond.parameters or {}).get("period")
            duplicate = (
                spec is not None and spec.id == "technical.relative_return"
                and cond.value in (None, 0, 0.0)
                and (period is None or period in lookbacks or None in lookbacks)
            )
            if duplicate and role == "청산":
                # 매도 칸의 '시장보다 강하면'(>, >=)·연산자 없음만 드리프트로 본다.
                duplicate = cond.operator in (">", ">=", None)
            if not duplicate:
                kept.append(cond)
                continue
            quote = (cond.source_text or "").strip()
            # 인용이 입력에 그대로 있을 때만 안내한다 — LLM이 원문에 없는 말을 덧붙인 인용
            # ('30% 이상 오른 (시장 대비)', 2026-10-26)을 사용자 말처럼 되돌려 주지 않는다.
            if (quote and len(quote) <= _QUOTED_FEATURE_MAX_LEN
                    and _compact(quote) in _compact(user_input or "")):
                notices.append(_reflected_notice(quote))
            _log_llm("✓ 상대강도 중복 제거",
                     f"{role} relative_return 조건 → 랭킹으로 일원화(인용={quote!r} 연산자={cond.operator!r})")
        return kept

    strategy.entry_conditions = _prune(strategy.entry_conditions, "진입")
    strategy.exit_conditions = _prune(strategy.exit_conditions, "청산")
    return notices


_UNSUPPORTED_QUOTE_OVERLAP_CHARS = 6


def _quotes_own_unsupported_report(cond: Any, quote: str, features: List[str]) -> bool:
    """값 없는 조건의 인용이 LLM 스스로 미지원이라 신고한 표현과 겹치는가(덧붙은 조건 판정의 **후보** 선별).

    다른 지표로 갈아 끼운 자리일 수 있다(2026-11-09 실측: '이자보상배율이 3배'→부채비율 값 되묻기,
    '영업이익 컨센서스'→영업이익 값 되묻기, '첫 30분 고가'→30일 돌파). 둘 다 LLM 출력이다.
    값이 필요한 비교 조건은 겹침만 보고, 값이 없어도 되는 신호는 인용의 앞머리(주어)가 겹칠 때만
    뺀다 — '5일선 돌파하고 외국인 순매수'처럼 뒤쪽만 미지원인 복합 인용의 조건은 남긴다."""
    if cond.value is not None or not quote:
        return False
    # 근사 신고는 근사 안내 채널이 알린다. 시작일 매수는 근사여도 말한 조건을 담지 못하는 빈 자리다.
    if cond.approximated and cond.factor != "technical.buy_at_start":
        return False
    from strategy_conversation.registry import indicator_registry

    spec = indicator_registry.resolve(cond.factor)
    needs_value = cond.operator in ("<", "<=", ">", ">=")
    head = quote[:_UNSUPPORTED_QUOTE_OVERLAP_CHARS]
    for feature in features:
        # 같은 구절의 이중 기입이거나 지표 이름 자체를 신고한 것이면 조건이 맞다 — 안내만 걷힌다.
        if not feature or quote in feature:
            continue
        named = indicator_registry.resolve(feature)
        if named is not None and spec is not None and named.id == spec.id:
            continue
        if quote.startswith(feature) or (len(head) == _UNSUPPORTED_QUOTE_OVERLAP_CHARS and head in feature):
            return True
        if needs_value:
            overlap = difflib.SequenceMatcher(None, quote, feature, autojunk=False).find_longest_match(
                0, len(quote), 0, len(feature))
            if overlap.size >= _UNSUPPORTED_QUOTE_OVERLAP_CHARS:
                return True
    return False


def _resolve_filler_conditions(
    intent: StrategyIntent, user_input: str, chat: Any, only: Optional[List[Any]] = None,
) -> None:
    """적립 문구·대피 자산·미지원 표현 자리에 덧붙은 조건을 LLM 두 번 일치 판정으로만 뺀다.

    LLM 출력 칸끼리의 표기는 물어볼 후보만 고른다. 판정 실패·불일치·unclear는 조건을 남긴다 —
    덧붙은 말을 하나 더 남기는 쪽이 사용자가 말한 조건을 지우는 쪽보다 낫다(2026-11-09 사용자 결정).
    """
    strategy = intent.strategy
    if strategy is None or not callable(chat):
        return
    from engine.nl_parser import _compact

    unsupported = [str(f) for f in intent.unsupported_features if f]
    compact_unsupported = [_compact(f) for f in unsupported]
    backtest = strategy.backtest
    has_plan = backtest.contribution_amount is not None or backtest.contribution_period is not None
    cash_name = _compact(strategy.portfolio.cash_asset or "")
    candidates = []
    for role in ("entry_conditions", "exit_conditions"):
        for cond in getattr(strategy, role):
            quote = _compact(cond.source_text or "")
            if not quote or (only is not None and not any(cond is added for added in only)):
                continue
            beside_plan = has_plan and cond.buy_amount is None and (
                cond.approximated or (cond.operator in ("<", "<=", ">", ">=") and cond.value is None))
            # 대피 구절은 '그렇지 않으면'처럼 자산 이름 없이도 인용된다(2026-11-09 실측) — 대피가 있으면 매수 칸을 다 묻는다.
            if (role == "entry_conditions" and (beside_plan or cash_name)) \
                    or _quotes_own_unsupported_report(cond, quote, compact_unsupported):
                candidates.append((cond, role))
    if not candidates:
        return
    for cond in quote_check.check_filler_quotes(user_input, candidates, unsupported, chat):
        role = next(r for c, r in candidates if c is cond)
        setattr(strategy, role, [c for c in getattr(strategy, role) if c is not cond])
        _log_llm("✂ 덧붙은 조건 제거", f"'{cond.source_text}' ({cond.factor})")


def _fill_deterministic_condition_params(
    intent: StrategyIntent, quote_verdicts: Optional[Any] = None, *, semantic_authority: bool = False,
) -> List[str]:
    """Normalize numeric output; KR semantic changes require structured LLM verdicts.

    The lexical compatibility branches are retained only for the excluded US
    lane. Quoted raw fragments are not a semantic authority in the KR lane.
    """
    from engine.nl_parser import _compact

    notices: List[str] = []
    strategy = intent.strategy
    if strategy is None:
        return notices
    # The interpreter can both report a phrase as unsupported and attach an
    # approximation for that same phrase (example 12: five consecutive rises
    # became a five-day MA state).  Those outputs conflict; retain the explicit
    # unsupported report and discard only the approximation.
    unsupported_quotes = [_compact(str(f)) for f in intent.unsupported_features if f]
    # '장중 VWAP'을 일봉 VWAP 조건으로 옮기고도 같은 표현을 미지원으로 신고한 출력(2026-11-09 실측 2/2) —
    # 일봉 누적으로 근사 반영하고 알리기로 한 개념이다(11-06 사용자 결정). LLM 출력끼리의 표기 대조.
    for role in ("entry_conditions", "exit_conditions"):
        for cond in getattr(strategy, role):
            if (cond.factor == quote_check.VWAP_FACTOR
                    and any(len(feature) >= 4 and feature in _compact(cond.source_text or "")
                            for feature in unsupported_quotes)):
                cond.approximated = True
    for role in ("entry_conditions", "exit_conditions"):
        setattr(strategy, role, [
            cond for cond in getattr(strategy, role)
            if not (cond.approximated
                    and cond.factor in ("technical.ma_crossover", "technical.ema")
                    and (quote := _compact(cond.source_text or ""))
                    and any(quote in feature or feature in quote
                            for feature in unsupported_quotes))
        ])
    if not semantic_authority:
        _SELL_DECLARED_CONCEPTS = {"concept.dead_cross", "concept.macd_dead_cross"}
        # 잎 팩터의 매도 방향 선언 — registry notes "crosses_below=데드크로스"(ma_crossover)이고
        # 엔진(signals.py)은 두 지표의 교차 방향을 signal_type으로만 정한다.
        _SELL_DECLARED_LEAVES = {"technical.ma_crossover", "technical.ema"}
        # 해석 레인은 KR/US 공유라 인용이 영어로 올 수 있다 — 영어 매수 표기도 같은 자리.
        _BUY_CUES = ("매수", "진입", "편입", "사고", "사줘", "사면", "삽",
                     "buy", "enter", "entry", "purchase")

        def _sell_declared(c) -> bool:
            return (c.factor in _SELL_DECLARED_CONCEPTS
                    or (c.factor in _SELL_DECLARED_LEAVES and c.operator == "crosses_below"))

        # 적립식(납입 계획이 있는 턴)엔 매도가 없다 — "200일선 아래에 있으면"을 crosses_below로 낸 출력을
        # 매도 선언으로 보고 청산 칸에 옮기면 그 순간 '매수·매도 조건이 있는 적립식'이 되어 계획이 통째로
        # 빠진다(2026-09-22 실측). 적립식 판정이 이 보정보다 먼저 돌아 계획 칸이 채워져 있다.
        _bt = strategy.backtest
        _contribution_turn = _bt.contribution_amount is not None or _bt.contribution_period is not None
        if not strategy.exit_conditions and not _contribution_turn:
            relocated = []
            for cond in list(strategy.entry_conditions):
                quote = (cond.source_text or "").lower()
                if (_sell_declared(cond)
                        and not any(cue in quote for cue in _BUY_CUES)):
                    strategy.entry_conditions.remove(cond)
                    relocated.append(cond)
            if relocated:
                strategy.exit_conditions = list(strategy.exit_conditions) + relocated
        # 'EMA 골든크로스/데드크로스'는 EMA 두 선의 교차인데, 개념 전개는 단순이동평균으로
        # 간다(concept.golden_cross → technical.ma_crossover, 엔진에서 close_N_sma). 인용이
        # EMA를 지목하면 EMA 잎으로 착지시키고, 개념 선언의 정본 기간(5/20)은 **빈 자리에만**
        # 옮겨 숫자를 바꾸지 않는다 — 잎의 registry 기본값(20/60)으로 떨어지면 사용자가 말한
        # 적 없는 기간이 된다(2026-08-18 예시 29·51·64·73·77).
        from strategy_conversation.registry.concept_ontology import concept_spec

        for cond in list(strategy.entry_conditions) + list(strategy.exit_conditions):
            concept = concept_spec(cond.factor)
            expansion = concept.expansion if concept is not None else None
            if not expansion or expansion.get("factor") != "technical.ma_crossover":
                continue
            if not _quotes_ema(cond.source_text):
                continue
            cond.factor = "technical.ema"
            cond.operator = expansion.get("operator") or cond.operator
            for pname, pvalue in (expansion.get("default_parameters") or {}).items():
                if cond.parameters.get(pname) is None:
                    cond.parameters[pname] = float(pvalue)

    for cond in list(strategy.entry_conditions) + list(strategy.exit_conditions):
        spec = REGISTRY.get(cond.factor)
        if spec is None:
            continue
        # 신고가/박스권 인용의 오분류 교정: LLM이 볼린저·이동평균 조건의 인용을 신고가·고점·
        # 박스권 돌파라고 답했으면 지표가 바뀐 것이다 — 밴드·이평선과 박스권은 다른 개념이라
        # 신호 의미가 달라진다(실측 2026-08-26, /us 게이트 27·69: 볼린저로, KR 27 재파싱에선
        # ma_crossover로 나감 — 같은 드리프트의 두 착지). 판정은 조건 인용 대조(LLM)의 enum
        # 값뿐이다 — 종전 어휘 정규식 판독은 2026-09-17 이관으로 제거. 판정이 없으면
        # (패스 실패·호출 없음) 교정하지 않는다.
        if quote_check.quote_describes_breakout(quote_verdicts, cond):
            cond.factor = "technical.breakout"
            spec = REGISTRY.get(cond.factor) or spec
        if not semantic_authority and spec.id == "technical.breakout":
            lookback = _explicit_breakout_lookback(cond.source_text)
            current = cond.parameters.get("lookback_period")
            # 인용이 기간을 명시했는데 파라미터가 **다른 값**이면 파라미터가 틀린 것이다 —
            # 인용은 사용자의 표현 그대로이고 파라미터는 그 옮겨 적기다(수정 패치의
            # `_quote_contradicts_value`와 같은 계약: LLM 출력 두 조각의 대조).
            # 실측 2026-08-18: 인용 '20일 신고가 돌파'에 lookback_period=10을 냈고,
            # 종전 조건(`is None`일 때만 채움)이 그 값을 그대로 통과시켰다.
            if lookback is not None and (
                current is None or abs(float(current) - float(lookback)) > 1e-6
            ):
                cond.parameters["lookback_period"] = float(lookback)
        elif not semantic_authority and spec.id in ("technical.ema", "technical.ma_crossover"):
            # 인용이 EMA를 말하는데 factor가 단순이동평균(ma_crossover)이면 지표가 바뀐다 —
            # 엔진에서 ma_crossover는 SMA 컬럼(close_N_sma), ema는 EMA 컬럼을 쓴다.
            # 프롬프트 규칙 5-3이 1차 방어지만 '종가가 20일 EMA를 회복' 같은 표현에서
            # SMA 예시 표기를 그대로 가져오는 드리프트가 남는다(2026-08-18 예시 26).
            # 인용에 적힌 지표 이름을 그대로 따르는 것이므로 선언 기반 정규화다(§ 3-2).
            if spec.id == "technical.ma_crossover" and _quotes_ema(cond.source_text):
                cond.factor = "technical.ema"
                spec = REGISTRY.get(cond.factor) or spec
            # 인용이 두 선을 모두 이름 붙여 부르면("20일 EMA가 60일 EMA 위") 두 기간이
            # 다 남아야 한다. 하나만 채우면 컴파일러가 '가격 vs EMA'로 접어 사용자가 말한
            # 선 하나가 조용히 사라진다(2026-08-18 예시 22·26·80). 프롬프트 규칙 5-3이
            # 1차 방어지만 temp 0에서도 배치가 흔들린다(08-14 dead_cross 재배치와 같은 자리).
            periods = _explicit_ma_periods(cond.source_text)
            have = [v for v in (cond.parameters.get("short_period"),
                                cond.parameters.get("long_period")) if v is not None]
            if len(periods) >= 2:
                if not {float(x) for x in periods} <= {float(v) for v in have}:
                    cond.parameters["short_period"] = float(periods[0])
                    cond.parameters["long_period"] = float(periods[-1])
            elif len(periods) == 1 and have:
                # 인용이 선 하나만 부르는데 파라미터에 **인용에 없는 기간**이 들어 있거나
                # 두 기간이 같으면(선은 자기 자신과 교차할 수 없다) 그 숫자는 사용자가 말한
                # 적 없는 값이다. 실측 2026-08-18: '20일 EMA 이탈 시 청산'에 {20,60}(옆 절의
                # 60을 끌어옴), '20일 EMA를 이탈하면 청산'에 {20,20}(자기 교차 — 영원히
                # 발화하지 않는 청산). 지어낸 숫자만 걷어내고 **새 숫자를 만들지 않는다** —
                # 상대편이 종가인지(교차) 상태 비교인지는 LLM이 낸 연산자가 이미 말한다.
                named = {float(periods[0]), 1.0}  # 1 = 종가(가격을 1일 이동평균으로 표기)
                unnamed = [v for v in have if float(v) not in named]
                degenerate = len(have) == 2 and float(have[0]) == float(have[1])
                if unnamed or degenerate:
                    cond.parameters["short_period"] = None
                    cond.parameters["long_period"] = float(periods[0])

        # ④ 금액 임계 검산: 인용의 금액 표기와 value가 다르면 인용이 이긴다 —
        # breakout lookback과 같은 계약(LLM 출력 두 조각의 대조). 9B가 영어 단위를
        # 억 환산 없이 그대로 옮기는 드리프트("$50 billion"→50, "$100 million"→100)는
        # 프롬프트 명시 예시(4.1)로도 고정되지 않았다(2026-08-26 실측, /us 영어 전수
        # 게이트 57·58). 인용에 금액 표기가 정확히 하나일 때만 판정하고, 값이 비어
        # 있으면 인용의 값으로 채워 헛질문을 막는다(breakout과 동형). elif 체인 밖에
        # 두는 이유: 위 교정(신고가 등)이 끝난 뒤의 지표로 판정해야 한다.
        spec = REGISTRY.get(cond.factor) or spec
        if spec.value_type == "억원":
            want = _explicit_amount_eok(cond.source_text)
            if want is not None and (
                cond.value is None or abs(float(cond.value) - want) > 1e-6
            ):
                cond.value = want

    if not semantic_authority:
        # ④-2 리스크 인용의 조건 오배치: 인용이 손절/익절 선언으로 **시작**하는 조건은
        #    리스크 슬롯의 오배치다(실측 2026-08-26, /us 영어 게이트 83: "Set the stop-loss
        #    example value to -9%" 인용이 fundamental.trading_value>=9 조건으로 나가고
        #    stop_loss는 비었다). 인용 판독은 § 3-2(LLM 출력 두 조각의 대조)이며, 인용
        #    선두가 리스크 선언일 때만 옮긴다 — 조건+리스크가 섞인 긴 인용을 오폭하지
        #    않기 위한 보수 조건. 옮긴 값은 빈 슬롯에만 넣는다(숫자를 바꾸지 않는다).
        for cond in list(strategy.entry_conditions) + list(strategy.exit_conditions):
            quote = cond.source_text or ""
            for rx, slot in ((_SL_QUOTE_RE, "stop_loss"), (_TP_QUOTE_RE, "take_profit")):
                m = rx.match(quote)
                if m is None:
                    continue
                if cond in strategy.entry_conditions:
                    strategy.entry_conditions.remove(cond)
                elif cond in strategy.exit_conditions:
                    strategy.exit_conditions.remove(cond)
                if strategy.risk_management is not None and                     getattr(strategy.risk_management, slot, None) is None:
                    setattr(strategy.risk_management, slot, float(m.group(1)))
                break

        # ⑤ 지원되는 설정을 미지원으로 신고하고 슬롯은 비운 모순(2026-08-18 실측): "손절 -7%,
        #    보유 기간 상한 40거래일을 추가해 주세요"처럼 **문장 끝에 온** 보유 기간이
        #    unsupported_features에 '최대 보유 기간 40거래일'로 인용된 채 portfolio는 비었다.
        #    LLM 자신이 '최대 보유 기간'이라 부른 개념은 프롬프트 규칙 5가 지원한다고 명시한
        #    슬롯이므로 두 출력 조각이 서로 모순이다 — 인용대로 슬롯을 채우고 미지원 목록에서
        #    뺀다(신고가 룩백에서 '인용이 이긴다'와 같은 계약, FR-STR-019y ⑤). 프롬프트 보강만
        #    으로는 문장 끝 위치에서 재발했고(어휘·규칙 위치를 바꾼 3회 실측), 방치하면 사용자가
        #    말한 조건이 사라지는 동시에 지원되는 개념을 "지원하지 않는다"고 안내하게 된다.
        if strategy.portfolio is not None and strategy.portfolio.hold_period_days is None:
            kept: List[str] = []
            for feature in intent.unsupported_features:
                days = _hold_days_from_unsupported_feature(feature)
                if days is not None and strategy.portfolio.hold_period_days is None:
                    strategy.portfolio.hold_period_days = days
                    continue
                kept.append(feature)
            intent.unsupported_features = kept
    return notices


_HOLD_UNIT_DAYS = (("개월", 21), ("년", 252), ("거래일", 1), ("일", 1))


def _hold_days_from_unsupported_feature(feature: str) -> Optional[int]:
    """LLM이 미지원으로 신고한 문구가 **최대/상한 보유 기간**이면 거래일 수를 돌려준다.

    입력은 사용자 원문이 아니라 LLM이 스스로 낸 짧은 문자열이다(§ 3-2) — 원문을 다시
    읽지 않는다. 하한 표현('최소 N개월 보유')은 실제로 미지원이므로 건드리지 않는다.
    """
    compact = feature.replace(" ", "")
    if not re.search(r"보유|들고|유지|hold", compact, re.IGNORECASE):
        return None
    # 하한('최소 3개월 보유'·'3개월 이상 보유')은 실제로 미지원 개념이다 — 뒤집어 넣지 않는다.
    if ("최소" in compact or "이상" in compact
            or re.search(r"at\s*least|minimum", compact, re.IGNORECASE)):
        return None
    # 상한 낱말('최대'·'상한')을 요구하지 않는 이유: '15거래일 정도만 보유'처럼 낱말 없이도
    # 상한을 말한다(2026-08-18 예시 55 — 이 문구가 "지원하지 않아 반영하지 못했어요"라는
    # 틀린 안내로 나갔다). 하한만 걸러내면 나머지 보유 기간 표현은 프롬프트 규칙 5가 정한
    # 대로 hold_period_days(최대 보유)다 — 새로운 의미 판정이 아니라 그 계약의 적용이다.
    match = re.search(r"(\d+)\s*(개월|년|거래일|일)", feature)
    if match is not None:
        unit_days = dict(_HOLD_UNIT_DAYS)[match.group(2)]
    else:
        # 영어 신고 표기(2026-08-26, /us 영어 레인): "hold for 15 trading days" 등.
        match = re.search(r"(\d+)\s*(trading\s*day|day|month|year)s?", feature,
                          re.IGNORECASE)
        if match is None:
            return None
        unit_days = {"tradingday": 1, "day": 1, "month": 21, "year": 252}[
            re.sub(r"\s+", "", match.group(2)).lower()]
    days = int(match.group(1)) * unit_days
    return days if 1 <= days <= 2000 else None


def _quote_has_echo(quote: str, compact_input: str) -> bool:
    """인용의 표기 에코 — 전체 포함이 우선, 실패 시 4자 연속 조각 존재로 판정한다.

    부분 에코를 두는 이유: LLM이 인용을 가볍게 다듬는 경우(조사 생략·어순 변화)에 전체
    포함이 깨진다 — 진짜 조건을 오살하면 이 가드가 막으려는 '조용한 소실'을 스스로
    일으킨다. 완전 조작 인용은 입력과 4자 연속 조각조차 공유하지 않는다(실측 2026-08-14:
    '거래대금 50억 원 이상인 종목 중' vs 원문 — 공유 조각 최대 3자 '종목중').
    """
    if quote in compact_input:
        return True
    return any(quote[i:i + 4] in compact_input for i in range(len(quote) - 3))


def _shape_example_quotes() -> frozenset:
    """인터프리터 출력 형태 견본(_OUTPUT_SHAPE)에 실린 예시 조건 인용들(표기 정규화)."""
    from engine.nl_parser import _compact
    from strategy_conversation.interpreter.prompts import _OUTPUT_SHAPE

    strategy = _OUTPUT_SHAPE["strategy"]
    return frozenset(
        _compact(cond["source_text"])
        for role in ("entry_conditions", "exit_conditions")
        for cond in strategy.get(role, [])
        if cond.get("source_text")
    )


def _setting_slot_filled(strategy: Any, kind: Optional[str]) -> bool:
    """설정 종류(quote_check.SETTING_KINDS — LLM enum)의 칸이 채워졌는가 — 출력 필드의 값 존재만 본다."""
    portfolio, risk, backtest = strategy.portfolio, strategy.risk_management, strategy.backtest
    values = {
        "hold_period": (portfolio.hold_period_days, portfolio.min_hold_period_days),
        "stop_loss": (risk.stop_loss, risk.trailing_stop),
        "take_profit": (risk.take_profit, risk.partial_take_profits or None),
        "selection_count": (portfolio.selection_count, portfolio.selection_percent),
        "rebalance": (portfolio.rebalance_frequency,),
        "backtest_period": (backtest.period, backtest.start_date),
        "initial_capital": (backtest.initial_capital,),
    }.get(kind or "", ())
    return any(v is not None for v in values)


def _drop_fabricated_conditions(
    intent: StrategyIntent, user_input: str,
    quote_verdicts: Optional[Any] = None,
    only: Optional[List[Any]] = None,
) -> List[str]:
    """조건의 출처 인용 대조; 수정 턴에는 이번에 추가한 조건만 검사한다.

    수정 패치 환각 게이트 ①(출처 인용 대조)과 같은 판정이다(§ 3-1 대조 — 어휘도 의미도
    판단하지 않고, LLM의 출처 주장(source_text)이 실제 입력에 존재하는지만 본다).
    실측(2026-08-14, 프롬프트 v3.7 재검증): '반도체 업종 골든크로스' 예시에서 인터프리터가
    말한 적 없는 '거래대금 50억 원 이상' 조건을 인용문까지 지어내 조용히 추가했다(프롬프트
    예시 코퍼스 유출). 인용이 없는 조건은 대조 불가라 건드리지 않는다(완결성 검증이 묻는다).
    빼면서 안내를 반환한다 — 조용한 임의 변형 방지가 목적이므로 침묵 제거는 모순이다.

    예외: 인용이 **입력 전체**이고 같은 출력이 다른 칸도 채운 조건은 형식 위반이라(인터프리터가
    1회 재생성을 요청한 뒤에도 남은 것) 안내 없이 빼고 Trace에만 남긴다 — 인용할 조각이 없어 안내가 사용자 문장 전체를
    되돌려주게 되고(2026-09-17 사고), 사용자가 말한 조건이 아니므로 알릴 내용도 없다.
    """
    from engine.nl_parser import _compact
    from strategy_conversation.validation.capability_validator import (
        carry_approximation,
        ranking_mirrored_by,
    )

    notices: List[str] = []
    strategy = intent.strategy
    if strategy is None:
        return notices
    compact_input = _compact(user_input or "")
    if not compact_input:
        return notices
    from strategy_conversation.interpreter.output_repair import extracted_other_slots

    # 입력 전체 인용이 형식 위반이 되는 조건 — 인터프리터 재생성 판정과 같은 술어(결정 (a)).
    # A short modification answer may consist entirely of one condition quote;
    # its provenance was already checked at the patch gate. The whole-input
    # format rule belongs to the create-turn regeneration path only.
    whole_input_is_violation = only is None and extracted_other_slots(strategy)
    whole_input_dropped: List[Dict[str, Any]] = []
    shape_copies: List[Dict[str, Any]] = []
    for role in ("entry_conditions", "exit_conditions"):
        kept = []
        for cond in getattr(strategy, role):
            if only is not None and not any(cond is candidate for candidate in only):
                kept.append(cond)
                continue
            # 랭킹이 이미 담은 지표의 값 없는 껍데기 — 인용이 "PER, PBR, EV/EBITDA가 낮고"를
            # 쪼갠 "PER이 낮은"처럼 입력에 없는 꼴이어도 사용자는 그 말을 했고 랭킹이 반영한다.
            # 출처 대조 안내("요청 문장에서 확인되지 않아 반영하지 않았어요")를 내면 반영된
            # 조건에 거짓 딱지가 붙는다(2026-09-19 실측: PER·PBR·ROE 3줄). 검증기의 거울
            # 정리와 같은 판정으로 안내 없이 뺀다(대체였다면 근사 신고는 랭킹으로 옮긴다).
            if only is None and role == "entry_conditions":
                mirrored = ranking_mirrored_by(cond, strategy.ranking)
                if mirrored is not None:
                    carry_approximation(cond, mirrored)
                    continue
            quote = _compact(cond.source_text or "")
            # 인용이 입력 전체 — 출처 주장이 성립하지 않는 **형식 위반**이다(규칙 4는 조각).
            # 인터프리터가 이미 1회 재생성을 요청했는데도 남은 것이므로 의미 판정에 보내지
            # 않고 뺀다. 안내하지 않는다: 인용할 조각이 없고(문장 전체를 되돌려주는 안내가
            # 된다 — 2026-09-17 사고), 사용자가 말한 적 없는 조건이라 알릴 내용도 없다.
            # 기록은 Trace에 남긴다.
            if quote and quote == compact_input and whole_input_is_violation:
                whole_input_dropped.append({"role": role, "factor": cond.factor})
                continue
            if quote and not _quote_has_echo(quote, compact_input):
                # 출력 형태 견본의 예시 조건을 베낀 것 — 사용자가 한 적 없는 문구를 안내로
                # 되돌려주면 혼란만 준다(2026-10-07 예시 57·70, 120B 5/6: "'20일선을 상향
                # 돌파하면' 조건은 요청 문장에서 확인되지 않아…"). 빼는 것은 같고 안내만 생략,
                # 기록은 Trace에 남긴다. 판정은 LLM 인용 ↔ 우리 프롬프트 상수의 표기 대조다.
                if quote in _shape_example_quotes():
                    shape_copies.append({"role": role, "factor": cond.factor,
                                         "quote": cond.source_text})
                    continue
                notices.append(
                    f"'{cond.source_text}' 조건은 요청 문장에서 확인되지 않아 반영하지"
                    " 않았어요."
                )
                continue
            # 같은 인용·같은 파라미터의 확인된 사본이 있는 연산자 중복(2026-11-07 "200일선 위"를
            # `>`와 `crosses_above` 둘로 적음) — 사용자의 말은 사본에 반영돼 있어 안내 없이 뺀다.
            if quote_check.quote_duplicates_confirmed(quote_verdicts, cond, getattr(strategy, role)):
                shape_copies.append({"role": role, "factor": cond.factor,
                                     "quote": cond.source_text, "duplicate_of_confirmed": True})
                continue
            # 다른 설정의 문구로 만든 이동평균 신호(2026-08-18 예시 73 "최대 보유 기간은
            # 25거래일", 2026-09-16 "-8% 손절 시 매도") — 인용이 입력에 실재해 출처 대조를
            # 통과하는 틈이다. 판정은 조건 인용 대조(LLM)가 "인용이 이 조건을 말하지 않는다"고
            # **분명히** 답했을 때뿐이다(2026-09-17 어휘 정규식에서 이관, 같은 날 칸 분류 →
            # 조건 중심 질문으로 교정). unclear·판정 없음은 남긴다.
            # "첫 30분 고가"가 30일 돌파로 남던 사고(2026-11-09) — 분·장중 기준은 일봉 신호로 옮길 수 없다.
            if quote_check.quote_describes_intraday(quote_verdicts, cond):
                source = (cond.source_text or "").strip()
                notices.append(
                    f"'{source}'은(는) 장중·분봉 기준이라 일봉 백테스트로 표현할 수 없어 반영하지 않았어요."
                    if len(source) <= _QUOTED_FEATURE_MAX_LEN else
                    "요청 문장의 장중·분봉 기준은 일봉 백테스트로 표현할 수 없어 반영하지 않았어요."
                )
                continue
            if quote_check.quote_does_not_express(quote_verdicts, cond):
                source = (cond.source_text or "").strip()
                # A rejected quote absent from the request is model-authored
                # wording, not the user's phrase; do not echo it as a notice.
                if quote not in compact_input:
                    continue
                # 값 없는 시가총액 조건을 시장 이름("KOSPI 종목")으로 지어낸 것 — 그 구절은
                # universe.markets로 이미 반영됐으므로 "근거로 확인되지 않아" 안내는 거짓 딱지다
                # (2026-10-28 속설 #29). 기록은 Trace에만 남긴다.
                if quote_check._canonical_factor(cond.factor) == quote_check.MARKET_CAP_FACTOR:
                    shape_copies.append({"role": role, "factor": cond.factor,
                                         "quote": cond.source_text, "market_size": False})
                    continue
                # 바람·의도 문구로 지어낸 값 없는 재무 조건(2026-11-28 예시 25 "저평가 함정은 피하고 싶은
                # 의도"→ROE) — 아래 '신호의 근거' 문구는 재무 조건에 맞지 않아 조건 이름으로 알린다.
                if (quote_check.is_valueless_fundamental(cond)
                        and len(source) <= _QUOTED_FEATURE_MAX_LEN):
                    spec = REGISTRY.get(quote_check._canonical_factor(cond.factor))
                    notices.append(
                        f"'{source}'은(는) 구체적인 조건으로 확인되지 않아 "
                        f"{spec.display_name if spec else '재무'} 조건을 추가하지 않았어요."
                    )
                    continue
                # 다른 매수 기준(필터·랭킹)을 받는 '매수' 같은 말로 지어낸 시작일 매수 — 사용자의 매수
                # 기준은 다른 칸에 반영돼 있어 "근거로 확인되지 않아" 안내는 거짓 딱지다(2026-10-29).
                if quote_check._canonical_factor(cond.factor) == quote_check.BUY_AT_START_FACTOR:
                    shape_copies.append({"role": role, "factor": cond.factor,
                                         "quote": cond.source_text, "buy_at_start": False})
                    continue
                # 같은 방식으로 지어낸 기술 신호(2026-10-30 MACD 골든크로스, 인용 "매수") — 남은 매수 조건·랭킹이
                # 사용자의 매수 기준을 이미 담고 있을 때만 안내를 생략한다. 매수 기준이 그 신호뿐이면 알린다.
                if (role == "entry_conditions" and quote_check.is_generic_signal(cond.factor)
                        and (strategy.ranking or any(
                            other is not cond
                            and not quote_check.quote_does_not_express(quote_verdicts, other)
                            for other in strategy.entry_conditions))):
                    shape_copies.append({"role": role, "factor": cond.factor,
                                         "quote": cond.source_text, "other_buy_basis": True})
                    continue
                # 인용이 순위 선정 구절이고 전략에 랭킹이 있으면 그 구절은 랭킹으로 반영됐다 —
                # "매수 신호의 근거로 확인되지 않아"는 반영된 구절에 붙는 거짓 딱지다(2026-10-07
                # 예시 57·70, 120B 3/6). 판정은 LLM(describes=ranking), 반영 확인은 랭킹 칸 구조.
                # 지정가 구절에 붙은 가짜 신호(2026-11-09 #36) — 지정가는 체결 칸에 반영됐고 다른 매수 기준도 남아 있다.
                if (role == "entry_conditions" and strategy.backtest.entry_limit_percent is not None
                        and any(other is not cond
                                and not quote_check.quote_does_not_express(quote_verdicts, other)
                                for other in strategy.entry_conditions)):
                    shape_copies.append({"role": role, "factor": cond.factor,
                                         "quote": cond.source_text, "limit_order_phrase": True})
                    continue
                if strategy.ranking and quote_check.quote_describes_ranking(quote_verdicts, cond):
                    shape_copies.append({"role": role, "factor": cond.factor,
                                         "quote": cond.source_text, "ranking_phrase": True})
                    continue
                # An extra sell condition can quote part of a valid buy condition
                # (example 49: "20일 이동평균선 위에 있을 때").  The source was
                # already represented, so removing the fabricated role needs no
                # misleading "not a moving average" notice.
                represented_elsewhere = any(
                    other is not cond and other.factor == cond.factor
                    and not quote_check.quote_does_not_express(quote_verdicts, other)
                    and _compact(other.source_text or "")
                    and (quote in _compact(other.source_text or "")
                         or _compact(other.source_text or "") in quote)
                    for other in (list(strategy.entry_conditions)
                                  + list(strategy.exit_conditions))
                )
                if represented_elsewhere:
                    continue
                # 인용이 설정 문구이고 그 설정 칸이 채워졌으면 구절은 거기 반영됐다 — "신호의 근거로
                # 확인되지 않아" 안내는 거짓 딱지다(2026-10-28 "120거래일 보유한 뒤 매도"). 칸이
                # 비어 있으면 사용자의 말이 어디에도 안 들어간 것이라 안내를 낸다.
                if _setting_slot_filled(strategy, quote_check.quote_setting_kind(quote_verdicts, cond)):
                    shape_copies.append({"role": role, "factor": cond.factor,
                                         "quote": cond.source_text, "setting_phrase": True})
                    continue
                action = "매수" if role == "entry_conditions" else "매도"
                if len(source) <= _QUOTED_FEATURE_MAX_LEN:
                    notices.append(
                        f"'{source}'는 {action} 신호의 근거로 확인되지 않아 그 신호를 반영하지 않았어요."
                    )
                else:
                    notices.append(
                        f"요청 문장의 일부 표현은 {action} 신호의 근거로 확인되지 않아 그 신호를"
                        " 반영하지 않았어요."
                    )
                continue
            kept.append(cond)
        setattr(strategy, role, kept)
    if shape_copies:
        from observability import span

        _log_llm("✂ 형태 견본 복사·랭킹 구절 이동평균 조건 제거", (
            ", ".join(f"{d['role']}:{d['factor']}" for d in shape_copies) + " — 안내 없음"))
        with span("Guard · 형태 견본 복사 조건 제거", "chain",
                  inputs={"user_input": user_input}) as _trace:
            _trace.output(dropped=shape_copies)
    if whole_input_dropped:
        from observability import span

        _log_llm("✂ 입력 전체 인용 조건 제거", (
            ", ".join(f"{d['role']}:{d['factor']}" for d in whole_input_dropped)
            + " — 형식 위반(재생성 후 잔존), 안내 없음"
        ))
        with span("Guard · 입력 전체 인용 조건 제거", "chain",
                  inputs={"user_input": user_input}) as _trace:
            _trace.output(dropped=whole_input_dropped)
    return notices


# StrategySpec(인터프리터 초안)이 표현하지 못해 decompile→compile 왕복으로 복원되지 않는
# ParsedStrategy 필드. 수정 레인은 이 셋을 이전 전략에서 **이월**한다 — 왕복 가드가
# 이 필드의 차이로 오폭해 모든 수정이 레거시 레인에 떨어지는 것을 막는다.
#   · description    — 초안은 사용자 원문을 담지 않는다
#   · entry_filters  — 진입 게이트는 조건 목록에 합쳐져 되돌아오지 않는다
#   · max_positions_explicit — 보유 수의 **출처 표식**. 디컴파일러가 물질화 기본값(10)까지
#     selection_count에 채워 넣으므로(비우면 수정 턴마다 사용자가 말한 종목 수가 10으로
#     되돌아간다) 재컴파일은 무조건 '사용자가 말했다'가 된다. 이번 턴이 실제로 바꿨는지는
#     패치 경로로 판정한다(response/provenance.explicit_fields_from_patches와 같은 계약).
# execution_timing은 BacktestSpec이 표현할 수 있게 되어(2026-07-26) 여기 없다 — 이월하면
# "당일 종가로 체결해줘" 같은 수정이 삼켜진다.
NON_ROUNDTRIP_FIELDS: tuple[str, ...] = (
    "description", "entry_filters", "max_positions_explicit",
)


# ── 관측 로그 헬퍼 — dev 콘솔 [LLM-INTERPRETER] 흐름 추적용 ────────────────────
def _short(value: Any) -> str:
    """로그용 값 축약 — 긴 목록(symbols 1747개 등)은 개수로, 그 외는 100자 repr."""
    if isinstance(value, list) and len(value) > 5:
        return f"[{len(value)}개 목록]"
    text = repr(value)
    return text if len(text) <= 100 else text[:100] + "…"


def _value_diff(before: Any, after: Any) -> str:
    """값 쌍을 '이전 → 이후'로 요약한다. dict·같은 길이 목록은 다른 부분만 파고든다 —
    100자 절단 repr이 차이 지점 앞에서 잘리면 diff가 무의미해지는 것 방지(rsi mode 등)."""
    if isinstance(before, dict) and isinstance(after, dict):
        return ", ".join(
            f"{k}: {_value_diff(before.get(k), after.get(k))}"
            for k in sorted(set(before) | set(after)) if before.get(k) != after.get(k)
        )
    if isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        return "; ".join(
            f"[{i}] {_value_diff(b, a)}"
            for i, (b, a) in enumerate(zip(before, after)) if b != a
        )
    return f"{_short(before)} → {_short(after)}"


def _diff_fields(before: Dict[str, Any], after: Dict[str, Any]) -> List[str]:
    """두 model_dump의 값이 다른 최상위 필드를 '필드: 이전 → 이후'로 요약한다."""
    return [
        f"{key}: {_value_diff(before.get(key), after.get(key))}"
        for key in sorted(set(before) | set(after))
        if before.get(key) != after.get(key)
    ]


def _explicit_fields(strategy: Any, previous: Optional[List[str]]) -> List[str]:
    """이번 턴 LLM 출력의 명시 필드 + 이전 턴 에코를 누적한다(provenance 단일 진실 소스)."""
    from strategy_conversation.response.provenance import (
        explicit_fields_from_spec,
        merge_explicit_fields,
    )

    return merge_explicit_fields(previous, explicit_fields_from_spec(strategy))


def _modify_explicit_fields(patches: Any, previous: Optional[List[str]]) -> List[str]:
    """수정 턴의 명시 필드 — 근거는 이번 턴이 바꾼 패치다(초안 State가 아니다).

    최초 파스(_explicit_fields)와 근거가 다른 이유는 spec의 출처가 다르기 때문이다:
    최초 파스의 spec은 LLM이 사용자 발화에서 뽑은 것이지만, 수정 턴의 spec은
    **이전 전략 디컴파일 초안 + 패치**라 물질화 기본값이 이미 들어 있다.
    """
    from strategy_conversation.response.provenance import (
        explicit_fields_from_patches,
        merge_explicit_fields,
    )

    return merge_explicit_fields(previous, explicit_fields_from_patches(patches))


def derive_field_states(
    parsed: Any, explicit_fields: Optional[Iterable[str]] = None,
) -> Dict[str, Dict[str, str]]:
    """파이프라인 불변조건 — **어느 레인이 응답을 만들었든** 파생 상태를 매 턴 재계산한다.

    파생 상태는 저장되지 않는다. 그래서 "이번 턴에 계산하지 않았다"는 곧 프론트가 직전
    턴의 사본을 계속 들고 있다는 뜻이고, 전략이 바뀐 턴에서는 그것이 틀린 표시가 된다
    (실측: 칩 답변으로 최대 보유가 10→5로 바뀌어도 상태 맵은 이전 턴 것이 그대로 남았다).
    그래서 이 계산은 planner·인터프리터의 출력 여부와 무관하게 항상 돈다.

    ParsedStrategy만으로 시작해 StrategySpec을 되짚고(decompile) 검증기를 돌려 파생 축을
    채운다 — 인터프리터 레인이 이미 (strategy, report)를 들고 있으면 그쪽을 쓰는 것이 싸므로
    `_field_states`를 직접 호출한다. 되짚기·검증 실패는 오버라이드 없음으로 강등한다
    (값 축과 NOT_APPLICABLE은 ParsedStrategy만으로 성립하므로 계산 자체는 살아남는다).

    입력은 ParsedStrategy로 정규화한다 — 응답 payload의 `parsed`는 dict(model_dump)라
    호출부(main._ensure_field_states)가 그대로 넘긴다. dict를 그냥 흘리면 되짚기가
    AttributeError로 죽고 값 축까지 전부 UNKNOWN으로 무너져(모든 슬롯 실측), 인터프리터
    레인 밖의 모든 턴이 빈 상태 표시를 받는다(2026-07-31 실측).
    """
    from engine.nl_parser import ParsedStrategy

    if isinstance(parsed, dict):
        parsed = ParsedStrategy.model_validate(parsed)
    strategy = report = None
    try:
        from strategy_conversation.compiler.strategy_decompiler import decompile_strategy
        from strategy_conversation.interpreter.models import StrategyIntent
        from strategy_conversation.validation.pipeline import run_validation

        strategy = decompile_strategy(parsed)
        _, report = run_validation(
            StrategyIntent(intent="CREATE_STRATEGY", strategy=strategy, confidence=1.0))
    except Exception:  # noqa: BLE001 — 되짚기 실패는 파생 축의 범위를 좁힐 뿐이다
        logger.warning("파생 상태 재검증 실패 — 오버라이드 없이 계산", exc_info=True)
        strategy = report = None
    return _field_states(parsed, strategy, report, explicit_fields)


def _field_states(
    parsed: Any, strategy: Any, report: Any, explicit_fields: Optional[Iterable[str]],
) -> Dict[str, Dict[str, str]]:
    """진행 골격 8칸의 두 상태 축(설계 스펙 § 5)을 계산해 응답에 실을 형태로 만든다.

    `filled_slots`(완료/미완료)가 뭉개던 것을 나눠 준다 — 해당 없음(단독 종목의 최대
    보유·리밸런싱), 값은 있으나 미확인(기본값 물질화), 확인 필요(미지원 지표·모순).
    되묻기 게이트와 실행 버튼은 이 값을 쓰지 않는다(표시 전용 — 흐름 동작 불변).

    반환 형태는 슬롯 → {"value": …, "derived": …}. 두 축을 하나로 줄이지 않는 이유는
    "값은 확정인데 지금 유니버스에서 못 쓴다"가 표현돼야 하기 때문이다.

    검증 실패로 리포트·spec이 없어도 진행은 막지 않는다 — 상태 축은 부가 정보다.
    strategy·report가 없는 레인(칩 답변 등)에서도 값 축은 계산되고, 파생 축은
    오버라이드 없이 ParsedStrategy만으로 산출된다(계산의 누락이 아니라 입력의 범위).
    """
    from strategy_conversation.validation.field_state import slot_status_overrides

    try:
        overrides = slot_status_overrides(strategy, report)
        return {
            slot: state.as_payload()
            for slot, state in strategy_slots.slot_statuses(
                parsed,
                explicit_fields=explicit_fields,
                require_explicit=True,
                status_overrides=overrides,
            ).items()
        }
    except Exception:  # noqa: BLE001 — 표시용 부가 정보가 파스를 깨면 안 된다
        logger.warning("필드 상태 축 계산 실패 — 생략", exc_info=True)
        return {}


def _check_condition_quotes(
    intent: Any, user_input: str, chat: Any,
    only: Optional[List[Any]] = None,
) -> Optional[Any]:
    """판정이 결과를 바꿀 수 있는 조건(이동평균·볼린저)의 인용만 LLM에 대조시킨다.

    only: 이 조건들만 대상으로 한다(수정 레인 — 이번 턴에 새로 들어온 조건). 생성 턴에서
    입력 전체를 인용한 형식 위반 조건은 어차피 빠지므로 묻지 않는다. chat이 없는 주입
    스텁(테스트·QA 하니스)은 판정 없음으로 진행한다.
    """
    if not callable(chat):
        return None
    targets = quote_check.targets_for_intent(intent, user_input, only)
    if not targets:
        return None
    verdicts = quote_check.check_quotes(user_input, targets, chat, classify_settings=only is None)
    if verdicts is None:
        _log_llm("△ 조건 인용 대조 실패", f"{len(targets)}개 조건 — 판정 없음으로 진행(교정·제거 안 함)")
    else:
        # 반대 칸 교정 — 두 역할 판정이 일치한 조건만 옮긴다(quote_check.quote_move_target).
        strategy = intent.strategy
        for cond, role in targets:
            move_to = quote_check.quote_move_target(verdicts, cond)
            if move_to is None or move_to == role:
                continue
            setattr(strategy, role, [c for c in getattr(strategy, role) if c is not cond])
            # 같은 인용·같은 지표가 옮길 칸에 이미 있으면 이 조건은 그 조건의 중복 기재다 —
            # 옮기면 같은 조건이 두 번(반대 방향 연산자로) 들어가 검증이 막힌다(2026-11-27
            # '20일 이동평균선 아래로 내려가면 매도'가 매수 칸에 상향 돌파로 한 번 더 적힘).
            # 비교는 LLM 출력 칸끼리뿐이다(원문 미사용).
            if quote_check.has_same_quote_condition(getattr(strategy, move_to), cond):
                _log_llm("↔ 조건 칸 교정", f"'{cond.source_text}' {role} 중복 기재 제거({move_to}에 이미 있음)")
                continue
            getattr(strategy, move_to).append(cond)
            _log_llm("↔ 조건 칸 교정", f"'{cond.source_text}' {role} → {move_to}")
        _log_llm("✓ 조건 인용 대조", "; ".join(
            f"{cond.source_text}={getattr(verdicts.get(cond), 'expresses', None)}/"
            f"{getattr(verdicts.get(cond), 'describes', None)}"
            for cond, _role in targets
        ))
    return verdicts


def _resolve_trading_value_comparisons(
    intent: Any, user_input: str, chat: Any,
    only: Optional[List[Any]] = None,
    rejected_volume: Optional[List[Any]] = None,
) -> List[str]:
    """금액(값)이 없는 거래대금 조건이 금액 비교인지 자기 평균 비교인지 LLM에 묻고,
    평균 비교면 거래대금 배수로 옮긴다(interpreter/trading_value_check.py).

    2026-09-18 실측: '최근 거래대금이 30일 평균보다 높은'을 120B가 4회 중 1회 기간 없이
    fundamental.trading_value로 내 "일평균거래대금 기준값을 몇 억?" 헛질문이 나갔다 — 그 형태는
    '금액을 아직 말하지 않은 거래대금 조건'과 구별되지 않는다. 대상 조건이 없으면 호출이 없고,
    실패·unclear는 판정 없음(종전대로 금액을 되묻는다). chat이 없는 주입 스텁은 건너뛴다.
    """
    from strategy_conversation.interpreter import trading_value_check

    strategy = getattr(intent, "strategy", None)
    if strategy is None or not callable(chat):
        return []
    targets = trading_value_check.conditions_to_check(strategy, only=only)
    if not targets:
        return []
    pairs = trading_value_check.check_trading_value_quotes(user_input, targets, chat)
    if pairs is None:
        _log_llm("△ 거래대금 비교 대상 대조 실패", f"{len(targets)}개 조건 — 판정 없음으로 진행")
        return []
    moved = trading_value_check.apply_verdicts(pairs)
    # A quantity-of-shares quote cannot be represented by the money-valued
    # trading_value factor. Keep it visible as unsupported instead of asking
    # the user for a money threshold they never requested.
    notices: List[str] = []
    for cond, verdict in pairs:
        if verdict.compares != "volume":
            continue
        for role in ("entry_conditions", "exit_conditions"):
            conditions = getattr(strategy, role)
            if any(candidate is cond for candidate in conditions):
                conditions[:] = [candidate for candidate in conditions if candidate is not cond]
                if rejected_volume is not None:
                    rejected_volume.append((role, cond))
                if only is None and cond.source_text not in intent.unsupported_features:
                    intent.unsupported_features.append(cond.source_text)
                notices.append(
                    f"'{cond.source_text}'은 거래량 조건인데 거래대금으로 해석되어 반영하지 않았어요."
                )
                break
    _log_llm("✓ 거래대금 비교 대상 대조", "; ".join(
        f"{cond.source_text}={verdict.compares}" for cond, verdict in pairs
    ) + (f" → 거래대금 배수 {len(moved)}개" if moved else ""))
    return notices


def _resolve_breakout_price_basis(
    intent: Any, user_input: str, chat: Any, only: Optional[List[Any]] = None,
) -> None:
    """돌파 조건이 종가 기준인지 LLM에 묻고, 종가면 price_basis="close"를 싣는다
    (interpreter/breakout_basis_check.py, 엔진 v16.44).

    2026-10-29 실측: '종가가 20일 신고가를 돌파하면 매수'가 고가 기준 돌파로 백테스트됐다 — 메인
    프롬프트의 돌파 형태에는 가격 기준 자리가 없다. 대상 조건이 없으면 호출이 없고, 실패·unclear는
    판정 없음(종전대로 고가·저가 기준). chat이 없는 주입 스텁은 건너뛴다.
    """
    from strategy_conversation.interpreter import breakout_basis_check

    strategy = getattr(intent, "strategy", None)
    if strategy is None or not callable(chat):
        return
    targets = breakout_basis_check.conditions_to_check(strategy, only=only)
    if not targets:
        return
    pairs = breakout_basis_check.check_breakout_basis(user_input, targets, chat)
    if pairs is None:
        _log_llm("△ 돌파 가격 기준 대조 실패", f"{len(targets)}개 조건 — 판정 없음으로 진행")
        return
    marked = breakout_basis_check.apply_verdicts(pairs)
    if marked:
        _log_llm("✓ 돌파 가격 기준", f"종가 기준 {len(marked)}개 조건")


def _resolve_liquidity_exclusions(intent: Any, user_input: str, chat: Any) -> None:
    """미지원으로 보고된 구절이 '거래가 적은 종목 제외'(기준 숫자 없음)인지 LLM에 묻고, 그렇다면
    보고를 걷어 값 없는 거래대금 조건으로 옮긴다 — 이미 유동성 기준이 있으면 보고만 걷는다
    (interpreter/liquidity_exclusion_check.py). 2026-10-07 실측: 프롬프트 규칙 6-5가 있는데도
    120B가 '거래가 너무 없는 종목은 제외'를 미지원으로 보고해 "지원하지 않아" 안내가 나갔다.
    미지원 보고가 없으면 호출이 없고, 실패·unclear는 판정 없음(종전대로 안내). chat이 없는
    주입 스텁은 건너뛴다."""
    from strategy_conversation.interpreter import liquidity_exclusion_check

    if getattr(intent, "strategy", None) is None or not callable(chat):
        return
    targets = liquidity_exclusion_check.features_to_check(intent, user_input)
    if not targets:
        return
    pairs = liquidity_exclusion_check.check_features(user_input, targets, chat)
    if pairs is None:
        _log_llm("△ 유동성 제외 대조 실패", f"{len(targets)}개 보고 — 판정 없음으로 진행")
        return
    moved = liquidity_exclusion_check.apply_verdicts(intent, pairs)
    _log_llm("✓ 유동성 제외 대조", "; ".join(f"{text}={kind}" for text, kind in pairs)
             + (f" → 거래대금 기준으로 {len(moved)}개" if moved else ""))


def _resolve_contribution_plan(
    intent: Any, user_input: str, chat: Any, only: Optional[List[Any]] = None,
) -> None:
    """적립식 전용 판정(통합) — 계획·조건별 매수 금액·현금 관리 규칙을 한 호출로 묻고 전략에 옮긴다
    (interpreter/contribution_plan_check.py, 엔진 v16.20~22).

    종전에는 계획 회수·현금 풀·조건부 금액이 별도 판정이었고 발동 조건(계획 존재)·항목 순서 대조·
    일반 전략용 보정(crosses_below→청산 재배치)에 얽혀 하나가 흔들리면 "매수·매도 조건이 있는
    적립식은 미지원"으로 무너졌다(2026-09-22, 모듈 docstring). 이 함수는 조건 파라미터 보정보다
    **먼저** 돈다 — 계획을 채우고 상태 연산자를 옮긴 뒤에야 그 보정이 적립 턴을 알아볼 수 있다.
    적립이 아닌 턴은 호출이 없고, 실패는 판정 없음(종전 동작). chat이 없는 주입 스텁은 건너뛴다."""
    from strategy_conversation.interpreter import contribution_plan_check

    strategy = getattr(intent, "strategy", None)
    if strategy is None or not callable(chat) or not contribution_plan_check.applies_to(intent):
        return
    targets = [c for c in strategy.entry_conditions if c.buy_amount is None and c.source_text
               and (only is None or any(c is o for o in only))]
    if only is not None and not targets:
        return
    verdict = contribution_plan_check.check_contribution_plan(user_input, targets, chat)
    if verdict is None:
        _log_llm("△ 적립식 판정 실패", "판정 없음으로 진행")
        return
    # A frequency alone is ambiguous: the checker can copy "월간 리밸런싱" as a
    # monthly plan even though the user never asked to contribute cash.  Only a
    # quoted contribution amount can recover a plan absent from the first pass.
    if (strategy.backtest.contribution_amount is None
            and strategy.backtest.contribution_period is None
            and verdict.plan_amount is None):
        verdict.plan_period = None
    notes = contribution_plan_check.apply_verdict(intent, verdict, only=only)
    if notes:
        _log_llm("✓ 적립식 판정", "; ".join(notes))


def _condition_keys(strategy) -> frozenset:
    """(칸, 정본 지표) 집합 — 해석 직후와 검증 직전의 차이로 이 턴에 빠진·보류된 조건을 센다."""
    if strategy is None:
        return frozenset()
    return frozenset(
        (role, getattr(resolve(c.factor), "id", c.factor))
        for role in ("entry_conditions", "exit_conditions") for c in getattr(strategy, role))


# ── 실패 사유 메모 · 자가 복구 ───────────────────────────────────────────────────
# 해석 경로가 None(실패 보고)으로 끝날 때 어디서 왜 끝났는지를 라벨로 남긴다. ① 하류가 거부한
# 출력은 사유와 함께 인터프리터에 한 번 돌려주고 다시 받는다(_self_repairing) ② 그래도 실패하면
# 호출부(main)가 라벨을 키로 정해진 안내 문구를 고른다 — "해석하지 못했어요" 한 문장으로 원인이
# 뭉개지지 않게 한다(2026-11-16). 라벨·사유는 시스템 출력이고 사용자 원문을 읽지 않는다.
_FAILURE_NOTE: contextvars.ContextVar[Optional[Dict[str, Any]]] = contextvars.ContextVar(
    "primary_failure_note", default=None)
# NO_PATCHES(바꿀 것 없음·수정 요청 아님)는 다시 묻지 않는다 — 그것도 LLM의 판정이고, "패치를 내라"는
# 사유를 붙여 재요청하면 말하지 않은 변경을 지어내게 미는 재심이 된다(안내 문구만 고른다).
_RETRYABLE_FAILURES = frozenset({"FORMAT", "PATCH_INVALID", "VALIDATION", "COMPILE"})


def _note_failure(code: str, detail: Any = "", raw: Optional[str] = None) -> None:
    _FAILURE_NOTE.set({"code": code, "detail": str(detail)[:500], "raw": raw})


def take_failure() -> Optional[Dict[str, Any]]:
    """이번 요청의 실패 사유 메모를 꺼내고 비운다(없으면 None)."""
    note = _FAILURE_NOTE.get()
    _FAILURE_NOTE.set(None)
    return note


def _self_repairing(run_once: Callable[..., Optional[Dict[str, Any]]], *args: Any,
                    **kwargs: Any) -> Optional[Dict[str, Any]]:
    """한 번 실패하면 거부 사유를 인터프리터에 돌려주고 한 번만 더 돈다(무한 재시도 금지)."""
    _FAILURE_NOTE.set(None)
    result = run_once(*args, **kwargs)
    first = _FAILURE_NOTE.get()
    if (result is not None or not first or not first.get("raw")
            or first["code"] not in _RETRYABLE_FAILURES):
        if result is not None:
            _FAILURE_NOTE.set(None)
        return result
    _log_llm("⟳ 자가 복구", f"{first['code']}: {first['detail'][:200]} — 사유를 돌려주고 한 번 더")
    _FAILURE_NOTE.set(None)
    result = run_once(*args, repair_from=(first["raw"], first["detail"]), **kwargs)
    if result is not None:
        _FAILURE_NOTE.set(None)
        _log_llm("✓ 자가 복구 성공", first["code"])
    elif _FAILURE_NOTE.get() is None:
        _FAILURE_NOTE.set(first)
    return result


# ── 값 확인 질문 — 자기 검증 에이전트가 '틀린 값'으로 본 숫자 한 칸을 사용자에게 묻는다 ──────
_VALUE_CHECK_LABELS = {
    "/risk_management/stop_loss": ("손절 기준", "%"),
    "/risk_management/take_profit": ("익절 기준", "%"),
    "/risk_management/trailing_stop": ("트레일링 스탑", "%"),
    "/portfolio/selection_count": ("보유 종목 수", "개"),
}
_VALUE_CHECK_TOPIC = "값 확인"


def _value_check_ask(corrections: List[Dict[str, Any]], validated: Any, report: Any,
                     base_parsed: Any, final_parsed: Any, compile_user_input: str,
                     partial: bool) -> Optional[tuple]:
    """값 확인 후보 하나를 (질문, 칩, pending_ask)로 만든다. 만들 수 없으면 None.

    값은 고치지 않는다 — 요청 문장의 값과 전략의 값을 나란히 보여 주고 사용자가 고른다
    (두 번째 AI가 맞는 값을 뒤집은 2026-10-23 사고 때문에 자동 교체는 하지 않는다).
    칩은 발행 시점에 값에 결속한다(칩=값 결속 계약): 바꾸는 칩은 고친 전략을 컴파일해 달라진
    필드만, 유지 칩은 지금 값을 싣는다. 컴파일 뒤 단계가 그 필드를 손댔으면(결속값이 최종
    전략과 어긋난다) 묻지 않는다.
    """
    from strategy_conversation.compiler.strategy_compiler import StrategyCompileError
    from strategy_conversation.conversation.patch_applier import PatchError, apply_patches
    from strategy_conversation.interpreter.models import PatchOp
    from strategy_conversation.tools import call as call_tool

    for item in corrections[:1]:
        path = item["path"]
        if path in _VALUE_CHECK_LABELS:
            label, unit = _VALUE_CHECK_LABELS[path]
        else:
            role, index, _ = path.strip("/").split("/")
            spec = resolve(getattr(validated.strategy, role)[int(index)].factor)
            if spec is None:
                return None
            side = "매수" if role == "entry_conditions" else "매도"
            label, unit = f"{side} 조건 {spec.display_name} 기준값", ""
        try:
            fixed_spec = apply_patches(validated.strategy, [
                PatchOp(op="replace", path=path, value=item["proposed"])])
            fixed = call_tool(
                "compile_strategy", intent=validated.model_copy(update={"strategy": fixed_spec}),
                report=report, user_input=compile_user_input, partial=partial).parsed
        except (PatchError, StrategyCompileError, ValueError):
            return None
        base, fixed_dump, final = base_parsed.model_dump(), fixed.model_dump(), final_parsed.model_dump()
        changed = [key for key in fixed_dump if key != "description" and fixed_dump[key] != base.get(key)]
        if not changed or any(final.get(key) != base.get(key) for key in changed):
            return None
        current_text, proposed_text = f"{item['current']:g}{unit}", f"{item['proposed']:g}{unit}"
        change_chip, keep_chip = f"{label} {proposed_text}", f"{label} {current_text} 유지"
        question = (f"요청의 '{item['quote']}'와(과) 전략에 들어간 값이 달라 보여요. "
                    f"{label}: 지금 {current_text}, 요청 문장 기준 {proposed_text}. 어느 값으로 할까요?")
        _log_llm("? 값 확인 질문", f"{path}: {current_text} ↔ {proposed_text}")
        return question, [change_chip, keep_chip], {
            "question": question, "topic": _VALUE_CHECK_TOPIC, "chips": [change_chip, keep_chip],
            "chip_bindings": {change_chip: {key: fixed_dump[key] for key in changed},
                              keep_chip: {key: final[key] for key in changed}},
        }
    return None


def _with_value_check(value_ask: Optional[tuple], question: Optional[str],
                      suggestions: Optional[List[str]], priority: Optional[str],
                      pending_ask: Optional[Dict[str, Any]]) -> tuple:
    """값 확인 질문을 이번 턴 질문으로 올리고, 원래 내려던 질문은 큐로 넘긴다(한 턴에 한 질문)."""
    if value_ask is None or priority not in (None, "dag_planner", "pending_values"):
        return question, suggestions, priority, pending_ask
    new_question, chips, ask = value_ask
    if question:
        queued = ({key: pending_ask[key] for key in ("question", "topic", "chips") if key in pending_ask}
                  if pending_ask else {"question": question, "topic": None, "chips": []})
        ask["queue"] = [queued, *((pending_ask or {}).get("queue") or [])]
    return new_question, chips, "pending_values", ask


def run_primary_parse(user_input: str, *args: Any, **kwargs: Any) -> Optional[Dict[str, Any]]:
    """초기 파스의 LLM Interpreter 기본 경로 — 본체는 _run_primary_parse_once(자가 복구 1회 포함)."""
    if config.interpretation_agent_mode() == "primary" and ui_language.get_ui_language() != "en":
        # 실험 레인: 해석의 진행을 LLM이 쥔다(planner/interpretation_agent.py, 기본 off).
        from strategy_conversation.planner.interpretation_agent import run_agent_parse

        _FAILURE_NOTE.set(None)
        return run_agent_parse(user_input, kwargs.get("previous_explicit_fields"))
    return _self_repairing(_run_primary_parse_once, user_input, *args, **kwargs)


@decision_session
def _run_primary_parse_once(
    user_input: str, on_stage=None,
    previous_explicit_fields: Optional[List[str]] = None,
    repair_from: Optional[tuple] = None,
) -> Optional[Dict[str, Any]]:
    """LLM Interpreter 기본 경로 실행. 성공 시 결과 dict, 해석 실패 시 None.

    None은 "규칙 파서로 재해석하라"가 아니라 실패 보고다 — 호출부(main)는 되묻기
    (interpretation_failed)로 끝낸다(계약 § 8, 1c 폴백 차단, 2026-07-26). LLM 서버
    연결 장애는 None으로 삼키지 않고 그대로 던진다 — 인프라 장애가 "입력을 바꿔라"로
    위장되지 않게 main의 503 경로(_is_llm_connection_error)가 처리한다.

    반환: {"parsed": ParsedStrategy, "clarification_question": str|None,
           "clarification_suggestions": [str]|None, "notices": [str],
           "interpreter": 관측 메타}
    """
    from strategy_conversation.compiler.strategy_compiler import StrategyCompileError
    from strategy_conversation.interpreter.llm_strategy_interpreter import (
        InterpreterError,
        StrategyInterpreter,
    )
    from strategy_conversation.tools import call as call_tool

    if on_stage is not None:
        on_stage("thinking")
    from llm_backend import is_openrouter

    # 원문만 입력으로 받는 호출(planner-first·조건 구절 나열)은 인터프리터와 동시에 보낸다 —
    # 서로의 출력을 입력으로 받지 않으니 LLM이 보는 입출력은 순차와 같고, 결과를 합치는
    # 순서는 아래 코드가 그대로 지킨다(config.parallel_parse_enabled 주석).
    parallel = config.parallel_parse_enabled() and is_openrouter()
    # Phase 5(2026-07-28): 제어 역전 — planner가 파스 최선두에서 실행된다(Universe-first).
    # 유니버스 표현의 추출·분류·해석을 planner가 소유해, 인터프리터 sectors 필드 누락이
    # 유니버스 해석 체인 전체를 침묵시키던 '보안주' 사고를 구조적으로 차단한다.
    # 실패(None)·비활성(off/shadow)은 현행 고정 파이프라인 그대로 — 폴백 레인 보존.
    planner_first: Optional[Any] = None
    planner_future: Optional[concurrent.futures.Future] = None
    defer_planner = config.call_reduction_enabled() and config.condition_recall_enabled()
    if config.dag_planner_mode() == "primary" and not defer_planner:
        # planner-first는 유니버스 표현의 추출·해석 단계다 — 진행 표시도 그대로 알린다.
        if on_stage is not None:
            on_stage("universe")
        if parallel:
            planner_future = _start_parallel(_plan_first, user_input)
        else:
            planner_first = _plan_first(user_input)
    # Phase 4 shadow: DAG planner 관측 실행(기본 off, STRATEGY_DAG_PLANNER_MODE=shadow)
    # — 대화 턴 전체를 DAG로 계획하는 실험 레인. 비차단·응답 불변, 로그만 남긴다.
    try:
        from strategy_conversation.planner.dag_shadow import maybe_shadow_plan_dag

        maybe_shadow_plan_dag(user_input)
    except Exception:  # noqa: BLE001 — 관측 실행 실패가 파스를 깨면 안 된다
        logger.debug("dag planner shadow launch failed", exc_info=True)
    from strategy_conversation.interpreter.parse_evidence import ParseEvidence, extract_evidence

    evidence = ParseEvidence()
    evidence_future = None
    scheduled_plan = None
    phrases_future: Optional[concurrent.futures.Future] = None
    try:
        interpreter = _get_interpreter(StrategyInterpreter)
        # 주입 스텁(테스트·QA 하니스)은 chat 핸들을 갖지 않는다 — 그때는 대조 패스를 건너뛴다
        # (보조 그물이 없다고 턴의 계약이 달라지지 않는다).
        recall_chat = getattr(interpreter, "_chat", None)
        if (config.call_reduction_enabled() and config.condition_recall_enabled()
                and callable(recall_chat)):
            if parallel:
                evidence_future = _start_parallel(extract_evidence, user_input, recall_chat)
                if config.dag_planner_mode() == "primary" and defer_planner:
                    from strategy_conversation.runtime.planner_gate import plan_after_evidence

                    scheduled_plan = _start_parallel(
                        plan_after_evidence, evidence_future, user_input, _plan_first)
            else:
                evidence = extract_evidence(user_input, recall_chat)
        elif parallel and config.condition_recall_enabled() and callable(recall_chat):
            from strategy_conversation.interpreter.condition_recall import (
                extract_condition_phrases,
            )

            phrases_future = _start_parallel(extract_condition_phrases, user_input, recall_chat)
        # on_stage: 인터프리터가 스트리밍 출력의 섹션 키를 보고 유니버스→매수→매도→리스크
        # 단계 전환을 알린다(비스트리밍 chat 주입 시 자동 비활성 — 동작 동일).
        result = interpreter.interpret(user_input, on_stage=on_stage, repair_from=repair_from)
    except InterpreterError as exc:
        logger.warning("interpreter primary failed, reporting failure | err=%s",
                       str(exc)[:200])
        # 형식 실패는 모델 출력이 실린 경우뿐이다 — 모델 슬롯 미설정 같은 구성 오류도 같은 예외로
        # 오므로, 출력이 없으면 라벨을 달지 않는다(일반 안내). 자가 복구본이 또 깨지면 더 돌지 않는다.
        if getattr(exc, "raw_output", None) is not None:
            _note_failure("FORMAT", exc, None if repair_from else exc.raw_output)
        return None
    # 조건 인용 대조(LLM) — 이동평균·볼린저 조건마다 "인용이 이 조건을 말하나"를 묻는다(신고가
    # 오분류 교정·다른 설정 문구 가드의 판정 근거). 인터프리터 출력이 입력이라 동시 전송은
    # 못 하지만, planner-first가 아직 도는 동안 **메인 스레드에서** 보내 대기 시간과 겹친다
    # (병렬 풀 워커를 더 쓰지 않는다). 해당 조건이 없는 턴은 호출이 없고, 실패는 판정 없음
    # (교정·제거 안 함, quote_check 모듈 docstring).
    if evidence_future is not None:
        evidence = evidence_future.result()
    if config.dag_planner_mode() == "primary" and defer_planner and scheduled_plan is None:
        from strategy_conversation.runtime.planner_gate import settle_plain_markets

        planner_first = settle_plain_markets(result.intent, evidence)
        if planner_first is None:
            if on_stage is not None:
                on_stage("universe")
            if parallel:
                planner_future = _start_parallel(_plan_first, user_input)
            else:
                planner_first = _plan_first(user_input)
    from strategy_conversation.interpreter.check_batch import prepare_chat

    conditions_before_guards = _condition_keys(result.intent.strategy)
    bind_conditions(result.intent.strategy)
    checks = required_policy()
    required_targets = checks.conditions(result.intent, user_input)
    check_chat = (prepare_chat(result.intent, user_input, recall_chat)
                  if config.call_reduction_enabled() else recall_chat)
    quote_verdicts = _check_condition_quotes(result.intent, user_input, check_chat)
    # Resolve previously reported liquidity before checking the resulting
    # condition's measurement unit. Otherwise a rejected share-volume quote
    # can be reintroduced as a money-valued trading_value condition.
    _resolve_liquidity_exclusions(result.intent, user_input, recall_chat)
    bind_conditions(result.intent.strategy)
    required_targets = (required_targets[0], checks.conditions(result.intent, user_input)[1])
    trading_notices = _resolve_trading_value_comparisons(
        result.intent, user_input, check_chat)
    _resolve_breakout_price_basis(result.intent, user_input, check_chat)
    checks.settle(required_targets, quote_verdicts)
    # 적립식 판정(통합) — 파라미터 보정보다 먼저: 계획을 채우고 조건에 금액·상태 연산자를 달아야
    # 아래 보정(매도 선언 재배치 등)이 이 턴을 적립식으로 알아본다(2026-09-22).
    _resolve_contribution_plan(result.intent, user_input, check_chat)
    _resolve_filler_conditions(result.intent, user_input, recall_chat)
    if planner_future is not None:
        planner_first = planner_future.result()
    if scheduled_plan is not None:
        from strategy_conversation.runtime.planner_gate import settle_plain_markets

        planner_first, candidate_only = scheduled_plan.result()
        if candidate_only:
            planner_first = settle_plain_markets(result.intent, evidence)
            if planner_first is None:
                planner_first = _plan_first(user_input)
    _recover_kr_etf_product(result.intent, planner_first)
    _recover_kr_theme_group(result.intent, planner_first, user_input, recall_chat)

    from strategy_conversation.interpreter.holding_period_check import (
        recover_create_misfiled_holding_period,
    )

    repair_notices = trading_notices + recover_create_misfiled_holding_period(
        result.intent, user_input, recall_chat)
    from strategy_conversation.interpreter.relative_return_check import (
        reconcile_qualitative_return,
    )

    repair_notices += reconcile_qualitative_return(
        result.intent, user_input, recall_chat)
    from strategy_conversation.registry.capability_registry import US_MARKETS
    kr_semantic = result.intent.strategy is not None and not (
        set(result.intent.strategy.universe.markets or []) & set(US_MARKETS))
    repair_notices += _fill_deterministic_condition_params(result.intent, quote_verdicts,
                                                          semantic_authority=kr_semantic)
    if kr_semantic:
        from strategy_conversation.interpreter.semantic_reconciliation import reconcile_semantic_fields
        reconcile_semantic_fields(result.intent, user_input, recall_chat)
    _normalize_size_class_labels(result.intent)
    repair_notices += _dedupe_relative_return_against_ranking(result.intent, user_input)
    # 수익률 하한 대조 — 랭킹 전략의 'N% 이상 오른' 하한이 1차 해석에서 빠지면(위 중복 제거가 엉뚱한
    # 시장 대비 조건을 걷어낸 자리 포함) LLM에게 다시 묻는다(2026-10-26 속설 #27, 2회 중 1회 소실).
    from strategy_conversation.interpreter.return_floor_check import recover_return_floor

    recover_return_floor(result.intent, user_input, recall_chat)
    # 조건 누락 대조 패스 — 1차 해석은 조건이 여러 개 나열되면 하나를 밀어낸다(2026-08-18
    # 실측: 위치·문장 길이가 무엇이 밀릴지 정하고, 프롬프트 보강·컨텍스트 확대 모두 무효).
    # 빠진 조건을 LLM에게 다시 묻고(해석은 LLM 레인) 되살린다. 환각 가드 앞에 두어
    # 되살린 조건도 같은 출처 대조를 받게 한다.
    if (config.condition_recall_enabled() and result.intent.strategy is not None
            and callable(recall_chat)):
        from strategy_conversation.interpreter.condition_recall import (
            recover_missing_conditions,
        )

        recovered = recover_missing_conditions(
            result.intent, user_input, recall_chat,
            phrases=phrases_future.result() if phrases_future is not None else evidence.phrases,
        )
        if recovered:
            _log_llm("✓ 누락 조건 회수", ", ".join(recovered))
            # 되살린 조건도 적립 턴이면 같은 금액 판정을 받는다(그 조건에 한해 한 번 더).
            _recovered_conditions = [
                c for c in result.intent.strategy.entry_conditions if c.factor in recovered]
            # 인용 속 기간 채우기는 회수보다 먼저 돌았다 — 되살린 신고가 돌파에도 같은 규칙을
            # 적용해 인용에 적힌 기간('10일 고가 돌파')을 되묻지 않는다(2026-10-07 예시 34).
            for cond in _recovered_conditions:
                if cond.factor == "technical.breakout":
                    lookback = _explicit_breakout_lookback(cond.source_text)
                    if lookback is not None:
                        cond.parameters["lookback_period"] = float(lookback)
            _resolve_contribution_plan(result.intent, user_input, recall_chat, only=_recovered_conditions)
        from strategy_conversation.interpreter.condition_recall import recover_market_cap_bounds

        cap_bounds = recover_market_cap_bounds(result.intent, user_input, recall_chat)
        if cap_bounds:
            _log_llm("✓ 시가총액 범위 회수", ", ".join(cap_bounds))
        from strategy_conversation.interpreter.condition_recall import (
            recover_ranking_selection_percent,
        )

        selection_percent = recover_ranking_selection_percent(
            result.intent, user_input, recall_chat, result.unreflected_numbers)
        if selection_percent is not None:
            _log_llm("✓ 랭킹 상위 비율 회수", f"{selection_percent:g}%")
        # 설정 슬롯도 같은 결함을 겪는다 — "최근 1년"을 말했는데 기간만 빠져 이미 답한
        # 값을 다시 묻던 사고(2026-09-16). 기간이 빈 턴에서만 부른다(대부분은 호출 없음).
        from strategy_conversation.interpreter.condition_recall import (
            recover_backtest_period,
        )

        filled_period = recover_backtest_period(result.intent, user_input, evidence.period_chat(recall_chat))
        if filled_period:
            _log_llm("✓ 백테스트 기간 회수", filled_period)
    # 출처 인용 대조(환각 조건 가드) — 파라미터 보정 뒤, 검증 전에 뺀다(환각 조건이
    # 완결성 검증에 들어가면 지어낸 조건의 값을 사용자에게 되묻는 사고가 된다).
    repair_notices += _drop_fabricated_conditions(result.intent, user_input, quote_verdicts)
    # 순위 기준 대조 — 복합 순위에 끼운 재무 지표는 인용이 없어 위 가드가 못 본다(2026-11-29 예시 25).
    from strategy_conversation.interpreter.ranking_check import drop_unrequested_rankings

    repair_notices += drop_unrequested_rankings(result.intent, user_input, recall_chat)
    held_conditions = checks.filter_conditions(result.intent.strategy) if result.intent.strategy else []
    # 검증 전 스냅샷: capability validator는 정본 목록 밖 섹터 표현('이재명 관련주')을
    # 미지원으로 판정하며 universe.sectors에서 제거한다. term-in 해석 체인(§ 11-3)의
    # 입력은 'LLM이 뽑은 표현'이므로 제거 전 값을 보존해야 한다 — 검증 후 값을 읽으면
    # 미지 테마가 체인에 도달하지 못하고 미지원 안내로 소실된다(2026-07-26 회귀).
    pre_validation_sectors: List[str] = (
        list(result.intent.strategy.universe.sectors)
        if result.intent.strategy is not None else []
    )
    validation = call_tool("validate_intent", intent=result.intent)
    validated, report = validation.intent, validation.report
    _log_llm("✓ 검증", (
        f"status={report.status} 오류={len(report.errors)} 누락={len(report.missing_fields)} "
        f"질문={len(report.clarification_questions)} 미지원={report.unsupported_features or '[]'}"
    ))
    # UNSUPPORTED_REQUEST 오라벨 강등 — 9B가 미지원 개념이 섞인 전략 서술("파동이론
    # 기준으로 저점 잡아서 사줘")을 통째로 UNSUPPORTED_REQUEST로 밀어내는 드리프트.
    # 섀도 대조 실측(2026-08-12, r1~r3): 라벨 정의 명문화·규칙·대조 예시 세 차례
    # 프롬프트 반복으로도 15/64가 고정되지 않고 케이스만 교체됐다. 라벨과 실체(전략
    # 골격 + 구체 미지원 개념 보고)가 모순이면 실체를 따른다 — bare enum 수리·
    # workflow 불성립 NONE 강등과 같은 LLM 출력 정규화(원문을 읽지 않는다).
    # 단 종목 추천·시장 전망 등 역할 밖 **행위** 보고만 있으면 강등하지 않는다 —
    # 규제 거절을 약화시키지 않기 위한 가드(판정 입력도 LLM 출력 문자열뿐이다).
    # 판정은 인텐트의 **자체 보고**(validated.unsupported_features)를 본다 — 검증기는
    # 비전략 라벨에서 자체 보고를 리포트로 옮기지 않으므로 report 쪽은 비어 있다.
    # 전략 골격은 요구하지 않는다(실측: 골격 없이 개념 보고만 내는 형태가 다수) —
    # 골격이 없으면 빈 골격으로 진행해 "X는 지원하지 않아요 + 어떤 조건으로 할까요?"
    # 되묻기 턴이 되게 한다(조용한 실패 안내보다 정직하고 진행 가능).
    if (validated.intent == "UNSUPPORTED_REQUEST"
            and _reportable_unsupported_features(validated.unsupported_features)):
        _log_llm("⚖ 라벨 강등", (
            f"UNSUPPORTED_REQUEST+미지원 보고={validated.unsupported_features}"
            f"+골격={'있음' if validated.strategy is not None else '없음→빈 골격'}"
            " — CREATE_STRATEGY로 진행(모순 라벨 정규화)"
        ))
        validated.intent = "CREATE_STRATEGY"
        if validated.strategy is None:
            from strategy_conversation.interpreter.models import StrategySpec
            validated.strategy = StrategySpec()
        # CREATE 레인으로 재검증 — 지원 여부·완결성 검사와 자체 보고→리포트 병합이
        # 이 레인에서만 수행되므로, 재검증 없이 진행하면 미지원 안내가 소실된다.
        validation = call_tool("validate_intent", intent=validated)
        validated, report = validation.intent, validation.report
        _log_llm("✓ 재검증", (
            f"status={report.status} 오류={len(report.errors)} "
            f"질문={len(report.clarification_questions)} 미지원={report.unsupported_features or '[]'}"
        ))
    # RUN_BACKTEST 오라벨 정규화 — 조건을 서술하며 "백테스트 돌려봐"로 끝난 첫 문장을
    # RUN_BACKTEST로 라벨하면서 조건은 제대로 채운 출력(2026-11-16 실측: 조건 5개·손절·
    # 익절이 채워졌는데 비전략 라벨로 거부돼 해석 실패 안내). 생성 턴에는 실행할 기존
    # 전략이 없으므로, 조건이 채워진 RUN_BACKTEST는 라벨과 실체의 모순이다 — 실체를
    # 따른다(위 UNSUPPORTED_REQUEST 강등과 같은 LLM 출력 정규화, 원문을 읽지 않는다).
    if validated.intent == "RUN_BACKTEST" and validated.strategy is not None and (
            validated.strategy.entry_conditions or validated.strategy.exit_conditions
            or validated.strategy.ranking):
        _log_llm("⚖ 라벨 정규화", "RUN_BACKTEST+조건 있음 — CREATE_STRATEGY로 진행(모순 라벨 정규화)")
        validated.intent = "CREATE_STRATEGY"
        validation = call_tool("validate_intent", intent=validated)
        validated, report = validation.intent, validation.report
        _log_llm("✓ 재검증", (
            f"status={report.status} 오류={len(report.errors)} "
            f"질문={len(report.clarification_questions)} 미지원={report.unsupported_features or '[]'}"
        ))
    if validated.intent not in _STRATEGY_INTENTS or validated.strategy is None:
        _log_llm("↩ 실패 보고", f"전략 파이프라인 대상이 아닌 intent={validated.intent} — 되묻기로")
        logger.info("interpreter primary non-strategy intent=%s, reporting failure",
                    validated.intent)
        _note_failure("NOT_STRATEGY", validated.intent)
        return None

    # [지역 격리] /us 요청의 한국 시장 명시는 컴파일 전에 거절한다 — 검증기 오류만으로는
    # create 레인에서 표면화 경로가 없고(오류→질문 변환은 수정 레인 전용), 컴파일을
    # 지나면 한국 유니버스 전략 카드가 /us에 물질화된다(2026-08-26 실측: KOSPI200 지정이
    # PER 되묻기로 진행). 전략은 만들지 않고 거절 안내를 되묻기 채널로 낸다.
    # 거울 방향(2026-09-21 지시): KR 요청의 미국 시장 지정도 같은 자리에서 거절한다 —
    # 지나가면 미국 요청이 국내 유니버스 전략으로 조용히 바뀐다.
    _region_refusal = (_us_region_kr_market_refusal(validated)
                       or _kr_region_us_market_refusal(
                           validated, recall_chat, planner_result=planner_first))
    if _region_refusal is not None:
        from engine.nl_parser import ParsedStrategy

        return finalize_user_response({
            "parsed": ParsedStrategy(description=user_input),
            "clarification_question": _region_refusal,
            "clarification_suggestions": None,
            "clarification_priority": "region_market_unsupported",
            "notices": [],
            "interpreter": {
                "mode": "primary_region_market_refusal",
                "model_name": result.model_name,
                "prompt_version": result.prompt_version,
                "repair_attempts": result.repair_attempts,
                "llm_latency_ms": result.latency_ms,
                "validation_status": report.status,
                "confidence": validated.confidence,
            },
        })

    value_corrections: List[Dict[str, Any]] = []
    # 해석 자기 검증 에이전트 — 검증 통과본을 요청 문장과 대조해 빠진 칸을 채운다(도구 루프,
    # planner/verify_agent.py). 앞 단계들이 빼거나 보류한 조건은 다시 넣지 못하게 넘긴다.
    # 채운 것이 없거나 실패하면 원래 결과 그대로다.
    if config.verify_agent_mode() == "primary" and kr_semantic and callable(recall_chat):
        from strategy_conversation.planner.verify_agent import verify_interpretation

        verified = verify_interpretation(
            validated, report, user_input, recall_chat,
            blocked=conditions_before_guards - _condition_keys(result.intent.strategy))
        if verified is not None:
            validated, report = verified.intent, verified.report
            value_corrections = verified.corrections
            if verified.filled:
                _log_llm("✓ 자기 검증", f"빠진 칸 채움 — status={report.status}")
    notices: List[str] = initial_validation_notices(report) + repair_notices
    if checks.blocked(validated.strategy.universe):
        held_conditions += [i for i in checks.items if i["subject"] is validated.strategy.universe
                            and i["status"] != "ACCEPT"]
        validated.strategy.universe.symbols = []
        validated.strategy.universe.sectors = []
        pre_validation_sectors = []
        planner_first = None
    create_domain_ask = None
    if kr_semantic and report.errors:
        from strategy_conversation.interpreter.domain_approval import approve_domains, create_domain_candidates
        from strategy_conversation.conversation.patch_applier import apply_patches

        baseline, create_approval = create_domain_candidates(validated.strategy)
        origins = create_approval.condition_origins(validated.strategy)
        spec, _, blocked, domain_result, diagnostics, domain_questions = approve_domains(
            create_approval, baseline, validated.strategy, origins, set(),
            lambda candidate: call_tool("validate_intent", intent=candidate.model_copy(update={
                "intent": "CREATE_STRATEGY", "unsupported_features": validated.unsupported_features})),
            apply_patches)
        if blocked:
            validated, report = domain_result.intent, domain_result.report
            notices.extend(diagnostics)
            question = (domain_questions[0].question if domain_questions else
                        "보류한 조건의 값과 적용 범위를 다시 알려주시겠어요?")
            create_domain_ask = (question, None, {"question": question, "topic": "보류한 조건", "chips": []})
            if any(op["field"] == "universe" and op["group"] in blocked for op in create_approval.operations):
                pre_validation_sectors, planner_first = [], None
    notices += _preparing_notice(report)
    try:
        compiled = call_tool("compile_strategy", intent=validated, report=report,
                             user_input=user_input, partial=not report.is_valid)
        parsed, dropped = compiled.parsed, compiled.dropped
        compiled_base = parsed.model_copy(deep=True)
        pending_conditions = list(compiled.pending_conditions)
    except StrategyCompileError as exc:
        logger.warning("interpreter primary compile failed, reporting failure | err=%s", exc)
        _note_failure("COMPILE", exc, None if repair_from else getattr(result, "raw_output", None))
        return None
    _log_llm("✓ 컴파일", (
        f"{'전체' if report.is_valid else '부분'} 컴파일 — 제외 조건: {', '.join(dropped) or '없음'}"
    ))
    # 이름으로 지목된 종목이 구 사명이면 알린다(수정 레인과 같은 계약) — 요약 카드에는
    # 현재 등록명만 뜨므로, 말하지 않으면 다른 종목이 담긴 것처럼 보인다.
    notices += _renamed_symbol_notices(
        getattr(validated.strategy.universe, "symbols", None), parsed.target_symbols)
    # 레거시 파서와 동일한 결정적 보정 전체를 적용한다 — 명시적 날짜·지정 종목만 부분
    # 적용하던 시절, '최근 3년'→MA 365일 오귀속(QA 11-1), 익절 0.0001% 드롭(14-5),
    # 시총 100조→100억 단위 오류(24-2), 슬리피지 드롭(24-10) 등 인터프리터 LLM의 수치
    # 드리프트가 그대로 노출됐다. 프롬프트에 명시된 값만 덮어쓰므로 인터프리터 해석과
    # 충돌하지 않는다(레거시 LLM 폴백과 같은 계약).
    if _us_market_context(parsed) and config.prompt_overrides_enabled():
        from engine.nl_parser import _apply_prompt_overrides
        compiled_dump = parsed.model_dump()
        parsed = _apply_prompt_overrides(parsed, user_input)
        override_diff = _diff_fields(compiled_dump, parsed.model_dump())
        if override_diff:
            _log_llm("✓ 결정적 보정", "; ".join(override_diff))
    # 보정이 결정적으로 되살린 진입/청산 조건의 되묻기 질문을 지운다 — 완성 전략을 다시
    # 되묻는 사고 방지(흑자 기업 등 LLM 누락 → eps>0 필터로 복원됐는데 진입 질문 잔존).
    _prune_clarifications_filled_by_overrides(report, parsed)
    # Phase 5: planner-first 관찰값의 결정론 적용 — planner가 최선두에서 해석한
    # 유니버스(테마 상장사·학습 섹터)를 확정값으로 병합한다(관찰값에서만 채택,
    # 적용은 고정 체인과 동일한 결정론 경로 재사용).
    universe_resolutions = [] if not _us_market_context(parsed) or report._universe_findings else None
    if not _us_market_context(parsed):
        from engine.universe_pit import normalize_sector
        for term in pre_validation_sectors:
            if normalize_sector(term) in (validated.strategy.universe.sectors or []):
                remember_resolution(universe_resolutions, term, parsed, "compiled_sector", field="sector")
        if parsed.etf_theme:
            remember_resolution(universe_resolutions, parsed.etf_theme, parsed, "compiled_etf", field="etf_theme")
    planner_resolved_terms: set = set()
    planner_unresolved_terms: set = set()
    planner_applied_terms: set = set()
    if planner_first is not None:
        (planner_resolved_terms, planner_unresolved_terms,
         planner_applied_terms) = _apply_planner_first_universe(
            planner_first, parsed, notices,
            **({"resolution_evidence": universe_resolutions} if universe_resolutions is not None else {}),
        )
    # 범위 모호성(카탈로그 후보 2개 이상) 되묻기는 **결정론이 소유한다** — planner가
    # 유니버스 ask를 계획하지 않고 조건 ask로 드리프트해도('미용기기' 사고 2026-07-28)
    # 관찰된 후보가 있으면 여기서 범위 질문을 확정한다(질문 문구는 planner 유니버스
    # ask가 있으면 그것을, 없으면 고정 템플릿).
    planner_scope_question: Optional[str] = None
    planner_scope_chips: Optional[List[str]] = None
    planner_scope_terms: set = set()
    if planner_first is not None and planner_unresolved_terms:
        scope = _planner_scope_ask(planner_first, planner_unresolved_terms, pre_validation_sectors)
        if scope is not None:
            planner_scope_question, planner_scope_chips, planner_scope_terms = scope
            # 범위 질문이 나가는 표현의 미지원 안내는 지운다 — 질문이 그 표현을 다루는데
            # "반영되지 않았어요" 안내가 함께 나가면 모순.
            if _us_market_context(parsed) and report.unsupported_features:
                report.unsupported_features = [
                    f for f in report.unsupported_features
                    if not any(t and t in f for t in planner_scope_terms)
                ]
    # § 11-3 (1c′, 2026-07-26): 미해결 업종/테마 표현의 term-in 해석 체인.
    # 입력은 원문이 아니라 LLM이 universe.sectors로 뽑은 표현 중 리졸버가 못 푼 것만
    # (§ 3-2 지식 조회). 체인: KG 테마 상장사 → 검색 그라운딩 학습 → 되묻기/종결 안내.
    # 레거시 레인의 원문 스캔(apply_theme_universe·detect_unresolved_sector_clarification·
    # 파싱 전 어휘집 학습)은 off/shadow 기본 경로에만 남는다(1d 이관 대상).
    # 이 위치(미지원 프루닝·target_symbols 질문 프루닝 앞)여야 학습된 섹터·적용된 테마
    # 종목이 아래 프루닝에 반영된다.
    sector_question: Optional[str] = None
    sector_suggestions: Optional[List[str]] = None
    unresolved_sector_terms: List[str] = []
    # ETF 유니버스는 제외 — validator가 테마를 etf_theme로 승격하고 sectors를 비운다.
    if pre_validation_sectors and "ETF" not in validated.strategy.universe.markets:
        unresolved_sector_terms = _sector_terms_for_chain(pre_validation_sectors)
    # 체인 제외는 planner가 **실제로 종결한** 표현만: 해석 완료분 + 범위 질문이 나가는
    # 모호 표현. planner가 건드리고도 못 푼 나머지 표현은 반드시 체인으로 흘려보낸다 —
    # 무조건 제외하면 planner 드리프트 시 표현이 어느 레인에도 속하지 않고 증발한다
    # ('미용기기' 사고: KG에 상장사 19곳이 있는데 검색·되묻기 없이 미지원 안내만 남음).
    if planner_resolved_terms or planner_scope_terms:
        handled_keys = {
            t.replace(" ", "").lower()
            for t in (planner_resolved_terms | planner_scope_terms)
        }
        unresolved_sector_terms = [
            t for t in unresolved_sector_terms
            if t.replace(" ", "").lower() not in handled_keys
        ]
    if unresolved_sector_terms and _us_market_context(parsed):
        # [시장 격리] 미국 시장 문맥의 테마어는 US 카탈로그·KG로만 해석한다. 아래 KR
        # 체인(KG 상장사·네이버 검색 그라운딩)은 한국 시장 기계라, 여기로 흘리면 미국
        # 전략에 한국 종목이 실린다(2026-08-26 실측: /us EN "AI-Related Stock
        # Investment Strategy"가 KR 66코드 유니버스로 조립). 카탈로그 밖 표현은
        # 조용히 소실시키지 않고 되묻기로 표면화한다.
        sector_question, sector_suggestions = _resolve_sector_terms_us(
            parsed, unresolved_sector_terms, on_stage=on_stage,
        )
    elif unresolved_sector_terms:
        if config.planner_mode() == "primary":
            # Phase 3 승격(2026-07-26): 미해석 표현 구간을 planner가 담당 —
            # planner 실패는 표현 단위로 아래 고정 체인 폴백(단독 실패 지점 불가).
            sector_question, sector_suggestions = _resolve_sector_terms_planner_primary(
                parsed, unresolved_sector_terms, notices, on_stage=on_stage,
                **({"resolution_evidence": universe_resolutions} if universe_resolutions is not None else {}),
            )
        else:
            # Phase 3 shadow: mini-planner 관측 실행(기본 off, STRATEGY_PLANNER_MODE=
            # shadow) — 학습 전 상태를 관측하도록 term-in 체인보다 먼저 띄운다(비차단).
            try:
                from strategy_conversation.planner.shadow import maybe_shadow_plan

                maybe_shadow_plan(unresolved_sector_terms)
            except Exception:  # noqa: BLE001 — 관측 실행 실패가 파스를 깨면 안 된다
                logger.debug("planner shadow launch failed", exc_info=True)
            sector_question, sector_suggestions = _resolve_sector_terms_term_in(
                parsed, unresolved_sector_terms, notices, on_stage=on_stage,
                **({"resolution_evidence": universe_resolutions} if universe_resolutions is not None else {}),
            )
    # 보정·term-in 체인이 섹터를 해석했으면(검색 그라운딩 학습분·테마 상장사 적용 포함)
    # 같은 테마를 가리키는 미지원 안내도 지운다 — "'마운자로 관련주'는 반영되지 않았어요"가
    # 반영된 전략과 모순.
    if universe_resolutions is None and (parsed.sector or parsed.target_symbols) and report.unsupported_features:
        from engine.nl_parser import _extract_sector
        # 체인이 전부 해석했으면(sector_question 없음) 그 표현들의 미지원 항목도 지운다 —
        # 검증기가 걸렀던 '섹터 X'가 테마 상장사로 반영됐는데 안내가 남으면 모순.
        resolved_theme_terms = list(unresolved_sector_terms) if sector_question is None else []
        # planner-first가 유니버스로 반영한 표현도 같은 자격이다 — 그 표현은 위에서
        # 이미 체인 목록(unresolved_sector_terms)에서 빠지므로 체인 목록만 보면
        # 걸러지지 않는다. 2026-09-08 실측: '생명보험 관려주'가 생명보험 테마 상장사
        # 5곳으로 반영됐는데 "'생명보험 관려주' 조건은 지원하지 않아 전략에 반영하지
        # 못했어요" 안내가 요약 카드와 함께 나갔다(반영된 표현의 거짓 미반영 안내).
        resolved_theme_terms += sorted(planner_applied_terms)
        report.unsupported_features = [
            f for f in report.unsupported_features
            if observed_call("engine.nl_parser._extract_sector", _extract_sector, f) is None
            and not any(t and t in f for t in resolved_theme_terms)
        ]
    # ETF 테마가 반영됐으면 같은 테마를 가리키는 미지원 안내도 지운다 — 실측 사고
    # (2026-07-27): etf_theme="배당"으로 반영된 전략에 "'배당 조건'은 아직 지원되지 않아요"
    # 안내가 함께 나갔다(모델이 테마를 etf_theme와 unsupported_features 양쪽에 넣은 드리프트).
    if _us_market_context(parsed) and parsed.etf_theme and report.unsupported_features:
        theme_key = parsed.etf_theme.replace(" ", "").lower()
        report.unsupported_features = [
            f for f in report.unsupported_features
            if theme_key not in (f or "").replace(" ", "").lower()
        ]
    if parsed.target_symbols:
        # 지정 종목 전략의 청산 누락은 호출부 공유 보정(apply_single_asset_adjustments)이
        # 기간 종료 보유 안내(비차단 notices)로 처리하고 매도 조건은 진행 골격 게이트가 묻는다(FR-STR-068) —
        # 정기 리밸런싱을 추천하는 유니버스형 되묻기 질문은 지정 종목에 맞지 않아 제거한다.
        report.clarification_questions = [
            q for q in report.clarification_questions
            if q.field != "strategy.exit_conditions"
        ]

    # 종목명 오타 되묻기(term-in) — 입력은 원문이 아니라 LLM이 universe.symbols로 뽑았는데
    # 리졸버가 못 푼 표현뿐이다(계약 § 3-2). 원문 토큰을 마스터에 근접 매칭하던 레거시
    # 스캔은 "20일 고점을 넘기는 날"의 '넘기는'을 '삼기'로 오탐했다(2026-07-29).
    symbol_question, symbol_suggestions = _symbol_typo_term_in(validated.strategy, parsed, user_input)

    clarification_question, clarification_suggestions, fallback_topic = _build_clarification(
        report, validated)
    # 질문 단위 항목 — 검증 리포트 질문이 여러 개면 첫 질문만 이번 턴에 나가고
    # 나머지는 pending_ask.queue로 이월된다(한 턴에 한 질문, 2026-08-03 사용자 결정).
    clarification_items = _clarification_items(report, validated)
    clarification_priority = None
    pending_ask: Optional[Dict[str, Any]] = None
    # 결속 체인 관찰용 — 어느 게이트에서 pending_ask가 끊겼는지 이름 붙이기 위한 값들.
    ask_reject_reason: Optional[str] = None
    chips_offered: Optional[List[str]] = None
    # 슬롯 판정(engine.strategy_slots)은 provenance를 함께 본다 — 값만 보면 기본값
    # 물질화가 '이미 채워짐'이 돼 planner가 그 슬롯을 영영 묻지 않는다(FR-STR-019k).
    turn_explicit_fields = _explicit_fields(validated.strategy, previous_explicit_fields)
    if planner_scope_question is not None:
        # Phase 5: 범위 모호성 되묻기(결정론 소유) — 유니버스 범위는 모든 조건보다
        # 선행 결정 사항이라 어떤 질문보다 먼저 나간다. 칩은 관찰된 카탈로그 후보
        # 표기 그대로라 클릭 시 결정론 귀속(카탈로그 정확 일치)이 성립한다.
        clarification_question, clarification_suggestions = (
            planner_scope_question, planner_scope_chips
        )
        clarification_priority = "dag_planner"
        chips_offered = list(clarification_suggestions or [])
        pending_ask = _pending_ask_payload(
            clarification_question, clarification_suggestions, "유니버스"
        )
    elif sector_question is not None:
        # 종목 범위(유니버스/섹터)는 진입 조건보다 선행 결정 사항 — 미해결 업종 질문이
        # 조건 질문보다 우선하고, 우선순위 마커로 프론트 explicit 게이트 삼킴을 막는다
        # (레거시 sector_reask와 동일 계약).
        clarification_question, clarification_suggestions = sector_question, sector_suggestions
        clarification_priority = "sector_unresolved"
    elif symbol_question is not None:
        # 종목 범위는 조건보다 선행 결정 사항 — 조용히 전체 시장으로 강등하지 않는다.
        clarification_question, clarification_suggestions = symbol_question, symbol_suggestions
        clarification_priority = "sector_unresolved"
    elif planner_first is not None:
        # Phase 5: planner는 이 턴 최선두에서 이미 실행됐다 — 재계획 재호출 없이 그
        # ask를 소비한다. 유니버스 ask는 위 범위 되묻기(결정론)가 소유하므로 여기서는
        # 조건 슬롯 ask만, 결정론 게이트가 공백을 인정할 때 채택한다(완성 전략
        # 재질문·관찰과 모순되는 질문 방지). 채택 불가면 검증 리포트의 고정 질문 유지.
        planner_ask, ask_reject_reason = _planner_first_ask(
            planner_first, parsed, user_input, turn_explicit_fields,
            pending_conditions=pending_conditions)
        if planner_ask is not None:
            clarification_question, clarification_suggestions, dag_topic = planner_ask
            clarification_priority = "dag_planner"
            clarification_question = strategy_slots.shared_topic_question(
                dag_topic, parsed) or clarification_question
            pending_ask, clarification_suggestions = _bound_ask_with_slot_fallback(
                clarification_question, clarification_suggestions, dag_topic, parsed
            )
            chips_offered = list(clarification_suggestions or [])
            # 결속된 칩만 보인다 — 전부 탈락하면 질문은 남기고 자유 서술로 받는다.
            clarification_suggestions = pending_ask["chips"] if pending_ask else None
    # planner-first가 실패(None)한 턴의 '재계획' 분기는 제거됐다(2026-07-29). planner는
    # mode=primary인 모든 턴에서 이미 최선두로 돌기 때문에, 그 분기는 **실패한 계획을
    # 처음부터 다시 세우는 재시도 전용**이었다 — 값은 거의 못 얻으면서 LLM 턴 예산을 한 벌
    # 더 쓴다(실측: 예산 소진 → 재계획으로 planner가 한 파스에서 6회 호출, 148초 + 84초).
    # 예산 소진은 실패가 아니라 검증 리포트의 고정 질문으로 폴백하는 정상 경로다.
    # (_dag_planner_clarification 자체는 수정 턴의 재계획 _replan_next_question이 계속 쓴다.)
    # 고정 파이프라인 질문의 결속(2026-07-31). 지금까지 pending_ask는 planner 분기
    # 두 곳에서만 발행됐다 — planner가 실패하거나(예산 소진) 가드가 그 ask를 거부하면
    # (_is_filled_slot_topic) 폴백인 검증 리포트 질문에는 결속이 없었고, 사용자의 다음
    # 답변은 "어느 질문의 답인지" 근거를 잃고 일반 분류 레인으로 떨어졌다. 가드 판단은
    # 옳다 — 잃지 말아야 할 것은 **폴백의 결속**이다.
    # 미해결 업종·종목 질문(sector_unresolved)은 제외한다: 그 칩은 값이 아니라 후보
    # 표기라 값 결속 계약(_bind_chips)의 대상이 아니다.
    if pending_ask is None and clarification_priority != "sector_unresolved":
        # 한 턴에 한 질문(2026-08-03 사용자 결정 — 기준값 3개를 한 버블에 묶어 묻던 것 폐지):
        # 질문이 여러 개면 첫 질문만 이번 턴에 묻고, 나머지는 pending_ask.queue로 이월한다.
        # 답이 반영되면 칩/수정 레인이 큐에서 다음 질문을 결정론으로 발행한다
        # (_next_ask_from_queue). 칩 결속은 표면화 시점의 parsed로 계산한다.
        queued_items: List[Dict[str, Any]] = []
        if len(clarification_items) > 1:
            first = clarification_items[0]
            clarification_question = first["question"]
            clarification_suggestions = first["chips"] or None
            fallback_topic = first["topic"]
            # 슬롯 질문(청산·종목 수·리밸런싱·손절 등)은 큐에 싣지 않는다(2026-08-11
            # 사용자 지시 — "그 다음부턴 우리가 이미 가지고 있는 걸 보여주면서 슬롯을
            # 채우면 돼"). 큐가 나르는 것은 진행 골격이 묻지 않는 질문(조건 기준값·
            # 파라미터)뿐이고, 슬롯 되묻기는 답 반영 후 기존 기제(재계획 planner의 정본
            # 칩 폴백·프론트 explicit 게이트의 슬롯 박스)가 정본 문구·칩으로 잇는다 —
            # 큐의 전용 문구가 그 박스를 덮어쓰면 같은 슬롯의 되묻기가 두 벌이 된다.
            queued_items = [i for i in clarification_items[1:] if not i.get("slot")]
        chips_offered = list(clarification_suggestions or [])
        pending_ask = _pending_ask_payload(
            clarification_question, clarification_suggestions, fallback_topic, parsed
        )
        if pending_ask is not None:
            # 결속된 칩만 보인다 — planner 분기와 같은 계약.
            clarification_suggestions = pending_ask["chips"]
        elif clarification_question and queued_items:
            # 첫 질문이 무칩(지표 선택 되묻기 등)이거나 칩이 전부 결속 탈락 — 그래도
            # 질문은 하나만 낸다. 무칩 ask는 클릭 귀속 대상이 없지만 큐를 나르는
            # 그릇으로는 성립한다: 답변은 자유 서술로 수정 레인이 받고, 그 턴이 큐를
            # 이어 소비한다(_next_ask_from_queue). 종전에는 여기서 전체 질문 병합으로
            # 폴백해 한 버블에 질문 2~3개가 나갔다(2026-08-10 사용자 보고: 랭킹 지표
            # 선택+청산 질문이 한 번에 — "한 번에 한 가지만 물어봐야 한다").
            pending_ask = {
                "topic": fallback_topic, "question": clarification_question, "chips": [],
            }
        if pending_ask is not None and queued_items:
            pending_ask["queue"] = queued_items

    # 값-대기 조건의 기준값 질문은 프론트 explicit 게이트(유니버스 질문)에 밀리지 않게
    # 우선순위 마커를 붙인다(2026-08-03 사용자 결정 — "당기순이익·영업이익률이 얼마나
    # 높은 종목인지 숫자를 물어봐야지"). 이해한 조건의 값 확인이 첫 후속 질문이어야
    # 빈 전략 오독이 없다. 다른 우선순위(dag_planner·sector_unresolved)가 이미 있으면
    # 그 선행 결정(유니버스 범위)이 그대로 이긴다.
    # 변동성 산정 기간(strategy.ranking[0].lookback_days)도 같은 계약이다(2026-08-10) —
    # 방금 말한 매수 조건(변동성 랭킹)의 파라미터 확인이라, 마커 없이 내보내면 프론트
    # explicit 게이트의 시장 질문이 삼켜 영영 노출되지 않는다(실측: 질문이 안 보임).
    first_question_field = (
        report.clarification_questions[0].field if report.clarification_questions else None
    )
    if clarification_priority is None and clarification_question and (
        pending_conditions or _RANKING_LOOKBACK_FIELD_RE.fullmatch(first_question_field or "")
        # 첫 매수 비중(v16.36) — 우선순위 마커가 없으면 프론트 게이트의 골격 질문이 삼켜
        # 끝내 묻지 않았다(2026-09-28 실측: 카드에 '첫 회차 비중 미정'만 남음).
        or first_question_field == "strategy.backtest.entry_tranches.first_percent"
    ):
        clarification_priority = "pending_values"

    # 인터프리터의 unsupported_features를 **무필터로** 인용하던 안내는 폐지했다(2026-08-01,
    # 사용자 판단). LLM이 자유 서술로 쓰는 채널이라 내부 사정("unsupported_features에
    # 기록합니다")·지원되는 필드명(risk_management.stop_loss)·발화 조각이 그대로 노출됐고,
    # 정작 미지원 개념 안내는 결정론 게이트(build_unsupported_concept_notice)가 이미 낸다.
    # 2026-08-12 사용자 결정: 수정 레인의 가드(에코 오라벨·내부 식별자 치환)를 얹어
    # **목록 밖 개념 한정**으로 부활 — 아래 잔여 미지원 안내 블록 참고.
    # 조용한 누락 방지는 아래 결정론 대조(제외 조건·잔여 미지원·미반영 수치)가 담당한다.
    # 제외됐지만 질문이 다루지 않는 조건이 있으면 정직하게 알린다.
    # 이월 큐(queue)에 실린 질문은 "다음 턴에 물을 예정"이므로 다룬 것으로 친다 —
    # 안 그러면 한 턴에 한 질문 분할이 뒤 질문의 조건마다 미반영 안내를 만든다.
    if _us_market_context(parsed):
        notices.extend(pending_value_notices(
            dropped, pending_conditions, clarification_question=clarification_question,
            clarification_suggestions=clarification_suggestions, pending_ask=pending_ask, notices=notices,
        ))
        # 아래 잔여 미지원 안내가 '이미 다룬 글'을 대조할 때 같은 재료를 쓴다.
        queued_question_text = _queued_ask_text(pending_ask)
        pending_labels = {(p or {}).get("label") for p in (pending_conditions or [])}
        # ── 근사 반영 안내(LLM 신고 채널, 2026-09-10 신설) ──
        # 정확히 같은 지표가 없어 가까운 지표로 대신 반영한 조건을 사용자에게 알린다.
        # 종전에는 이 알림을 **원문 정규식**(build_unsupported_concept_notice)이 냈다 —
        # 낱말만 보고 판정하니 정확히 반영된 요청에도 "지원되지 않아요"가 붙었고(사고
        # 2026-09-10: PER로 반영된 "실적 대비 가격"), 그것은 LLM의 의미 판정을 정규식이
        # 원문을 다시 읽고 뒤집는 재심 구조였다(대원칙 1 위반). 이제 판정은 LLM이 자기
        # 출력에 적은 approximated 플래그이고, 여기서는 그 신고를 문구로 옮기기만 한다.
        notices.extend(_approximation_notices(getattr(validated, "strategy", None)))
        # ── 잔여 미지원 안내(LLM 보고 채널, 2026-08-12 부활 — 사용자 결정) ──
        # 인터프리터가 unsupported_features로 보고했지만 어떤 채널(되묻기·큐·제외 조건 안내·
        # 값 대기)도 다루지 않은 개념의 조용한 소실 방지. 2026-08-01 폐지의 원인은 채널이
        # 아니라 **무필터 인용**이었다 — 수정 레인(primary_modify_unsupported)에서 검증된
        # 가드를 그대로 얹는다: ① 발화 전체 에코 오라벨이면 침묵(기존 채널이 담당),
        # ② 내부 식별자·개념 ID는 평이화(_humanize_features).
        # [2026-09-10 이관] 종전 ③(미지원 개념 목록 34개에 매칭되면 제외 — 그 안내는 원문
        # 정규식 게이트 소관)은 폐지했다. primary 레인에서 그 게이트를 끄면서(main.py —
        # 원문 재심 구조 제거) 이 채널이 미지원 안내의 **단일 정본**이 됐다: 제외를 남겨
        # 두면 LLM이 정직하게 보고한 미지원 개념이 아무 데서도 안내되지 않는다.
        # 판정 입력은 전부 LLM 출력·자기 응답 문자열이다(라벨 정규식 매칭은
        # concepts_covered_by_pending과 같은 계약 — 원문을 읽지 않는다).
        if universe_resolutions is not None:
            assembled = assemble_sector_notices(report, parsed, universe_resolutions,
                scope_terms=planner_scope_terms if planner_scope_question is not None else ())
            notices.extend(assembled["notices"])
            report.unsupported_features = assembled["unsupported_features"]
            from observability import span
            with span("Create universe notice assembly", "chain") as trace:
                trace.local_evidence(universe_notice_decisions=assembled["decisions"])

        if report.unsupported_features and not _reported_features_echo_input(
            report.unsupported_features, user_input
        ):
            from engine.nl_parser import concepts_expressed_in_strategy

            covered_text = " ".join(
                [clarification_question or "", queued_question_text]
                + notices
                + [str(label) for label in pending_labels if label]
            )
            # 스키마 필드 경로(technical.beta 등)는 검증기가 담는 내부 식별자다 — 그
            # 조건의 탈락은 제외 조건 안내가 source_text(사용자 표현)로 이미 알리고,
            # 내부명은 노출 금지(레드팀 QA 20-5)이므로 여기서 제외한다.
            field_path_rx = re.compile(r"\b[a-z_]{2,}\.[a-z_0-9]{2,}")
            field_name_rx = _INTERNAL_FIELD_NAME_RE
            # 개념 ID 영문 표기('volatility' 등)는 사용자에게 보일 말이 아니다 — 정본
            # 한국어 라벨로 옮긴다(_humanize_features). 종전에는 결정론 게이트가 같은
            # 개념을 한국어로 안내했으므로 여기서 버렸지만, 게이트가 꺼진 지금 버리면
            # 그 개념은 어디서도 안내되지 않는다.
            # 검증을 통과해 **전략에 남은** 조건의 사용자 인용 — 같은 표현이 조건으로도
            # 반영되고 미지원으로도 보고되면(프롬프트 4-1 위반) 반영된 조건에 "반영하지
            # 못했어요"가 붙는다. 값-대기 대조와 같은 표기 포함 판정으로 걷어낸다.
            reflected_conditions = (
                list(validated.strategy.entry_conditions)
                + list(validated.strategy.exit_conditions)
            ) if validated.strategy is not None else []
            reflected_texts = [cond.source_text or "" for cond in reflected_conditions]
            if validated.strategy is not None:
                from engine.nl_parser import MacroFilter
                executable_macro = MacroFilter.executable(parsed.macro_filters)
                reflected_texts += [
                    spec.source_text or ""
                    for spec, compiled in zip(validated.strategy.macro_filters, parsed.macro_filters)
                    if compiled in executable_macro
                ]
            # 전략이 실제로 표현한 개념(랭킹으로 반영된 현금흐름·이동평균 정배열 등)은
            # 제외한다 — 결정론 게이트가 하던 '의도적 제외'의 이관분이다(판정 입력은 컴파일
            # 결과이고, 개념 대조는 LLM이 보고한 라벨 문자열에 건다).
            expressed = concepts_expressed_in_strategy(parsed, user_input)
            # 전략에 남은 랭킹이 계산 안에 이미 품은 것(재료 지표·내장 처리)의 이중 보고
            # (2026-09-21 실측 9B: pead 랭킹이 반영된 턴에 '윈저라이즈 처리'·'실적 발표일 전후
            # 초과수익률 계산'이 미지원으로 나갔다). 보고 조각 ↔ 레지스트리 대조(§ 3-2).
            from strategy_conversation.registry.indicator_registry import ranking_covers

            ranking_ids = [
                rank.metric for rank in (validated.strategy.ranking if validated.strategy else [])
            ]
            leftover_features = [
                f for f in _humanize_features(report.unsupported_features)
                if f and f not in covered_text
                and not _concept_expressed(f, expressed)
                # 값-대기 조건의 사용자 표현을 담은 이중 기입은 거짓 미반영 안내가 된다 —
                # source_text 포함 대조로 걷어낸다(2026-08-14, _covered_by_pending_texts).
                and not _covered_by_pending_texts(f, pending_conditions)
                and not _covered_by_source_texts(f, reflected_texts)
                and not _covered_by_risk_values(f, parsed)
                # 근사 반영된 조건의 인용문 **안에 든** 조각도 이중 기입이다(2026-09-13,
                # _covered_by_approximated_texts) — 근사 안내가 이미 그 문장을 다뤘다.
                and not _covered_by_approximated_texts(f, reflected_conditions)
                and not ranking_covers(f, ranking_ids)
                and not field_path_rx.search(f)
                and not field_name_rx.search(f)
            ]
            leftover_features = _drop_fragments_wrapping_others(leftover_features)
            # 무엇을 지원하지 않는지는 **항상 이름으로** 알린다(2026-09-21 사용자 지시). 종전에는
            # 25자를 넘는 조각을 "말씀하신 조건 중 일부는 지원하지 않아…"로 뭉뚱그렸는데(2026-08-12
            # 결정 — 자기 말 반 토막을 되돌려받는 안내 방지), 그러면 사용자는 **무엇이** 빠졌는지 알
            # 길이 없다(실측: "단일 매수 금액은 보유 현금의 10%를 넘지 않으며"가 27자라 일반 문구만
            # 나갔다). 짧은 이름은 종전대로 한 줄에 모으고, 긴 조각은 한 줄에 하나씩 그대로 인용한다.
            # 발화 전체를 담은 오라벨은 위 _reported_features_echo_input이 이미 걸렀다.
            named = [f for f in leftover_features if len(f) <= _QUOTED_FEATURE_MAX_LEN]
            long_fragments = [f for f in leftover_features if len(f) > _QUOTED_FEATURE_MAX_LEN]
            for names in ([", ".join(named)] if named else []) + long_fragments:
                notices.append(ui_language.msg(
                    "'{names}' 조건은 지원하지 않아 전략에 반영하지 못했어요.",
                    "The condition '{names}' is not supported, so it was not reflected in the strategy.",
                    names=names,
                ))
            if leftover_features:
                _log_llm("△ 잔여 미지원 안내", (
                    f"지목={named or '[]'} 긴조각={long_fragments or '[]'}"
                ))
    # 미반영 수치 **안내**는 폐지했다(2026-08-01, 사용자 판단) — 로그로만 남긴다.
    # 대조는 크기만 보는 수치 대조라 라벨이 맥락 없는 숫자 나열("'1, 20일' 수치는…")이 되고,
    # 정작 '월 1회 리밸런싱'·'20일 평균 거래대금'처럼 **이미 반영된** 표현이 자주 걸린다
    # (표현형이 달라 숫자가 남지 않을 뿐이다). 사용자가 무엇을 다시 말해야 하는지 알 수 없는
    # 안내라 정보값이 없다. 재요청 증거로서의 쓰임(_recall_gap → 인터프리터 재생성)은 그대로다.
    if result.unreflected_numbers:
        from strategy_conversation.validation.recall_validator import labels_absent_from

        # description은 사용자 원문 그대로라 대조 대상에서 뺀다 — 넣으면 입력에 있는 모든
        # 수치가 자기 자신과 매칭돼(원문 에코) 대조가 영구히 침묵한다.
        strategy_payload = parsed.model_dump()
        strategy_payload.pop("description", None)
        still_missing = labels_absent_from(result.unreflected_numbers, strategy_payload)
        if still_missing:
            _log_llm("△ 미반영(안내 없음)", f"{', '.join(still_missing)}")

    if held_conditions:
        old_ask = pending_ask
        clarification_question, clarification_suggestions, pending_ask = checks.question(held_conditions)
        clarification_priority = "pending_values"
        queued = list((old_ask or {}).get("queue") or [])
        if pending_conditions and old_ask and old_ask.get("question") != clarification_question:
            queued.insert(0, {k: old_ask[k] for k in ("question", "topic", "chips") if k in old_ask})
        if queued:
            pending_ask.setdefault("queue", []).extend(queued)

    elif create_domain_ask is not None:
        old_ask = pending_ask
        clarification_question, clarification_suggestions, pending_ask = create_domain_ask
        clarification_priority = "pending_values"
        if old_ask and old_ask.get("question") != clarification_question:
            pending_ask["queue"] = [{k: old_ask[k] for k in ("question", "topic", "chips") if k in old_ask}]
            pending_ask["queue"].extend(old_ask.get("queue") or [])

    if value_corrections and not held_conditions and create_domain_ask is None:
        (clarification_question, clarification_suggestions, clarification_priority,
         pending_ask) = _with_value_check(
            _value_check_ask(value_corrections, validated, report, compiled_base, parsed,
                             user_input, not report.is_valid),
            clarification_question, clarification_suggestions, clarification_priority, pending_ask)
        if (pending_ask or {}).get("topic") == _VALUE_CHECK_TOPIC:
            chips_offered = len(pending_ask["chips"])

    # 결속 체인 판정 — 되묻기로 끝나는 턴인데 pending_ask가 없으면 다음 턴의 답변은
    # 귀속 근거 없이 일반 분류 레인으로 떨어진다. 그 손실이 어느 게이트에서 났는지를
    # 남긴다(관찰 전용 — 응답도 실행도 바꾸지 않는다).
    from observability import span
    from observability.agent_trace import ask_binding_gate

    ask_gate = ask_binding_gate(
        question=clarification_question,
        priority=clarification_priority,
        chips_offered=chips_offered,
        pending_ask=pending_ask,
        planner_mode_primary=config.dag_planner_mode() == "primary",
        planner_ran=planner_first is not None,
        ask_reason=ask_reject_reason,
    )
    if ask_gate["gate"] != "no_question":
        with span("Ask 결속", "state", inputs={"question": clarification_question},
                  metadata={"ask_gate": ask_gate["gate"]}) as _trace:
            _trace.output(**ask_gate)
        if not ask_gate["bound"]:
            _log_llm("🔗 결속 소실", (
                f"gate={ask_gate['gate']} 칩={ask_gate['chips_bound']}/"
                f"{ask_gate['chips_offered']}"
                + (f" 탈락={ask_gate['chips_dropped']}" if ask_gate.get("chips_dropped") else "")
            ))

    turn_declined = list(getattr(validated.strategy, "declined", None) or []) \
        if validated.strategy is not None else []
    if report.clarification_questions:
        first = report.clarification_questions[0]
        operands = validated._unresolved_operands.get(first.field)
        if (operands and first.question == clarification_question
                and operands["source_text"] in user_input):
            pending_ask = dict(pending_ask or {}, question=first.question,
                               unresolved_condition=operands)
            pending_ask.setdefault("chips", [])
            clarification_priority = "pending_values"

    return finalize_user_response({
        **({"_notice_context": notice_context(report, validated.strategy, user_input,
            universe_resolutions, planner_scope_terms if planner_scope_question else (),
            pending_conditions, dropped)} if not _us_market_context(parsed) else {}),
        "parsed": parsed,
        "clarification_question": clarification_question,
        "clarification_suggestions": clarification_suggestions,
        "clarification_priority": clarification_priority,
        "pending_ask": pending_ask,
        "explicit_fields": turn_explicit_fields,
        # 자유 서술의 '손절 안 함'(v16.14, 2026-09-19) — 칩 거부와 같은 채널로 나른다.
        **({"declined_fields": turn_declined} if turn_declined else {}),
        # 값 미정으로 컴파일에서 제외된 조건(구조화) — parsed에는 없으므로 이 채널이
        # 없으면 프론트 요약이 빈 전략으로 보인다(2026-08-03 '당기순이익' 사고).
        "pending_conditions": pending_conditions,
        "field_states": _field_states(
            parsed, validated.strategy, report, turn_explicit_fields
        ),
        "notices": notices,
        "interpreter": {
            "mode": "primary",
            "model_name": result.model_name,
            "prompt_version": result.prompt_version,
            "repair_attempts": result.repair_attempts,
            "llm_latency_ms": result.latency_ms,
            "validation_status": report.status,
            "confidence": validated.confidence,
        },
    })


def _self_doubt_patch_fields(patches: List[Any], questions: List[Any]) -> List[str]:
    """패치 대상 필드와 인터프리터 자신의 질문 필드가 겹치는 필드 목록(형식 비교만).

    입력은 전부 LLM 구조화 출력이다 — 패치 경로("/universe/markets/0")와 질문 필드
    ("universe.markets" 또는 "strategy.universe.markets")를 정규화해 비교한다.
    """
    def _norm_path(path: str) -> str:
        parts = [p for p in (path or "").strip("/").split("/")
                 if p and not p.isdigit() and p != "-"]
        return ".".join(parts)

    def _norm_field(field: str) -> str:
        f = field or ""
        if f.startswith("strategy."):
            f = f[len("strategy."):]
        return re.sub(r"\[\d+\]", "", f)

    question_fields = {
        _norm_field(getattr(q, "field", "") or "") for q in (questions or [])
    }
    question_fields.discard("")
    overlaps: List[str] = []
    for p in patches or []:
        patch_field = _norm_path(getattr(p, "path", "") or "")
        if patch_field and any(
            patch_field == qf or patch_field.startswith(qf + ".")
            or qf.startswith(patch_field + ".")
            for qf in question_fields
        ):
            overlaps.append(patch_field)
    return overlaps



def _symbol_typo_term_in(
    strategy: Any, parsed: Any, user_input: str
) -> tuple[Optional[str], Optional[List[str]]]:
    """LLM이 종목명이라고 판정한 표현 중 리졸버가 못 푼 것만 오타 되묻기 후보로 넘긴다.

    이미 종목이 해석됐으면(target_symbols) 되묻지 않는다 — 일부만 실패한 경우는
    해석된 종목으로 진행하고, 미해석 표현은 상위의 미반영 안내가 다룬다.
    """
    if getattr(parsed, "target_symbols", None):
        return None, None
    refs = list(getattr(getattr(strategy, "universe", None), "symbols", None) or [])
    if not refs:
        return None, None
    from strategy_conversation.registry.universe_resolver import resolve_symbols

    _codes, unresolved = resolve_symbols(refs)
    if not unresolved:
        return None, None
    from engine.nl_parser import detect_symbol_typo_clarification

    return detect_symbol_typo_clarification(parsed, user_input, terms=unresolved)


def _dag_state_summary(
    parsed: Any, explicit_fields: Optional[Iterable[str]] = None,
    declined_fields: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """DAG planner에 넘길 '이미 결정된 전략 State' 요약 — 재질문 방지 근거.

    입력은 결정론 파이프라인 산출물(ParsedStrategy)이며 원문 해석이 아니다.
    신호는 타입만 요약한다(planner의 판단 근거로 충분 — 프롬프트 비대 방지).
    explicit_fields는 provenance(사용자가 실제로 말한 설정) — 없으면 기본값 물질화가
    '이미 채워짐'으로 보여 planner가 그 슬롯을 영영 묻지 않는다(FR-STR-019k).
    """
    def _signal_types(signals: Any) -> List[str]:
        types: List[str] = []
        for s in signals or []:
            t = (s.get("indicator") if isinstance(s, dict)
                 else getattr(s, "indicator", None))
            if t:
                types.append(str(t))
        return types

    summary: Dict[str, Any] = {}
    for field in ("universe", "sector", "etf_theme", "target_symbols",
                  "new_listing_only", "listing_from", "listing_to", "max_positions",
                  "rebalancing_period", "ranking_metric", "ranking_lookback_days",
                  "stop_loss_pct", "take_profit_pct", "trailing_stop_pct",
                  "hold_period_days", "backtest_period", "initial_capital"):
        value = getattr(parsed, field, None)
        if value:
            summary[field] = value
    entry_types = _signal_types(getattr(parsed, "entry_signals", None))
    exit_types = _signal_types(getattr(parsed, "exit_signals", None))
    filters = getattr(parsed, "fundamental_filters", None) or []
    if entry_types:
        summary["entry_signal_types"] = entry_types
    if exit_types:
        summary["exit_signal_types"] = exit_types
    if filters:
        summary["fundamental_filter_count"] = len(filters)
    # 골격 슬롯 충족 판정은 결정론으로 계산해 내려준다 — 9B가 원시 필드에서 추론하게
    # 두면 랭킹(ranking_metric)이 매수 조건 슬롯을 채운다는 것을 놓친다("최근 3개월
    # 수익률 상위 매수" 후 매수 조건 재질문 사고). 판정의 정본은 engine.strategy_slots
    # 하나이며, 되묻기 게이트·프론트 진행률도 같은 술어를 쓴다.
    filled_slots = strategy_slots.filled_slots(
        parsed, explicit_fields=explicit_fields, require_explicit=True,
        declined_fields=declined_fields,
    )
    summary["filled_slots"] = filled_slots
    return summary


@replay_dependency
def _dag_planner_clarification(
    user_input: str, parsed: Any, explicit_fields: Optional[Iterable[str]] = None,
    declined_fields: Optional[Iterable[str]] = None,
) -> Optional[tuple[str, Optional[List[str]], Optional[str]]]:
    """DAG planner primary — 다음 되묻기 질문·칩을 planner가 계획한다(Phase 4).

    planner 질문은 내부에서 이미 output_guard를 통과했고, 반환 후 finalize_user_response
    관문을 한 번 더 지난다. 실패(None)·예외·ask 아닌 결과는 기존 고정 질문 유지 —
    planner는 단독 실패 지점이 될 수 없다.
    반환: (질문, 칩, ask 노드의 topic) — topic은 pending_ask(칩 답변 귀속 근거)로 노출된다.
    """
    try:
        from strategy_conversation.planner.dag_planner import plan_strategy_dag
        from strategy_conversation.planner.shadow import _default_chat

        result = plan_strategy_dag(
            user_input, _default_chat(),
            state_summary=_dag_state_summary(parsed, explicit_fields, declined_fields),
        )
    except Exception:  # noqa: BLE001 — planner 장애가 파스를 깨면 안 된다(기존 질문 유지)
        logger.warning("dag planner primary 실행 실패 — 기존 질문 유지", exc_info=True)
        return None
    if result is None or result.outcome != "ask" or not result.question:
        return None
    _log_llm("? DAG planner 질문", result.question)
    return result.question, (list(result.chips) or None), result.topic


# 칩 결속에서 '값'으로 세지 않는 필드 — description은 발화 원문 보관용이라 전략을
# 바꾸지 않는다. 이 필드만 달라진 칩은 결속 실패다(무변경을 반영으로 오보고하던 구멍).
_CHIP_BINDING_IGNORED_FIELDS = frozenset({"description"})

# 확정 판정용 프로브 — 필드 ↔ (ParsedStrategy 속성, 현재값과 반드시 다른 유효 대체값).
# 대체값은 스키마가 허용하는 값 중 현재값이 아닌 것을 고른다(Literal은 다른 멤버, 수치는
# 범위 안의 다른 값). 물질화 기본값과 같은 칩을 눌렀을 때 "이 칩이 정말 이 필드를
# 그 값으로 정하는가"를 확인하는 데만 쓰인다.
_CONFIRM_PROBES: Dict[str, tuple[str, Any, Any]] = {
    strategy_slots.MAX_POSITIONS: ("max_positions", 1, 2),
    strategy_slots.REBALANCING: ("rebalancing_period", "monthly", "quarterly"),
    strategy_slots.BACKTEST_PERIOD: ("backtest_period", "1y", "3y"),
    strategy_slots.INITIAL_CAPITAL: ("initial_capital", 5_000_000.0, 30_000_000.0),
}


def _confirm_target(base: Dict[str, Any], chip_text: str, topic: Optional[str]) -> Optional[str]:
    """값을 바꾸지 않는 칩이 '현재값 확정'인지 판정한다(설계 스펙 § 7 CONFIRM).

    값이 안 바뀌는 칩에는 두 가지가 섞여 있다 — ① 엔진이 표현할 수 없는 칩(결속 실패)과
    ② **이미 물질화된 기본값과 같은 값을 가리키는 칩**이다. 둘을 구분하지 않고 전부
    떨어뜨리면, 우리가 물어놓고 화면에 보여준 그 값을 사용자가 선택할 방법이 사라진다
    (실측: "최대 몇 종목?"에서 '최대 10종목', "초기 자금?"에서 '1,000만원'이 사라짐 —
    현재값과 같다는 이유로 "표현할 수 없어 노출 제외"로 기록되고 있었다).

    구분은 프로브로 한다: 그 필드를 **현재값이 아닌 값**으로 바꿔 둔 State에 칩을 적용해
    현재값으로 되돌아오면, 그 칩은 그 필드를 그 값으로 정하는 칩이다(② 확정). 되돌아오지
    않으면 그 필드를 정하지 못하는 칩이다(① 결속 실패 — 기존대로 탈락).
    "패치가 비었으니 topic의 확정"으로 추정하지 않는 이유는, 그 추정이 아무 뜻도 결속되지
    않은 칩을 사용자 확정으로 둔갑시켜 되묻기를 삼키기 때문이다(말하지 않은 값 확정 금지).
    """
    field = strategy_slots.confirmable_field_for_topic(topic)
    probe = _CONFIRM_PROBES.get(field or "")
    if probe is None:
        return None
    from engine.nl_parser import ParsedStrategy, _apply_prompt_overrides

    attr, first, second = probe
    current = base.get(attr)
    probe_value = second if first == current else first
    try:
        after = _apply_prompt_overrides(
            ParsedStrategy.model_validate({**base, attr: probe_value}), chip_text,
            skip_signal_validation=True, preserve_universe=True,
        )
    except Exception:  # noqa: BLE001 — 프로브 실패는 확정 불가일 뿐 파스 실패가 아니다
        logger.warning("확정 칩 프로브 실패 | chip=%s field=%s", chip_text, field, exc_info=True)
        return None
    return field if getattr(after, attr, None) == current else None


def _bind_chips(
    chips: List[str], parsed: Any, topic: Optional[str]
) -> tuple[List[str], Dict[str, Dict[str, Any]], Dict[str, str], Dict[str, str]]:
    """칩이 뜻하는 State 변경을 **발행 시점에** 확정한다(칩=값 결속 계약).

    칩은 우리 agent가 만들어 보여준 열거형 선택지다 — 값은 보여주는 순간 이미 알고
    있어야 하고, 클릭은 그 값을 꺼내 쓰는 행위여야 한다(재해석 금지). 그래서
    ① 결속되는 칩만 사용자에게 보이고 ② 클릭은 여기서 저장한 값을 그대로 적용한다.
    여기서 결속하지 못한 칩은 엔진이 표현할 수 없는 조건이므로 애초에 내보내지 않는다
    (2026-07-29 사고: planner가 지어낸 '거래량 급감(전일 대비 1/2 이하) 시 매도'가
    그대로 노출됐고, 클릭하면 volume 하락은 registry에 없어 미해석 안내로 끝났다).
    미지원 개념을 언급하는 칩은 **부분 결속에 성공해도** 내보내지 않는다
    (2026-08-02 사고: '거래량 급증(전일 대비 3배) 시 매수'는 '거래량 급증'만
    volume_spike로 결속돼 필터를 통과했고, 배수 조건은 조용히 소실된 채 노출됐다 —
    칩 텍스트는 planner LLM 출력이므로 미지원 개념 검사는 결정론 레인이다).

    유니버스 범위 칩은 여기서 다루지 않는다 — 칩이 카탈로그 후보 표기 그대로라 결속이
    이미 보장돼 있고(_planner_scope_ask), 결속 시도가 테마 상장사 조회를 칩 수만큼
    반복해 발행 지연을 키운다. 클릭 시 _apply_universe_chip이 결정론으로 적용한다.

    값을 바꾸지 않는 칩 중 현재값을 그대로 가리키는 것은 탈락시키지 않고 **확정 칩**으로
    결속한다(_confirm_target, § 7 CONFIRM) — 값은 그대로 두고 상태만 PROVISIONAL →
    CONFIRMED로 올린다.
    거부 칩('손절 안 함' 등, strategy_slots.DECLINE_CHIP_FIELDS)도 값을 바꾸지 않는다 —
    값이 없는 상태를 사용자가 확정하는 것이므로 결속 대상은 값이 아니라 거부 필드다.
    반환: (보여줄 칩, {칩: {필드: 값}}, {칩: 확정 필드}, {칩: 거부 필드})."""
    if _is_universe_topic(topic):
        return list(chips), {}, {}, {}
    from engine.nl_parser import (
        ParsedStrategy, _apply_prompt_overrides, _mentioned_unsupported_concepts,
        chip_mentions_unbindable_volume_multiple,
    )

    try:
        base = ParsedStrategy.model_validate(
            parsed.model_dump() if hasattr(parsed, "model_dump") else parsed
        ).model_dump()
    except Exception:  # noqa: BLE001 — 비정상 State는 결속 없이 기존 동작 유지
        return list(chips), {}, {}, {}

    bound: List[str] = []
    bindings: Dict[str, Dict[str, Any]] = {}
    confirms: Dict[str, str] = {}
    declines: Dict[str, str] = {}
    for chip in chips:
        text = (chip or "").strip()
        if not text:
            continue
        decline_field = strategy_slots.DECLINE_CHIP_FIELDS.get(text)
        if decline_field is not None:
            # 거부 칩은 값을 바꾸지 않으므로 아래 값 대조로는 영원히 탈락한다 — 정본 표에
            # 있는 칩만 여기서 거부로 결속한다(칩=하드코딩 정본 계약).
            bound.append(text)
            declines[text] = decline_field
            continue
        method_value = strategy_slots.REBALANCE_METHOD_CHIP_VALUES.get(text)
        if method_value is not None:
            # 리밸런싱 방식 칩(FR-BT-067) — 원문 보정 파서에 방식 어휘를 넣지 않으므로
            # (원문 해석은 LLM 소관, 대원칙 1) 정본 표로 직접 결속한다.
            bound.append(text)
            bindings[text] = {"rebalance_method": method_value}
            continue
        touch_patch = (strategy_slots.bollinger_touch_chip_patch(text, base)
                       or strategy_slots.volume_ratio_chip_patch(text, base)
                       or strategy_slots.vwap_period_chip_patch(text, base)
                       or strategy_slots.market_index_return_chip_patch(text, base))
        if touch_patch is not None:
            # 볼린저 하단 터치 인정 기간 칩(v16.39) — 값 대기 조건은 parsed에 없으므로 정본 표가
            # 신호 전체를 추가하는 패치로 결속한다(원문 보정 파서에 어휘를 넣지 않는다).
            bound.append(text)
            bindings[text] = touch_patch
            continue
        portfolio_patch = strategy_slots.portfolio_chip_patch(text, base)
        if portfolio_patch is not None:
            # 시장 국면·역비중 기간 칩(v16.14) — 정본 표로 직접 결속한다(원문 보정 파서에
            # 어휘를 넣지 않는다, 리밸런싱 방식 칩과 같은 계약).
            bound.append(text)
            bindings[text] = portfolio_patch
            continue
        capital_value = strategy_slots.CAPITAL_CHIP_VALUES.get(text)
        if capital_value is not None:
            # 달러 초기 자본 칩(미국 전략) — 원화 보정 파서는 "$10,000" 표기를 읽지
            # 못하므로 정본 표로 직접 결속한다(거부 칩과 같은 하드코딩 정본 계약).
            bound.append(text)
            bindings[text] = {"initial_capital": capital_value}
            continue
        unsupported = _mentioned_unsupported_concepts(text)
        if chip_mentions_unbindable_volume_multiple(text):
            # 거래량 배수는 엔진(v16.10)이 지원하지만 이 결속기는 배수를 옮기지 못한다 —
            # '거래량 급증'만 부분 결속된 채 배수가 사라지는 칩은 노출하지 않는다.
            unsupported = list(unsupported) + ["volume_multiple(결속 불가)"]
        if unsupported:
            _log_llm("↩ 칩 노출 제외",
                     f"칩 '{text}' 미지원 개념 언급({', '.join(unsupported)}) — 부분 결속 여부와 무관")
            continue
        try:
            after = _apply_prompt_overrides(
                ParsedStrategy.model_validate(base), text,
                skip_signal_validation=True, preserve_universe=True,
            ).model_dump()
        except Exception:  # noqa: BLE001 — 결속 실패는 칩 탈락이지 파스 실패가 아니다
            logger.warning("칩 결속 실패 — 칩 제외 | chip=%s", text, exc_info=True)
            continue
        patch = {
            key: value for key, value in after.items()
            if key not in _CHIP_BINDING_IGNORED_FIELDS and base.get(key) != value
        }
        if not patch:
            confirm_field = _confirm_target(base, text, topic)
            if confirm_field is not None:
                _log_llm("✓ 확정 칩 결속", f"칩 '{text}' = 현재값 — {confirm_field} 확정용으로 노출")
                bound.append(text)
                confirms[text] = confirm_field
                continue
            _log_llm("↩ 칩 결속 실패", f"칩 '{text}' 값 미결속 — 표현할 수 없어 노출 제외")
            continue
        bound.append(text)
        bindings[text] = patch
    return bound, bindings, confirms, declines


def _next_ask_from_queue(
    pending_ask: Optional[Dict[str, Any]], parsed: Any,
    explicit_fields: Optional[Iterable[str]] = None,
) -> Optional[tuple[str, Optional[List[str]], str, Optional[Dict[str, Any]]]]:
    """직전 ask의 이월 질문 큐에서 다음 질문 하나를 꺼내 발행한다(한 턴에 한 질문).

    답이 이미 반영된 항목은 건너뛴다 — 조건 임계값 질문은 metric이 parsed의 재무 필터에
    있으면, 슬롯 질문은 그 슬롯이 채워졌으면(자유 서술로 큐보다 앞서 답한 경우 재질문 방지).
    칩 결속은 표면화 시점의 최신 parsed로 계산한다(발행 시 확정 계약). 결속이 안 되면
    질문만 내보내고 자유 서술로 받는다(결속 안 되는 칩 노출 금지 — 다음 답변은 수정
    인터프리터가 처리). 큐가 없거나 전부 기충족이면 None — 재계획 폴백.

    반환: (질문, 노출 칩, 우선순위 마커, pending_ask). 우선순위는 pending_values —
    프론트 explicit 게이트(유니버스 질문)가 이월 질문을 삼키지 않게 한다.
    """
    queue = list((pending_ask or {}).get("queue") or [])
    while queue:
        item = queue.pop(0)
        question = str(item.get("question") or "").strip()
        if not question:
            continue
        metric = item.get("metric")
        # 밴드('중형주' = 시총 하한+상한)는 같은 지표의 질문이 둘이다 — 하한을 답했다고
        # 상한 질문을 '기충족'으로 건너뛰면 상한이 조용히 사라진다(2026-09-14). 항목에
        # 방향이 실려 있으면 같은 방향의 필터가 있을 때만 기충족이다.
        direction = str(item.get("direction") or "")
        if metric and any(
            getattr(f, "metric", None) == metric
            and (not direction or str(getattr(f, "operator", "") or "").startswith(direction))
            for f in (getattr(parsed, "fundamental_filters", None) or [])
        ):
            continue  # 답이 이미 반영된 조건 — 재질문 금지
        topic = item.get("topic")
        if topic and _is_filled_slot_topic(topic, parsed, explicit_fields):
            continue  # 큐보다 앞서 자유 서술로 채워진 슬롯 — 재질문 금지
        chips = [c for c in (item.get("chips") or []) if isinstance(c, str) and c.strip()]
        ask = _pending_ask_payload(question, chips or None, topic, parsed)
        if ask is None:
            # 무칩·결속 탈락 질문이어도 남은 큐는 잃지 않는다(한 턴에 한 질문 유지) —
            # 초기 파스의 무칩 첫 질문과 같은 계약: 질문만 내보내고 자유 서술로 받되,
            # 큐는 이 ask에 실어 다음 턴이 이어 소비한다.
            ask = {"topic": topic, "question": question, "chips": []}
        if queue:
            ask["queue"] = queue
        _log_llm("→ 이월 질문 발행", f"'{question[:60]}' (남은 큐 {len(queue)}개)")
        return question, (ask["chips"] or None), "pending_values", ask
    return None


def _pending_ask_payload(
    question: Optional[str], chips: Optional[List[str]], topic: Optional[str],
    parsed: Any = None,
) -> Optional[Dict[str, Any]]:
    """planner ask를 프론트가 다음 턴에 에코할 pending_ask로 만든다(FR 칩 답변 귀속).

    previous_coach_text(FR-STR-019e)와 같은 무상태 컨텍스트 에코 계약 — 백엔드는
    세션을 들지 않고, 프론트가 이 blob을 다음 파스 요청에 그대로 실어 보낸다.
    칩이 없는 질문은 에코해도 결정론 귀속(정확 일치)이 성립하지 않으므로 내지 않는다.
    parsed가 주어지면 칩을 값에 결속해(_bind_chips) 결속된 칩만 싣는다 — 호출자는
    payload["chips"]를 사용자에게 보일 칩 목록의 정본으로 삼아야 한다.
    """
    if not question or not chips:
        return None
    if parsed is None:
        return {"topic": topic, "question": question, "chips": list(chips)}
    bound, bindings, confirms, declines = _bind_chips(list(chips), parsed, topic)
    if not bound:
        return None
    payload = {
        "topic": topic, "question": question, "chips": bound,
        "chip_bindings": bindings,
    }
    if confirms:
        # 값이 아니라 상태만 올리는 칩(§ 7 CONFIRM) — chip_bindings와 섞으면 무변경
        # 패치가 되어 '반영 없음'으로 떨어진다. 채널을 나눠 클릭 시 확정으로 처리한다.
        payload["chip_confirms"] = confirms
    if declines:
        # '안 함' 칩 — 값이 아니라 거부를 남긴다(같은 이유로 별도 채널).
        payload["chip_declines"] = declines
    return payload


# 병렬 파스 전용 풀 — 파스 한 번이 워커 둘(planner-first·조건 구절 나열)을 호출 동안만 쓴다.
_PARALLEL_POOL = concurrent.futures.ThreadPoolExecutor(
    max_workers=8, thread_name_prefix="parse-parallel",
)


def _start_parallel(fn: Callable[..., Any], *args: Any) -> concurrent.futures.Future:
    """fn을 병렬 풀에서 돌린다. 요청 컨텍스트(취소 토큰·trace 부모·진행 표시)를 복사해
    넘긴다 — contextvar는 스레드를 건너가지 않아, 빠뜨리면 '대화 종료'가 이 호출을 못 끊고
    trace에서도 span이 떨어져 나간다."""
    return _PARALLEL_POOL.submit(contextvars.copy_context().run, fn, *args)


@replay_dependency
def _plan_first(user_input: str) -> Optional[Any]:
    """Phase 5 제어 역전(2026-07-28) — 파스 최선두에서 대화 턴을 DAG로 계획한다.

    인터프리터보다 먼저 실행되어 유니버스 표현의 추출·분류·해석(Universe-first,
    CONCEPT 후보 되묻기 포함)을 planner가 소유한다. 실패는 전부 None — 현행 고정
    파이프라인이 그대로 담당한다(planner는 단독 실패 지점이 될 수 없다)."""
    try:
        from strategy_conversation.planner.dag_planner import plan_strategy_dag
        from strategy_conversation.planner.shadow import _default_chat

        result = plan_strategy_dag(user_input, _default_chat())
    except Exception:  # noqa: BLE001 — planner 장애가 파스를 깨면 안 된다(폴백)
        logger.warning("planner-first 실행 실패 — 고정 파이프라인 폴백", exc_info=True)
        return None
    if result is not None:
        executed_tools = [e.node.tool for e in result.executed.values()
                          if e.node.type == "tool"]
        _log_llm("▶ planner-first", (
            f"outcome={result.outcome} 도구={executed_tools or '없음'} "
            f"턴={result.llm_turns} ({result.latency_ms}ms)"
        ))
    return result


def _is_filled_slot_topic(
    topic: Optional[str], parsed: Any, explicit_fields: Optional[Iterable[str]] = None,
    declined_fields: Optional[Iterable[str]] = None,
) -> bool:
    """ask의 topic이 이미 채워진 골격 슬롯을 가리키는가(결정론 판정).

    dag_planner 내부 가드(채워진 슬롯 ask 건너뛰기)와 동일 계약 — topic↔슬롯 라벨의
    공백 무시 비교뿐이며 의미 판단은 없다. 내부 가드만으로는 부족한 이유: planner-first
    (Phase 5)는 인터프리터보다 **먼저** 실행돼 state_summary가 없다(filled_slots가 빈
    상태로 계획한다). 그래서 채워진 슬롯 판정은 파스 결과가 존재하는 채택 시점,
    즉 여기서 한 번 더 해야 한다.
    """
    normalized = (topic or "").replace(" ", "")
    if not normalized:
        return False
    filled = {
        slot.replace(" ", "")
        for slot in strategy_slots.filled_slots(
            parsed, explicit_fields=explicit_fields, require_explicit=True,
            declined_fields=declined_fields,
        )
    }
    return normalized in filled


def _is_universe_topic(topic: Optional[str]) -> bool:
    """유니버스 범위 ask 판정 — 9B가 '유니버스 범위'처럼 topic을 변주하는 실측 드리프트
    때문에 정확 일치가 아니라 포함으로 본다(표기 정규화 — 의미 판단 없음)."""
    return "유니버스" in (topic or "")


def _planner_observations(result: Any) -> List[tuple[str, Dict[str, Any]]]:
    """실행된 tool 노드·자동 에필로그의 (표현, 관찰값) 목록(실행 순서 보존)."""
    observations: List[tuple[str, Dict[str, Any]]] = []
    for entry in result.executed.values():
        if entry.node.type == "tool" and entry.observation is not None:
            observations.append(
                ((entry.node.args or {}).get("text") or "", entry.observation))
    for step in result.auto_steps:
        observations.append(
            ((step.get("args") or {}).get("text") or "", step.get("observation") or {}))
    return observations


def _ambiguous_candidate_terms(result: Any) -> Dict[str, List[str]]:
    """표현별 카탈로그 후보 — **사용자에게 물어야 하는** 표현만 담는다(결정론 판정 근거).

    두 경우가 여기 들어온다(둘 다 "우리가 고를 수 없다"는 같은 결론이다):
      ① 후보 2개 이상 — 범위가 갈리는 표현('보안주' → 정보/물리)
      ② 후보 1개인데 **표기가 다른** 표현 — 이름 안에 글자가 들어 있을 뿐이다
         ('2차전지' → '2차전지 장비'는 장비만으로 좁히는 것이고, '종목' → '철강
         주요종목'은 아예 무관하다). 표기 동일성 후보 1개('ESS' → '전력저장장치(ESS)')
         만 확인 없이 확정한다.
    ②는 2026-09-10 사고의 수정이다 — '후보 1개=범위가 갈리지 않음'이라는 규칙이
    부분 문자열 일치까지 자동 확정으로 밀어 넣었다(planner 프롬프트·수정 레인은 원래
    확인을 받으라고 명시하고 있었다 — 코드만 어긋나 있었다)."""
    ambiguous: Dict[str, List[str]] = {}
    for term, obs in _planner_observations(result):
        term = (term or "").strip()
        raw = [c for c in (obs.get("candidates") or [])
               if isinstance(c, dict) and c.get("term")]
        candidates = [c["term"] for c in raw]
        if not term or not candidates:
            continue
        if len(candidates) >= 2 or not raw[0].get("exact"):
            ambiguous[term] = candidates
    return ambiguous


def _us_region_kr_market_refusal(validated: Any) -> Optional[str]:
    """/us 요청(표시 언어 en)이 한국 시장을 명시했으면 거절 안내 문구, 아니면 None.

    판정 입력은 LLM 구조화 출력(universe.markets)과 요청 메타(언어)뿐이다 — 원문을
    읽지 않는다. 문구는 capability_validator의 지역 오류와 같은 내용(값 없는 고정
    문구지만 검증 오류 채널은 문자열이 합류·조립돼 프론트 사전 키와 어긋나므로
    ui_language.msg로 양언어를 백엔드에서 확정한다)."""
    if ui_language.get_ui_language() != "en":
        return None
    strategy = getattr(validated, "strategy", None)
    if strategy is None:
        return None
    from strategy_conversation.registry.capability_registry import US_MARKETS

    kr_named = set(strategy.universe.markets) - set(US_MARKETS)
    if not kr_named:
        return None
    _log_llm("⛔ 지역 격리", f"한국 시장 지정 거절: {sorted(kr_named)}")
    return ui_language.msg(
        "이 서비스는 미국 시장 전용입니다 — 한국 시장(코스피·코스닥·국내 ETF) "
        "백테스트는 한국 서비스에서 이용할 수 있어요. 미국 유니버스(S&P500·"
        "나스닥100·나스닥·다우·미국 전체·미국 ETF) 중 하나로 진행해 주세요.",
        "This service covers US markets only — Korean markets (KOSPI, KOSDAQ, "
        "Korean ETFs) are available on the Korean service. Please choose a US "
        "universe: S&P 500, Nasdaq-100, Nasdaq, Dow 30, the entire US market, "
        "or US ETFs.",
    )


def _is_etf_expression(term: str) -> bool:
    """LLM이 뽑은 표현이 ETF 상품 표현인가 — classify_universe와 같은 표기 표지를 쓴다."""
    from strategy_conversation.tools.catalog import _ETF_MARKERS

    key = (term or "").replace(" ", "").lower()
    return any(marker in key for marker in _ETF_MARKERS)


def _recover_kr_etf_product(intent: Any, planner_result: Any) -> Optional[str]:
    """KR 요청의 ETF 상품 표현을 국내 ETF 상품 키워드(etf_theme)로 옮긴다. 옮겼으면 키워드.

    2026-09-21 실측(120B): "매월 첫 거래일마다 S&P500 ETF를 100만 원씩…"에 인터프리터는
    실행마다 세 형태를 냈다 — markets=["ETF"]+symbols=["S&P500 ETF"](미해석 안내) /
    markets=["ETF"]뿐(표현 소실) / markets=["US_ETF"]. 어느 쪽도 etf_theme을 채우지 않아
    국내 ETF 1,384개 전체가 대상이 되거나 미국 요청으로 거절됐다. 국내에는 그 상품이
    상장돼 있다(상품명에 'S&P500' 52개·'나스닥' 33개). planner-first는 같은 턴에 3회 모두
    "S&P500 ETF"를 뽑아 ETF로 분류했다 — 그 관찰값으로 빈 칸을 채운다(/us 티커 소실을
    _apply_designated_symbol로 복구한 것과 같은 계약: 프롬프트는 이 층에서 수렴하지 않는다).

    계약: 입력은 planner LLM이 뽑은 표현과 그 분류 관찰값, 확정은 국내 ETF 마스터 대조
    (universe_pit.etf_theme_keyword — 명부에 걸리지 않으면 아무것도 하지 않는다). 원문은
    읽지 않는다. 인터프리터가 etf_theme을 이미 채웠으면 그 값이 이기고(planner 표현은 보지
    않는다) 시장 토큰만 맞춘다. 표현이 둘 이상이면 고르지 않는다. 한국 주식 시장(코스피
    등)이 함께 지정된 턴은 건드리지 않는다.

    markets의 미국 토큰을 'ETF'로 옮기는 근거: KR 레인의 ETF 칸은 국내 상장 상품이다
    (UniverseSpec.etf_theme 설명이 '미국 ETF'→키워드 '미국'을 명시) — 미국 티커(SPY)나
    "미국 주식"은 ETF 상품 표현이 아니어서 여기 오지 않고 지역 가드가 거절한다."""
    if ui_language.get_ui_language() == "en":
        return None
    strategy = getattr(intent, "strategy", None)
    if strategy is None:
        return None
    from engine.universe_pit import etf_theme_keyword
    from strategy_conversation.registry.capability_registry import US_MARKETS

    if set(strategy.universe.markets) - set(US_MARKETS) - {"ETF"}:
        return None
    if strategy.universe.etf_theme:
        # 인터프리터가 키워드를 직접 적은 턴 — 그 값이 이긴다(네 번째 실측 형태:
        # markets=["US_ETF"] + etf_theme="S&P500"). 표지가 붙어 있으면("S&P500 ETF") 떼고,
        # 국내 명부에 걸릴 때만 시장 토큰을 국내 ETF로 맞춘다.
        terms = [strategy.universe.etf_theme]
        keyword = etf_theme_keyword(strategy.universe.etf_theme)
        if keyword is None:
            return None
    else:
        terms = [
            term.strip()
            for term, obs in (_planner_observations(planner_result)
                              if planner_result is not None else [])
            if obs.get("universe_type") == "ETF" and not obs.get("canonical") and term.strip()
        ]
        keywords = {kw for kw in (etf_theme_keyword(t) for t in terms) if kw}
        if len(keywords) != 1:
            return None
        keyword = keywords.pop()
    if strategy.universe.markets == ["ETF"] and strategy.universe.etf_theme == keyword:
        return None  # 이미 제자리
    before = list(strategy.universe.markets)
    strategy.universe.markets = ["ETF"]
    strategy.universe.etf_theme = keyword
    # 인터프리터가 같은 표현을 지정 종목 칸에도 적었으면 걷는다 — 남기면 상품 키워드로
    # 반영해 놓고 "종목으로 인식되지 않아" 안내가 함께 나간다.
    strategy.universe.symbols = [
        s for s in (strategy.universe.symbols or [])
        if not (isinstance(s, str) and _is_etf_expression(s) and etf_theme_keyword(s) == keyword)
    ]
    _log_llm("✓ 국내 ETF 상품 복구", (
        f"표현 {terms} → etf_theme='{keyword}' (markets {before}→['ETF'])"
    ))
    return keyword


def _us_market_unspecified(user_input: str, term: str, chat: Any) -> bool:
    """사용자가 관련주 대상의 시장을 말하지 않았는가 — 말하지 않았을 때만 국내에서 찾는다.

    2026-10-21 사용자 지시: "'미국' 시장 관련주라고 명확하게 말하지 않으면 항상 국내 주식시장에서
    관련주를 찾는다." 인터프리터의 markets=["US"]는 회사 국적만 보고도 붙으므로 근거가 못 된다 —
    명시 여부는 전용 판정(us_market_explicit_check, LLM)이 정한다. 표현이 시장 접두('미국 …'·
    'US …')를 달고 있으면 판정 없이 명시로 본다(catalog._classify_universe의 미국 표지 규칙).
    판정 실패는 False — 미국 요청을 조용히 국내 전략으로 바꾸지 않고 지역 가드에 맡긴다."""
    if term.replace(" ", "").lower().startswith(("미국", "us")):
        return False
    if not callable(chat):
        return False
    from strategy_conversation.interpreter.us_market_explicit_check import (
        check_us_market_explicit,
    )

    return check_us_market_explicit(user_input, term, chat) == "NOT_SPECIFIED"


def _recover_kr_theme_group(
    intent: Any, planner_result: Any, user_input: str = "", chat: Any = None,
) -> Optional[str]:
    """KR 생성 턴: '…관련주' 표현이 국내 테마로 풀렸고 사용자가 미국을 말하지 않았으면 미국 시장 토큰을 걷는다.

    2026-10-21 실측: "스페이스x 관련주 전략을 만들어줘"에 인터프리터는 markets=["US"]
    +sectors=["스페이스x"]를 냈고, 지역 가드 ①이 "한국 주식시장만 지원"으로 거절했다.
    같은 턴의 planner는 "스페이스x 관련주"를 뽑아 CONCEPT으로 분류했고 국내 테마
    카탈로그('스페이스X' 14곳)를 찾았다 — 국내에 그 관련주 테마가 있다.
    _recover_kr_etf_product와 같은 계약이다(프롬프트는 이 층에서 수렴하지 않는다).

    계약: 입력은 planner LLM이 뽑은 표현과 도구 관찰값(국내 테마 상장사 조회), 범주 접미
    ('관련주') 판정은 표기 대조, 미국 시장 명시 여부는 LLM 판정(_us_market_unspecified)이다.
    접미 없는 회사명('스페이스X 전략')은 미국 종목 요청이므로 여기 오지 않는다(2026-10-02 사용자
    결정). 한국 시장이 함께 지정됐거나, 미국 토큰이 없거나, 국내 테마 표현이 하나가 아니면
    불개입. 미국 종목 지정(symbols)은 건드리지 않는다 — 그쪽은 지역 가드 ②가 본다.

    수정 턴에는 이 복구가 없다 — 수정 턴의 시장 패치는 시장 범위 판정(patch_scope_check.
    market_patch_scope_verdict, LLM)이 사용자가 그 시장을 명시했을 때만 남기고 나머지는 기존
    시장으로 되돌린다(같은 지시를 이미 지킨다, 2026-10-21 실측 "스페이스x 관련주로 바꿔줘")."""
    if ui_language.get_ui_language() == "en":
        return None
    strategy = getattr(intent, "strategy", None)
    if strategy is None:
        return None
    from engine.universe_pit import has_group_suffix
    from strategy_conversation.registry.capability_registry import US_MARKETS

    markets = set(strategy.universe.markets or [])
    if not markets or markets - set(US_MARKETS):
        return None
    terms = {
        term.strip()
        for term, obs in (_planner_observations(planner_result)
                          if planner_result is not None else [])
        if term.strip() and has_group_suffix(term) and obs.get("found") and obs.get("companies")
    }
    if len(terms) != 1:
        return None
    term = terms.pop()
    if not _us_market_unspecified(user_input, term, chat):
        return None
    before = list(strategy.universe.markets)
    strategy.universe.markets = []
    _log_llm("✓ 국내 관련주 테마 복구", f"표현 '{term}' → 국내 테마 (markets {before}→[])")
    return term


KR_ONLY_MARKET_REFUSAL = (
    "죄송합니다. 현재 저는 한국 주식시장만 지원하고 있습니다.\n\n"
    "코스피·코스닥에 상장된 종목으로 같은 규칙의 전략을 만들어 드릴까요?"
)


def _kr_region_us_market_refusal(
    validated: Any, chat: Any = None, only_terms: Optional[List[str]] = None,
    planner_result: Any = None,
) -> Optional[str]:
    """KR 요청(표시 언어 ko)이 미국 시장을 대상으로 했으면 거절 안내 문구, 아니면 None.

    /us의 거울이다(_us_region_kr_market_refusal) — 지역 서비스 분리 원칙상 KR 레인은
    한국 시장 전용이고, 미국 요청을 조용히 국내 유니버스로 바꿔 진행하지 않는다.
    2026-09-21 실측: "매월 첫 거래일마다 S&P500 ETF를 100만 원씩"이 markets=["ETF"]
    (한국 ETF)로 조립돼 국내 ETF 전략이 나갔다.

    판정 근거 셋 — 앞의 둘은 결정론, 마지막 하나만 LLM이다(원문은 읽지 않는다):
      ① LLM이 고른 시장 enum ∩ US_MARKETS
      ② LLM이 종목으로 뽑은 표현을 registry가 **미국 티커로 푼** 경우('애플'·'SPY')
      ③ registry가 못 푼 표현의 시장을 LLM에게 물어(market_region_check) 미국이라는 답
    ③의 입력은 LLM이 뽑은 짧은 문자열이며, 실패·모름은 판정 없음(거절하지 않는다).

    planner_result: planner-first의 분류 관찰값도 ①②의 근거로 본다(생성 레인) — 관찰값이
    미국 시장 코드면 ①, 미국 티커면 ②다.

    **ETF 상품 표현은 거절 대상이 아니다**(2026-09-21 사용자 정정): "S&P500 ETF"·"나스닥
    ETF"는 국내에 상장된 상품을 말한다(명부 실측 52개·33개). 첫 구현은 이 표현을 ③에 올려
    미국 상품으로 거절했는데 전제가 틀렸다 — 그 표현은 이 가드보다 앞에서
    _recover_kr_etf_product가 국내 ETF 상품 키워드로 옮긴다.

    only_terms: ③의 대상을 이번 턴에 새로 들어온 표현으로 좁힌다(수정 레인 — 이월된
    표현은 자기 턴에서 이미 판정됐다). None이면 미해석 표현 전부가 대상이다."""
    if ui_language.get_ui_language() == "en":
        return None
    strategy = getattr(validated, "strategy", None)
    if strategy is None:
        return None
    from strategy_conversation.registry.capability_registry import US_MARKETS

    from engine.universe_pit import is_us_symbol

    us_named = set(strategy.universe.markets) & set(US_MARKETS)
    us_codes: List[str] = []
    for term, obs in (_planner_observations(planner_result) if planner_result is not None else []):
        kind, canonical = obs.get("universe_type"), obs.get("canonical")
        if kind == "MARKET" and canonical in US_MARKETS:
            us_named.add(canonical)
        elif kind == "SINGLE_STOCK" and canonical and is_us_symbol(str(canonical)):
            us_codes.append(str(canonical))
    if us_named:
        _log_llm("⛔ 지역 격리", f"미국 시장 지정 거절: {sorted(us_named)}")
        return KR_ONLY_MARKET_REFUSAL
    refs = [s for s in (strategy.universe.symbols or []) if isinstance(s, str) and s.strip()]
    unresolved: List[str] = []
    if refs:
        from strategy_conversation.registry.universe_resolver import resolve_symbols

        codes, unresolved = resolve_symbols(refs)
        us_codes += [c for c in codes if is_us_symbol(c)]
    if us_codes:
        _log_llm("⛔ 지역 격리", f"미국 종목 지정 거절: {sorted(set(us_codes))}")
        return KR_ONLY_MARKET_REFUSAL
    # ETF 상품 표현은 ③의 대상이 아니다 — KR 레인의 ETF는 국내 상장 상품이다("S&P500 ETF"·
    # "나스닥 ETF"는 국내에 상장돼 있다, _recover_kr_etf_product).
    terms = [t for t in unresolved
             if (only_terms is None or t in only_terms) and not _is_etf_expression(t)]
    if not terms:
        return None
    from strategy_conversation.interpreter import market_region_check

    verdicts = market_region_check.check_markets(terms, chat) if callable(chat) else None
    if verdicts is None or any(verdicts.get(term) not in ("KR", "US", "OTHER") for term in terms):
        required_note("region", strategy.universe, "UNRESOLVED", "universe",
                      {"terms": terms, "classification": verdicts})
    if verdicts is None:
        _log_llm("△ 종목 시장 판정 실패", f"{terms} — 판정 없음으로 진행(거절하지 않음)")
        return None
    us_terms = sorted(t for t, market in verdicts.items() if market == "US")
    if us_terms:
        _log_llm("⛔ 지역 격리", f"미국 상품 표현 거절: {us_terms}")
        required_note("region", strategy.universe, "REJECT", "universe",
                      {"terms": terms, "classification": verdicts})
        return KR_ONLY_MARKET_REFUSAL
    # Region classification alone cannot resolve these still-unknown symbols.
    required_note("region", strategy.universe, "UNRESOLVED", "universe",
                  {"terms": terms, "classification": verdicts, "canonical_symbols": []})
    return None


def _us_market_context(parsed: Any) -> bool:
    """이 전략이 미국 시장 문맥인가 — parsed.universe(컴파일 확정값) ∩ US_MARKETS.

    /us 요청은 시장 미언급이어도 컴파일 기본값이 미국이므로(strategy_compiler —
    지역이 곧 언어) 여기 걸린다. 테마·업종 해석 체인의 KR/US 분기가 이 판정 하나를
    공유한다."""
    from strategy_conversation.registry.capability_registry import US_MARKETS

    return bool(set(getattr(parsed, "universe", None) or []) & set(US_MARKETS))


def _resolve_sector_terms_us(
    parsed: Any, unresolved_terms: List[str], on_stage=None,
) -> tuple[Optional[str], Optional[List[str]]]:
    """미국 시장 문맥의 미해결 테마어 — US 카탈로그·KG + 공시 검색 그라운딩으로 해석한다.

    KR 체인(_resolve_sector_terms_term_in)과 같은 반환 계약: 전부 해석되면
    (None, None), 아니면 (되묻기 질문, 칩 없음 — 무칩 ask). 체인은 ① US 카탈로그·
    시드·학습 오버레이 조회 → ② SEC 공시 전문검색 그라운딩(us_term_grounding —
    후보 정본 조인 + LLM 소속 심사 + 최소 구성 게이트)이고, 둘 다 실패하면 되묻는다.
    KR KG·네이버 검색 그라운딩은 한국 시장 기계라 여기서 부르지 않는다(시장 격리) —
    US 그라운딩은 소스가 미국 공시라 같은 자리에 서도 한국 종목이 실리지 않는다.

    축은 셋이다: 분류(GICS 필터) → 테마(카탈로그·시드·학습) → 회사 앵커('X 관련주').
    회사 앵커는 테마 색인이 회사명을 의도적으로 제외하기 때문에 필요한 별도 축이다."""
    from engine.universe_pit import resolve_us_company_related, resolve_us_theme

    still_unresolved: List[str] = []
    for term in unresolved_terms:
        # [축 순서] 분류(정본) → 카탈로그·시드 테마 → 공시 학습. 업종 이름이면 업종
        # 분류가 답한다 — 실측(2026-08-27): 시드의 산업형 테마는 표본 수준이라
        # 'airlines' 4곳 vs 분류 18곳, 'restaurants' 5곳 vs 54곳, 'semiconductors'
        # 20곳 vs 72곳이다. 카탈로그 테마는 분류가 표현할 수 없는 것(AI 반도체·
        # 빅테크·GLP-1)을 위해 남는다.
        if _apply_us_industry(parsed, term):
            continue
        if _apply_us_theme_companies(parsed, term):
            parsed.universe_source = "theme_catalog"
            _log_llm("✓ US 테마 상장사",
                     f"'{term}' → 지정 종목 {len(parsed.target_symbols)}곳")
            continue
        if _apply_us_company_related(parsed, term, on_stage=on_stage):
            continue
        # 검증기(capability_validator)가 같은 축으로 이미 확정했으면 재적용 불필요다
        # (지정 종목 보유 시 _apply_us_* 는 불개입 계약이라 False를 돌려준다). 축마다
        # 이 가드를 두지 않으면 유니버스는 붙어 있는데 "찾지 못했어요" 되묻기가 함께
        # 나간다 — 회사 앵커 축을 추가하며 실측한 모순이다(2026-08-27).
        already = getattr(parsed, "theme_universe", None)
        resolved = resolve_us_theme(term)
        if resolved is not None and already == resolved[0]:
            continue
        _related = resolve_us_company_related(term)
        if _related is not None and already == _related[0]:
            continue
        if _ground_us_theme_term(parsed, term, on_stage=on_stage):
            continue
        still_unresolved.append(term)
    if not still_unresolved:
        return None, None
    _log_llm("? US 테마 되묻기", f"미해결 표현: {', '.join(still_unresolved)}")
    question = ui_language.msg(
        "'{terms}'은(는) 아직 미국 테마 카탈로그에서 찾지 못했어요. 다른 테마로 "
        "바꾸거나, S&P500·나스닥100 같은 지수 유니버스로 진행해 주시겠어요?",
        "I couldn't find '{terms}' in the US theme catalog yet. Could you try a "
        "different theme, or use an index universe like the S&P 500 or Nasdaq-100?",
        terms=", ".join(still_unresolved),
    )
    return question, None


@replay_dependency
def _apply_us_theme_companies(parsed: Any, term: str) -> bool:
    """US 테마 카탈로그 정본이면 구성 티커를 '테마 유래 지정 종목'으로 적용한다.

    apply_theme_companies(KR KG)의 US 카탈로그 판 — 같은 계약(지정 종목 + 출처 표기,
    이미 지정 종목이 있으면 불개입). 입력은 LLM/planner가 뽑은 짧은 표현이다(§ 3-2).
    """
    if getattr(parsed, "target_symbols", None):
        return False
    from engine.universe_pit import resolve_us_theme

    theme = resolve_us_theme(term)
    if theme is None:
        return False
    theme_name, theme_symbols = theme
    parsed.target_symbols = list(theme_symbols)
    parsed.sector = None
    parsed.theme_universe = theme_name
    parsed.universe_source = "theme_catalog"
    return True


@replay_dependency
def _apply_us_company_related(parsed: Any, term: str, on_stage=None) -> bool:
    """'X 관련주'(X=미국 상장사)를 관계 기업 집합으로 전개한다(FR-STR-074 ⑦, 2026-08-27).

    테마 축과 나란한 **회사 앵커 축**이다 — 미국 지식그래프는 회사명을 테마 별칭에서
    의도적으로 제외하므로('company:' 노드 격리), 이 레인이 없으면 'nvidia 관련주'는
    테마로도 단일 종목으로도 서지 못하고 표현이 사라진다(2026-08-27 사고).

    순서는 테마 축과 같다: ① 학습 오버레이 결정론 조회 → ② SEC 공시 그라운딩. 관계
    목록의 근거는 기업 자신의 연차보고서 기술이므로 객관적 사실이지 추천이 아니다.
    실패는 False — 조용한 확정 없이 호출부의 되묻기가 표면화한다."""
    if getattr(parsed, "target_symbols", None):
        return False  # 이미 지정 종목이 있으면 불개입(_apply_us_theme_companies와 동일)
    from engine.universe_pit import has_group_suffix, resolve_us_company_related

    if not has_group_suffix(term):
        return False  # 범주 접미가 없으면 이 축이 아니다(단일 종목 지정 소관)
    related = resolve_us_company_related(term)
    if related is None:
        try:
            from engine.us_term_grounding import ground_us_company_related
            from strategy_conversation.planner.shadow import _default_chat

            def _searching() -> None:
                if on_stage is not None:
                    on_stage("searching")

            related = ground_us_company_related(term, _default_chat(), on_search=_searching)
        except Exception:  # noqa: BLE001 — 그라운딩 실패가 파스를 깨면 안 된다
            logger.debug("us company-related grounding failed | term=%r", term, exc_info=True)
            return False
        finally:
            if on_stage is not None:
                on_stage("thinking")
    if related is None:
        return False
    label, symbols = related
    parsed.target_symbols = list(symbols)
    parsed.sector = None
    parsed.theme_universe = label
    parsed.universe_source = "company_related"
    _log_llm("✓ US 관련주 앵커", f"'{term}' → '{label}' 지정 종목 {len(symbols)}곳")
    return True


@replay_dependency
def _apply_us_industry(parsed: Any, term: str) -> bool:
    """분류(GICS 섹터·산업) 표현이면 미국 업종 **필터**로 확정한다(FR-STR-074 ⑩).

    [축 구분, 2026-08-27] 분류는 정본이라 결정론 조회로 끝나고, 유니버스에 교집합으로
    적용된다 — 테마처럼 종목 목록으로 전개하지 않는다(전개하면 지수 선택과 조합할 수
    없고 명부가 큰 섹터는 세울 수조차 없다). 정상 경로에서는 컴파일러가 이미 채우므로
    여기는 planner 관찰값 등 컴파일러가 보지 못한 표현의 보완이다."""
    from engine.universe_pit import us_industry_label

    label = us_industry_label(term)
    if label is None:
        return False
    if {"ETF", "US_ETF"} & set(getattr(parsed, "universe", None) or []):
        # ETF 유니버스에는 업종 필터가 성립하지 않는다 — ETF는 여러 기업을 묶은
        # **상품**이라 GICS 분류가 없다(정본이 us-etf-master.json이고 종목 정본이
        # 아니다). 교집합이 항상 공집합이라 전략이 조용히 0종목이 된다(실측
        # 2026-08-27: US_ETF 31종 × 'Aerospace & Defense' → 0). 검증기는 ETF일 때
        # sectors를 etf_theme로 승격하며 비우므로, 이 체인만이 필터를 붙일 수 있는
        # 자리다. 적용하지 않고 미해결로 남겨 되묻기가 표면화한다(조용한 공집합 금지).
        _log_llm("· ETF×업종 미적용", f"'{term}' → '{label}' (ETF엔 업종 분류가 없다)")
        return False
    if getattr(parsed, "us_industry", None) == label:
        return True  # 컴파일러가 이미 확정 — 중복 적용 불필요
    if getattr(parsed, "us_industry", None):
        return False  # 다른 업종이 이미 확정돼 있으면 덮어쓰지 않는다
    parsed.us_industry = label
    parsed.universe_source = "industry"
    _log_llm("✓ US 업종 필터", f"'{term}' → '{label}'")
    return True


@replay_dependency
def _ground_us_theme_term(parsed: Any, term: str, on_stage=None) -> bool:
    """카탈로그 밖 테마어를 SEC 공시 전문검색으로 학습해 지정 종목으로 적용한다.

    한국 체인의 검색 그라운딩(_ground_sector_term)과 같은 자리·같은 계약이다 —
    실패는 조용한 확정이 아니라 False(되묻기 소관)이고, 그라운딩 예외가 파스를 깨지
    않는다. 소스는 미국 공시(EDGAR)라 한국 종목이 섞일 경로가 없다(시장 격리)."""
    if getattr(parsed, "target_symbols", None):
        return False  # 이미 지정 종목이 있으면 불개입(_apply_us_theme_companies와 동일)
    try:
        from engine.us_term_grounding import ground_us_theme
        from strategy_conversation.planner.shadow import _default_chat

        def _searching() -> None:
            if on_stage is not None:
                on_stage("searching")

        grounded = ground_us_theme(term, _default_chat(), on_search=_searching)
    except Exception:  # noqa: BLE001 — 그라운딩 실패가 파스를 깨면 안 된다
        logger.debug("us theme grounding failed | term=%r", term, exc_info=True)
        return False
    finally:
        if on_stage is not None:
            on_stage("thinking")
    if grounded is None:
        return False
    theme_name, theme_symbols = grounded
    parsed.target_symbols = list(theme_symbols)
    parsed.sector = None
    parsed.theme_universe = theme_name
    parsed.universe_source = "theme_learned"
    _log_llm("✓ US 테마 공시 학습",
             f"'{term}' → '{theme_name}' 지정 종목 {len(theme_symbols)}곳")
    return True


def _classification_reflected(
    parsed: Any, universe_type: str, canonical: Optional[str]
) -> bool:
    """분류기가 낸 유니버스 판정이 실제 전략에 반영돼 있는가(값 대조뿐).

    planner 관찰값을 '해석 완료'로 인정할지의 판정이다. 대조는 확정값끼리만 한다 —
    사용자 원문을 다시 읽지 않는다(계약 § 판정 기준). 정본 표기가 없는 판정
    (canonical=None인 ETF 등)은 해당 축이 채워졌는지만 본다."""
    def _sector_values() -> List[str]:
        raw = getattr(parsed, "sector", None)
        if isinstance(raw, str):
            return [raw]
        return [s for s in (raw or []) if isinstance(s, str)]

    if universe_type == "SINGLE_STOCK":
        return bool(canonical) and canonical in (getattr(parsed, "target_symbols", None) or [])
    if universe_type == "MARKET":
        return bool(canonical) and canonical in (getattr(parsed, "universe", None) or [])
    if universe_type == "SECTOR":
        # 테마는 종목으로, 분류는 업종 필터로, 한국 섹터는 sector로 착지한다 — 축마다
        # 착지점이 다르므로 canonical이 어느 축에 들어갔는지를 모두 본다.
        return bool(canonical) and (
            canonical in _sector_values()
            or canonical == getattr(parsed, "us_industry", None)
            or canonical == getattr(parsed, "theme_universe", None)
        )
    if universe_type == "ETF":
        return bool(getattr(parsed, "etf_theme", None)) or bool(
            {"ETF", "US_ETF"} & set(getattr(parsed, "universe", None) or [])
        )
    return True


def _apply_designated_symbol(
    parsed: Any, term: str, universe_type: str, canonical: Optional[str]
) -> bool:
    """분류기가 확정한 **지정 종목**을 전략에 결정론으로 적용한다(2026-08-27).

    해석기가 상품 티커를 유니버스 칸에 넣어버리는 드리프트의 결정론 복구다 — 실측:
    "Buy DIA when …"이 markets=["US_ETF"](미국 ETF 전체)로 파스돼 **상품 하나가 전체
    유니버스로 벌어졌다**. 프롬프트로는 수렴하지 않는다(규칙을 옮길 때마다 이기는
    티커만 바뀌는 시소 — 4.8/4.9/변형 C 실측). 반면 결정론 층은 답을 이미 알고 있다:
    planner가 뽑은 짧은 표현을 classify_universe가 정본 registry로 SINGLE_STOCK +
    티커까지 확정해 둔다. 그 관찰값을 쓰기만 하면 된다.

    계약은 다른 적용기(_apply_us_theme_companies 등)와 같다 — 입력은 LLM이 뽑은 표현,
    확정은 정본 registry, **이미 지정 종목이 있으면 불개입**(테마 전개·사용자 지목과
    섞지 않는다). 원문은 읽지 않는다.
    """
    if universe_type != "SINGLE_STOCK" or not canonical:
        return False
    from engine.universe_pit import has_group_suffix

    if has_group_suffix(term):
        # 범주 접미가 붙은 표현('X 관련주')을 한 종목으로 좁히지 않는다 — 분류기가
        # 드리프트해 SINGLE_STOCK을 내더라도(A1 가드가 정상이면 CONCEPT이다) 여기서
        # 적용하면 2026-08-27 사고를 그대로 되살린다: 'nvidia 관련주' 유니버스가
        # NVDA 한 종목으로 조용히 좁혀진다. 집합 표현은 해석 체인 소관이다.
        return False
    if getattr(parsed, "target_symbols", None):
        return False
    parsed.target_symbols = [canonical]
    return True


# 업종 해석 안내의 식별 구간. 입력은 우리가 만든 안내 문구이므로(사용자 원문 아님)
# 표기만 보고 결정되는 정규화다 — [대원칙 1]의 해석 레인이 아니다.
_SECTOR_NOTICE_RE = re.compile(r"'[^']+' 업종 관련으로 해석했어요")


def sector_notice_already_present(notices: Iterable[str], candidate: str) -> bool:
    """candidate와 같은 업종을 알리는 안내가 이미 notices에 있는지 본다."""
    match = _SECTOR_NOTICE_RE.search(candidate)
    if match is None:
        return False
    return any(match.group(0) in n for n in notices)


def _append_sector_notice(notices: List[str], sector: str, text: str) -> None:
    """같은 업종으로 해석했다는 안내는 한 턴에 한 번만 싣는다.

    한 요청에서 표현이 여러 개 잡히면('nvidia 관련주'와 'nvidia') 각 표현이 따로 해석돼
    같은 업종 안내가 그만큼 반복됐다(2026-08-29 사용자 보고: '반도체' 안내 2회). 표현이
    다를 뿐 사용자가 얻는 정보는 같으므로 먼저 나간 것만 남긴다 — 해석·병합 자체는 그대로다.
    """
    if any(f"'{sector}' 업종 관련으로 해석했어요" in n for n in notices):
        return
    notices.append(text)


def _apply_planner_first_universe(
    result: Any, parsed: Any, notices: List[str], resolution_evidence=None
) -> tuple[set, set, set]:
    """planner-first 도구 관찰값을 결정론으로 parsed에 병합한다(관찰값에서만 채택).

    적용은 고정 체인과 동일한 결정론 경로(apply_theme_companies·_merge_learned_sector)
    재사용 — planner의 역할은 실행 흐름 계획이고 확정값 채택 규칙은 기존 계약 그대로다.
    범위 후보가 2개 이상인 표현은 planner ask 여부와 무관하게 자동 적용을 차단한다 —
    범위 되묻기는 결정론(_planner_scope_ask)이 항상 표면화하므로, 여기서 적용하면
    '보안주'에 '보안' 테마를 조용히 적용하면서 범위 질문이 함께 나가는 모순이 생긴다
    (실측 사고 2026-07-28 — 조용한 확정 금지는 결정론이 지킨다).
    반환: (해석된 표현, 미해결 표현 — 모호 표현은 범위 되묻기, 나머지는 term-in 체인
    소관, 유니버스에 **실제 반영된** 표현). 세 번째 값은 '반영하지 못했어요' 안내의
    프루닝 근거다 — 해석 완료(resolved)에는 반영할 필드가 없는 NOT_UNIVERSE 판정도
    섞여 있어 그것으로 안내를 지우면 진짜 미지원 개념까지 침묵한다."""
    from engine.nl_parser import apply_theme_companies

    resolved: set = set()
    unresolved: set = set()
    applied: set = set()
    ambiguous_terms = _ambiguous_candidate_terms(result)
    # 사용자가 고르기를 기다리는 후보 표기 자체도 적용 대상이 아니다 — planner가 질문
    # 대신 후보 이름으로 테마를 조회해 버리면(자기 선택) 되묻기와 적용이 한 턴에 공존한다.
    # 이 표기는 사용자 표현이 아니라 우리 카탈로그 라벨이므로 미해결 목록에도 넣지 않는다
    # (해석해야 할 표현은 원 표현이고, 그것은 이미 unresolved에 있다).
    pending_choice = {
        (c or "").replace(" ", "").lower()
        for cands in ambiguous_terms.values() for c in cands
    }
    # 미국 시장 문맥 판정 — 아래 루프에서 테마·업종 해석 체인을 US 카탈로그로 한정한다.
    from strategy_conversation.registry.capability_registry import US_MARKETS

    _us_ctx = bool(set(getattr(parsed, "universe", None) or []) & set(US_MARKETS))
    for term, obs in _planner_observations(result):
        term = (term or "").strip()
        if not term:
            continue
        if term in ambiguous_terms:
            # 범위 질문이 나가는 표현 — 사용자가 고르기 전까지 어떤 해석도 확정하지 않는다
            unresolved.add(term)
            continue
        if term.replace(" ", "").lower() in pending_choice:
            continue
        if term in resolved:
            unresolved.discard(term)
            continue
        # MARKET/SECTOR/SINGLE_STOCK/ETF 분류는 인터프리터가 원래 필드(universe·
        # sector·target_symbols)로 표현하므로 여기서 병합할 것이 없다 — **다만 실제로
        # 표현됐는지 확인한다.** 확인 없이 완료로 도장을 찍던 종전 계약은 두 컴포넌트가
        # 서로 "상대가 했겠지"로 어긋나는 순간 표현을 통째로 삼켰다(2026-08-27 사고:
        # 'nvidia Related Stock'을 분류기가 SINGLE_STOCK NVDA로 읽어 완료 처리했는데
        # 인터프리터는 sectors에 담았고 검증기가 그것을 지워, 되묻기도 안내도 없이
        # 미국 전체 유니버스만 남았다). 반영이 없으면 미해결로 남겨 해석 체인·되묻기가
        # 표면화한다 — 조용한 소실 금지.
        _utype = obs.get("universe_type")
        if _utype == "NOT_UNIVERSE":
            # 유니버스 표현이 아니라는 판정 자체가 결론이다(지표 조건 구 오라우팅
            # 백스톱) — 반영할 필드가 없으므로 확인 대상이 아니다.
            resolved.add(term)
            unresolved.discard(term)
            continue
        if _utype not in (None, "CONCEPT"):
            if _classification_reflected(parsed, _utype, obs.get("canonical")):
                resolved.add(term)
                applied.add(term)
                remember_resolution(resolution_evidence, term, parsed, "planner_first",
                    field={"MARKET": "universe", "SECTOR": "sector", "SINGLE_STOCK": "target_symbols",
                           "ETF": "etf_theme"}.get(_utype))
                unresolved.discard(term)
            elif _apply_designated_symbol(parsed, term, _utype, obs.get("canonical")):
                _log_llm("✓ 지정 종목 복구",
                         f"'{term}' → {obs.get('canonical')} (해석기 미반영분 결정론 적용)")
                resolved.add(term)
                applied.add(term)
                remember_resolution(resolution_evidence, term, parsed, "planner_first")
                unresolved.discard(term)
            else:
                _log_llm("· 분류 미반영",
                         f"'{term}' {_utype}({obs.get('canonical')}) — 전략에 없어 해석 체인으로")
                unresolved.add(term)
            continue
        if _us_ctx:
            # 미국 시장 문맥: 테마 해석은 US 카탈로그(정본 registry)만 쓴다. 아래 KR
            # KG·업종 근사 체인은 한국 시장 기계라, 여기로 흘리면 미국 전략에 한국
            # 종목이 실린다(2026-08-26 실측: EN 입력 "semiconductor"→'반도체' 업종
            # 병합→KG 소속 전개로 한국 66코드가 target_symbols에 주입 — capability
            # validator의 혼합 제거 가드는 universe.symbols만 보므로 이 채널을 못
            # 막는다). 카탈로그 미스는 미해결로 남긴다 — 되묻기·미지원 안내 채널이
            # 표면화한다(조용한 소실 금지, KR 폴백 확정보다 정직하다).
            _us_theme = _apply_us_theme_companies(parsed, term)
            if _us_theme:
                _log_llm("✓ planner-first US 테마",
                         f"'{term}' → 지정 종목 {len(parsed.target_symbols)}곳")
                resolved.add(term)
                applied.add(term)
                remember_resolution(resolution_evidence, term, parsed, "planner_first")
                unresolved.discard(term)
            else:
                unresolved.add(term)
            continue
        if obs.get("found") and obs.get("companies"):
            # 적용 안내는 사용자 notices에 싣지 않는다(2026-08-02 사용자 지시 —
            # 요약 카드가 유니버스를 이미 표시, 반환 문구는 적용 신호 전용).
            if observed_call("engine.nl_parser.apply_theme_companies", apply_theme_companies, parsed, term):
                _log_llm("✓ planner-first 테마",
                         f"'{term}' → 지정 종목 {len(parsed.target_symbols)}곳")
                resolved.add(term)
                applied.add(term)
                remember_resolution(resolution_evidence, term, parsed, "planner_first")
                unresolved.discard(term)
                continue
        if obs.get("sector"):
            # 업종 근사보다 테마 상장사가 우선한다 — 채택 규칙은 planner가 어떤 노드를
            # 계획했는지와 무관하게 고정 체인·미해결 체인과 동일해야 한다. 2026-08-24
            # '블랙핑크' 사고 2차: 학습된 업종 근사가 kg_resolve_sector에 히트하자
            # 9B DAG가 테마 조회 노드를 생략한 턴에서 '관련주'가 업종 전체(미디어/엔터
            # 수십 곳)로 확정됐다. 테마 조회는 결정론 지식 조회(~ms)라 여기서 보충한다.
            if observed_call("engine.nl_parser.apply_theme_companies", apply_theme_companies, parsed, term):
                _log_llm("✓ planner-first 테마",
                         f"'{term}' → 지정 종목 {len(parsed.target_symbols)}곳(업종 근사 대체)")
                resolved.add(term)
                applied.add(term)
                remember_resolution(resolution_evidence, term, parsed, "planner_first")
                unresolved.discard(term)
                continue
            if _term_is_applied_theme(parsed, term):
                resolved.add(term)
                applied.add(term)
                remember_resolution(resolution_evidence, term, parsed, "applied_theme_same_canonical")
                unresolved.discard(term)
                continue
            _merge_learned_sector(parsed, obs["sector"])
            _log_llm("✓ planner-first 섹터", f"'{term}' → 섹터 '{obs['sector']}'")
            _append_sector_notice(
                notices, obs["sector"],
                f"'{term}'은(는) '{obs['sector']}' 업종 관련으로 해석했어요. "
                "다른 업종을 원하시면 말씀해 주세요.",
            )
            resolved.add(term)
            applied.add(term)
            remember_resolution(resolution_evidence, term, parsed, "planner_first_sector", field="sector")
            unresolved.discard(term)
            continue
        unresolved.add(term)
    # 후보 1개 표현의 해석 완료 전파(2026-08-02 감사 #3 #4 후속): 'ESS'의 후보 조회가
    # '전력저장장치(ESS)' 하나를 냈고 그 정본 표기가 (에필로그 테마 조회로) 해석
    # 완료됐으면, 원 표현 'ESS'도 완료다. 전파하지 않으면 원 표현이 term-in 체인으로
    # 흘러 kg_resolve_sector가 섹터를 **또** 병합한다 — 같은 표현의 이중 해석(테마
    # 60곳 + 섹터)이자 Artifact 근거 대조를 STALE로 오염시키는 원인(실측).
    resolved_keys = {t.replace(" ", "").lower() for t in resolved}
    applied_keys = {t.replace(" ", "").lower() for t in applied}
    for term, obs in _planner_observations(result):
        term = (term or "").strip()
        candidates = [
            c.get("term") for c in (obs.get("candidates") or [])
            if isinstance(c, dict) and c.get("term")
        ]
        if (term and term in unresolved and len(candidates) == 1
                and str(candidates[0]).replace(" ", "").lower() in resolved_keys):
            resolved.add(term)
            unresolved.discard(term)
            # 정본 표기가 유니버스에 반영됐으면 원 표현도 반영된 것이다(같은 전파).
            if str(candidates[0]).replace(" ", "").lower() in applied_keys:
                applied.add(term)
                inherit_resolution(resolution_evidence, term, candidates[0])
    return resolved, unresolved, applied


def _planner_scope_ask(
    result: Any, unresolved_terms: set, chosen_terms: Iterable[str] = ()
) -> Optional[tuple[str, List[str], set]]:
    """카탈로그 후보 되묻기의 결정론 확정 — 범위 선택(후보 2개 이상)과 범위 확인
    (표기가 다른 후보 1개, 2026-09-10)을 함께 소유한다.

    판정은 관찰값(후보 목록·표기 동일성)으로만 한다 — planner가 유니버스 ask를
    계획했는지에 의존하지 않는다('미용기기' 사고 2026-07-28: planner가 조건 ask로 드리프트하면
    모호 표현이 어느 레인에도 속하지 않고 증발했다). 질문 문구는 planner의 유니버스
    ask가 있으면 재사용(이미 output_guard 통과), 없으면 고정 템플릿. 칩은 항상
    관찰된 카탈로그 후보 표기 그대로다(9B 칩 지어내기 드리프트 차단 — 후보 표기여야
    칩 클릭의 결정론 귀속이 성립한다).
    반환: (질문, 칩, 질문이 다루는 표현들) | None(모호 표현 없음).

    chosen_terms: 인터프리터가 universe.sectors로 이미 고른 표현. planner가 그 표현을
    줄여 조회한 후보 목록에 그 표현이 표기 그대로 들어 있으면 범위는 이미 정해진 것이다
    (2026-11-27 뉴스 무인 실행: '보안주(정보)'를 planner가 '보안주'로 조회해 정보/물리
    범위를 되물었다). 비교 대상은 LLM 출력과 카탈로그 표기뿐이다(원문 미사용)."""
    ambiguous = _ambiguous_candidate_terms(result)
    key = lambda t: str(t).replace(" ", "").lower()  # noqa: E731
    chosen = {key(t) for t in chosen_terms if t}
    scope_terms = {t for t in unresolved_terms if t in ambiguous
                   and not any(key(c) in chosen for c in ambiguous[t])}
    if not scope_terms:
        return None
    chips: List[str] = []
    for term in sorted(scope_terms):
        chips.extend(c for c in ambiguous[term] if c not in chips)
    if len(scope_terms) == 1 and len(chips) == 1:
        # 범위 확인 — 후보가 하나지만 표기가 달라 "이게 맞나요"를 묻는다. planner의
        # 일반 유니버스 질문("어떤 업종을 대상으로?")을 재사용하면 칩 하나와 어긋나므로
        # 이 경우만 전용 문구를 쓴다(수정 레인 _resolve_theme_change와 같은 계약·문형).
        term = next(iter(scope_terms))
        return ui_language.msg(
            "'{term}'은(는) '{cand}' 테마로 정리되어 있어요. 이 범위로 진행할까요?",
            "'{term}' is catalogued as the '{cand}' theme. Shall we use that scope?",
            term=term, cand=chips[0],
        ), chips, scope_terms
    if result.outcome == "ask" and _is_universe_topic(result.topic) and result.question:
        question = result.question
    else:
        term_label = ", ".join(f"'{t}'" for t in sorted(scope_terms))
        # 값(표현)이 섞인 질문이라 프론트 사전으로 못 옮긴다 — ui_language.msg 레인.
        question = ui_language.msg(
            "{terms}의 범위를 어떻게 정할까요?", "How should we scope {terms}?", terms=term_label,
        )
    return question, chips, scope_terms


def _planner_first_ask(
    result: Any, parsed: Any, user_input: str = "",
    explicit_fields: Optional[Iterable[str]] = None,
    pending_conditions: Optional[List[Dict[str, Any]]] = None,
) -> tuple[Optional[tuple[str, Optional[List[str]], Optional[str]]], Optional[str]]:
    """planner-first가 표면화한 조건 슬롯 ask의 채택 판정(결정론 게이트가 최종 권한).

    유니버스 범위 ask는 _planner_scope_ask(결정론)가 소유하므로 여기서는 다루지
    않는다. 조건 슬롯 ask는 결정론 게이트(detect_incomplete_backtest_conditions)가
    공백을 인정할 때만 채택한다 — planner 계획이 인터프리터 해석 결과와 모순되면
    (이미 채워진 슬롯 재질문 등) 게이트가 이긴다. 채택 불가는 None(검증 리포트
    고정 질문 유지).

    반환: (ask, 거부 사유). 채택되면 (ask, None), 거부되면 (None, 사유) — 사유는
    관찰 계층(ask_binding_gate)이 "왜 결속이 없나"를 이름 붙이는 데 쓴다. 거부가 전부
    None 하나로 뭉개져 있으면 Trace에서 원인을 구분할 수 없다."""
    if result.outcome == "universe_settled":
        # 분류로 유니버스가 종결돼 planner가 조건 질문을 계획하지 않은 턴 — 거부가 아니라
        # 설계상 결정론 질문 레인 소관이다(Trace에서 not_ask와 구분).
        return None, "universe_settled"
    if result.outcome != "ask" or not result.question:
        return None, "not_ask"
    if _is_universe_topic(result.topic):
        return None, "universe_topic"
    # 슬롯 단위 재질문 차단 — 게이트가 "어딘가 비었다"고만 답하므로(첫 공백 하나),
    # 그것만으로 채택하면 **다른** 슬롯의 공백을 근거로 이미 채워진 슬롯을 다시 묻게 된다
    # (2026-07-29 사고: 매수 조건 '20일 고점 돌파'가 반영됐는데 리밸런싱·기간이 비었다는
    # 이유로 "박스권 돌파 시 매수할까요?"가 채택됨 — planner-first는 파스 전에 계획하므로
    # 자기 filled_slots를 볼 수 없다).
    if _is_filled_slot_topic(result.topic, parsed, explicit_fields):
        logger.info("planner-first ask 채택 거부 — 이미 채워진 슬롯 | topic=%s", result.topic)
        return None, "filled_slot"
    # 값-대기 조건이 있는 슬롯의 열린 질문 차단(2026-08-03 '당기순이익' 사고 2차) —
    # 인터프리터가 그 슬롯의 조건을 이미 이해했고 값만 비었는데(compile_partial 드롭),
    # parsed만 보면 공백이라 planner의 일반 질문("어떤 조건에서 매수할까요?")이 채택돼
    # 검증 리포트의 **기준값 질문**("영업이익률 기준값을 얼마로 할까요?")을 덮어쓴다.
    # 그 슬롯은 공백이 아니라 값 대기다 — 거부하고 폴백(검증 리포트 질문+칩 결속)에 맡긴다.
    if pending_conditions:
        from engine import strategy_slots
        slot = strategy_slots.slot_for_topic(result.topic)
        pending_roles = {p.get("role") for p in pending_conditions}
        if (slot == strategy_slots.ENTRY and "entry" in pending_roles) or (
                slot == strategy_slots.EXIT and "exit" in pending_roles):
            logger.info("planner-first ask 채택 거부 — 값 대기 조건 존재 | topic=%s", result.topic)
            return None, "pending_value_conditions"
    from engine.nl_parser import detect_incomplete_backtest_conditions

    gate_question, _gate_chips = detect_incomplete_backtest_conditions(parsed, user_input)
    if gate_question is None:
        return None, "gate_says_complete"
    return (result.question, (list(result.chips) or None), result.topic), None


def _bound_ask_with_slot_fallback(
    question: Optional[str], chips: Optional[List[str]], topic: Optional[str], parsed: Any,
    declined_fields: Optional[Iterable[str]] = None,
) -> tuple[Optional[Dict[str, Any]], Optional[List[str]]]:
    """planner ask의 질문은 쓰되, 칩은 **항상** 슬롯 SOT의 정본 칩으로 발행한다.

    반환: (pending_ask, 발행 시도한 칩 목록 — 관찰용).

    planner 칩(LLM 출력)을 그대로 노출하는 경로는 폐지했다(2026-08-02 사용자 결정 —
    모든 옵션 칩은 하드코딩 정본이어야 지원을 확신할 수 있다). 결속 게이트만으로는
    지원을 보증할 수 없다: '거래량 급증(전일 대비 3배) 시 매수'는 '거래량 급증'만
    부분 결속돼 게이트를 통과했고, 배수 조건은 조용히 소실된 채 노출됐다.
    planner 칩은 여기서 버려지고 로그로만 남는다.

    정본 칩은 진행 골격 슬롯 SOT(engine.strategy_slots._QUESTIONS)에서 가져온다 —
    어휘를 새로 만들지 않는다(복제하면 반드시 어긋난다, strategy_slots 도입 배경).
    그 칩들은 결속이 실증돼 있고(test_slot_clarification_chips), ETF 유니버스에는
    재무 칩(PER·ROE)이 제외된다(universe_capabilities — ETF는 기업 재무 사용 불가).
    topic이 슬롯에 매칭되지 않으면 칩 없이 질문만 남는다(자유 서술 — LLM 칩으로
    메우지 않는다).
    손절·익절은 topic 라벨('리스크 관리')을 공유한다 — 어느 쪽 칩인지는 State(parsed·
    declined_fields)에서 아직 비어 있는 필드로 정한다(strategy_slots.ask_field_for_topic).
    """
    canonical = strategy_slots.suggestions_for_topic(
        topic, universe=getattr(parsed, "universe", None), parsed=parsed,
        declined_fields=declined_fields)
    discarded = [c for c in (chips or []) if c not in canonical]
    if discarded:
        _log_llm("↩ planner 칩 폐기", (
            f"LLM 생성 칩 {len(discarded)}개 — topic={topic!r} 정본 칩 "
            f"{len(canonical)}개로 대체"
        ))
    if not canonical:
        return None, None
    ask = _pending_ask_payload(question, canonical, topic, parsed)
    if ask is None:
        return None, canonical
    return ask, canonical


def _replan_next_question(
    user_input: str, parsed: Any, explicit_fields: Optional[Iterable[str]] = None,
    declined_fields: Optional[Iterable[str]] = None,
) -> tuple[Optional[str], Optional[List[str]], Optional[str], Optional[Dict[str, Any]]]:
    """State 변경 후 다음 질문을 DAG planner로 재계획한다(§4 — 수정 턴 전용, 칩 답변 턴은 쓰지 않는다).

    골격 공백 여부는 결정론 게이트(detect_incomplete_backtest_conditions)가 판정하고,
    planner 실패 시 질문 없음 유지(기존 프론트 게이트 폴백).
    반환: (질문, 칩, 우선순위 마커, pending_ask)."""
    if config.dag_planner_mode() != "primary":
        return None, None, None, None
    from engine.nl_parser import detect_incomplete_backtest_conditions

    gate_question, _gate_chips = detect_incomplete_backtest_conditions(
        parsed, user_input, declined_fields)
    if gate_question is None:
        return None, None, None, None
    dag_clarification = _dag_planner_clarification(
        user_input, parsed, explicit_fields, declined_fields)
    if dag_clarification is None:
        return None, None, None, None
    from observability import span
    from observability.agent_trace import ask_binding_gate

    question, chips, topic = dag_clarification
    # 재계획은 골격 공백(위 게이트가 인정한 칸)을 묻는 자리다 — planner topic이 골격 칸이 아니면
    # 채택하지 않고 결정론 게이트 질문에 맡긴다. 2026-09-28 실측: 첫 매수 비중 답("처음에 30%만
    # 살게")을 반영한 턴에 planner가 방금 답한 내용을 '초기 진입 비중'이라는 새 질문으로 지어냈다.
    # (topic↔칸 라벨 대조뿐 — 의미 판단 없음.)
    if strategy_slots.slot_for_topic(topic) is None:
        _log_llm("↩ 재계획 질문 불채택", f"골격 칸이 아닌 topic={topic!r}")
        return None, None, None, None
    question = strategy_slots.shared_topic_question(topic, parsed, declined_fields) or question
    next_ask, chips = _bound_ask_with_slot_fallback(
        question, chips, topic, parsed, declined_fields=declined_fields)
    # 결속된 칩만 보인다(_bind_chips) — 재계획 질문의 칩도 같은 계약을 따른다.
    gate = ask_binding_gate(
        question=question, priority="dag_planner", chips_offered=chips,
        pending_ask=next_ask, planner_mode_primary=True, planner_ran=True,
    )
    if gate["gate"] != "no_question":
        with span("Ask 결속", "state", inputs={"question": question},
                  metadata={"ask_gate": gate["gate"], "lane": "replan"}) as _trace:
            _trace.output(**dict(gate, lane="replan"))
        if not gate["bound"]:
            _log_llm("🔗 결속 소실(재계획)", (
                f"gate={gate['gate']} 칩={gate['chips_bound']}/{gate['chips_offered']}"
            ))
    return question, (next_ask["chips"] if next_ask else None), "dag_planner", next_ask


# 칩 답변 턴은 다음 질문을 planner(LLM)로 재계획하지 않는다 — 칩 선택은 결정론이라 LLM 왕복이
# 클릭 반영을 '생각 중...'으로 붙잡는다(2026-10-28 사용자 지시, 실측 planner 1.2초). 질문이 비면
# 최소 조건 게이트(main._build_parse_result)가 다음 빈 칸을 결정론 질문·결속 칩으로 묻는다.
_CHIP_TURN_NO_PLANNER_QUESTION: Dict[str, Any] = {
    "clarification_question": None,
    "clarification_suggestions": None,
    "clarification_priority": None,
    "pending_ask": None,
}


def run_chip_answer(
    user_input: str,
    previous_parsed: Optional[Dict[str, Any]],
    pending_ask: Optional[Dict[str, Any]],
    previous_explicit_fields: Optional[List[str]] = None,
    previous_declined_fields: Optional[List[str]] = None,
) -> Optional[Dict[str, Any]]:
    """직전 planner ask의 옵션 칩 클릭을 결정론으로 State에 반영한다(Phase 4 후속 ①).

    판정은 형식 비교뿐이다: 입력이 직전 ask의 칩 문자열과 정확히 일치하면(공백 정규화)
    그 입력은 자연어 해석 대상이 아니라 시스템이 생성한 열거형 옵션의 '선택'이다.
    칩 텍스트는 planner LLM 출력(자기완결 정본 표기)이므로 결정적 추출로 적용하는 것은
    원문 해석이 아니라 LLM 출력 정규화다(계약 § 판정 기준). 효과:
    ① 오귀속 제거 — 어느 ask의 답인지 프론트 에코(pending_ask)가 확정한다
    ② 수정 인터프리터 LLM 턴 생략(지연 절감)
    칩 값은 발행 시점에 이미 결속돼 pending_ask.chip_bindings로 에코된다(_bind_chips)
    — 클릭은 그 값을 꺼내 쓰는 것이지 칩 문구를 다시 해석하는 것이 아니다. 결속이 없는
    구(舊) 에코만 칩 문구 결정적 추출로 강등한다(하위 호환 안전망).
    결정적으로 적용되지 않는 칩(추출 실패)은 None — 기존 수정 인터프리터 경로가
    처리한다(칩 자기완결 계약의 안전망). 정확 일치가 아닌 자유 서술 답변도 None —
    §4(답변 강제 귀속 금지)에 따라 Interpreter가 State 변경을 판정한다.

    확정 칩(chip_confirms, § 7 CONFIRM)은 값이 아니라 상태를 바꾼다 — 전략은 그대로 두고
    그 필드를 explicit_fields에 넣어 PROVISIONAL → CONFIRMED로 올린다.
    거부 칩(chip_declines, '손절 안 함')도 값을 바꾸지 않는다 — 그 필드를 declined_fields에
    넣어 "묻지 않아도 되는 빈 값"으로 확정한다(strategy_slots._decided ②).
    """
    if not previous_parsed or not isinstance(pending_ask, dict):
        return None
    chips = pending_ask.get("chips")
    if not isinstance(chips, list):
        return None
    text = (user_input or "").strip()
    chip_texts = {str(c).strip() for c in chips if isinstance(c, str) and str(c).strip()}
    if not text or text not in chip_texts:
        return None
    from engine.nl_parser import ParsedStrategy, _apply_prompt_overrides

    try:
        prev = ParsedStrategy.model_validate(previous_parsed)
    except Exception:  # noqa: BLE001 — 비정상 previous는 기존 경로가 처리
        return None
    if _is_universe_topic(pending_ask.get("topic")):
        # Phase 5: 유니버스 범위 칩(CONCEPT 후보) 결정론 귀속 — 칩 텍스트는
        # list_concept_candidates 관찰의 카탈로그 정본 표기 그대로라 정확 일치 해석
        # (테마 카탈로그 정합)이 성립한다. 원문 해석이 아니라 시스템 생성 선택지의
        # 적용이다(계약 § 판정 기준). 적용 실패는 None — 수정 인터프리터가 처리.
        return _apply_universe_chip(prev, text)
    decline_field = (pending_ask.get("chip_declines") or {}).get(text)
    if isinstance(decline_field, str) and decline_field:
        # '안 함' — 전략 값은 그대로(비어 있는 채) 두고 그 슬롯을 더 묻지 않는다.
        # 값 패치 경로로 보내면 무변경이라 "해석하지 못했어요"로 끝난다(거부도 답이다).
        from strategy_conversation.response.provenance import merge_declined_fields

        declined = merge_declined_fields(previous_declined_fields, [decline_field])
        _log_llm("✓ 거부 칩 클릭", f"칩 '{text}' — {decline_field} 사용 안 함으로 확정")
        return finalize_user_response({
            "parsed": prev,
            **_CHIP_TURN_NO_PLANNER_QUESTION,
            "declined_fields": declined,
            "notices": [],
            "interpreter": {
                "mode": "primary_chip_decline",
                "llm_latency_ms": 0,
                "patch_count": 0,
                "declined_fields": [decline_field],
            },
        })
    confirm_field = (pending_ask.get("chip_confirms") or {}).get(text)
    if isinstance(confirm_field, str) and confirm_field:
        # § 7 CONFIRM — 값은 그대로, 상태 축만 PROVISIONAL → CONFIRMED.
        # 값 패치 경로로 보내면 "변경 없음"이 되어 미해석 안내로 끝난다(확정도 응답이다).
        from strategy_conversation.response.provenance import merge_explicit_fields

        explicit = merge_explicit_fields(previous_explicit_fields, [confirm_field])
        _log_llm("✓ 확정 칩 클릭", f"칩 '{text}' — {confirm_field} 현재값 확정(값 불변)")
        return finalize_user_response({
            "parsed": prev,
            **_CHIP_TURN_NO_PLANNER_QUESTION,
            "explicit_fields": explicit,
            "notices": [],
            "interpreter": {
                "mode": "primary_chip_confirm",
                "llm_latency_ms": 0,
                "patch_count": 0,
                "confirmed_fields": [confirm_field],
            },
        })
    prev_dump = prev.model_dump()
    binding = (pending_ask.get("chip_bindings") or {}).get(text)
    if isinstance(binding, dict) and binding:
        # 발행 때 결속한 값을 그대로 적용한다 — 칩 문구 재해석 없음(칩=값 결속 계약).
        try:
            parsed = ParsedStrategy.model_validate({**prev_dump, **binding})
        except Exception:  # noqa: BLE001 — 오염된 에코는 기존 경로가 처리
            logger.warning("칩 결속값 적용 실패 — 기존 경로로 | chip=%s", text, exc_info=True)
            return None
    else:
        # 하위 호환: 결속 없는 구 에코는 칩 문구 결정적 추출로 강등한다(수정 레인과 동일
        # 계약 — 신호 재검증 생략·universe 보존). 칩은 조건 추가/값 확정이지 유니버스
        # 변경이 아니다.
        parsed = _apply_prompt_overrides(
            prev, text, skip_signal_validation=True, preserve_universe=True
        )
    diff = [
        d for d in _diff_fields(prev_dump, parsed.model_dump())
        if d.split(":", 1)[0] not in _CHIP_BINDING_IGNORED_FIELDS
    ]
    explicit = previous_explicit_fields
    if not diff:
        if not (isinstance(binding, dict) and binding):
            # description만 달라진 것은 '반영'이 아니다 — 전략은 그대로인데 확정으로
            # 보고하면 사용자는 답했는데 아무것도 안 바뀐 화면을 본다(2026-07-29 사고).
            _log_llm("↩ 칩 결정론 미적용", f"칩 '{text}' 결정적 추출 무변경 — 수정 인터프리터로")
            return None
        # 결속값이 이미 State와 같다 — 칩이 정한 값이 이미 반영돼 있으므로 그대로 확정한다.
        # 수정 인터프리터로 넘기면 칩 클릭이 '생각 중...'(LLM)으로 빠진다(2026-10-19 실측:
        # 매도 조건이 채워진 뒤 '데드크로스(5일/20일) 발생 시 매도' 클릭). 저장값 비교뿐이다.
        confirm_field = strategy_slots.confirmable_field_for_topic(pending_ask.get("topic"))
        if confirm_field is not None:
            from strategy_conversation.response.provenance import merge_explicit_fields

            explicit = merge_explicit_fields(previous_explicit_fields, [confirm_field])
        _log_llm("✓ 칩 답변 확정", f"칩 '{text}' 결속값 = 현재값 — 이미 반영(LLM 생략)")
    else:
        _log_llm("✓ 칩 답변 확정", f"칩 '{text}' 결정적 반영(LLM 생략): {'; '.join(diff)}")

    # 이월 질문 큐(한 턴에 한 질문)가 있으면 큐의 다음 질문을 결정론으로 발행한다.
    # 큐가 없으면 질문을 내지 않는다 — 다음 골격 질문은 최소 조건 게이트가 결정론으로 묻는다.
    queued = _next_ask_from_queue(pending_ask, parsed, explicit)
    next_question = (
        dict(zip(("clarification_question", "clarification_suggestions",
                  "clarification_priority", "pending_ask"), queued))
        if queued is not None else _CHIP_TURN_NO_PLANNER_QUESTION
    )
    return finalize_user_response({
        "parsed": parsed,
        **next_question,
        **({"explicit_fields": explicit} if explicit is not previous_explicit_fields else {}),
        "notices": [],
        "interpreter": {
            "mode": "primary_chip_answer",
            "llm_latency_ms": 0,
            "patch_count": 0,
            "applied_fields": diff,
        },
    })


def _apply_universe_chip(prev: Any, chip_text: str) -> Optional[Dict[str, Any]]:
    """유니버스 범위 칩 하나를 결정론으로 적용한다(Phase 5 — 칩 답변 결정론 계약 확장).

    정본 섹터 표기는 sector 병합, 카탈로그 테마 표기는 테마 상장사 적용(고정 체인과
    동일한 결정론 경로). 어느 쪽도 성립하지 않으면 None — 기존 수정 인터프리터가
    처리한다('직접 입력' 등 자유 서술 안전망)."""
    from engine.universe_pit import normalize_sector
    from engine.nl_parser import replace_theme_universe

    prev_dump = prev.model_dump()
    notices: List[str] = []
    sector = normalize_sector(chip_text)
    if sector:
        _merge_learned_sector(prev, sector)
    else:
        # replace_theme_universe: 테마 확인·범위 칩은 **교체**일 수도 있다(테마 전략의
        # "쿠팡 관련주로" 되묻기에 답하는 칩) — 이전 테마에서 온 종목만 비우고 재조회한다.
        # 사용자가 직접 지목한 종목은 그대로 두므로 기존 가드(테마가 지정 종목을 덮지
        # 않는다)는 유지된다.
        # 적용 안내는 사용자 notices에 싣지 않는다(2026-08-02 사용자 지시 — 요약
        # 카드가 유니버스를 이미 표시, 반환 문구는 적용 신호 전용).
        if observed_call("engine.nl_parser.replace_theme_universe", replace_theme_universe, prev, chip_text) is None:
            _log_llm("↩ 유니버스 칩 미적용",
                     f"칩 '{chip_text}' 카탈로그 정합 실패 — 수정 인터프리터로")
            return None
    diff = _diff_fields(prev_dump, prev.model_dump())
    if not diff:
        return None
    _log_llm("✓ 유니버스 칩 확정", f"칩 '{chip_text}' 결정적 반영(LLM 생략): {'; '.join(diff)}")
    return finalize_user_response({
        "parsed": prev,
        **_CHIP_TURN_NO_PLANNER_QUESTION,
        "notices": notices,
        "interpreter": {
            "mode": "primary_chip_answer",
            "llm_latency_ms": 0,
            "patch_count": 0,
            "applied_fields": diff,
        },
    })


def _sector_terms_for_chain(pre_validation_sectors: List[str]) -> List[str]:
    """검증기가 미지원으로 제거하는 섹터 표현만 체인에 넘긴다(게이트 판정 기준 통일).

    'LCD 부품' 사고 2차(2026-07-27): 게이트가 resolve_sectors(KG 층 포함)를 쓰면 검색
    학습 노드가 섹터를 해석하는 표현('LCD 부품'→디스플레이/부품)이 '해석 성공'으로
    게이트를 통과해 체인에 도달하지 못한다 — 그런데 검증기(capability_validator)는
    정본 사전(normalize_sector)만 알아 그 표현을 이미 sectors에서 제거했고 게이트의
    해석값은 쓰이지 않아, 유니버스가 통째로 소실됐다. 게이트 기준은 검증기와 동일하게
    normalize_sector만 본다 — KG 섹터 해석·테마 상장사 적용은 체인(§ 11-3) 소관이다."""
    from engine.universe_pit import normalize_sector

    terms = [
        t.strip() for t in pre_validation_sectors
        if isinstance(t, str) and t.strip() and normalize_sector(t.strip()) is None
    ]
    return list(dict.fromkeys(terms))


def _resolve_sector_terms_term_in(
    parsed: Any,
    unresolved_terms: List[str],
    notices: List[str],
    on_stage=None,
    resolution_evidence=None,
) -> tuple[Optional[str], Optional[List[str]]]:
    """미해결 업종/테마 표현(LLM 추출)을 지식 조회 체인으로 해석한다(§ 11-3 term-in).

    표현별 체인: ① KG 테마 상장사(apply_theme_companies) — 검증 상장사를 지정 종목으로
    자동 적용(FR-STR-071 ④와 동일 계약, 입력만 원문→표현) ② 검색 그라운딩 학습
    (ground_term 도구) 후 테마 재조회→섹터 병합 ③ 끝까지 미해결이면 되묻기 —
    검색이 실제 수행됐지만 실패한 테마는 종결 안내(THEME_NOT_FOUND).
    parsed는 제자리 변형(target_symbols/sector), 안내는 notices에 덧붙인다.
    반환: (질문, 칩) — 전부 해석됐으면 (None, None)."""
    from engine.nl_parser import (
        SECTOR_REASK_QUESTION,
        SECTOR_REASK_SUGGESTIONS,
        THEME_NOT_FOUND_QUESTION,
        THEME_NOT_FOUND_SUGGESTIONS,
        apply_theme_companies,
    )

    still_unresolved: List[str] = []
    for term in unresolved_terms:
        # 테마 적용 안내는 사용자 notices에 싣지 않는다(2026-08-02 사용자 지시 —
        # 요약 카드가 유니버스를 이미 표시, 반환 문구는 적용 신호 전용).
        if observed_call("engine.nl_parser.apply_theme_companies", apply_theme_companies, parsed, term):
            _log_llm("✓ 테마 상장사", f"'{term}' → 지정 종목 {len(parsed.target_symbols)}곳")
            remember_resolution(resolution_evidence, term, parsed, "_resolve_sector_terms_term_in")
            continue
        # 표기 변형 흡수 — 결정론 스캔이 놓쳤을 때만(닫힌 목록 LLM 선택)
        if _apply_theme_via_canonical_match(parsed, term):
            remember_resolution(resolution_evidence, term, parsed, "_resolve_sector_terms_term_in")
            continue
        learned = _ground_sector_term(term, on_stage=on_stage)
        if learned:
            # 학습이 테마 앵커를 만들었으면 상장사 적용이 우선(레거시 학습→테마 순서와 동일),
            # 아니면 업종 근사로 병합한다.
            if observed_call("engine.nl_parser.apply_theme_companies", apply_theme_companies, parsed, term):
                _log_llm("✓ 검색 학습→테마", f"'{term}' → 지정 종목 {len(parsed.target_symbols)}곳")
                remember_resolution(resolution_evidence, term, parsed, "term_in_grounded_theme")
            elif _term_is_applied_theme(parsed, term):
                remember_resolution(resolution_evidence, term, parsed, "applied_theme_same_canonical")
            else:
                _merge_learned_sector(parsed, learned)
                remember_resolution(resolution_evidence, term, parsed, "term_in_grounded_sector", field="sector")
                _log_llm("✓ 검색 학습", f"'{term}' → 섹터 '{learned}'")
                _append_sector_notice(
                    notices, learned,
                    f"'{term}'은(는) 인터넷 검색으로 확인해 '{learned}' 업종 관련으로 "
                    "해석했어요. 다른 업종을 원하시면 말씀해 주세요.",
                )
            continue
        still_unresolved.append(term)
    if not still_unresolved:
        return None, None
    term = still_unresolved[0]
    entry = _searched_unresolved_lexicon_entry(term)
    if entry is not None:
        _log_llm("✗ 테마 종결", f"'{term}' — 검색 소진, 전략 불가 안내")
        return (
            THEME_NOT_FOUND_QUESTION.format(term=entry.get("term") or term),
            list(THEME_NOT_FOUND_SUGGESTIONS),
        )
    _log_llm("? 업종 되묻기", f"미해결 표현: {', '.join(still_unresolved)}")
    return SECTOR_REASK_QUESTION, list(SECTOR_REASK_SUGGESTIONS)


def _resolve_sector_terms_planner_primary(
    parsed: Any,
    unresolved_terms: List[str],
    notices: List[str],
    on_stage=None,
    resolution_evidence=None,
) -> tuple[Optional[str], Optional[List[str]]]:
    """미해결 표현을 mini-planner가 담당한다(STRATEGY_PLANNER_MODE=primary, Phase 3 승격).

    planner의 결정은 '검색할 가치 vs 되묻기'뿐이고 적용은 고정 체인과 같은 결정론
    경로를 재사용한다(apply_theme_companies·_merge_learned_sector). planner 실패(None)·
    예외는 표현 단위로 고정 체인(_resolve_sector_terms_term_in) 폴백 — planner는
    단독 실패 지점이 될 수 없다(Phase 3 안전 계약). 반환: (질문, 칩)."""
    from engine.nl_parser import SECTOR_REASK_SUGGESTIONS, apply_theme_companies

    fallback_terms: List[str] = []
    clarify: Optional[tuple] = None
    for term in unresolved_terms:
        if on_stage is not None:
            on_stage("searching")
        try:
            from strategy_conversation.planner.mini_planner import plan_universe_resolution
            from strategy_conversation.planner.shadow import _default_chat

            result = plan_universe_resolution(term, _default_chat())
        except Exception:  # noqa: BLE001 — planner 장애가 파스를 깨면 안 된다(폴백)
            logger.warning("planner primary 실행 실패 — 고정 체인 폴백 | term=%r",
                           term, exc_info=True)
            result = None
        finally:
            if on_stage is not None:
                on_stage("thinking")
        if result is None:
            fallback_terms.append(term)
            continue
        if result.outcome == "clarify":
            # planner의 결정 권한은 '검색(ground_term)할 표현인가, 되물을 표현인가'뿐이다
            # (mini_planner 계약). 되묻기를 골랐다고 해서 **우리가 이미 답할 수 있는**
            # 표현까지 못 한다고 말해서는 안 된다 — 고정 체인(_resolve_sector_terms_term_in)은
            # 되묻기 전에 테마 상장사·정본 매핑을 먼저 본다. planner 레인만 그 순서를
            # 건너뛰어, 같은 입력이 레인·표본에 따라 갈렸다(2026-09-16 사용자 제보:
            # '석유 관련주'가 한 레인에선 네이버 업종 '석유와가스' 13종목으로, 다른
            # 레인에선 "'섹터 '석유''는 지원하지 않아 반영하지 못했어요"로 끝났다).
            if observed_call("engine.nl_parser.apply_theme_companies", apply_theme_companies, parsed, term):
                _log_llm("✓ planner 테마(되묻기 전 조회)",
                         f"'{term}' → 지정 종목 {len(parsed.target_symbols)}곳")
                remember_resolution(resolution_evidence, term, parsed, "_resolve_sector_terms_planner_primary")
                continue
            if _apply_theme_via_canonical_match(parsed, term):
                remember_resolution(resolution_evidence, term, parsed, "_resolve_sector_terms_planner_primary")
                continue
            # 되묻기 질문은 planner 내부에서 이미 output_guard를 통과했다
            _log_llm("? planner 되묻기", f"'{term}': {result.question}")
            if clarify is None:
                clarify = (result.question, list(SECTOR_REASK_SUGGESTIONS))
            continue
        # resolved — planner의 ground_term 학습이 어휘집·KG에 반영된 뒤라 고정 체인과
        # 같은 결정적 적용이 성립한다. 적용 안내는 사용자 notices에 싣지 않는다
        # (2026-08-02 사용자 지시 — 요약 카드가 유니버스를 이미 표시, 반환 문구는 신호 전용).
        if observed_call("engine.nl_parser.apply_theme_companies", apply_theme_companies, parsed, term):
            _log_llm("✓ planner 테마", f"'{term}' → 지정 종목 {len(parsed.target_symbols)}곳")
            remember_resolution(resolution_evidence, term, parsed, "_resolve_sector_terms_planner_primary")
            continue
        # 고정 체인과 같은 순서 — 업종 근사보다 테마 정본 매핑이 먼저다
        if _apply_theme_via_canonical_match(parsed, term):
            remember_resolution(resolution_evidence, term, parsed, "_resolve_sector_terms_planner_primary")
            continue
        if result.sector and _term_is_applied_theme(parsed, term):
            remember_resolution(resolution_evidence, term, parsed, "applied_theme_same_canonical")
            _log_llm("✓ 적용된 테마와 같은 표현", f"'{term}' → 업종 근사 생략")
            continue
        if result.sector:
            _merge_learned_sector(parsed, result.sector)
            remember_resolution(resolution_evidence, term, parsed, "mini_planner_sector", field="sector")
            _log_llm("✓ planner 해석", f"'{term}' → 섹터 '{result.sector}'")
            _append_sector_notice(
                notices, result.sector,
                f"'{term}'은(는) '{result.sector}' 업종 관련으로 해석했어요. "
                "다른 업종을 원하시면 말씀해 주세요.",
            )
            continue
        if result.companies:
            symbols = [c.get("symbol") for c in result.companies
                       if isinstance(c, dict) and c.get("symbol")]
            if symbols:
                parsed.target_symbols = list(dict.fromkeys(
                    [*(parsed.target_symbols or []), *symbols]))
                remember_resolution(resolution_evidence, term, parsed, "mini_planner_companies")
                _log_llm("✓ planner 상장사", f"'{term}' → 지정 종목 {len(symbols)}곳")
                notices.append(
                    f"'{term}'은(는) 관련 상장사 {len(symbols)}곳으로 해석해 "
                    "지정 종목에 반영했어요."
                )
                continue
        fallback_terms.append(term)  # resolved인데 관찰값 적용 실패 — 도달 불가 안전망
    if fallback_terms:
        question, suggestions = _resolve_sector_terms_term_in(
            parsed, fallback_terms, notices, on_stage=on_stage,
            **({"resolution_evidence": resolution_evidence} if resolution_evidence is not None else {}),
        )
        if clarify is None and question:
            clarify = (question, suggestions)
    return clarify if clarify is not None else (None, None)


@replay_dependency

def _apply_theme_via_canonical_match(parsed: Any, term: str) -> bool:
    """결정론 조회가 놓친 표기를 KG 테마 정본 이름으로 매핑해 다시 적용한다(KR 레인).

    개념 인식이 정규화 문자열 정확 일치라 표기 변형('코로나' vs '코로나19')은 별칭을 손으로
    적어야만 잡혔다 — 그 열거는 끝나지 않는다. 의미 판정만 LLM으로 옮기고(닫힌 목록에서
    고르기만 한다) 적용은 종전과 같은 결정론 경로(apply_theme_companies)를 재사용한다.

    스캔이 맞힌 표현은 여기 도달하지 않으므로 기존 경로의 지연·동작은 변하지 않는다.
    실패는 조용히 False — 기존 그라운딩·되묻기 체인이 그대로 담당한다.

    KG_THEME_CANONICAL_MATCH=off면 이 단계를 건너뛴다(운영 기본 on). 테스트는 conftest가
    off로 고정한다 — 체인 테스트가 조용히 실 LLM을 타면 느려지고 결정성을 잃는다."""
    import os

    from engine.nl_parser import apply_theme_companies

    if os.getenv("KG_THEME_CANONICAL_MATCH", "on").strip().lower() == "off":
        return False
    try:
        from engine.term_grounding import resolve_kg_theme
        from strategy_conversation.planner.shadow import _default_chat

        canonical = resolve_kg_theme(term, _default_chat())
    except Exception:  # noqa: BLE001 — 정본 매핑 실패가 파스를 깨면 안 된다
        logger.debug("KG 테마 정본 매핑 실패 | term=%r", term, exc_info=True)
        return False
    if not canonical or not observed_call("engine.nl_parser.apply_theme_companies", apply_theme_companies, parsed, canonical):
        return False
    _log_llm("✓ 테마 정본 매핑",
             f"'{term}' → '{canonical}' → 지정 종목 {len(parsed.target_symbols)}곳")
    return True


@replay_dependency
def _ground_sector_term(term: str, on_stage=None) -> Optional[str]:
    """표현 하나를 검색 그라운딩으로 학습한다(ground_term 도구 — 어휘집→KG→내부 LLM→검색).

    레거시 파싱 전 학습(_learn_unknown_sector_term)과 달리 원문 큐 게이트가 없다 —
    '미해결 업종 표현'이라는 판정을 리졸버가 이미 내렸다. 검색 자격 증명이 없으면
    침묵한다(레거시와 동일 게이트). 실패는 None(되묻기 소관)."""
    from engine.term_grounding import search_available

    if not search_available():
        return None
    if on_stage is not None:
        on_stage("searching")
    try:
        from strategy_conversation.planner.shadow import _default_chat
        from strategy_conversation.tools import call as call_tool

        return call_tool("ground_term", text=term, chat=_default_chat()).sector
    except Exception:  # noqa: BLE001 — 그라운딩 실패가 파스를 깨면 안 된다
        logger.debug("sector term grounding failed | term=%r", term, exc_info=True)
        return None
    finally:
        if on_stage is not None:
            on_stage("thinking")


def _merge_learned_sector(parsed: Any, sector: str) -> None:
    """학습된 정본 섹터를 sector 필드 계약(None/str/list, FR-STR-066 ⑦)대로 병합한다.

    시장(universe)은 건드리지 않는다 — 시장 선택은 인터프리터 LLM 소유(universe.markets)로
    해석 시점에 이미 결정됐고, 표현의 해석 성공 여부와 무관하다."""
    current = getattr(parsed, "sector", None)
    if current is None:
        parsed.sector = sector
    elif isinstance(current, str):
        if current != sector:
            parsed.sector = [current, sector]
    elif sector not in current:
        parsed.sector = [*current, sector]


def _term_is_applied_theme(parsed: Any, term: str) -> bool:
    """업종 근사를 붙이려는 표현이 이미 적용된 테마 유니버스와 같은 것을 가리키는가.

    같은 표현이 '○○ 관련주'(유니버스 분류 → 테마 적용)와 '○○'(인터프리터 universe.sectors)
    두 이름으로 따로 체인을 타면, 둘째 이름은 apply_theme_companies가 이미 채워진
    target_symbols 가드로 None을 돌려줘 업종 근사로 떨어졌다 — 테마 종목 위에 문장에 없는
    업종이 한 칸 더 붙었다(2026-11 뉴스 무인 실행 5회: 반도체 기판→전자부품, 카지노→레저,
    전기차→자동차, 반도체 장비→반도체). 같은 테마가 'PCB'처럼 다른 정본 이름으로 적용되기도
    해서(실측) 이름 동일성과 KG 테마 상장사 구성 동일성을 함께 본다. 입력은 LLM이 뽑은
    짧은 표현이고 판정은 지식 조회 결과의 비교뿐이다(원문 미사용).

    업종을 실제로 병합하기 **직전에만** 부른다 — 조회 비용과 재생 하니스의 기록 밖 조회를
    그 경우로 한정한다. 조회 실패는 False(종전 동작)."""
    applied = getattr(parsed, "theme_universe", None)
    symbols = getattr(parsed, "target_symbols", None)
    if not applied or not symbols:
        return False
    key = lambda t: str(t).replace(" ", "").lower()  # noqa: E731
    if key(term) == key(applied):
        return True
    from engine.knowledge_graph import theme_backtest_companies

    try:
        theme = theme_backtest_companies(term)
    except Exception:  # noqa: BLE001 — 조회 실패가 파싱을 막으면 안 된다
        return False
    if not theme:
        return False
    if key(theme.get("term") or "") == key(applied):
        return True
    companies = {c.get("symbol") for c in theme.get("companies") or [] if c.get("symbol")}
    return bool(companies) and companies == set(symbols)


@replay_dependency
def _searched_unresolved_lexicon_entry(term: str) -> Optional[dict]:
    """검색이 실제 수행됐지만(searched_at 원장) 업종 매핑에 실패한 어휘집 항목(term-in)."""
    try:
        from engine.term_grounding import lexicon_entry

        entry = lexicon_entry(term)
    except Exception:  # noqa: BLE001 — 어휘집 조회 실패가 되묻기 흐름을 막으면 안 된다
        return None
    if entry is not None and entry.get("searched_at") and not entry.get("sector"):
        return entry
    return None


def _changed_universe_terms(patched: Any, previous: Any) -> List[str]:
    """이번 수정이 **새로 넣은** 유니버스 표현(초안에 없던 sectors 항목).

    수정 인터프리터는 테마 교체를 universe.sectors 패치로 표현한다(실측 2026-07-30:
    '쿠팡 관련주로 수정해줘' → replace /universe/sectors/- = '쿠팡'). 생성 경로 규칙
    6-0-2('X 관련주'→sectors)와 같은 출력이라 별도 필드를 두는 것보다 안전하다 —
    형태에 없는 키는 9B가 채우지 않는다는 성질([[project_interpreter_output_shape_authority]]).
    이미 초안에 있던 표현은 제외한다(이번 턴의 변경만이 해석 대상)."""
    before = {t.strip() for t in (previous.sectors or []) if isinstance(t, str)}
    return [
        t.strip() for t in (patched.sectors or [])
        if isinstance(t, str) and t.strip() and t.strip() not in before
    ]


def _resolve_us_universe_change(
    parsed: Any, term: str, notices: List[str], on_stage=None,
) -> Optional[tuple[str, List[str]]]:
    """수정 턴의 유니버스 교체 표현을 **미국 축 체인**으로 해석한다(FR-STR-074 ⑦⑩).

    [시장 격리] 생성 경로(_resolve_sector_terms_us)와 같은 계약·같은 순서다 —
    ① 분류(GICS) → ② 카탈로그·시드·학습 테마 → ③ 공시 학습 → 되묻기. 한국 판
    (_resolve_theme_change)은 네이버 카탈로그·검색 그라운딩을 부르는 한국 시장
    기계라 미국 문맥에서 부르면 한국 종목이 실린다 — 생성 레인에서 막아 둔 구멍이
    수정 레인에 남아 있었다(2026-08-27 축 작업 중 발견).

    반환: None(적용 완료) | (질문, 칩) — 되묻기(호출부가 전략을 무변경으로 유지)."""
    from engine.universe_pit import us_industry_label

    previous_theme = getattr(parsed, "theme_universe", None)

    def _clear_previous_theme() -> None:
        # 이전 **테마에서 온** 종목만 비운다 — 사용자가 직접 지목한 종목은 건드리지 않는다
        # (한국 replace_theme_universe와 같은 판정 근거: theme_universe 출처 표기).
        if previous_theme:
            parsed.target_symbols = []
            parsed.theme_universe = None

    label = us_industry_label(term)
    if label is not None:
        _clear_previous_theme()
        parsed.us_industry = label
        parsed.universe_source = "industry"
        _log_llm("✓ US 업종 교체", f"'{term}' → '{label}'")
        return None

    # 분류가 아니면 테마 축 — 카탈로그·학습 조회 후 공시 학습까지 생성 경로와 동일하다.
    parsed.us_industry = None  # 업종 필터에서 테마로 바꾸는 턴
    parsed.target_symbols = []
    parsed.theme_universe = None
    if _apply_us_theme_companies(parsed, term):
        parsed.universe_source = "theme_catalog"
        _log_llm("✓ US 테마 교체", f"'{term}' → 지정 종목 {len(parsed.target_symbols)}곳")
        return None
    if _apply_us_company_related(parsed, term, on_stage=on_stage):
        return None
    if _ground_us_theme_term(parsed, term, on_stage=on_stage):
        return None

    # 되묻기 — 전략은 그대로 두고 범위를 묻는다(생성 경로와 같은 문구).
    _log_llm("? US 유니버스 교체 되묻기", f"미해결 표현: {term}")
    parsed.us_industry = getattr(parsed, "us_industry", None)
    return ui_language.msg(
        "'{terms}'은(는) 아직 미국 테마 카탈로그에서 찾지 못했어요. 다른 테마로 "
        "바꾸거나, S&P500·나스닥100 같은 지수 유니버스로 진행해 주시겠어요?",
        "I couldn't find '{terms}' in the US theme catalog yet. Could you try a "
        "different theme, or use an index universe like the S&P 500 or Nasdaq-100?",
        terms=term,
    ), []


def _resolve_theme_change(
    parsed: Any, term: str, notices: List[str], on_stage=None,
) -> Optional[tuple[str, List[str]]]:
    """수정 턴의 테마 교체 표현을 지식 조회 체인으로 해석한다(§ 11-3 term-in, 수정 레인).

    생성 경로(planner Universe-first)와 **같은 계약**을 따른다 — 수정 턴만 다르게
    판정하면 "생성 때는 되는데 수정 때는 안 되는" 비대칭이 다시 생긴다(2026-07-30 사고의
    본체는 수정 레인에 이 체인 자체가 없었다는 것):
      ① 카탈로그 후보 2개 이상 = 범위가 갈리는 표현 → 조용히 확정하지 않고 범위 되묻기
      ② 후보 1개인데 표기가 다르면 → 그 정본 표기를 칩 하나로 제시해 확인받는다
         (부분 문자열 일치 자동 확정 금지). 표기 동일성 후보('ESS'→'전력저장장치(ESS)')는
         확인 없이 ③의 적용 경로로 간다 — 생성 레인(planner)과 같은 기준이다
         (2026-09-10: 생성은 후보 1개를 전부 자동 적용하고 수정은 전부 되물어, 같은
         표현이 레인에 따라 다르게 처리되던 비대칭을 한 기준으로 통일했다)
      ③ 후보 0개 → 지식그래프 직접 조회 → 미해석이면 검색 학습 후 재조회 → 그래도
         미해석이면 되묻기(검색이 소진된 표현은 종결 안내)
    적용은 replace_theme_universe — 이전 **테마에서 온** 종목만 교체하고, 사용자가 직접
    지목한 종목은 건드리지 않는다. parsed는 제자리 변형, 안내는 notices에 덧붙인다.
    반환: None(적용 완료) | (질문, 칩) — 되묻기(호출부가 전략을 무변경으로 유지한다)."""
    from engine.knowledge_graph import catalog_theme_candidates
    from engine.nl_parser import (
        SECTOR_REASK_QUESTION,
        SECTOR_REASK_SUGGESTIONS,
        THEME_NOT_FOUND_QUESTION,
        THEME_NOT_FOUND_SUGGESTIONS,
        replace_theme_universe,
    )

    try:
        raw_candidates = [c for c in observed_call("engine.knowledge_graph.catalog_theme_candidates", catalog_theme_candidates, term) if c.get("term")]
    except Exception:  # noqa: BLE001 — 후보 열거 실패가 교체 자체를 막으면 안 된다
        logger.warning("테마 후보 열거 실패 | term=%r", term, exc_info=True)
        raw_candidates = []
    candidates = [c["term"] for c in raw_candidates]
    # 표기 동일성 후보 1개는 확인 대상이 아니다 — 같은 것을 부르는 다른 표기일 뿐이라
    # 아래 적용 경로(replace_theme_universe)가 그대로 해석한다(생성 레인과 같은 기준).
    if len(candidates) == 1 and raw_candidates[0].get("exact"):
        candidates = []
    if len(candidates) >= 2:
        _log_llm("? 테마 범위 되묻기", f"'{term}' 후보 {len(candidates)}개 — 조용한 확정 금지")
        return f"'{term}'의 범위를 어떻게 정할까요?", candidates
    if len(candidates) == 1:
        _log_llm("? 테마 확인 되묻기", f"'{term}' → 카탈로그 '{candidates[0]}' 확인 요청")
        return (
            f"'{term}' 관련주는 '{candidates[0]}' 테마로 정리되어 있어요. "
            "이 범위로 바꿀까요?",
            candidates,
        )
    notice = observed_call("engine.nl_parser.replace_theme_universe", replace_theme_universe, parsed, term)
    if notice is None:
        learned = _ground_sector_term(term, on_stage=on_stage)
        if learned:
            notice = observed_call("engine.nl_parser.replace_theme_universe", replace_theme_universe, parsed, term)
            if notice is None:
                _merge_learned_sector(parsed, learned)
                _log_llm("✓ 검색 학습(테마 교체)", f"'{term}' → 섹터 '{learned}'")
                _append_sector_notice(
                    notices, learned,
                    f"'{term}'은(는) 인터넷 검색으로 확인해 '{learned}' 업종 관련으로 "
                    "해석했어요. 다른 업종을 원하시면 말씀해 주세요.",
                )
                return None
    if notice is None:
        entry = _searched_unresolved_lexicon_entry(term)
        if entry is not None:
            _log_llm("✗ 테마 교체 종결", f"'{term}' — 검색 소진, 전략 불가 안내")
            return (
                THEME_NOT_FOUND_QUESTION.format(term=entry.get("term") or term),
                list(THEME_NOT_FOUND_SUGGESTIONS),
            )
        _log_llm("? 테마 교체 되묻기", f"'{term}' 미해석 — 전략 유지")
        return SECTOR_REASK_QUESTION, list(SECTOR_REASK_SUGGESTIONS)
    # 교체 안내는 사용자 notices에 싣지 않는다(2026-08-02 사용자 지시 — 요약 카드가
    # 유니버스를 이미 표시, 반환 문구는 적용 신호 전용).
    _log_llm("✓ 테마 교체", f"'{term}' → 지정 종목 {len(parsed.target_symbols)}곳")
    return None


def _restore_confirmed_operands(intent, previous, draft, ask, question, answer):
    """Bind one grounded metric selection to the operands of the echoed open question."""
    from strategy_conversation.registry.indicator_registry import resolve

    if (intent.intent != "MODIFY_STRATEGY" or not isinstance(ask, dict)
            or not question or ask.get("question") != question):
        return intent
    saved = ask.get("unresolved_condition")
    if not isinstance(saved, dict) or saved.get("field") not in ("entry_conditions", "exit_conditions"):
        return intent
    field = saved["field"]
    quote, value, operator = saved.get("source_text"), saved.get("value"), saved.get("operator")
    if (not isinstance(quote, str) or not quote or quote not in question
            or quote not in (previous.description or "") or type(value) not in (int, float)
            or value not in _input_number_candidates(quote) or _input_number_candidates(answer)
            or operator not in ("<", "<=", ">", ">=", "==")):
        return intent
    count = len(getattr(draft, field))
    additions = [p for p in intent.patches if p.op == "add"
                 and p.path in (f"/{field}/-", f"/{field}/{count}") and isinstance(p.value, dict)]
    if len(additions) != 1:
        return intent
    patch = additions[0]
    condition = patch.value
    factor = condition.get("factor")
    spec = resolve(factor) if isinstance(factor, str) else None
    evidence = patch.source_text or condition.get("source_text")
    if (not spec or not isinstance(evidence, str) or evidence not in answer
            or spec.display_name not in evidence or spec.display_name not in quote
            or operator not in spec.allowed_operators
            or (saved.get("unit") and condition.get("unit") not in (None, saved["unit"]))
            or condition.get("operator") not in (None, operator)
            or condition.get("value") not in (None, value)):
        return intent
    updated = {**condition, "value": value, "operator": operator}
    if saved.get("unit") and not updated.get("unit"):
        updated["unit"] = saved["unit"]
    replacement = patch.model_copy(update={"value": updated})
    path = f"strategy.{field}[{count}].value"
    return intent.model_copy(update={
        "patches": [replacement if p is patch else p for p in intent.patches],
        "clarification_questions": [q for q in intent.clarification_questions if q.field != path],
    })


def _draft_for_interpreter(draft_spec: Any) -> dict:
    """수정 인터프리터에 보여 줄 초안 — 현금 풀(v16.22)은 가린다.

    현금 풀은 메인 프롬프트가 모르는 칸이고(전용 판정·칩이 채운다), 초안에 실리면 수정 LLM의
    귀속이 흔들린다 — 2026-09-21 실측: "어떤 종목을 적립식으로 사 모을까요?"에 "TIGER 미국S&P500"을
    답하자 3/4가 `/backtest/contribution_amount`에 종목명을 넣어 해석 실패로 끝났다(현금 풀이
    초안에 없던 때는 3/3 etf_theme·symbols로 정상). 패치는 draft_spec 원본에 적용되므로 가린
    칸은 손실 없이 이월된다."""
    from strategy_conversation.interpreter.models import scale_in_view

    draft = draft_spec.model_dump()
    (draft.get("backtest") or {}).pop("cash_pool", None)
    # 사다리 단계는 메인 프롬프트가 가르치는 자리(risk_management.scale_in_buys)로 보인다.
    return scale_in_view(draft)


def _cash_reserve_answer_result(draft_spec: Any, user_input: str, pending_question: Optional[str]) -> Any:
    """현금 하한을 되묻는 중이고 지금 입력이 그 질문의 답이면, 전용 판정으로 값을 옮겨 패치 하나짜리
    해석 결과를 만든다(아니면 None → 일반 수정 인터프리터).

    초안에서 현금 풀을 가렸으므로(_draft_for_interpreter) 수정 LLM은 이 답을 옮길 자리를 모른다.
    "이 질문의 답인가"는 **우리가 낸 질문 문장의 동일성**으로 판정한다(사용자 입력을 읽지 않는다).
    값 옮겨 적기는 LLM(cash_pool_check.check_reserve_answer), 값이 없거나 실패면 None."""
    from strategy_conversation.interpreter import cash_pool_check
    from strategy_conversation.interpreter.llm_strategy_interpreter import (
        InterpreterResult,
        StrategyInterpreter,
    )
    from strategy_conversation.interpreter.models import PatchOp, StrategyIntent
    from strategy_conversation.validation.completeness_validator import CASH_RESERVE_QUESTION

    pool = draft_spec.backtest.cash_pool
    if pool is None or pool.is_complete() or (pending_question or "").strip() not in CASH_RESERVE_QUESTION:
        return None
    interpreter = _get_interpreter(StrategyInterpreter)
    chat = getattr(interpreter, "_chat", None)
    if not callable(chat):
        return None
    verdict = cash_pool_check.check_reserve_answer(user_input, chat)
    if not verdict:
        return None
    (field, value), = verdict.items()
    _log_llm("✓ 현금 하한 답변", f"{field}={value}")
    intent = StrategyIntent(intent="MODIFY_STRATEGY", patches=[PatchOp(
        op="replace", path=f"/backtest/cash_pool/{field}", value=value, source_text=user_input.strip())])
    return InterpreterResult(intent=intent, raw_output="", repair_attempts=0, latency_ms=0.0,
                             model_name=getattr(interpreter, "model_name", "") or "")


def _first_buy_answer_result(draft_spec: Any, user_input: str, pending_question: Optional[str]) -> Any:
    """첫 매수 비중을 되묻는 중이고 지금 입력이 그 질문의 답이면, 전용 판정으로 값을 옮겨 패치 하나짜리
    해석 결과를 만든다(아니면 None → 일반 수정 인터프리터).

    일반 수정 LLM은 이 답의 자리를 못 찾고 칸을 지어냈다(2026-09-28 실측 2/2). "이 질문의 답인가"는
    **우리가 낸 질문 문장의 동일성**으로 판정하고(사용자 입력을 읽지 않는다), 값 옮겨 적기는 LLM
    (tranche_check.check_first_buy_answer) — 현금 하한 답변과 같은 계약."""
    from strategy_conversation.interpreter import tranche_check
    from strategy_conversation.interpreter.llm_strategy_interpreter import (
        InterpreterResult,
        StrategyInterpreter,
    )
    from strategy_conversation.interpreter.models import PatchOp, StrategyIntent
    from strategy_conversation.validation.completeness_validator import FIRST_BUY_QUESTION

    tr = draft_spec.backtest.entry_tranches
    if (tr is None or not tr.levels or tr.first_percent is not None
            or (pending_question or "").strip() not in FIRST_BUY_QUESTION):
        return None
    interpreter = _get_interpreter(StrategyInterpreter)
    chat = getattr(interpreter, "_chat", None)
    if not callable(chat):
        return None
    verdict = tranche_check.check_first_buy_answer(user_input, chat)
    if not verdict:
        return None
    _log_llm("✓ 첫 매수 비중 답변", f"first_percent={verdict['first_percent']}")
    intent = StrategyIntent(intent="MODIFY_STRATEGY", patches=[PatchOp(
        op="replace", path="/backtest/entry_tranches/first_percent", value=verdict["first_percent"],
        source_text=user_input.strip())])
    return InterpreterResult(intent=intent, raw_output="", repair_attempts=0, latency_ms=0.0,
                             model_name=getattr(interpreter, "model_name", "") or "")


def _contribution_symbol_answer_result(draft_spec: Any, user_input: str, pending_question: Optional[str]) -> Any:
    """적립식의 '어떤 종목을 사 모을까요?'를 되묻는 중이면, 전용 판정이 옮겨 적은 종목 표현으로
    패치 하나짜리 해석 결과를 만든다(아니면 None → 일반 수정 인터프리터).

    "이 질문의 답인가"는 우리가 낸 질문 문장의 동일성으로 판정하고, 표현 추출은 LLM, 코드 해석은
    정본 registry다(패치 출처 가드가 registry로 검증한다 — 못 푸는 이름은 거부·안내)."""
    from strategy_conversation.interpreter import contribution_amount_check
    from strategy_conversation.interpreter.llm_strategy_interpreter import (
        InterpreterResult,
        StrategyInterpreter,
    )
    from strategy_conversation.interpreter.models import PatchOp, StrategyIntent
    from strategy_conversation.validation.completeness_validator import CONTRIBUTION_SYMBOL_QUESTION

    bt = draft_spec.backtest
    if ((bt.contribution_amount is None and bt.contribution_period is None)
            or draft_spec.universe.symbols
            or (pending_question or "").strip() not in CONTRIBUTION_SYMBOL_QUESTION):
        return None
    interpreter = _get_interpreter(StrategyInterpreter)
    chat = getattr(interpreter, "_chat", None)
    if not callable(chat):
        return None
    symbols = contribution_amount_check.check_symbol_answer(user_input, chat)
    if not symbols:
        return None
    _log_llm("✓ 적립 종목 답변", f"{symbols}")
    intent = StrategyIntent(intent="MODIFY_STRATEGY", patches=[PatchOp(
        op="replace", path="/universe/symbols", value=symbols, source_text=user_input.strip())])
    return InterpreterResult(intent=intent, raw_output="", repair_attempts=0, latency_ms=0.0,
                             model_name=getattr(interpreter, "model_name", "") or "")


def run_primary_modification(user_input: str, previous_parsed: dict, *args: Any,
                             **kwargs: Any) -> Optional[Dict[str, Any]]:
    """수정 요청의 LLM Interpreter 기본 경로 — 본체는 _run_primary_modification_once(자가 복구 1회 포함)."""
    return _self_repairing(_run_primary_modification_once, user_input, previous_parsed, *args, **kwargs)


@decision_session
def _run_primary_modification_once(
    user_input: str, previous_parsed: dict, on_stage=None,
    previous_explicit_fields: Optional[List[str]] = None,
    pending_ask: Optional[Dict[str, Any]] = None,
    pending_question: Optional[str] = None,
    previous_coach_text: Optional[str] = None,
    previous_declined_fields: Optional[List[str]] = None,
    repair_from: Optional[tuple] = None,
) -> Optional[Dict[str, Any]]:
    """수정 요청의 LLM Interpreter 기본 경로. 성공 시 결과 dict, 폴백 필요 시 None.

    안전 장치(전부 결정론):
    ① 라운드트립 가드 — 기존 전략을 decompile→재compile(+이월)했을 때 원본과 1비트라도
       다르면 StrategySpec이 표현 못 하는 전략(rsi rebound/macd zero 모드 등)이므로 이관을
       거부하고 기존 modify 경로로 폴백한다(목록형 필드 소실 사고 방지의 구조적 보장).
    ② patches 필수 — LLM이 전체 전략을 재출력하면(필드 소실 위험) 수락하지 않는다.
       예외: CLARIFY_STRATEGY(패치 없음)+질문이면 폴백해 질문을 버리는 대신 전략을
       그대로 유지한 채 질문을 clarification 채널로 전달한다(무변경 요약만 재렌더링되던
       2026-07-17 사고 방지).
       예외 2: 패치 없이 EXPLAIN_INDICATOR거나 unsupported_features만 보고된 경우도
       폴백하지 않고 전략을 유지한다(같은 사고의 2차 — 인터프리터가 질문 대신
       unsupported_features=["PBR 개념 설명 요청"]으로 보고). EXPLAIN_INDICATOR(LLM 라벨)면
       /query/general과 같은 LLM 설명을 notices로 실제 답변하고, 아니면 미반영을 알린다.
    ③ 패치 적용 후 검증 READY일 때만 컴파일. 임계값 없는 조건 추가 등은 validate_intent가
       호출하는 validate_completeness가 패치 필드 자체를 겨냥한 질문으로 잡아 아래에서
       전략 무변경+되묻기(clarification_priority=modify_unapplied)로 반환한다(2026-08-02:
       원문 정규식으로 상류에서 가로채던 clarification_for_add 호출 제거, 대원칙 1).
    description·execution_timing·entry_filters는 StrategySpec 밖이므로 원본에서 이월.
    """
    from engine.nl_parser import ParsedStrategy
    from strategy_conversation.compiler.strategy_compiler import StrategyCompileError
    from strategy_conversation.compiler.strategy_decompiler import decompile_strategy
    from strategy_conversation.conversation.patch_applier import (
        DECLINABLE_PATHS, PatchError, apply_patches, is_noop_clear, patch_document)
    from strategy_conversation.interpreter.llm_strategy_interpreter import (
        InterpreterError,
        StrategyInterpreter,
    )
    from strategy_conversation.interpreter.models import StrategyIntent as _Intent
    from strategy_conversation.tools import call as call_tool

    try:
        prev = ParsedStrategy.model_validate(previous_parsed)
    except Exception:  # noqa: BLE001 — 비정상 previous는 기존 경로가 처리
        return None
    # None 파라미터를 엔진 실효값으로 명시 채운다(의미 불변) — 라운드트립이 Registry
    # 표준값(20/60 등)을 채워 '표현 불가'로 오폭하던 것을 막는다(2026-07-26 제주반도체
    # 추가 사고: 기간 없는 골든크로스 전략의 모든 수정이 레거시 레인으로 떨어짐).
    from strategy_conversation.compiler.engine_defaults import materialize_engine_defaults
    prev = materialize_engine_defaults(prev)

    # The primary modification lane never asks the legacy raw-text parser to
    # decide whether a request is eligible for interpretation.

    def _carry_over(parsed):
        return parsed.model_copy(update={
            field: getattr(prev, field) for field in NON_ROUNDTRIP_FIELDS
        })

    draft_spec = decompile_strategy(prev)
    ready_report = ValidationReport(is_valid=True, status="READY")
    try:
        roundtrip = _carry_over(call_tool(
            "compile_strategy",
            intent=_Intent(intent="CREATE_STRATEGY", strategy=draft_spec, confidence=1.0),
            report=ready_report, user_input=prev.description,
        ).parsed)
    except StrategyCompileError:
        return None
    prev_dump = prev.model_dump()
    roundtrip_dump = roundtrip.model_dump()
    if roundtrip_dump != prev_dump:
        diff = _diff_fields(prev_dump, roundtrip_dump)
        _log_llm("↩ 폴백", (
            "라운드트립 불일치(표현 불가 전략) — 기존 수정 경로로 | "
            f"불일치 필드(원본 → 복원본): {'; '.join(diff)}"
        ))
        logger.info("modify primary roundtrip mismatch, falling back to legacy modify")
        return None
    _log_llm("✓ 라운드트립", "기존 전략의 StrategySpec 무손실 변환 확인 — 인터프리터 호출")

    if on_stage is not None:
        on_stage("thinking")
    try:
        result = _cash_reserve_answer_result(draft_spec, user_input, pending_question) \
            or _contribution_symbol_answer_result(draft_spec, user_input, pending_question) \
            or _first_buy_answer_result(draft_spec, user_input, pending_question) \
            or _get_interpreter(StrategyInterpreter).interpret(
                user_input, draft=_draft_for_interpreter(draft_spec), pending_question=pending_question,
                previous_coach_text=previous_coach_text if not pending_question else None,
                repair_from=repair_from,
            )
    except InterpreterError as exc:
        logger.warning("modify primary interpreter failed, falling back | err=%s", str(exc)[:200])
        if getattr(exc, "raw_output", None) is not None:  # 구성 오류(출력 없음)는 형식 실패가 아니다
            _note_failure("FORMAT", exc, None if repair_from else exc.raw_output)
        return None
    except Exception as exc:  # noqa: BLE001
        if config.modify_interpreter_mode() == "llm_first" and isinstance(exc, OSError):
            # llm_first는 레거시 수정 폴백이 없다(2026-07-26 제거) — LLM 서버 연결 장애를
            # None(→되묻기)으로 삼키면 인프라 장애가 "입력을 바꿔라"로 위장된다.
            # 503 경로(main._is_llm_connection_error)가 처리하도록 그대로 던진다.
            raise
        logger.warning("modify primary transport error, falling back | err=%r", exc)
        return None

    intent = _restore_confirmed_operands(result.intent, prev, draft_spec, pending_ask,
                                         pending_question, user_input)
    # 2026-07-26 계약 전환: 인터프리터가 패치를 못 냈을 때 결정론 fast-path(_modify_rule_based,
    # 원문 정규식)에게 해석 가능 여부를 묻던 상담을 제거했다 — llm_first에서 원문 해석은
    # LLM만 한다. 인터프리터가 되묻기·설명도 내지 못한 미해석 발화는 아래 patches 미출력
    # 폴백(None)으로 기존 경로에 넘어간다(레거시 계층 자체는 § 11 격차 1·3의 이관 대상).
    if intent.intent == "CLARIFY_STRATEGY" and not intent.patches and intent.clarification_questions:
        # 되묻기 의도를 폴백으로 버리면 기존 수정 LLM이 무변경 전략을 정상 응답처럼
        # 반환해 질문이 사라진다(2026-07-17 "pbr이 뭐야?" 사고). LLM의 되묻기가 곧
        # 해석 결과다 — 전략을 유지한 채 질문을 채널로 전달한다.
        question, chips, ask = _modify_clarification(
            ValidationReport(clarification_questions=intent.clarification_questions),
            intent, prev,
        )
        _log_llm("✓ 되묻기", (
            f"질문={len(intent.clarification_questions)} — 전략 유지, clarification 채널로"
        ))
        return finalize_user_response({
            "parsed": prev,
            "clarification_question": question,
            "clarification_suggestions": chips,
            "pending_ask": ask,
            # 무변경 되묻기 공통 계약 — 프론트 설정 게이트가 삼키면 질문이 사라진다.
            "clarification_priority": "modify_unapplied",
            "notices": [],
            "interpreter": {
                "mode": "primary_modify_clarify",
                "model_name": result.model_name,
                "prompt_version": result.prompt_version,
                "repair_attempts": result.repair_attempts,
                "llm_latency_ms": result.latency_ms,
                "patch_count": 0,
                "confidence": intent.confidence,
            },
        })
    if not intent.patches and (
        intent.intent == "EXPLAIN_INDICATOR" or intent.unsupported_features
    ):
        # 개념 설명 질문·미지원 개념 요청을 폴백으로 버리면 기존 수정 LLM이 무변경 전략을
        # 정상 응답처럼 반환해 요청이 조용히 사라진다(2026-07-17 "pbr이 뭐야?" 사고 2차 —
        # 인터프리터가 질문을 내지 않고 unsupported_features로만 보고한 케이스). 전략은
        # 그대로 유지하되, 질문이면 /query/general과 같은 LLM 답변을 생성해 notices로
        # 실제 설명을 전달한다("변경하지 않았어요" 안내만 주던 2026-07-19 교정).
        # 질문 판정은 인터프리터 LLM의 라벨(EXPLAIN_INDICATOR)만 쓴다 — 원문 결정적
        # cue(is_definition_question 등)는 계약이 금지한 원문 의도 분류라 제거했다
        # (2026-07-26). 인터프리터가 질문을 unsupported_features로 오라벨하는 드리프트는
        # 프롬프트 규칙 10(설명 질문=EXPLAIN_INDICATOR)이 담당한다.
        from api.intent_routes import generate_general_answer

        is_question = intent.intent == "EXPLAIN_INDICATOR"
        answer = generate_general_answer(user_input) if is_question else None
        if answer:
            notices = [answer]
        elif is_question:
            notices = ["용어·지표 설명 질문으로 이해했지만 지금은 설명을 준비하지 못했어요. "
                       "전략은 변경하지 않았어요."]
        elif _reported_features_echo_input(intent.unsupported_features, user_input):
            # 인터프리터가 미지원 항목에 **발화 전체**를 그대로 담은 경우(오라벨). 그대로
            # 인용하면 "'어떻게 해야 할까?'은(는) 전략 조건으로 반영할 수 없어요"처럼
            # 뜻이 통하지 않는 안내가 나간다 — 조건 이름을 지목하지 않고 사실만 말한다.
            # 판정은 LLM 출력과 입력 문자열의 대조이지 원문 의미 해석이 아니다(§ 3-1).
            notices = ["요청을 전략 조건으로 해석하지 못했어요. 전략은 그대로 두었습니다."]
        else:
            # 사실 한 문장까지가 이 채널의 몫이다 — "그래서 지금 무엇을 하면 되는가"는
            # 진행 상태가 답한다(다음에 정할 조건 되묻기 / 실행 가능 안내, FR-SA-016·019).
            features = ", ".join(_humanize_features(intent.unsupported_features))
            notices = [
                f"'{features}' 조건은 지원하지 않아 전략에 넣지 못했어요. 나머지 조건은 그대로입니다."
            ]
        _log_llm("✓ 설명/미반영", (
            f"intent={intent.intent} 질문={is_question} 답변={'있음' if answer else '없음'} "
            f"미지원={intent.unsupported_features or '[]'} — 전략 유지, notices 채널로"
        ))
        return finalize_user_response({
            "parsed": prev,
            "clarification_question": None,
            "clarification_suggestions": None,
            # 답을 기다리던 질문이 있으면 되붙인다 — 설명 턴이 되묻기를 삼키지 않게.
            **_reattach_open_question(pending_ask, pending_question, prev),
            "notices": notices,
            "interpreter": {
                "mode": "primary_modify_explain" if is_question else "primary_modify_unsupported",
                "model_name": result.model_name,
                "prompt_version": result.prompt_version,
                "repair_attempts": result.repair_attempts,
                "llm_latency_ms": result.latency_ms,
                "patch_count": 0,
                "confidence": intent.confidence,
            },
        })
    if intent.intent == "CONFIRM_RECOMMENDATION" and not intent.patches:
        # § 7 CONFIRM의 자유 서술 레인("응 그걸로", "그대로 좋아"). 확정이라는 판정은
        # 원문 해석이므로 LLM만 한다(intent 라벨). **무엇을** 확정했는지는 묻지 않는다 —
        # 확정은 언제나 우리가 방금 던진 질문에 대한 답이므로 pending_ask.topic으로
        # 결정론이 정한다(§ 20 정정이 되돌림 지점을 LLM에 묻지 않는 것과 같은 이유).
        # 물어본 적이 없거나 확정 가능 필드가 아니면 무엇을 확정했는지 알 수 없다 —
        # 임의로 고르지 말고 기존 경로로 넘긴다(말하지 않은 값 확정 금지).
        confirm_field = strategy_slots.confirmable_field_for_topic(
            (pending_ask or {}).get("topic"))
        if confirm_field is not None:
            from strategy_conversation.response.provenance import merge_explicit_fields

            explicit = merge_explicit_fields(previous_explicit_fields, [confirm_field])
            _log_llm("✓ 추천값 수락", f"{confirm_field} 현재값 확정(값 불변) — topic={pending_ask.get('topic')}")
            question, suggestions, priority, next_ask = _replan_next_question(
                user_input, prev, explicit, previous_declined_fields)
            return finalize_user_response({
                "parsed": prev,
                "clarification_question": question,
                "clarification_suggestions": suggestions,
                "clarification_priority": priority,
                "pending_ask": next_ask,
                "explicit_fields": explicit,
                "notices": [],
                "interpreter": {
                    "mode": "primary_modify_confirm",
                    "model_name": result.model_name,
                    "prompt_version": result.prompt_version,
                    "repair_attempts": result.repair_attempts,
                    "llm_latency_ms": result.latency_ms,
                    "patch_count": 0,
                    "confidence": intent.confidence,
                    "confirmed_fields": [confirm_field],
                },
            })
        _log_llm("↩ 폴백", "추천값 수락이지만 직전 질문이 없어 확정 대상 불명 — 기존 경로로")
    if intent.intent not in ("MODIFY_STRATEGY", "CLARIFY_STRATEGY") or not intent.patches:
        _log_llm("↩ 폴백", f"patches 미출력(intent={intent.intent}) — 기존 수정 경로로")
        logger.info("modify primary without patches (intent=%s), falling back", intent.intent)
        _note_failure("NO_PATCHES", f"intent={intent.intent}")
        return None

    decision_log = current_log()
    checks = required_policy()
    if decision_log is not None:
        for index, patch in enumerate(intent.patches):
            prior_identity = decision_log.bindings.get(id(patch))
            decision_log.bind(patch, prior_identity[0] if prior_identity else f"patch:{index}:{digest(patch)[:16]}",
                              _patch_group_key(patch.path) or f"patch:{index}")
    linked_pairs = []
    blocked_groups_final = set()
    pair_question = None
    held_clarification = None
    # 도메인 보류 질문은 독립 변경을 반영한 뒤에 묻는다 — 그 칩은 이 턴의 최종 전략 위에서
    # 결속해야 한다(아래 소비 지점에서 다시 결속).
    held_rebind_on_final = False
    # 환각 게이트: 출처 인용도 수치 근거도 없는 패치는 지어낸 것이다 — 거부한다(대조, § 3-1).
    from engine.nl_parser import _compact
    compact_input = _compact(user_input)
    input_numbers = _input_number_candidates(user_input)
    verdicts = [
        _patch_provenance_supported(p, compact_input, input_numbers) for p in intent.patches
    ]
    for index, patch in enumerate(intent.patches):
        if checks.blocked(patch):
            verdicts[index] = False
        elif any(i["subject"] is patch and i["kind"] == "holding" and i["status"] == "ACCEPT"
                 for i in checks.items):
            verdicts[index] = True
    # 같은 조건 객체를 겨냥한 형제 패치는 **한 덩어리의 수정**이다(factor·operator·value를
    # 함께 갈아끼우는 조건 교체). 개별 판정하면 일부만 통과해 LLM이 제안한 적 없는 상태가
    # 만들어진다 — "매수조건을 per 50이하로"에서 factor 패치만 인용 오기로 거부돼
    # `ma_crossover <= 50`이라는 불가능한 조건이 남고 검증이 오류로 폴백한 2026-07-31 사고.
    # 그룹 안에서 하나라도 출처가 확인되면 그 그룹은 실재하는 요청이므로 함께 수락한다
    # (§ 3-1 대조의 단위를 필드가 아니라 조건으로 잡는 것 — 근거 없는 그룹은 그대로 거부).
    groups: Dict[str, List[int]] = {}
    for i, p in enumerate(intent.patches):
        key = _patch_group_key(p.path)
        if key is not None:
            groups.setdefault(key, []).append(i)
    for key, idxs in groups.items():
        if len(idxs) < 2 or not any(verdicts[i] for i in idxs):
            continue
        carried = [intent.patches[i].path for i in idxs if not verdicts[i]]
        if carried:
            _log_llm("✓ 형제 패치 근거 전파", (
                f"{key} 그룹에 출처 확인된 패치가 있어 함께 수락: {'; '.join(carried)}"
            ))
        for i in idxs:
            verdicts[i] = True
    # 이미 정한 값을 다시 적은 패치(무변경)는 보류할 변경이 아니다 — 수치 대조에 올리면 바꾼 것
    # 없는 사용자에게 "보류한 변경의 수량과 단위"를 묻는다(2026-11-13 가상 사용자 SU02·SU04).
    from strategy_conversation.conversation.patch_applier import unchanged_replace_indices
    unchanged = unchanged_replace_indices(draft_spec, intent.patches)
    numeric_candidates = [
        (i, p) for i, p in enumerate(intent.patches)
        if not verdicts[i] and p.op in ("add", "replace") and p.source_text
        and i not in unchanged and not checks.blocked(p)
        and isinstance(p.value, (int, float)) and not isinstance(p.value, bool)
    ]
    checks.plan("numeric", [p for _, p in numeric_candidates])
    if numeric_candidates:
        from strategy_conversation.interpreter.numeric_patch_check import confirmed_numeric_patches

        chat = getattr(_get_interpreter(StrategyInterpreter), "_chat", None)
        confirmed_numeric = confirmed_numeric_patches(numeric_candidates, user_input, chat)
        for index, patch in numeric_candidates:
            required_note("numeric", patch, "ACCEPT" if index in confirmed_numeric else "UNRESOLVED", patch.path)
        for index in confirmed_numeric:
            verdicts[index] = True
            _log_llm("✓ 수치 패치 출처 대조", intent.patches[index].path)
    # A literal source quote proves only that the words exist, not that a
    # separate market patch was requested. Ask the existing LLM lane for that
    # semantic verdict; an invalid or unavailable verdict leaves the patch as is.
    market_scope_notices: List[str] = []
    market_candidates = [
        (i, p) for i, p in enumerate(intent.patches)
        if verdicts[i] and p.path == "/universe/markets"
    ]
    checks.plan("market", [p for _, p in market_candidates])
    if market_candidates:
        from strategy_conversation.interpreter.patch_scope_check import (
            market_patch_scope_verdict,
        )

        chat = getattr(_get_interpreter(StrategyInterpreter), "_chat", None)
        for index, patch in market_candidates:
            scope = market_patch_scope_verdict(patch, user_input, chat)
            required_note("market", patch, "ACCEPT" if scope is True else "REJECT" if scope is False else "UNRESOLVED", patch.path)
            if scope is not True:
                verdicts[index] = False
                if scope is False:
                    market_scope_notices.append(
                    "시장 범위 변경은 요청에서 확인되지 않아 기존 범위를 유지했어요."
                    )
                _log_llm("✗ 시장 패치 출처 대조", patch.path)
    # 위험 관리 설정(익절·손절 등)을 비우는 패치도 같다 — 매도 조건 답 전체를 인용으로 단 익절 비우기가
    # 인용 대조를 통과해 기존 익절이 사라졌다(2026-11-06). 사용자가 없애라고 명시했다는 LLM 판정이
    # 있을 때만 남기고, 판정 실패·unclear는 기존 값을 지키며 되묻는다.
    # 이미 비어 있는 설정을 다시 비우는 패치는 바뀌는 것이 없어 묻지 않는다 — 수정 LLM이 '익절 안 함' 한 마디에
    # 위험 관리 칸 전부를 비우면 칸마다 판정이 돌고 "설정을 없앨지" 되묻기까지 나갔다(2026-11-13 실측).
    # 손절·익절은 비움이 곧 '안 함' 신고(_record_null_declines)라 그대로 판정한다.
    draft_doc = patch_document(draft_spec)
    risk_clear_candidates = [
        (i, p) for i, p in enumerate(intent.patches)
        if verdicts[i] and is_risk_clear_patch(p)
        and (p.path in DECLINABLE_PATHS or not is_noop_clear(draft_doc, p))
    ]
    checks.plan("risk_clear", [p for _, p in risk_clear_candidates])
    if risk_clear_candidates:
        from strategy_conversation.interpreter.patch_scope_check import risk_clear_scope_verdict

        chat = getattr(_get_interpreter(StrategyInterpreter), "_chat", None)
        for index, patch in risk_clear_candidates:
            scope = risk_clear_scope_verdict(patch, user_input, chat)
            required_note("risk_clear", patch, "ACCEPT" if scope is True else "REJECT" if scope is False else "UNRESOLVED", patch.path)
            if scope is not True:
                verdicts[index] = False
                _log_llm("✗ 위험 관리 해제 출처 대조", patch.path)
    # An add and an ungrounded remove in the same condition list are one proposed
    # replacement. Applying only the add silently keeps the old condition too.
    pair_ambiguous = False
    for list_field in _CONDITION_LIST_FIELDS:
        adds = [(i, p) for i, p in enumerate(intent.patches)
                if verdicts[i] and p.op == "add" and p.path == f"/{list_field}/-"]
        removes = [(i, p) for i, p in enumerate(intent.patches)
                   if not verdicts[i] and p.op == "remove"
                   and p.path.startswith(f"/{list_field}/")]
        if not adds or not removes:
            continue
        if len(adds) != 1 or len(removes) != 1:
            pair_ambiguous = True
            break
        add_index, add_patch = adds[0]
        remove_index, remove_patch = removes[0]
        token = remove_patch.path.removeprefix(f"/{list_field}/")
        old_conditions = getattr(draft_spec, list_field)
        if (remove_patch.source_text or not token.isdigit()
                or not 0 <= int(token) < len(old_conditions)):
            pair_ambiguous = True
            break
        from strategy_conversation.interpreter.patch_pair_check import classify_condition_pair

        new_quote = add_patch.source_text or (
            add_patch.value.get("source_text") if isinstance(add_patch.value, dict) else None
        )
        verdict = classify_condition_pair(
            user_input, pending_question, list_field,
            old_conditions[int(token)].model_dump(), add_patch.value, new_quote,
            getattr(_get_interpreter(StrategyInterpreter), "_chat", None),
        )
        record("patch_relation", add_patch, "ACCEPT" if verdict in ("replace", "add") else "UNRESOLVED",
               "RELATION_CONFIRMED" if verdict in ("replace", "add") else "RELATION_NOT_CONFIRMED", verdict)
        required_note("pair", add_patch, "ACCEPT" if verdict in ("replace", "add") else "UNRESOLVED", list_field, verdict)

        if verdict == "replace":
            linked_pairs.append((add_patch, remove_patch))
            verdicts[remove_index] = True
            _log_llm("✓ 조건 교체 대조", f"{list_field}[{token}] → 새 조건")
        elif verdict != "add":
            pair_ambiguous = True
            break
    if pair_ambiguous:
        pair_question = "기존 조건을 새 조건으로 바꿀까요, 아니면 새 조건을 추가할까요?"
        for field in _CONDITION_LIST_FIELDS:
            adds = [i for i, p in enumerate(intent.patches) if verdicts[i] and p.op == "add" and p.path == f"/{field}/-"]
            removes = [i for i, p in enumerate(intent.patches) if not verdicts[i] and p.op == "remove" and p.path.startswith(f"/{field}/")]
            if adds and removes:
                for index in adds + removes:
                    verdicts[index] = False
                    required_note("pair", intent.patches[index], "UNRESOLVED", field)
                    record("patch_dependency", intent.patches[index], "UNRESOLVED",
                           "RELATION_NOT_CONFIRMED", group_id=f"ambiguous:{field}")
                if decision_log is not None:
                    decision_log.groups.append({"stage": "dependency_group_hold",
                        "change_group_id": f"ambiguous:{field}", "status": "UNRESOLVED",
                        "action": "HOLD", "reason_code": "RELATION_NOT_CONFIRMED"})
    if pair_ambiguous and not any(verdicts):
        question = pair_question
        _log_llm("? 조건 패치 원자성", "추가·삭제의 관계를 확인하지 못해 둘 다 적용하지 않음")
        return finalize_user_response({
            "parsed": prev,
            "clarification_question": question,
            "clarification_suggestions": None,
            "clarification_priority": "modify_unapplied",
            "pending_ask": {"question": question,
                            "topic": "매수 조건" if list_field == "entry_conditions" else "매도 조건",
                            "chips": []},
            "notices": [],
            "interpreter": {"mode": "primary_modify_ambiguous_patches",
                            "model_name": result.model_name,
                            "prompt_version": result.prompt_version,
                            "repair_attempts": result.repair_attempts,
                            "llm_latency_ms": result.latency_ms,
                            "patch_count": 0,
                            "confidence": intent.confidence},
        })
    # A doubtful condition can be independent of another accepted add. When a
    # question names one of several added conditions, confirm that particular
    # condition before allowing its question to veto the whole modification.
    questioned_adds: Dict[int, int] = {}
    condition_groups = {
        field: [i for i, patch in enumerate(intent.patches)
                if verdicts[i] and patch.op == "add"
                and patch.path == f"/{field}/-" and isinstance(patch.value, dict)]
        for field in _CONDITION_LIST_FIELDS
    }
    for question_index, question in enumerate(intent.clarification_questions):
        match = re.match(
            r"^(?:strategy\.)?(entry_conditions|exit_conditions)\[(\d+)\](?:\.|$)",
            question.field or "",
        )
        if match:
            group = condition_groups.get(match.group(1), [])
            ordinal = int(match.group(2))
            if len(group) >= 2 and ordinal < len(group):
                questioned_adds[question_index] = group[ordinal]
    condition_scope_notices: List[str] = []
    rejected_questioned_adds: set[int] = set()
    # An incomplete second add can block an independent complete add even when
    # the model files its question under another structured field. Check that
    # candidate's provenance without interpreting the utterance here.
    scope_targets = set(questioned_adds.values())
    for group in condition_groups.values():
        if len(group) >= 2:
            scope_targets.update(
                index for index in group
                if intent.patches[index].value.get("value") is None
            )
    checks.plan("condition", [intent.patches[index] for index in sorted(scope_targets)])
    if scope_targets:
        from strategy_conversation.interpreter.patch_scope_check import (
            condition_patch_scope_verdicts,
        )

        candidate_indices = sorted(set(i for group in condition_groups.values() for i in group))
        candidates = [(i, intent.patches[i]) for i in candidate_indices]
        chat = getattr(_get_interpreter(StrategyInterpreter), "_chat", None)
        scope_verdicts = condition_patch_scope_verdicts(candidates, user_input, chat)
        for index in scope_targets:
            scope = scope_verdicts.get(index)
            required_note("condition", intent.patches[index], "ACCEPT" if scope is True else "REJECT" if scope is False else "UNRESOLVED", intent.patches[index].path)
            if scope is not True:
                verdicts[index] = False
                rejected_questioned_adds.add(index)
                if scope is False:
                    condition_scope_notices.append(
                    "요청에서 확인되지 않은 추가 조건은 반영하지 않았어요."
                    )
                _log_llm("✗ 질문 조건 출처 대조", intent.patches[index].path)
    remaining_questions = [
        question for question_index, question in enumerate(intent.clarification_questions)
        if questioned_adds.get(question_index) not in rejected_questioned_adds
    ]
    # 추가만 한 조건 패치의 교체 여부 — 인터프리터가 remove 없이 add만 냈어도 사용자는 기존
    # 조건 전부를 바꾸라고 했을 수 있다("…종목을 진입 대상으로 설정해 주세요", 2026-12-03 사용자 결정:
    # 교체). 그 판정은 LLM(classify_add_only_replacement)이 하고, replace면 기존 조건 삭제 패치를
    # 덧붙여 첫 새 조건과 한 덩어리로 묶는다(그 조건이 거부되면 삭제도 함께 빠진다). 판정 실패·unclear는
    # 종전대로 덧붙인다.
    removed_any = {field for field in _CONDITION_LIST_FIELDS
                   if any(p.op in ("remove", "replace") and p.path.startswith(f"/{field}/")
                          for p in intent.patches)}
    for list_field in _CONDITION_LIST_FIELDS:
        old_conditions = getattr(draft_spec, list_field)
        add_only = [p for i, p in enumerate(intent.patches)
                    if verdicts[i] and p.op == "add" and p.path == f"/{list_field}/-"]
        if not add_only or not old_conditions or list_field in removed_any:
            continue
        from strategy_conversation.interpreter.models import PatchOp as _PatchOp
        from strategy_conversation.interpreter.patch_pair_check import classify_add_only_replacement

        action = classify_add_only_replacement(
            user_input, pending_question, list_field,
            [c.model_dump() for c in old_conditions],
            [p.value.model_dump() if hasattr(p.value, "model_dump") else p.value for p in add_only],
            getattr(_get_interpreter(StrategyInterpreter), "_chat", None),
        )
        if action != "replace":
            continue
        quote = add_only[0].source_text or (
            add_only[0].value.get("source_text") if isinstance(add_only[0].value, dict) else None)
        for position in reversed(range(len(old_conditions))):
            remove_patch = _PatchOp(op="remove", path=f"/{list_field}/{position}", source_text=quote)
            intent.patches.append(remove_patch)
            verdicts.append(True)
            if decision_log is not None:
                decision_log.bind(remove_patch, f"patch:{len(intent.patches) - 1}:{digest(remove_patch)[:16]}",
                                  _patch_group_key(remove_patch.path) or f"patch:{len(intent.patches) - 1}")
            # 첫 새 조건에만 묶는다 — 묶음은 그룹을 합치므로 전부 묶으면 값을 되묻는 조건 하나(거래량 배수)의
            # 보류가 다른 새 조건과 삭제까지 함께 붙잡는다.
            linked_pairs.append((add_only[0], remove_patch))
        _log_llm("✓ 추가→교체 대조", f"{list_field} 기존 {len(old_conditions)}개 → 새 조건 {len(add_only)}개")
    cued_patches, rejected_patches = approve_legacy_patches(intent.patches, verdicts)
    # Confirmed replacement dependencies must be held even when scope rejects
    # the add before the speculative condition checks.
    for left, right in linked_pairs:
        if left in rejected_patches or right in rejected_patches:
            cued_patches = [p for p in cued_patches if p is not left and p is not right]
    if checks.question() is not None:
        held_clarification = checks.question()
        held_patches = [i["subject"] for i in checks.items if i["status"] == "UNRESOLVED"
                        and hasattr(i["subject"], "path")]
        if _self_doubt_patch_fields(held_patches, remaining_questions):
            specific_question = _modify_clarification(
                ValidationReport(clarification_questions=remaining_questions), intent, prev)
            if specific_question[0]:
                held_clarification = specific_question
    if rejected_patches:
        _log_llm("✗ 패치 거부", (
            "발화에 근거 없음(환각 게이트 — 인용 부재·불일치 또는 인용↔값 자릿수 어긋남): "
            + "; ".join(f"{p.op} {p.path}={_short(p.value)}" for p in rejected_patches)
        ))
    # 자기 의심 패치 게이트: 인터프리터가 패치 대상 필드에 스스로 질문을 낸 경우 —
    # 모델이 자기 해석을 불확실하다고 표시한 것이다("삼성전자 관련 etf"를 KOSPI200으로
    # 재해석하며 'KOSPI200인가요, 테마 ETF인가요?' 질문을 병행한 2026-07-27 사고).
    # 그 패치를 적용하는 대신 그 질문을 표면화한다(전략 무변경 — 조용한 오해석 차단).
    doubt_fields = _self_doubt_patch_fields(cued_patches, remaining_questions)
    if doubt_fields:
        question, chips, ask = _modify_clarification(
            ValidationReport(clarification_questions=remaining_questions),
            intent.model_copy(update={"clarification_questions": remaining_questions}), prev,
        )
        if question:
            independent = [patch for patch in cued_patches
                           if not _self_doubt_patch_fields([patch], remaining_questions)]
            if independent:
                for patch in cued_patches:
                    if not any(patch is other for other in independent):
                        record("model_field_question", patch, "UNRESOLVED", "MODEL_REQUESTED_CLARIFICATION")
                cued_patches = independent
                held_clarification = (question, chips, ask)
                if decision_log is not None:
                    decision_log.groups.append({"stage": "model_question_group_hold",
                        "fields": doubt_fields, "status": "UNRESOLVED", "action": "HOLD"})
        if question and held_clarification is None:
            _log_llm("? 자기 의심 패치", (
                f"패치 필드={', '.join(doubt_fields)}에 모델 자신의 질문 병행 — "
                "적용 대신 되묻기(전략 유지)"
            ))
            return finalize_user_response({
                "parsed": prev,
                "clarification_question": question,
                "clarification_suggestions": chips,
                "pending_ask": ask,
                # 전략을 바꾸지 않았다는 사실은 이 질문으로만 드러난다 — 마커가 없으면
                # 프론트 explicit 설정 게이트가 자기 질문("어떤 조건에서 매수할지…")으로
                # 덮어써, 요청이 반영되지 않은 것을 사용자가 알 방법이 사라진다
                # (2026-07-30 사고: 쿠팡 요청이 화면에서 통째로 증발).
                "clarification_priority": "modify_unapplied",
                "notices": [],
                "interpreter": {
                    "mode": "primary_modify_self_doubt",
                    "model_name": result.model_name,
                    "prompt_version": result.prompt_version,
                    "repair_attempts": result.repair_attempts,
                    "llm_latency_ms": result.latency_ms,
                    "patch_count": 0,
                    "confidence": intent.confidence,
                },
            })
    if not cued_patches:
        if held_clarification is not None:
            question, chips, ask = held_clarification
            return finalize_user_response({"parsed": prev, "clarification_question": question,
                "clarification_suggestions": chips, "pending_ask": ask,
                "clarification_priority": "modify_unapplied", "notices": [],
                "interpreter": {"mode": "primary_modify_required_hold", "patch_count": 0,
                                "model_name": result.model_name, "prompt_version": result.prompt_version,
                                "repair_attempts": result.repair_attempts, "llm_latency_ms": result.latency_ms,
                                "confidence": intent.confidence}})
        # 인터프리터가 유효 패치를 못 냈어도, 결정적 지정 종목/섹터 변경은 StrategySpec 밖이라
        # 여기서 구제한다 — 종목-only 수정("삼성전자 투자 하는 전략")은 _modify_rule_based
        # fast-path도 못 잡아(신호·수치 키워드 부재) 여기 도달하는데, 그대로 '해석 못 함'으로
        # 처리하면 지정 종목이 조용히 무시되고 유니버스 전략이 유지된다(FR-STR-068 회귀).
        # [[project_single_asset_backtest]]: 레거시 결정적 오버라이드는 primary에도 미러링.
        from engine.nl_parser import _apply_prompt_overrides
        det = (
            _apply_prompt_overrides(prev, user_input, preserve_universe=True)
            if _us_market_context(prev) and config.prompt_overrides_enabled() else prev
        )
        if det.target_symbols != prev.target_symbols or det.sector != prev.sector:
            _log_llm("✓ 결정적 종목/섹터 수정", "인터프리터 무효 패치 — 결정적 오버라이드로 구제")
            return finalize_user_response({
                "parsed": det,
                "clarification_question": None,
                "clarification_suggestions": None,
                "notices": [],
                "interpreter": {
                    "mode": "primary_modify_deterministic_symbol",
                    "model_name": result.model_name,
                    "prompt_version": result.prompt_version,
                    "repair_attempts": result.repair_attempts,
                    "llm_latency_ms": result.latency_ms,
                    "patch_count": 0,
                    "confidence": intent.confidence,
                },
            })
        # 전량 환각(예: 후속 질문 "다른 예는 없어?"에 임의 패치) — 전략을 그대로 유지하고
        # 미해석을 정직하게 안내한다(QA 20-3: 임의 변형 차단이 핵심). 과거의 질문 판정
        # 정규식(원문 의도 분류)과 fast-path 상담(원문 파서 상담)은 계약 위반이라 제거했다
        # (2026-07-26) — 후속 질문 라우팅은 상류 분류기(history 배선, FR-SA-002c-3) 소관.
        #
        # 다만 종목 패치의 거부 사유는 둘로 갈린다: 이름을 지어냈거나(환각), 사용자가
        # 실제로 부른 이름을 registry가 모르거나(구 사명·미등록·오타). 후자에 "해석하지
        # 못했다"고 답하면 원인이 감춰진다 — 사용자는 분명히 종목을 말했는데 무엇이
        # 문제인지 알 수 없다(2026-08-29 사고: "제이콘텐트리 종목을 추가해줘" → 구 사명이라
        # 무매칭 → 환각으로 판정 → 위 문구). 발화에 그대로 등장하는 이름이면 환각이 아니므로
        # 그 이름을 짚어 안내한다(전략은 여전히 무변경 — 임의 치환 금지).
        unknown_names = _unresolvable_symbol_names(rejected_patches, compact_input)
        if unknown_names:
            names = ", ".join(f"'{n}'" for n in unknown_names)
            notices = [
                f"{names} 종목을 찾지 못해 전략은 그대로 유지했어요. "
                "상장 종목의 정확한 이름이나 6자리 종목코드로 다시 말씀해 주세요."
            ]
        else:
            notices = [
                "요청을 전략 변경으로 해석하지 못해 전략은 그대로 유지했어요. "
                "바꾸고 싶은 조건(예: 손절 10%로, 종목 20개로)을 구체적으로 말씀해 주세요."
            ]
        return finalize_user_response({
            "parsed": prev,
            "clarification_question": None,
            "clarification_suggestions": None,
            # 답을 기다리던 질문이 있으면 되붙인다(감사 #3 C1-T6: 미반영 안내가
            # 열려 있던 익절 질문을 화면에서 지웠다).
            **_reattach_open_question(pending_ask, pending_question, prev),
            "notices": notices,
            "interpreter": {
                "mode": "primary_modify_rejected_patches",
                "model_name": result.model_name,
                "prompt_version": result.prompt_version,
                "repair_attempts": result.repair_attempts,
                "llm_latency_ms": result.latency_ms,
                "patch_count": 0,
                "confidence": intent.confidence,
            },
        })
    _log_llm("✓ 패치 수락", "; ".join(
        f"{p.op} {p.path}={_short(p.value)}" for p in cued_patches
    ))
    try:
        approval = PatchApproval(draft_spec, cued_patches, linked_pairs)
        approval.bind_log(decision_log)
        patched_spec = apply_patches(draft_spec, cued_patches)
    except PatchError as exc:
        _log_llm("↩ 폴백", f"패치 거부: {str(exc)[:150]} — 기존 수정 경로로")
        logger.warning("modify primary patch rejected, falling back | err=%s", exc)
        _note_failure("PATCH_INVALID", f"patches를 초안에 적용하지 못했습니다: {exc}",
                      None if repair_from else getattr(result, "raw_output", None))
        return None
    # 이전 턴까지의 '안 함'은 초안(ParsedStrategy 디컴파일)에 실리지 않는다 — 검증이 '매도 조건 없이 보유'로
    # 정한 전략에 청산 규칙을 다시 묻지 않게 이번 턴 신고와 합쳐 싣는다.
    if previous_declined_fields:
        from strategy_conversation.response.provenance import merge_declined_fields

        patched_spec.declined = merge_declined_fields(previous_declined_fields, patched_spec.declined)

    # 이번 턴이 새로 넣은 유니버스 표현 중 정본 섹터로 풀리지 않는 것(= 테마 표현)은
    # **미지원이 아니라 지식 조회 대상**이다. 검증기(정본 사전만 안다)에 그대로 넘기면
    # 오류로 판정돼 이 레인 전체가 폴백하고, 요청은 무변경으로 끝난다(2026-07-30 사고).
    # 생성 경로에서 검증기가 sectors를 비우고 pre-validation 스냅샷으로 체인을 돌리는
    # 것과 같은 구조 — 여기서는 표현을 미리 떼어 두고 컴파일 뒤 체인에 넘긴다.
    theme_terms = (
        _sector_terms_for_chain(_changed_universe_terms(
            patched_spec.universe, draft_spec.universe))
        if "ETF" not in patched_spec.universe.markets else []
    )
    universe_changed = bool(
        _changed_universe_terms(patched_spec.universe, draft_spec.universe))
    if theme_terms:
        pending_theme = {t.replace(" ", "").lower() for t in theme_terms}
        patched_spec.universe.sectors = [
            s for s in patched_spec.universe.sectors
            if s.replace(" ", "").lower() not in pending_theme
        ]
        _log_llm("▶ 테마 표현 감지", f"{', '.join(theme_terms)} — 검증 대신 지식 조회로")

    modify_intent = _Intent(
        intent="MODIFY_STRATEGY", strategy=patched_spec,
        confidence=intent.confidence, unsupported_features=intent.unsupported_features,
    )
    approval.bind_universe(modify_intent.strategy.universe, decision_log)
    # 조건 인용 대조는 **이번 턴에 새로 들어온** 이동평균·볼린저 조건만 묻는다 — 이월된 조건은
    # 자기 턴에서 이미 판정됐다(해당 조건이 없는 수정 턴은 호출이 없다).
    draft_conditions = list(draft_spec.entry_conditions) + list(draft_spec.exit_conditions)
    added_conditions = [
        cond for cond in list(patched_spec.entry_conditions) + list(patched_spec.exit_conditions)
        if not any(cond == prior for prior in draft_conditions)
    ]
    modify_chat = getattr(_get_interpreter(StrategyInterpreter), "_chat", None)
    # [지역 격리] 수정 턴도 미국 시장으로 넘어갈 수 없다(생성 레인과 같은 계약, 2026-09-21
    # 지시) — 수정은 적용하지 않고 거절 안내를 되묻기 채널로 낸다. 미해석 표현의 시장을
    # LLM에 묻는 ③은 **이번 턴에 새로 들어온 표현**만 대상으로 한다(이월분은 자기 턴에서
    # 판정됐다).
    _added_symbols = [
        s for s in (patched_spec.universe.symbols or [])
        if isinstance(s, str) and s not in (draft_spec.universe.symbols or [])
    ]
    _region_refusal = _kr_region_us_market_refusal(
        modify_intent, modify_chat, only_terms=_added_symbols,
    )
    if _region_refusal is not None and checks.blocked(modify_intent.strategy.universe):
        held_clarification = (_region_refusal, None,
                              {"question": _region_refusal, "topic": "시장", "chips": []})
    elif _region_refusal is not None:
        return finalize_user_response({
            "parsed": prev,
            "clarification_question": _region_refusal,
            "clarification_suggestions": None,
            "clarification_priority": "region_market_unsupported",
            "notices": [],
            "interpreter": {
                "mode": "primary_modify_region_market_refusal",
                "model_name": result.model_name,
                "prompt_version": result.prompt_version,
                "repair_attempts": result.repair_attempts,
                "llm_latency_ms": result.latency_ms,
                "patch_count": 0,
                "confidence": intent.confidence,
            },
        })
    from strategy_conversation.interpreter.check_batch import prepare_chat

    check_chat = (prepare_chat(modify_intent, user_input, modify_chat, only=added_conditions)
                  if config.call_reduction_enabled() else modify_chat)
    bind_conditions(modify_intent.strategy, approval)
    condition_origins = approval.condition_origins(modify_intent.strategy)
    required_targets = checks.conditions(modify_intent, user_input, added_conditions)
    quote_verdicts = _check_condition_quotes(
        modify_intent, user_input, check_chat, only=added_conditions,
    )
    new_condition_roles = {
        id(cond): field for field in _CONDITION_LIST_FIELDS
        for cond in getattr(modify_intent.strategy, field)
        if any(cond is added for added in added_conditions)
    }
    rejected_volume: List[Any] = []
    trading_notices = _resolve_trading_value_comparisons(
        modify_intent, user_input, check_chat, only=added_conditions,
        rejected_volume=rejected_volume,
    )
    _resolve_breakout_price_basis(modify_intent, user_input, check_chat, only=added_conditions)
    checks.settle(required_targets, quote_verdicts)
    _resolve_contribution_plan(
        modify_intent, user_input, check_chat, only=added_conditions,
    )
    _resolve_filler_conditions(modify_intent, user_input, modify_chat, only=added_conditions)
    param_notices = _fill_deterministic_condition_params(modify_intent, quote_verdicts,
                                                        semantic_authority=not _us_market_context(prev))
    if not _us_market_context(prev):
        from strategy_conversation.interpreter.semantic_reconciliation import reconcile_semantic_fields
        reconcile_semantic_fields(modify_intent, user_input, modify_chat, only=added_conditions)
    drop_notices = _drop_fabricated_conditions(
        modify_intent, user_input, quote_verdicts, only=added_conditions,
    )
    guard_kept_ids = {id(c) for field in _CONDITION_LIST_FIELDS
                      for c in getattr(modify_intent.strategy, field)}
    guard_rejected_lists = {field for cond_id, field in new_condition_roles.items()
                            if cond_id not in guard_kept_ids}
    held_conditions = checks.filter_conditions(modify_intent.strategy)
    universe_held = checks.blocked(modify_intent.strategy.universe)
    if held_conditions or universe_held:
        held_clarification = checks.question() or held_clarification
    repair_notices = (param_notices + drop_notices + trading_notices + market_scope_notices
                      + condition_scope_notices)
    # A rejected new condition must not commit its paired remove or replace:
    # either destructive patch would erase the old condition.
    kept_condition_ids = {
        id(cond) for field in _CONDITION_LIST_FIELDS
        for cond in getattr(modify_intent.strategy, field)
    }
    rejected_added_lists = {
        field for cond_id, field in new_condition_roles.items()
        if cond_id not in kept_condition_ids
    }
    # When the only proposed condition was rejected as an unsupported indicator
    # reading, ask the existing holding-period checker whether the quoted
    # request instead specifies a time-based hold. Reapply to the original
    # draft so a rejected replacement cannot erase its old condition.
    holding_recovered = False
    if (len(intent.patches) == len(cued_patches) == len(added_conditions) == 1
            and ((cued_patches[0].op == "add"
                  and any(cued_patches[0].path == f"/{field}/-"
                          for field in _CONDITION_LIST_FIELDS))
                 or (cued_patches[0].op == "replace"
                     and any(cued_patches[0].path.startswith(f"/{field}/")
                             for field in _CONDITION_LIST_FIELDS)))
            and guard_rejected_lists):
        from strategy_conversation.interpreter.holding_period_check import (
            recover_misfiled_holding_period,
        )

        hold_patch = recover_misfiled_holding_period(
            user_input, added_conditions[0].source_text or "", pending_question,
            modify_chat,
        )
        if hold_patch is None:
            required_note("holding", added_conditions[0], "UNRESOLVED", "conditions")
            held_clarification = checks.question()
        if hold_patch is not None:
            try:
                patched_spec = apply_patches(draft_spec, [hold_patch])
            except PatchError:
                pass
            else:
                modify_intent.strategy = patched_spec
                cued_patches = [hold_patch]
                holding_recovered = True
                held_clarification = None
                required_note("holding", hold_patch, "ACCEPT", hold_patch.path,
                              {"recovered_from": added_conditions[0].model_dump()})
                repair_notices = param_notices
                _log_llm("✓ 보유 기간 재해석", f"{hold_patch.path}={hold_patch.value}")
    if (rejected_added_lists or universe_held) and not holding_recovered:
        rejected_cells = {condition_origins[cond_id] for cond_id in new_condition_roles
                          if cond_id not in kept_condition_ids}
        rejection_decisions = []
        for cell in sorted(rejected_cells):
            unresolved = any(condition_origins.get(id(i["subject"])) == cell and i["status"] == "UNRESOLVED"
                             for i in held_conditions)
            row = record("condition_exclusion", cell, "UNRESOLVED" if unresolved else "REJECT", "REQUIRED_HOLD" if unresolved else "EXCLUDED_BY_EXISTING_GUARDS",
                         group_id=approval.owners[cell])
            rejection_decisions.append(row or {"change_group_id": approval.owners[cell], "status": "REJECT"})
        if universe_held:
            rejection_decisions += [{"change_group_id": op["group"], "status": "UNRESOLVED"}
                                   for op in approval.operations if op["field"] == "universe"]
            theme_terms, universe_changed = [], False
        try:
            selected_spec, cued_patches, blocked = approval.restore_rejected(
                draft_spec, modify_intent.strategy, condition_origins, rejected_cells, apply_patches,
                decisions=rejection_decisions)
        except PatchError as exc:
            _note_failure("PATCH_INVALID", f"patches를 초안에 적용하지 못했습니다: {exc}",
                          None if repair_from else getattr(result, "raw_output", None))
            return None
        blocked_groups_final.update(blocked)
        if decision_log is not None:
            decision_log.groups.append({"stage": "modification_group_approval",
                "base_hash": approval.base_hash, "blocked_groups": sorted(blocked),
                "approved_patches": [patch.model_dump() for patch in cued_patches],
                "auxiliary_unresolved_policy": "required_group_hold"})
        modify_intent.strategy = selected_spec
        patched_spec = selected_spec
        repair_notices.append("확인되지 않은 변경은 보류하고 이전 조건을 유지했어요." if held_conditions or universe_held else
                              "거부된 조건 변경은 적용하지 않고 이전 조건을 유지했어요.")
        if not cued_patches:
            return finalize_user_response({
                "parsed": prev, "clarification_question": held_clarification[0] if held_clarification else None,
                "clarification_suggestions": None,
                "pending_ask": held_clarification[2] if held_clarification else None,
                "clarification_priority": "modify_unapplied" if held_clarification else None,
                "notices": repair_notices,
                "interpreter": {"mode": "primary_modify_rejected_condition_pair",
                                "model_name": result.model_name, "prompt_version": result.prompt_version,
                                "repair_attempts": result.repair_attempts, "llm_latency_ms": result.latency_ms,
                                "patch_count": 0, "confidence": intent.confidence},
            })
    _normalize_size_class_labels(modify_intent)
    validation = call_tool("validate_intent", intent=modify_intent)
    validated, report = validation.intent, validation.report
    _log_llm("✓ 검증", (
        f"status={report.status} patches={len(cued_patches)} "
        f"오류={len(report.errors)} 미지원={report.unsupported_features or '[]'}"
    ))
    # Domain validation owns the candidate group, not the entire turn.
    if not _us_market_context(prev) and (report.errors or report.clarification_questions):
        from strategy_conversation.interpreter.domain_approval import approve_domains

        before_blocked = set(blocked_groups_final)
        # 보류 전의 의도·보고서 — 보류된 패치가 의도에서 빠진 뒤에는 옵션 칩(조건 전체를 담은
        # 재전송 칩, "…조건을 빼고 ETF로 바꿔줘")을 만들 재료가 없다.
        pre_domain_validated, pre_domain_report = validated, report
        pre_domain_spec = patched_spec
        domain_spec, domain_patches, domain_blocked, domain_result, domain_notices, domain_questions = approve_domains(
            approval, draft_spec, modify_intent.strategy, condition_origins,
            before_blocked, lambda candidate: call_tool("validate_intent", intent=candidate.model_copy(update={
                "unsupported_features": modify_intent.unsupported_features})), apply_patches)
        if domain_blocked != before_blocked:
            blocked_groups_final.update(domain_blocked)
            cued_patches, patched_spec = domain_patches, domain_spec
            modify_intent.strategy = domain_spec
            validated, report = domain_result.intent, domain_result.report
            repair_notices.extend(domain_notices)
            repair_notices.append("확인되지 않은 변경은 보류하고 이전 조건을 유지했어요.")
            if domain_questions:
                held_report = pre_domain_report.model_copy(deep=True)
                held_report.clarification_questions = domain_questions
                question, chips, ask = _modify_clarification(held_report, pre_domain_validated, prev)
                if question:
                    held_clarification = (question, chips, ask)
                    held_rebind_on_final = True
            elif domain_notices and held_clarification is None:
                conflict = (_capability_conflict_clarification(
                    pre_domain_report, pre_domain_spec, draft_spec, prev)
                    if pre_domain_report.errors else (None, None, None))
                if conflict[0]:
                    # 검증 오류(capability 충돌)는 종전 분기와 같은 질문·제거 칩을 쓴다.
                    held_clarification = (conflict[0], conflict[1],
                                          conflict[2] or _pending_ask_payload(
                                              conflict[0], conflict[1], "전략 조건", prev))
                else:
                    held_clarification = (domain_notices[0], None,
                                          {"question": domain_notices[0], "topic": "전략 조건", "chips": []})
            if any(op["field"] == "universe" and op["group"] in domain_blocked
                   for op in approval.operations):
                theme_terms, universe_changed = [], False
    modification_partial = (not _us_market_context(prev) and not report.errors
                            and bool(report.unsupported_features))
    if not report.is_valid:
        # 오류 없이 질문만 남은 미완성은 두 경우를 구분한다(2026-07-27 재정의):
        #  · 질문이 이번 패치 필드 자체를 가리킴("데드크로스 청산 추가해줘" — 기간 미지정)
        #    → 전략 무변경+구체 질문·옵션 칩(2026-07-26 계약 유지). 칩은 조건 전체를 담아
        #    무상태 재전송으로 조건을 채운다.
        #  · 질문이 전부 다른 슬롯의 완결성(랭킹 추가 후 "리밸런싱 주기?") → 이번 수정은
        #    완결이므로 버리면 안 된다("최근 3개월 수익률 상위 매수" 답변이 폐기되고 매수
        #    조건을 재질문하던 사고). 부분 컴파일로 수정을 반영하고, 다음 질문은 아래 공통
        #    재계획 경로(DAG planner)가 갱신된 State 기준으로 담당한다.
        if not report.errors and report.clarification_questions:
            own_field_questions = _self_doubt_patch_fields(
                cued_patches, report.clarification_questions
            )
            if not own_field_questions:
                modification_partial = True
            else:
                question, chips, ask = _modify_clarification(report, validated, prev)
                if question:
                    _log_llm("✓ 되묻기", (
                        f"패치 필드 미확정 값 질문={len(report.clarification_questions)}"
                        " — 전략 유지, 옵션 칩과 함께 clarification 채널로"
                    ))
                    return finalize_user_response({
                        "parsed": prev,
                        "clarification_question": question,
                        "clarification_suggestions": chips,
                        "pending_ask": ask,
                        # 자기 의심 분기와 같은 이유 — 전략 무변경 되묻기는 프론트 게이트에
                        # 삼켜지면 "요청이 사라진" 것과 구분되지 않는다.
                        "clarification_priority": "modify_unapplied",
                        "notices": [],
                        "interpreter": {
                            "mode": "primary_modify_needs_value",
                            "model_name": result.model_name,
                            "prompt_version": result.prompt_version,
                            "repair_attempts": result.repair_attempts,
                            "llm_latency_ms": result.latency_ms,
                            "patch_count": len(cued_patches),
                            "confidence": intent.confidence,
                        },
                    })
        if not modification_partial and report.errors \
                and config.modify_interpreter_mode() == "llm_first":
            # 검증 오류 = 해석 실패가 아니다(2026-08-02 감사 #3 #1). llm_first에는 레거시
            # 구제가 없어 폴백하면 "해석하지 못했어요"로 원인이 위장된다 — 전략을 그대로
            # 두고 검증기 오류 문장을 되묻기로 전달한다(fast_path_first 롤백 모드는 종전
            # 폴백 유지 — 레거시 레인이 처리할 수 있다).
            question, chips, ask = _capability_conflict_clarification(
                report, patched_spec, draft_spec, prev)
            if question:
                _log_llm("✓ 검증 거부 되묻기", (
                    f"오류={len(report.errors)} 미지원={report.unsupported_features or '[]'}"
                    " — 전략 유지, 검증기 문구를 되묻기로"
                ))
                return finalize_user_response({
                    "parsed": prev,
                    "clarification_question": question,
                    "clarification_suggestions": chips,
                    "pending_ask": ask,
                    # 전략 무변경 되묻기 공통 계약 — 프론트 게이트 삼킴 방지.
                    "clarification_priority": "modify_unapplied",
                    "notices": [],
                    "interpreter": {
                        "mode": "primary_modify_capability_conflict",
                        "model_name": result.model_name,
                        "prompt_version": result.prompt_version,
                        "repair_attempts": result.repair_attempts,
                        "llm_latency_ms": result.latency_ms,
                        "patch_count": len(cued_patches),
                        "confidence": intent.confidence,
                    },
                })
        if not modification_partial:
            _log_llm("↩ 폴백", f"패치 적용 후 검증 미통과(status={report.status}) — 기존 수정 경로로")
            logger.info("modify primary not READY after patch (status=%s), falling back",
                        report.status)
            _note_failure("VALIDATION", "패치를 적용한 전략이 검증을 통과하지 못했습니다: "
                          + "; ".join(report.errors[:3]), None if repair_from else getattr(result, "raw_output", None))
            return None
    # 해석 자기 검증 에이전트(수정 턴) — 이번 발화가 말했는데 패치에 빠진 칸을 채우고, 틀려 보이는
    # 숫자 한 칸은 값 확인 후보로 받는다(생성 턴과 같은 관문, planner/verify_agent.py). 이 턴의
    # 게이트가 거부·보류한 조건은 다시 넣지 못하게 넘긴다.
    value_corrections: List[Dict[str, Any]] = []
    if (config.verify_agent_mode() == "primary" and callable(modify_chat)
            and validated.strategy is not None and not _us_market_context(prev)):
        from strategy_conversation.planner.verify_agent import verify_interpretation

        accepted_ids = {id(patch) for patch in cued_patches}
        # 이번 턴이 지운 조건·비운 설정 칸도 막는다 — "PER 조건은 빼줘"의 PER을 '말했는데 빠진 것'으로
        # 되살리면 사용자의 삭제를 뒤집는다.
        before_sections = {name: getattr(draft_spec, name).model_dump(mode="json")
                           for name in ("risk_management", "portfolio", "backtest")}
        after_sections = {name: getattr(validated.strategy, name).model_dump(mode="json")
                          for name in before_sections}
        verified = verify_interpretation(
            validated, report, user_input, modify_chat, pending_question=pending_question,
            blocked=frozenset(
                (patch.path.split("/")[1], getattr(resolve(patch.value["factor"]), "id", patch.value["factor"]))
                for patch in intent.patches
                if id(patch) not in accepted_ids and isinstance(patch.value, dict)
                and isinstance(patch.value.get("factor"), str) and patch.path.count("/") >= 2
            ) | (_condition_keys(draft_spec) - _condition_keys(validated.strategy)),
            blocked_paths=frozenset(
                f"/{name}/{key}" for name, fields in before_sections.items()
                for key, value in fields.items()
                if value not in (None, [], {}) and after_sections[name].get(key) in (None, [], {})))
        if verified is not None:
            validated, report = verified.intent, verified.report
            value_corrections = verified.corrections
            if verified.patches:
                cued_patches = [*cued_patches, *verified.patches]
                _log_llm("✓ 자기 검증", "빠진 칸 채움 — " + "; ".join(
                    f"{patch.op} {patch.path}" for patch in verified.patches))
    try:
        compiled_base = call_tool(
            "compile_strategy", intent=validated, report=report,
            user_input=prev.description, partial=modification_partial,
        ).parsed
        parsed = _carry_over(compiled_base)
    except StrategyCompileError as exc:
        logger.warning("modify primary compile failed, falling back | err=%s", exc)
        _note_failure("COMPILE", exc, None if repair_from else getattr(result, "raw_output", None))
        return None
    # 이번 턴이 보유 수를 실제로 바꿨으면 그때부터는 사용자가 말한 값이다(_carry_over가
    # 이월한 이전 출처에 이번 턴을 더한다). 판정 근거는 패치 경로뿐이다 — 디컴파일 초안의
    # 값으로는 '말했다'와 '기본값'을 구분할 수 없다.
    from strategy_conversation.response.provenance import explicit_fields_from_patches

    if "max_positions" in explicit_fields_from_patches(cued_patches):
        parsed = parsed.model_copy(update={"max_positions_explicit": True})
    # 레거시 수정 경로와 동일한 결정적 보정(신호 재검증 생략·universe 보존) — 명시된
    # 수치·날짜·리스크 값은 결정적 추출이 최종 진실이다.
    if _us_market_context(parsed) and config.prompt_overrides_enabled():
        from engine.nl_parser import _apply_prompt_overrides
        compiled_dump = parsed.model_dump()
        parsed = _apply_prompt_overrides(
            parsed, user_input, skip_signal_validation=True, preserve_universe=True
        )
        override_diff = _diff_fields(compiled_dump, parsed.model_dump())
        if override_diff:
            _log_llm("✓ 결정적 보정", "; ".join(override_diff))
    # 테마 유니버스 교체(§ 11-3 수정 레인) — 컴파일은 테마 **표기**를 옮길 뿐이고,
    # 그 테마의 상장사를 찾는 것은 지식 조회다. 이 체인이 없으면 인터프리터가 종목코드를
    # 스스로 알아내야 하는 처지가 되어, 모르는 테마의 교체 요청이 무변경으로 끝난다
    # (2026-07-30 "쿠팡 관련주로 수정해줘" 사고).
    notices = list(report.warnings) + repair_notices
    notices += _preparing_notice(report)
    if (universe_changed and prev.theme_universe
            and set(parsed.target_symbols) <= set(prev.target_symbols)):
        # 유니버스를 바꾸는 턴인데 남은 종목이 전부 이전 테마의 목록이다 — 지정 종목이
        # 우선하므로 그대로 두면 새 업종/테마가 아무 효과 없이 삼켜진다(인터프리터가
        # symbols 일부만 remove하는 실측 드리프트도 여기서 함께 정리된다). 사용자가 이번
        # 턴에 새 종목을 지목했으면(이전 목록 밖 코드가 있으면) 건드리지 않는다.
        parsed.target_symbols = []
        parsed.theme_universe = None
        _log_llm("✓ 이전 테마 종목 해제", f"'{prev.theme_universe}' 유래 지정 종목 비움")
    universe_resolutions = []
    if not _us_market_context(parsed) and parsed.etf_theme:
        remember_resolution(universe_resolutions, parsed.etf_theme, parsed, "compiled_etf", field="etf_theme")
    theme_hold = False
    held_theme_terms = []
    if theme_terms:
        # 교체 체인의 입력 상태를 이전 테마로 되돌린다 — replace_theme_universe가
        # "무엇을 비워도 되는지"를 이 출처 표기로 판정한다.
        parsed.theme_universe = prev.theme_universe
        parsed.target_symbols = list(prev.target_symbols)
        theme_ask = (
            _resolve_us_universe_change(parsed, theme_terms[0], notices, on_stage)
            if _us_market_context(parsed)
            else _resolve_theme_change(parsed, theme_terms[0], notices, on_stage)
        )
        if theme_ask is not None and not _us_market_context(prev):
            question, chips = theme_ask
            held_clarification = (question, chips, _pending_ask_payload(question, chips, "유니버스"))
            theme_hold = True
            held_theme_terms = list(theme_terms)
            universe_groups = {op["group"] for op in approval.operations if op["field"] == "universe"}
            blocked_groups_final.update(universe_groups)
            restored, cued_patches, blocked = approval.restore_rejected(
                draft_spec, modify_intent.strategy, condition_origins, set(), apply_patches,
                decisions=[{"change_group_id": group, "status": "UNRESOLVED"}
                           for group in blocked_groups_final])
            blocked_groups_final.update(blocked)
            validation = call_tool("validate_intent", intent=_Intent(intent="MODIFY_STRATEGY", strategy=restored))
            validated, report = validation.intent, validation.report
            if report.errors:
                return finalize_user_response({"parsed": prev, "clarification_question": question,
                    "clarification_suggestions": chips, "clarification_priority": "sector_unresolved",
                    "pending_ask": held_clarification[2], "notices": list(report.errors),
                    "interpreter": {"mode": "primary_modify_theme_ask", "patch_count": 0,
                                    "model_name": result.model_name, "prompt_version": result.prompt_version,
                                    "repair_attempts": result.repair_attempts, "llm_latency_ms": result.latency_ms,
                                    "confidence": intent.confidence}})
            parsed = _carry_over(call_tool("compile_strategy", intent=validated, report=report,
                                 user_input=prev.description, partial=not report.is_valid).parsed)
            parsed.target_symbols, parsed.theme_universe = list(prev.target_symbols), prev.theme_universe
            patched_spec = validated.strategy
            theme_terms, universe_changed = [], False
            notices.append("투자 대상 변경은 확인을 기다리고, 다른 확인된 변경은 반영했어요.")
            for group in universe_groups:
                record("theme_resolution", group, "UNRESOLVED", "UNIVERSE_SCOPE_PENDING",
                       group_id=group, value={"question": question})
        elif theme_ask is not None:
            question, chips = theme_ask
            return finalize_user_response({"parsed": prev, "clarification_question": question,
                "clarification_suggestions": chips, "clarification_priority": "sector_unresolved",
                "pending_ask": _pending_ask_payload(question, chips, "유니버스"), "notices": [],
                "interpreter": {"mode": "primary_modify_theme_ask", "patch_count": 0,
                                "model_name": result.model_name, "prompt_version": result.prompt_version,
                                "repair_attempts": result.repair_attempts, "llm_latency_ms": result.latency_ms,
                                "confidence": intent.confidence}})
        elif not _us_market_context(parsed):
            if parsed.target_symbols != prev.target_symbols or parsed.sector != prev.sector:
                remember_resolution(universe_resolutions, theme_terms[0], parsed, "modify_theme")
    elif parsed.target_symbols == prev.target_symbols:
        # 종목 구성이 그대로면 출처 표기도 그대로 — 컴파일이 초안 표기를 옮겨 놓았을 뿐
        # 이므로 원본 값으로 확정한다(종목이 바뀐 턴이면 위에서 이미 None으로 비웠다).
        parsed.theme_universe = prev.theme_universe
    # 시장 제약 반영(지식 조회) — 지정 종목 모드는 universe 시장이 실행에 반영되지
    # 않아(변환기가 target_symbols 우선) 시장만 바꾸는 패치가 무변경으로 끝난다
    # (2026-08-02 "코스피에만 속한 종목으로 변경" 사고). 테마 유래 종목만 종목 마스터
    # 정본 조회로 필터링한다 — 직접 지목 종목은 불변(filter 내부 가드).
    from engine.nl_parser import filter_target_symbols_by_market, unapplied_market_constraint

    market_note = filter_target_symbols_by_market(parsed)
    if market_note:
        _log_llm("✓ 시장 필터", market_note)
    else:
        unmet = unapplied_market_constraint(parsed)
        if unmet is not None:
            # 이해는 했지만 반영할 수 없다(테마 전체에도 해당 시장 종목 없음) — 시장
            # 패치까지 되돌려 전략을 원상 유지하고 그 사실을 알린다. 침묵 금지:
            # 2026-08-02 "미안해 코피닥 종목만 선택 해줘" 사고 — universe만 KOSDAQ으로
            # 뒤집힌 채 종목은 그대로, 안내도 없어 오타 미해석으로 오인됐다.
            if not _us_market_context(prev):
                universe_groups = {op["group"] for op in approval.operations if op["field"] == "universe"}
                blocked_groups_final.update(universe_groups)
                cued_patches, _ = approval.select(blocked_groups_final)
                restored = validated.strategy.model_copy(deep=True)
                restored.universe = draft_spec.universe.model_copy(deep=True)
                validation = call_tool("validate_intent", intent=_Intent(intent="MODIFY_STRATEGY", strategy=restored,
                                       unsupported_features=validated.unsupported_features))
                validated, report = validation.intent, validation.report
                if report.errors:
                    return None
                parsed = _carry_over(call_tool("compile_strategy", intent=validated, report=report,
                    user_input=prev.description, partial=not report.is_valid).parsed)
                parsed.target_symbols, parsed.theme_universe = list(prev.target_symbols), prev.theme_universe
                patched_spec = validated.strategy
                universe_resolutions = []
                for group in universe_groups:
                    record("market_constraint", group, "REJECT", "NO_MEMBERS_IN_REQUESTED_MARKET", group_id=group)
            parsed.universe = list(prev.universe or [])
            market_label = {"KOSPI": "코스피", "KOSDAQ": "코스닥"}.get(unmet, unmet)
            notices.append(
                f"'{parsed.theme_universe}' 관련 종목에서 {market_label} 소속을 찾지 "
                "못해 투자 대상의 시장 변경을 보류하고 기존 범위를 유지했어요."
            )
            _log_llm("△ 시장 필터 미반영", f"{unmet} 소속 0곳 — 전략 유지+안내")
    # 이번 턴에 이름으로 지목된 종목이 구 사명이면 그 사실을 알린다 — 요약 카드에는
    # 현재 등록명만 뜨므로, 말하지 않으면 다른 종목이 담긴 것처럼 보인다.
    notices += _renamed_symbol_notices(patched_spec.universe.symbols, parsed.target_symbols)
    # 근사 반영 안내 — 초기 파스 레인과 같은 채널(LLM이 신고한 approximated 조건).
    # 수정 레인도 원문 정규식 안내를 더는 받지 않으므로 여기서 함께 낸다.
    if _us_market_context(parsed):
        notices += _approximation_notices(patched_spec)
    final_diff = _diff_fields(prev_dump, parsed.model_dump())
    _log_llm("✓ 수정 완료", f"변경 필드(원본 대비): {'; '.join(final_diff) or '없음'}")

    # 미반영 수치는 로그로만 남긴다 — 안내 폐지(2026-08-01, 초기 파스 레인과 같은 판단).
    if result.unreflected_numbers:
        from strategy_conversation.validation.recall_validator import labels_absent_from

        # description은 사용자 원문 에코라 대조에서 뺀다(초기 파스 레인과 같은 이유).
        payload = parsed.model_dump()
        payload.pop("description", None)
        still_missing = labels_absent_from(result.unreflected_numbers, payload)
        if still_missing:
            _log_llm("△ 미반영(안내 없음)", f"{', '.join(still_missing)}")

    # 수정 턴의 명시 필드는 **이번 턴이 바꾼 것**(패치)에서 판정하고 이전 턴 에코와
    # 합집합한다 — 이전 턴에 말한 값이 이번 턴 침묵으로 지워지지 않게.
    # 패치 적용 후 State에서 판정하면 안 된다: 그 State는 이전 전략을 디컴파일한 초안이라
    # 물질화 기본값이 이미 채워져 있고, 값의 존재로 판정하면 사용자가 말한 적 없는 값이
    # '명시'가 된다(2026-08-02: 기간만 답했는데 초기 자금을 묻지 않게 되던 사고).
    # 다음 질문(큐 소비·재계획)보다 **먼저** 계산한다 — 이전 턴 에코만 넘기면 방금 답한
    # 슬롯이 플래너 눈에 여전히 빈 칸이라 같은 질문을 다시 낸다(2026-09-07 실측: 백테스트
    # 기간을 "2016년부터 2026년까지"로 정확히 답해도 재질문). 칩 확정 레인(run_chip_answer)
    # 이 재계획 전에 명시 필드를 합치는 것과 같은 순서다.
    # 값이 초안과 같은 패치(무변경)는 사용자가 그 값을 정했다는 근거가 못 된다 — "백테스트 돌려"에
    # 기간 5년을 다시 적은 패치가 기간을 명시로 올려 기간 질문이 생략됐다(2026-11-13). 방금 물어본
    # 칸에 대한 답이면 같은 값이어도 확정이다(§ 7 CONFIRM이 topic으로 대상을 정하는 것과 같다).
    asked_field = strategy_slots.slot_for_topic((pending_ask or {}).get("topic"))
    restated = {id(intent.patches[i]) for i in unchanged}
    turn_explicit_fields = _modify_explicit_fields(
        [p for p in cued_patches if id(p) not in restated
         or asked_field in _modify_explicit_fields([p], None)],
        previous_explicit_fields)
    # 수정 턴의 '안 함' 신고(declined 패치)도 생성 턴과 같은 채널로 나른다 — 빠지면 LLM이 거부를
    # 해석했는데도 게이트가 같은 슬롯을 다시 묻는다(2026-11-12 '익절 안 함' 반복 질문).
    turn_declined = list(getattr(validated.strategy, "declined", None) or []) \
        if validated.strategy is not None else []
    declined_fields = None
    if turn_declined:
        from strategy_conversation.response.provenance import merge_declined_fields

        declined_fields = merge_declined_fields(previous_declined_fields, turn_declined)

    # 이월 질문 큐(한 턴에 한 질문)가 있으면 재계획보다 먼저 소비한다 — 자유 서술
    # ('직접 입력' 후 "12% 이상")로 답한 턴에도 남은 기준값 질문이 이어져야 한다.
    # 이미 반영된 항목은 큐 소비가 건너뛴다(재질문 금지).
    queued_next = _next_ask_from_queue(pending_ask, parsed, turn_explicit_fields)
    if held_clarification is not None:
        dag_question, dag_suggestions, dag_pending_ask = held_clarification
        if held_rebind_on_final and dag_pending_ask is not None:
            # 칩 결속은 필드 전체 값을 담는다 — 수정 전 전략(prev) 위에서 결속하면 클릭이 이번 턴에
            # 반영한 독립 변경(새 신고가 조건 등)을 이전 값으로 덮는다(2026-12-03 사고).
            rebound = _pending_ask_payload(
                dag_question, dag_suggestions, dag_pending_ask.get("topic"), parsed)
            if rebound is not None:
                dag_pending_ask = {**dag_pending_ask, **rebound}
                dag_suggestions = rebound["chips"]
        dag_priority = "sector_unresolved" if theme_hold else "modify_unapplied"
        queued = list((pending_ask or {}).get("queue") or [])
        if queued:
            dag_pending_ask.setdefault("queue", []).extend(queued)
    elif pair_question is not None:
        dag_question, dag_suggestions, dag_priority = pair_question, None, "modify_unapplied"
        dag_pending_ask = {"question": pair_question, "topic": "매수 조건" if list_field == "entry_conditions" else "매도 조건", "chips": []}
    elif queued_next is not None:
        dag_question, dag_suggestions, dag_priority, dag_pending_ask = queued_next
    else:
        # Phase 4 primary — 수정 턴 재계획: 최신 입력이 State를 바꿨으니(위 패치 적용),
        # 다음 질문은 갱신된 State 기준으로 DAG planner가 다시 계획한다(유니버스가 바뀌면
        # 후속 질문·칩도 그에 맞게 재생성 — 사용자 계약 "입력은 답변 귀속이 아니라 State
        # 변경 판정이 먼저").
        dag_question, dag_suggestions, dag_priority, dag_pending_ask = _replan_next_question(
            user_input, parsed, turn_explicit_fields,
            declined_fields if declined_fields is not None else previous_declined_fields,
        )
    if value_corrections and held_clarification is None and pair_question is None:
        dag_question, dag_suggestions, dag_priority, dag_pending_ask = _with_value_check(
            _value_check_ask(value_corrections, validated, report, compiled_base, parsed,
                             prev.description, modification_partial),
            dag_question, dag_suggestions, dag_priority, dag_pending_ask)
    if decision_log is not None:
        decision_log.groups.append({"stage": "modification_commit", "base_hash": approval.base_hash,
            "approved_proposals": [patch.model_dump(mode="json") for patch in cued_patches],
            "committed_spec_delta": [patch.model_dump(mode="json") for patch in committed_delta(draft_spec, validated.strategy)],
            "final_state_hash": digest(parsed), "policy": "required_group_hold",
            "groups": [{"change_group_id": group, "verdict_status": decision_log.status(group),
                        "action": "HOLD" if group in blocked_groups_final else "APPLY_CHECKED_POLICY"}
                       for group in sorted({operation["group"] for operation in approval.operations})]})
    return finalize_user_response({
        **({"_notice_context": notice_context(report, validated.strategy, user_input,
            universe_resolutions, held_theme_terms)} if not _us_market_context(parsed) else {}),
        "parsed": parsed,
        "clarification_question": dag_question,
        "clarification_suggestions": dag_suggestions,
        "clarification_priority": dag_priority,
        "pending_ask": dag_pending_ask,
        "explicit_fields": turn_explicit_fields,
        **({"declined_fields": declined_fields} if declined_fields is not None else {}),
        "field_states": _field_states(
            parsed, validated.strategy, report, turn_explicit_fields,
        ),
        # 되돌리기(§ 19)의 근거 — 이 턴이 바꾼 필드 이름. 프론트가 변경 이력에 쌓고
        # 다음 턴에 에코한다(무상태 계약). _diff_fields는 사람이 읽는 로그 문장이라
        # 되돌리기 대상으로 쓸 수 없어 구조화 이름을 따로 낸다.
        "changed_fields": changed_field_names(prev_dump, parsed.model_dump()),
        "notices": notices,
        "interpreter": {
            "mode": "primary_modify",
            "model_name": result.model_name,
            "prompt_version": result.prompt_version,
            "repair_attempts": result.repair_attempts,
            "llm_latency_ms": result.latency_ms,
            "patch_count": len(cued_patches),
            "confidence": intent.confidence,
        },
    })


_interpreter_singleton = None


def _get_interpreter(cls):
    global _interpreter_singleton
    if _interpreter_singleton is None:
        _interpreter_singleton = cls()
    return _interpreter_singleton


def apply_primary_meta(result: dict, primary: Dict[str, Any]) -> None:
    """_build_parse_result 산출물에 primary 경로의 질문/안내/메타를 병합한다.

    인터프리터의 질문이 기존 detect_missing_entry_clarification 질문보다 구체적이므로
    있으면 우선한다. 단, 유니버스 범위 질문(clarification_priority — 테마 관련 상장사
    되묻기 FR-STR-071)은 조건 질문보다 선행 결정 사항이라 덮어쓰지 않는다.
    notices는 뒤에 덧붙인다(하한선 보정 안내가 앞).
    """
    if primary["clarification_question"] and not result.get("clarification_priority"):
        result["clarification_question"] = primary["clarification_question"]
        result["clarification_suggestions"] = primary["clarification_suggestions"]
        # term-in 체인의 미해결 업종 질문(§ 11-3)은 우선순위 마커까지 이월한다 —
        # 프론트 explicit 설정 게이트가 질문을 삼키지 않게(레거시 sector_reask와 동일 계약).
        if primary.get("clarification_priority"):
            result["clarification_priority"] = primary["clarification_priority"]
        # planner ask의 칩 답변 귀속 컨텍스트 — 질문이 채택된 경우에만 함께 이월한다
        # (채택되지 않은 질문의 pending_ask를 에코하면 다음 턴 칩 판정이 어긋난다).
        # **질문과 결속은 함께 움직인다** — primary 질문이 이겼는데 결속만 최소 조건
        # 게이트(main._build_parse_result)의 것이 남으면, 화면의 질문과 다음 턴 귀속
        # 근거가 서로 다른 질문을 가리킨다.
        result["pending_ask"] = primary.get("pending_ask")
    elif primary["interpreter"]["mode"] in ("primary_modify_explain", "primary_modify_unsupported", "primary_modify_rejected_patches"):
        # 전략 무변경 + 설명/미반영 안내 응답 — 프롬프트의 지표 언급("pbr이 뭐야?")에 반응한
        # 기존 되묻기("PBR은 몇 이하로 할까요?")는 설명·안내와 모순되므로 억제한다.
        result["clarification_question"] = None
        result["clarification_suggestions"] = None
    if primary.get("_notice_evidence") is not None:
        result["_notice_evidence"] = list(result.get("_notice_evidence") or []) + primary["_notice_evidence"]
    if primary.get("_notice_context") is not None:
        result["_notice_context"] = primary["_notice_context"]
    if primary["notices"]:
        result["notices"] = list(result.get("notices") or []) + primary["notices"]
    # provenance는 인터프리터가 판정한 경로에서만 갱신한다 — 폴백 경로(질문/설명/미반영)는
    # 이번 턴에 State를 바꾸지 않았으므로 호출부가 이전 턴 에코를 그대로 이월한다.
    if primary.get("explicit_fields") is not None:
        result["explicit_fields"] = primary["explicit_fields"]
    # 거부 목록(‘안 함’)도 같은 계약 — 거부를 만든 턴(거부 칩 클릭)만 갱신하고,
    # 나머지 턴은 호출부(_finalize_parse_result)가 이전 턴 에코를 이월한다.
    if primary.get("declined_fields") is not None:
        result["declined_fields"] = primary["declined_fields"]
    # 상태 축(§ 5)도 같은 계약 — 인터프리터가 State를 판정한 턴에서만 갱신한다.
    if primary.get("field_states"):
        result["field_states"] = primary["field_states"]
    # 값 미정으로 컴파일에서 제외된 조건 — parsed에 없는 "이해한 조건"의 유일한 채널이라
    # 질문 채택 여부와 무관하게 이월한다(질문이 explicit 게이트에 밀려도 요약에는 보여야 한다).
    if primary.get("pending_conditions") is not None:
        result["pending_conditions"] = primary["pending_conditions"]
    # 변경 이력(§ 19)도 같은 계약. 빈 목록도 유효한 값이라 None만 걸러낸다 —
    # "이 턴은 아무것도 바꾸지 않았다"는 사실 자체가 이력에 남아야 한다.
    if primary.get("changed_fields") is not None:
        result["changed_fields"] = primary["changed_fields"]
    result["runtime"]["interpreter"] = primary["interpreter"]


# Dedicated producers retain structured scope even while their public return
# contract remains list[str]. Remaining root messages bind to the result snapshot.
from strategy_conversation.response.notice_evidence import wrap_producer as _notice_producer
_renamed_symbol_notices = _notice_producer(_renamed_symbol_notices, "renamed_symbols")
_approximation_notices = _notice_producer(_approximation_notices, "approximation")
_preparing_notice = _notice_producer(_preparing_notice, "data_preparing", kind="TRANSITION")
_drop_fabricated_conditions = _notice_producer(_drop_fabricated_conditions, "condition_exclusion", kind="TRANSITION")

_resolve_trading_value_comparisons = _notice_producer(_resolve_trading_value_comparisons, "trading_comparison", kind="TRANSITION")
_dedupe_relative_return_against_ranking = _notice_producer(_dedupe_relative_return_against_ranking, "return_ranking",
    fields=("ranking_metric", "ranking_components", "ranking_lookback_days"))
