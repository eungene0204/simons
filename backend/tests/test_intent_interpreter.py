"""의도 분류 계약 레인 — 원문 → LLM → 구조화 출력 → 형식 정규화 → 도메인 정책.

검증 대상은 '정규식이 원문을 해석하지 않는다'는 계약과, LLM 라벨이 정해진 정책
응답으로 이어지는지다. 의미 판정 자체(어떤 문장이 어떤 라벨인가)는 LLM 소관이라
여기서 단정하지 않는다 — 그건 QA 하니스(scripts/qa_*)의 영역이다.
"""

from __future__ import annotations

import json

import pytest

from intent import interpreter
from intent.classifier import classify
from intent import clarify_targets
from intent.schemas import ChatTurn, QueryIntent, WorkflowEffect, WorkflowStatus


def stub_llm(intent: str, **extra):
    """구조화 출력을 그대로 돌려주는 LLM 스텁."""
    payload = json.dumps({"intent": intent, **extra}, ensure_ascii=False)
    return lambda system, user: payload


def capturing_llm(intent: str = "STRATEGY_ADVICE"):
    """LLM에 실제로 전달된 user 메시지를 잡아두는 스텁."""
    seen: dict[str, str] = {}

    def _llm(system, user):
        seen["system"] = system
        seen["user"] = user
        return json.dumps({"intent": intent})

    return _llm, seen


# ── 형식 정규화(입력이 LLM 출력) ─────────────────────────────────────────────

@pytest.mark.parametrize(
    "raw",
    [
        '{"intent": "OFF_TOPIC"}',
        '```json\n{"intent": "OFF_TOPIC"}\n```',
        '<think>음 이건 잡담인가</think>{"intent":"OFF_TOPIC"}',
        '설명을 붙이면 {"intent": "OFF_TOPIC"} 입니다',
    ],
)
def test_json_boundary_extraction_handles_wrappers(raw):
    assert interpreter.extract_json_object(raw) == {"intent": "OFF_TOPIC"}


def test_json_extraction_returns_none_instead_of_guessing():
    """JSON이 없으면 임의 보정하지 않고 실패로 끝난다(계약: 후처리 보정 금지)."""
    assert interpreter.extract_json_object("잘 모르겠어요") is None
    assert interpreter.extract_json_object("") is None


def test_bare_enum_value_is_repaired():
    """4B가 enum 값을 따옴표 없이 내놓는 형식 결함을 수리한다(2026-08-03 사고 —
    '면역항암제 관련주 투자 전략'이 6/20 확률로 UNKNOWN→일반 정의 답변으로 빠짐)."""
    raw = ('{"intent": "STRATEGY_ADVICE", "stock_name": null, '
           '"refers_to_last_stock": false, "workflow_effect": NONE, '
           '"modify_target": null}')
    assert interpreter.extract_json_object(raw) == {
        "intent": "STRATEGY_ADVICE",
        "stock_name": None,
        "refers_to_last_stock": False,
        "workflow_effect": "NONE",
        "modify_target": None,
    }


def test_bare_enum_repair_keeps_lowercase_literals_and_strings_intact():
    """수리는 값 자리의 대문자 bare 토큰만 감싼다 — 정상 JSON은 그대로 통과한다."""
    good = '{"intent": "OFF_TOPIC", "workflow_effect": "NONE", "flag": true}'
    assert interpreter.extract_json_object(good) == {
        "intent": "OFF_TOPIC", "workflow_effect": "NONE", "flag": True,
    }
    # 수리로도 안 되는 절단 출력은 여전히 실패 보고다.
    assert interpreter.extract_json_object('{"intent": STRATEGY_ADVICE, "x": ') is None


