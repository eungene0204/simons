"""Classify a dependent condition add/remove pair without reading raw words in code."""

from __future__ import annotations

from .decisions import observed_verdict

import json
from typing import Any, Callable, Optional

from .output_repair import extract_json_object


_SYSTEM = """사용자 발화가 기존 조건을 새 조건으로 교체하는지, 기존 조건은 두고 새 조건을 추가하는지 판정하세요. 패치 자체의 add/remove 연산을 정답으로 믿지 말고 사용자 발화와 직전 질문을 읽으세요. 명확하지 않으면 unclear로 답하세요. quote는 판단 근거인 사용자 발화의 짧은 조각을 그대로 인용하세요. JSON만 출력하세요: {"items":[{"id":"1","action":"unclear","quote":null}]}"""


@observed_verdict("pair")
def classify_condition_pair(
    user_input: str, pending_question: Optional[str], list_field: str,
    old_condition: Any, new_condition: Any, new_quote: str, chat: Callable,
) -> Optional[str]:
    """Return replace/add only for a valid quoted LLM verdict; otherwise None."""
    if not callable(chat) or not new_quote:
        return None
    request = {
        "utterance": user_input,
        "pending_question": pending_question,
        "condition_list": list_field,
        "existing_condition": old_condition,
        "proposed_condition": new_condition,
    }
    try:
        raw = chat(_SYSTEM, json.dumps(request, ensure_ascii=False), max_tokens=128)
        payload = json.loads(extract_json_object(raw))
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
            return None
        item = items[0]
        quote = item.get("quote")
        if (item.get("id") != "1" or item.get("action") not in ("replace", "add")
                or not isinstance(quote, str) or not quote.strip()
                or quote not in user_input or quote not in new_quote):
            return None
        return item["action"]
    except Exception:
        return None


_ADD_ONLY_SYSTEM = """전략 수정 요청이 새 조건을 추가만 하는 패치로 해석됐습니다. 사용자 발화가 기존 조건 전부를 새 조건으로 교체하라는 뜻인지, 기존 조건은 두고 새 조건을 덧붙이라는 뜻인지 판정하세요. 패치가 추가 연산이라는 사실을 정답으로 믿지 말고 사용자 발화와 직전 질문을 읽으세요. 새 조건으로 매수(또는 매도) 대상을 설정·지정하라는 문장이면 replace, 기존 조건에 추가·더하라고 말하면 add, 기존 조건 중 일부만 바꾸라는 뜻이거나 명확하지 않으면 unclear입니다. quote는 판단 근거인 사용자 발화의 짧은 조각을 그대로 인용하세요. JSON만 출력하세요: {"action":"unclear","quote":null}"""


@observed_verdict("pair")
def classify_add_only_replacement(
    user_input: str, pending_question: Optional[str], list_field: str,
    existing_conditions: list, proposed_conditions: list, chat: Callable,
) -> Optional[str]:
    """추가만 한 조건 패치가 기존 조건 전부의 교체인지(LLM 판정). 근거 인용이 있는 replace/add만, 나머지는 None.

    2026-12-03: "KOSDAQ에서 52주 신고가… 종목을 진입 대상으로 설정해 주세요"가 기존 골든크로스를 두고
    덧붙여졌다 — 수정 인터프리터는 remove 없이 add만 냈고, 교체 판정(classify_condition_pair)은
    add+remove 쌍이 있을 때만 돈다. 사용자 결정: 이 표현은 기존 매수 조건의 교체다.
    """
    if not callable(chat) or not existing_conditions or not proposed_conditions:
        return None
    request = {
        "utterance": user_input,
        "pending_question": pending_question,
        "condition_list": list_field,
        "existing_conditions": existing_conditions,
        "proposed_conditions": proposed_conditions,
    }
    try:
        raw = chat(_ADD_ONLY_SYSTEM, json.dumps(request, ensure_ascii=False), max_tokens=128)
        item = json.loads(extract_json_object(raw))
        if not isinstance(item, dict):
            return None
        quote = item.get("quote")
        if (item.get("action") not in ("replace", "add")
                or not isinstance(quote, str) or not quote.strip() or quote not in user_input):
            return None
        return item["action"]
    except Exception:
        return None