@pytest.mark.parametrize(
    "value, expected",
    [
        ("OFF_TOPIC", "OFF_TOPIC"),
        ("off_topic", "OFF_TOPIC"),
        ("off-topic", "OFF_TOPIC"),
        ("  Off Topic  ", "OFF_TOPIC"),
        ("STRATEGY_ADVICE", "STRATEGY_ADVICE"),
    ],
)
def test_label_normalization(value, expected):
    assert interpreter.normalize_intent_label(value) == expected


@pytest.mark.parametrize("value", ["NOT_A_LABEL", "", None, 42, {"a": 1}])
def test_unknown_label_is_rejected(value):
    assert interpreter.normalize_intent_label(value) is None


@pytest.mark.parametrize("value", ["null", "none", "없음", "", "  ", None, 7])
def test_empty_stock_name_variants_become_none(value):
    interp = interpreter.interpret("아무 말", stub_llm("STRATEGY_ADVICE", stock_name=value))
    assert interp is not None and interp.stock_name is None


# ── 실패 보고(정규식 재해석 폴백 없음) ────────────────────────────────────────

def test_malformed_output_reports_failure_without_regex_reinterpretation():
    result = classify("원자력 업종만 테스트 하고 싶어", llm=lambda s, u: "음... 글쎄요")
    assert result.intent == QueryIntent.UNKNOWN
    assert result.suggested_reply is None
    assert "해석 실패" in result.reason
    # 실패 보고 플래그 — 프론트가 이걸 봐야 실패 UNKNOWN을 일반 지식 답변으로 위장하지
    # 않는다(2026-08-03 사고). LLM이 판단한 UNKNOWN 라벨과 구분되는 축이다.
    assert result.interpretation_failed is True


def test_llm_unavailable_reports_interpretation_failure():
    result = classify("면역항암제 관련주 투자 전략", llm=None)
    assert result.intent == QueryIntent.UNKNOWN
    assert result.interpretation_failed is True


def test_llm_judged_unknown_is_not_a_failure():
    """LLM이 스스로 UNKNOWN 라벨을 낸 것은 해석 실패가 아니다 — 일반 답변 경로 유지."""
    result = classify("아무 말", llm=stub_llm("UNKNOWN"))
    assert result.intent == QueryIntent.UNKNOWN
    assert result.interpretation_failed is False


def test_unavailable_llm_reports_failure_and_does_not_refuse():
    """LLM이 없으면 UNKNOWN 실패 보고 — 정규식으로 판정해 거절 문구를 내지 않는다."""
    result = classify("원자력 업종만 테스트 하고 싶어", llm=None)
    assert result.intent == QueryIntent.UNKNOWN
    assert result.suggested_reply is None


def test_llm_connection_error_propagates():
    """연결 장애는 None으로 위장하지 않고 그대로 올린다(503 경로가 처리)."""
    def boom(system, user):
        raise ConnectionError("modal down")

    with pytest.raises(ConnectionError):
        classify("아무 말", llm=boom)


# ── 도메인 정책(라벨 → 정형 응답) ────────────────────────────────────────────

@pytest.mark.parametrize(
    "label, marker",
    [
        ("OFF_TOPIC", "현재 질문에는 도움을 드릴 수 없어요"),
        ("STRATEGY_PICK", "어떤 전략이 더 좋은지 판단하거나 추천해"),
        ("PERSONAL_ADVICE", "개인 상황에 맞춘 전략이나 종목 추천은 제공하지 않아요"),
        ("LIVE_TRADING", "실제 계좌로 매매를 실행하거나"),
        ("UNSUPPORTED_FEATURE", "전략 생성·검증·백테스트 전문 도구"),
        ("ONBOARDING", "단계별로 함께 전략을 만들어"),
    ],
)
def test_label_maps_to_policy_reply(label, marker):
    """[규제 안전] 안내 문구는 LLM이 짓지 않고 라벨에서 결정적으로 나온다."""
    result = classify("아무 말", llm=stub_llm(label))
    assert result.intent == QueryIntent(label)
    assert marker in (result.suggested_reply or "")


def test_strategy_advice_carries_no_canned_reply():
    """전략 요청은 정형 응답으로 끝내지 않고 파싱(인터프리터)으로 흘려보낸다."""
    result = classify("원자력 업종만 테스트 하고 싶어", llm=stub_llm("STRATEGY_ADVICE"))
    assert result.intent == QueryIntent.STRATEGY_ADVICE
    assert result.suggested_reply is None


def test_prompt_separates_performance_goals_from_selection_criteria():
    """[규제 안전, 2026-08-23 사고] 'CAGR 최대화·MDD 최소화 전략 만들자'가
    STRATEGY_ADVICE로 분류돼 추천 불가 안내 없이 빌더로 바로 들어갔다 — 9B가 CAGR·MDD를
    '종목 선별 기준(지표명)'으로 읽은 것이다. 성과 지표는 백테스트 **결과**이지 조건이
    아니므로, 그것만 말한 요청은 전략을 대신 골라 달라는 열린 요청(STRATEGY_PICK)이다.
    라이브 게이트는 scripts/qa_intent_open_pick_scope.py."""
    prompt = interpreter.SYSTEM_PROMPT
    pick_block = prompt.split("STRATEGY_PICK —")[1].split("PERSONAL_ADVICE —")[0]
    assert "성과 목표만" in pick_block
    assert "결과로 나오는 수치" in pick_block
    # 진행 중인 전략의 성과 개선은 다듬기다 — 안내문이 대화를 끊지 않아야 한다.
    assert "[진행 중인 전략]이 있는 상태에서" in pick_block


# ── 종목 정본 매핑(원문 스캔이 아니라 LLM 추출 문자열 → registry) ──────────────

def test_stock_name_from_llm_is_resolved_through_registry():
    result = classify(
        "그거 지금 사도 될까?", llm=stub_llm("STOCK_ANALYSIS", stock_name="삼성전자")
    )
    assert [s.symbol for s in result.symbols] == ["005930"]
    assert "삼성전자" in (result.suggested_reply or "")


def test_stock_not_named_by_llm_is_not_scanned_from_raw_text():
    """원문에 종목명이 있어도 LLM이 뽑지 않았으면 registry를 태우지 않는다 —
    원문 스캔(find_in_text(user_input)) 부활 방지."""
    result = classify("삼성전자 지금 사도 될까?", llm=stub_llm("STOCK_ANALYSIS"))
    assert result.symbols == []


def test_anaphora_resolves_from_last_symbol_when_llm_flags_it():
    result = classify(
        "이 종목 팔까?",
        last_symbol="005930",
        llm=stub_llm("STOCK_ANALYSIS", refers_to_last_stock=True),
    )
    assert [s.symbol for s in result.symbols] == ["005930"]


# ── LLM에 전달되는 맥락 ──────────────────────────────────────────────────────

def test_active_strategy_context_is_sent_to_llm():
    """진행 중인 전략 여부가 LLM 입력에 들어가야 짧은 수정 발화를 잡담으로 오판하지 않는다."""
    llm, seen = capturing_llm()
    classify("원자력 업종만 테스트 하고 싶어", llm=llm, active_strategy=True)
    assert "[진행 중인 전략] 있음" in seen["user"]


def test_history_is_sent_to_llm():
    llm, seen = capturing_llm()
    classify(
        "그럼 원자력만",
        llm=llm,
        history=[ChatTurn(role="user", text="원자력 관련주로 모멘텀 전략 만들어줘")],
    )
    assert "원자력 관련주로 모멘텀 전략" in seen["user"]
    assert "[최신 입력]" in seen["user"]


def test_prompt_does_not_receive_regex_derived_hints():
    """프롬프트에는 원문과 맥락만 들어간다 — 정규식이 미리 뽑은 신호를 주입하지 않는다."""
    llm, seen = capturing_llm()
    classify("PBR 1 이하 저평가 종목", llm=llm)
    assert "PBR 1 이하 저평가 종목" in seen["user"]
    for leaked in ("screening=", "finance_cue=", "strategy_kw="):
        assert leaked not in seen["user"]


# ── 워크플로 제어(설계 스펙 §4 — Conversation Mode / Workflow Effect 분리) ─────
# 제어 효과는 라벨과 직교하는 축이다. LLM은 효과를 '제안'만 하고, 성립 여부와 다음
# 상태는 결정론 코드가 정한다(스펙 §18 — LLM이 State를 직접 바꾸지 않는다).


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("CANCEL", WorkflowEffect.CANCEL),
        ("cancel", WorkflowEffect.CANCEL),
        ("roll back", WorkflowEffect.ROLLBACK),
        ("roll-back", WorkflowEffect.ROLLBACK),
        # 목록 밖 표기를 제어 동작으로 승격하지 않는다.
        ("DESTROY", WorkflowEffect.NONE),
        ("", WorkflowEffect.NONE),
        (None, WorkflowEffect.NONE),
        (3, WorkflowEffect.NONE),
    ],
)
def test_workflow_effect_label_normalization(raw, expected):
    assert interpreter.normalize_workflow_effect(raw) == expected


def test_missing_effect_field_does_not_fail_intent_classification():
    """효과 미출력은 라벨 분류를 실패로 만들지 않는다 — NONE이 기존 동작 그대로다."""
    result = classify("RSI 30 이하 매수 전략", llm=stub_llm("STRATEGY_ADVICE"))
    assert result.intent == QueryIntent.STRATEGY_ADVICE
    assert result.workflow_effect == WorkflowEffect.NONE


def test_cancel_requires_active_strategy():
    """되돌리거나 멈출 전략이 없으면 제어는 성립하지 않고 NONE으로 강등된다."""
    result = classify(
        "그만할래",
        llm=stub_llm("STRATEGY_ADVICE", workflow_effect="CANCEL"),
        active_strategy=False,
    )
    assert result.workflow_effect == WorkflowEffect.NONE
    assert result.workflow_status == WorkflowStatus.IDLE


def test_cancel_with_active_strategy_transitions_and_explains():
    result = classify(
        "그만할래",
        llm=stub_llm("STRATEGY_ADVICE", workflow_effect="CANCEL"),
        active_strategy=True,
    )
    assert result.workflow_effect == WorkflowEffect.CANCEL
    assert result.workflow_status == WorkflowStatus.CANCELLED
    assert result.suggested_reply is not None


def test_resume_requires_paused_status():
    """멈춘 적이 없으면 이어갈 것도 없다 — 직전 상태가 판정 입력이다."""
    stub = stub_llm("STRATEGY_ADVICE", workflow_effect="RESUME")
    assert classify(
        "아까 하던 거 계속하자", llm=stub, active_strategy=True,
        workflow_status=WorkflowStatus.ACTIVE,
    ).workflow_effect == WorkflowEffect.NONE
    resumed = classify(
        "아까 하던 거 계속하자", llm=stub, active_strategy=True,
        workflow_status=WorkflowStatus.PAUSED,
    )
    assert resumed.workflow_effect == WorkflowEffect.RESUME
    assert resumed.workflow_status == WorkflowStatus.ACTIVE


def test_pause_preserves_status_transition():
    result = classify(
        "잠깐 멈춰줘",
        llm=stub_llm("STRATEGY_ADVICE", workflow_effect="PAUSE"),
        active_strategy=True,
    )
    assert result.workflow_effect == WorkflowEffect.PAUSE
    assert result.workflow_status == WorkflowStatus.PAUSED


def test_rollback_carries_no_canned_reply():
    """되돌리기 안내 문구는 **결과**에 달려 있다(어느 변경을 되돌렸는지·되물어야 하는지).

    그 결과는 변경 이력을 들고 있는 프론트가 복원을 마친 뒤에야 정해지므로, 분류기가
    미리 문구를 정하면 실제 결과와 어긋난다(§ 19). 상태는 바꾸지 않는다 — 되돌리기의
    성공 여부를 여기서 알 수 없기 때문이다."""
    result = classify(
        "아까 바꾼 거 되돌려",
        llm=stub_llm("STRATEGY_ADVICE", workflow_effect="ROLLBACK"),
        active_strategy=True,
        workflow_status=WorkflowStatus.ACTIVE,
    )
    assert result.workflow_effect == WorkflowEffect.ROLLBACK
    assert result.workflow_status == WorkflowStatus.ACTIVE
    assert result.suggested_reply is None


@pytest.mark.parametrize(
    "intent",
    [
        "PERSONAL_ADVICE",
        "LIVE_TRADING",
        "UNSUPPORTED_FEATURE",
        "STOCK_PICK",
        "STRATEGY_PICK",
        "OFF_TOPIC",
        "GREETING",
        "ONBOARDING",
        "STOCK_ANALYSIS",
    ],
)
def test_regulatory_gate_labels_reject_workflow_control(intent):
    """[규제 안전] 제어가 정형 안내를 삼키지 못한다 — 게이트 라벨에서는 항상 NONE."""
    result = classify(
        "그만할래",
        llm=stub_llm(intent, workflow_effect="CANCEL"),
        active_strategy=True,
    )
    assert result.workflow_effect == WorkflowEffect.NONE
    # 라벨이 정한 안내는 그대로 나간다(제어 안내로 대체되지 않는다).
    assert "취소했습니다" not in (result.suggested_reply or "")


def test_workflow_status_survives_interpretation_failure():
    """분류 실패가 사용자의 '멈춤' 상태를 조용히 해제하면 안 된다."""
    result = classify(
        "???", llm=lambda s, u: "무슨 말인지 모르겠어요",
        workflow_status=WorkflowStatus.PAUSED,
    )
    assert result.intent == QueryIntent.UNKNOWN
    assert result.workflow_status == WorkflowStatus.PAUSED


def test_effect_is_sent_in_output_contract():
    """프롬프트의 출력 형태에 제어 키가 있어야 작은 모델이 그 필드를 채운다."""
    assert '"workflow_effect"' in interpreter.SYSTEM_PROMPT


# ── 정정(설계 스펙 § 20) ──────────────────────────────────────────────────────
# CORRECT는 되돌리기와 다르다: 되돌린 **자리에 새 지시를 적용**한다.


def test_correct_requires_something_to_correct():
    """되돌릴 State가 없으면 정정이 아니라 그냥 새 요청이다 — NONE 강등 후 일반 파스."""
    result = classify(
        "아니 그런 뜻이 아니라 ETF도 후보에 넣어줘",
        llm=stub_llm("STRATEGY_ADVICE", workflow_effect="CORRECT"),
        active_strategy=False,
    )
    assert result.workflow_effect == WorkflowEffect.NONE


def test_correct_keeps_workflow_active():
    """정정은 작업을 계속한다 — 되돌리고 끝나는 ROLLBACK과 다르다."""
    result = classify(
        "아니 그런 뜻이 아니라 ETF도 후보에 넣어줘",
        llm=stub_llm("STRATEGY_ADVICE", workflow_effect="CORRECT"),
        active_strategy=True,
    )
    assert result.workflow_effect == WorkflowEffect.CORRECT
    assert result.workflow_status == WorkflowStatus.ACTIVE


def test_correct_carries_no_canned_reply():
    """[스펙 § 20] 잘못 해석한 것을 변명하지 않는다 — 재해석 결과가 그대로 답이다."""
    result = classify(
        "아니 그게 아니라 관련 ETF를 추가하라는 거야",
        llm=stub_llm("STRATEGY_ADVICE", workflow_effect="CORRECT"),
        active_strategy=True,
    )
    assert result.suggested_reply is None


def test_correct_is_blocked_on_regulatory_gate_labels():
    result = classify(
        "아니 그게 아니라",
        llm=stub_llm("PERSONAL_ADVICE", workflow_effect="CORRECT"),
        active_strategy=True,
    )
    assert result.workflow_effect == WorkflowEffect.NONE


def test_prompt_separates_correct_from_rollback_and_update():
    """실측에서 갈릴 두 경계를 프롬프트가 명시한다."""
    assert "올바른 지시가 함께 있는가" in interpreter.SYSTEM_PROMPT
    assert "직전 해석이" in interpreter.SYSTEM_PROMPT


# ── 값 없이 지목된 수정 대상(clarify_target) ─────────────────────────────────
# 되묻기 판정을 원문 정규식에서 LLM 레인으로 옮긴 축(nl_interpretation_contract § 11-20).
# LLM은 대상을 제안만 하고, 성립 여부는 결정론 코드가 정한다(_resolve_workflow와 같은 계약).

@pytest.mark.parametrize(
    "raw, expected",
    [
        ("stop_loss", "stop_loss"),
        ("  STOP_LOSS  ", "stop_loss"),
        ("take-profit", "take_profit"),
        ("operating_margin", "operating_margin"),   # 재무 지표 키(정본 JSON)
        ("condition", "condition"),
        ("null", None),
        ("없음", None),
        ("손절", None),                              # 목록 밖 표기는 승격하지 않는다
        ("전혀_모르는_필드", None),
        (None, None),
        (123, None),
    ],
)
def test_clarify_target_normalization(raw, expected):
    assert clarify_targets.normalize_clarify_target(raw) == expected


def test_clarify_target_requires_active_strategy():
    """진행 중인 전략이 없으면 바꿀 대상도 없다 — None 강등(첫 발화는 파싱으로)."""
    result = classify(
        "손절 바꿔줘",
        llm=stub_llm("STRATEGY_ADVICE", modify_target="stop_loss"),
        active_strategy=False,
    )
    assert result.clarify_target is None


def test_clarify_target_survives_with_active_strategy():
    result = classify(
        "손절 바꿔줘",
        llm=stub_llm("STRATEGY_ADVICE", modify_target="stop_loss"),
        active_strategy=True,
    )
    assert result.clarify_target == "stop_loss"


# ── 값이 함께 온 수정 요청은 되묻지 않는다(2026-08-17 사고) ─────────────────
# '손절을 -15%로 해줘'에 "손절 기준을 몇 %로 변경할까요?"가 떴다. 9B는 "값이 함께 있으면
# null"이라는 조건부 규칙을 지키지 않고(실측 9/9 대상 출력) 값이 있어도 대상을 냈다.
# 출력 형태를 대상·값 표기·삭제 여부 3축으로 바꿔 LLM은 값을 **뽑기만** 하고, 되묻기
# 승격은 결정론이 표기 유무로 정한다. 값 표기의 내용은 읽지 않는다.

@pytest.mark.parametrize(
    "value",
    ["-15%", "15%", "3억", "분기", "KOSPI200", "코스닥", "7개", 15, 0, "없음"],
)
def test_modify_request_with_value_does_not_clarify(value):
    result = classify(
        "손절을 -15%로 해줘",
        llm=stub_llm("STRATEGY_ADVICE", modify_target="stop_loss", modify_value=value),
        active_strategy=True,
    )
    assert result.clarify_target is None


@pytest.mark.parametrize("value", [None, "", "  ", "null", "None", "n/a"])
def test_modify_request_without_value_clarifies(value):
    result = classify(
        "손절 바꿔줘",
        llm=stub_llm(
            "STRATEGY_ADVICE", modify_target="stop_loss", modify_value=value,
            modify_removes=False,
        ),
        active_strategy=True,
    )
    assert result.clarify_target == "stop_loss"


@pytest.mark.parametrize("removes", [True, "true", "True"])
def test_removal_request_does_not_clarify(removes):
    """지워 달라는 요청엔 값이 필요 없다 — '손절 없애줘'에 손절 값을 되묻지 않는다."""
    result = classify(
        "손절 없애줘",
        llm=stub_llm(
            "STRATEGY_ADVICE", modify_target="stop_loss", modify_value=None,
            modify_removes=removes,
        ),
        active_strategy=True,
    )
    assert result.clarify_target is None


def test_resolve_clarify_target_is_shape_only():
    """판정은 표기 유무만 본다 — 대상 정규화·값 유무·삭제 여부의 조합."""
    resolve = clarify_targets.resolve_clarify_target
    assert resolve("STOP_LOSS", None, False) == "stop_loss"
    assert resolve("stop_loss", "-15%", False) is None
    assert resolve("stop_loss", None, True) is None
    assert resolve("손절", None, False) is None          # 목록 밖 대상
    assert resolve(None, "-15%", False) is None
    assert resolve("condition", None, None) == "condition"


def test_prompt_output_shape_carries_modify_axes_not_clarify_target():
    """출력 형태가 규칙보다 강하다 — 자리에 'clarify_target'이 있으면 9B가 채운다.
    자리는 대상·값 표기·삭제 여부여야 하고, clarify_target은 프롬프트에 없어야 한다."""
    prompt = interpreter.SYSTEM_PROMPT
    assert '"modify_items"' in prompt
    assert '"modify_removes"' in prompt
    assert "clarify_target" not in prompt
    # 규칙 10 예시 — 값이 있는 발화는 값 표기를 뽑는다(조건부 null 규칙이 아니다).
    # 문구는 실측으로 고른 것이다(2026-08-17): 예시를 늘려 길게 쓰자 greedy 9B가
    # '조건을 변경할 수 있어?'→null, '영업이익률을 추가해 볼까?'→entry_signal로 흔들렸고,
    # 이 짧은 형태에서 25/25 일치했다. 바꾸면 실모델로 다시 재야 한다.
    assert "value='KOSPI200'" in prompt
    assert "value=null" in prompt
    assert "값이 함께 있으면 null" not in prompt


# ── 여러 설정을 한 번에 바꾸는 수정 요청(2026-12-03 사고) ─────────────────────
# 백테스트 뒤 "KOSDAQ에서 52주 신고가… 최대 보유 기간 20일, 최대 보유 종목 6개, 손절 -10%"를
# 보냈는데, 대상 칸이 하나뿐이라 120B가 condition+값 null로 접어(실측 1/3) 프론트가
# "그대로 둘 항목을 선택해 주세요"로 수정 요청을 삼켰다. 대상마다 한 항목(modify_items)을
# 뽑게 하고, 값이 실린 항목이 하나라도 있으면 되묻지 않는다.

def test_multi_target_modify_with_values_does_not_clarify():
    result = classify(
        "KOSDAQ에서 52주 신고가를 새로 만들고 거래량이 늘어난 종목으로, 최대 보유 기간 20일, "
        "최대 보유 종목 6개, 손절 -10%로 설정해 주세요.",
        llm=stub_llm(
            "STRATEGY_ADVICE",
            modify_items=[
                {"target": "universe", "value": "KOSDAQ"},
                {"target": "entry_signal", "value": "52주 신고가를 새로 만들고 거래량이 늘어난"},
                {"target": "hold_period", "value": "20일"},
                {"target": "max_positions", "value": "6개"},
                {"target": "stop_loss", "value": "-10%"},
            ],
            modify_removes=False,
        ),
        active_strategy=True,
    )
    assert result.clarify_target is None


def test_single_valueless_item_still_clarifies():
    result = classify(
        "손절 바꿔줘",
        llm=stub_llm("STRATEGY_ADVICE", modify_items=[{"target": "stop_loss", "value": None}]),
        active_strategy=True,
    )
    assert result.clarify_target == "stop_loss"


def test_multiple_valueless_items_fold_to_condition():
    result = classify(
        "손절이랑 익절 바꾸고 싶어",
        llm=stub_llm(
            "STRATEGY_ADVICE",
            modify_items=[{"target": "stop_loss", "value": None}, {"target": "take_profit", "value": None}],
        ),
        active_strategy=True,
    )
    assert result.clarify_target == "condition"


def test_empty_modify_items_is_not_a_clarification():
    result = classify(
        "손절 -8%로 바꿔줘 했던 거 맞지?",
        llm=stub_llm("STRATEGY_ADVICE", modify_items=[]),
        active_strategy=True,
    )
    assert result.clarify_target is None


@pytest.mark.parametrize(
    "label",
    ["OFF_TOPIC", "GREETING", "PERSONAL_ADVICE", "LIVE_TRADING", "UNSUPPORTED_FEATURE",
     "STOCK_PICK", "STRATEGY_PICK", "ONBOARDING", "STOCK_ANALYSIS"],
)
def test_regulated_labels_block_clarify_target(label):
    """[규제 안전] 정형 안내가 되묻기로 삼켜지지 않게 한다(제어 축과 같은 이유)."""
    result = classify(
        "아무 말",
        llm=stub_llm(label, modify_target="stop_loss"),
        active_strategy=True,
    )
    assert result.clarify_target is None


def test_clarify_target_absent_by_default():
    result = classify(
        "손절 -8%로 바꿔줘",
        llm=stub_llm("STRATEGY_ADVICE"),
        active_strategy=True,
    )
    assert result.clarify_target is None


def test_prompt_clarifies_that_enumerated_values_count_as_values():
    """'코스닥으로 변경해줘'가 값 없는 universe 되묻기로 오분류된 사고(2026-08-03) —
    프롬프트가 숫자 예시만 들어 LLM이 시장명 같은 열거형 값을 값으로 인식하지 못했다.
    이 예시 문구가 사라지면 같은 오분류가 재발한다."""
    assert "코스닥으로 변경해줘" in interpreter.SYSTEM_PROMPT
    assert "값은 숫자만이 아니다" in interpreter.SYSTEM_PROMPT


def test_prompt_lists_targets_from_registry():
    """목록은 정본에서 생성된다 — 프롬프트와 검증 목록이 갈라지지 않게."""
    lines = clarify_targets.prompt_target_lines()
    assert "stop_loss" in lines and "entry_signal" in lines
    for key in clarify_targets.factor_targets():
        assert key in lines
    assert clarify_targets.factor_targets(), "재무 지표 정본 JSON을 읽지 못했다"


# ── 답을 기다리는 질문(pending_question) ──────────────────────────────────────
# 되묻기가 열려 있는 상태의 짧은 답("아니야")이 문맥 없는 잡담으로 보여 인사로 오분류되던
# 사고(2026-07-31). 판정은 LLM 몫이고, 판정 재료를 전달하지 않은 것이 원인이었다.

def test_pending_question_is_passed_to_the_model():
    llm, seen = capturing_llm()
    classify(
        "아니야",
        llm=llm,
        active_strategy=True,
        pending_question="어떻게 하지?라는 표현이 무엇을 의미하는지 구체적으로 말씀해 주세요.",
    )
    assert "[답을 기다리는 질문]" in seen["user"]
    assert "구체적으로 말씀해 주세요" in seen["user"]


def test_pending_question_absent_when_nothing_is_open():
    llm, seen = capturing_llm()
    classify("안녕", llm=llm, active_strategy=True)
    assert "[답을 기다리는 질문]" not in seen["user"]


def test_prompt_tells_model_that_answers_are_not_greetings():
    """규칙이 사라지면 같은 오분류가 돌아온다 — 프롬프트 계약을 고정한다."""
    assert "[답을 기다리는 질문]" in interpreter.SYSTEM_PROMPT
    assert "GREETING" in interpreter.SYSTEM_PROMPT.split("4-1.")[1].split("\n\n")[0]
