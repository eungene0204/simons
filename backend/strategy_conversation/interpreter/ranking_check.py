"""순위 기준 대조 — 복합 순위(여러 지표 순위 합산)에 들어간 재무 지표를 사용자가 기준으로 말했는지 LLM에게 묻는다.

왜 필요한가(2026-11-29 예시 25, nemotron-3.5-super-vl): "PER과 PBR이 낮은 편이면서 최근 60거래일 수익률도
양호한 종목 … 너무 단순한 저평가 함정은 피하고 싶은 의도입니다"에서 인터프리터가 ROE를 지어냈다. 조건 칸에
넣으면 조건 인용 대조(quote_check — 값 없는 재무 조건)가 빼지만, 4회 중 1회는 ROE를 **순위 합산 항목**
(`strategy.ranking`)에 넣었다. 순위 항목에는 근거 인용이 없어 인용 대조로는 잡을 수 없고, ROE가 질문도
안내도 없이 종목 선정에 섞였다. 그 지표가 원문의 요청인지는 의미이므로 LLM이 원문 전체를 보고 판정한다
(대원칙 1 — 원문에서 지표 이름을 찾지 않는다).

결정론 코드의 몫: ① 대상 고르기(구조만 — 생성 턴, 순위 항목 2개 이상, 그중 재무 지표 항목) ② 항목을 평이한
문장으로 옮겨 적기(정본 이름·방향 표기 변환) ③ 응답이 정해진 enum인지 확인 ④ 두 판정이 모두 no인 항목만 뺀다.

실패 동작: 호출 오류·JSON 불성립·항목 수 불일치·enum 밖·"unclear"·두 판정 불일치 → 그 항목을 남긴다(fail-open).
순위 항목이 하나도 남지 않게 빼지는 않는다(전부 no면 아무것도 빼지 않는다 — 종목 선정 방식이 통째로 사라진다).
"""

from __future__ import annotations

import json
import logging
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

EXPRESSES = frozenset({"yes", "no", "unclear"})

_SYSTEM = """당신은 **대조기**입니다. 아래 전략은 여러 지표의 순위를 합산해 종목을 고릅니다.
[순위 기준]의 항목마다, [전략 문장]이 그 지표로 종목을 고르거나 순위를 매기라고 말했는지 답하세요.
원문이 그 지표나 그 성질(수익성·저평가·부채 등)을 종목을 고르는 기준으로 말하면 "yes",
그 지표를 기준으로 정하지 않고 바람·의도만 말했거나 원문에 없는 기준이면 "no", 판단이 어려우면 "unclear".
출력 형식(JSON만, 항목 순서대로): {"items": [{"expresses": "yes"}]}"""

_CONFIRM_SYSTEM = _SYSTEM + """
순위 기준을 빼기 전의 독립 재확인입니다. 원문이 그 지표나 그 성질을 종목을 고르는 기준으로 조금이라도 말했으면 "yes"로 답하세요."""


def build_system_prompt() -> str:
    return _SYSTEM


def _metric_id(rank: Any) -> str:
    from strategy_conversation.validation.capability_validator import _ranking_id

    return _ranking_id(getattr(rank, "metric", None) or "") or ""


def targets(intent: Any) -> List[Any]:
    """구조만 본다 — 순위 항목이 2개 이상인 복합 순위의 재무 지표 항목."""
    strategy = getattr(intent, "strategy", None)
    ranking = list(getattr(strategy, "ranking", None) or [])
    if len(ranking) < 2:
        return []
    return [rank for rank in ranking if _metric_id(rank).startswith("fundamental.")]


def _name(rank: Any) -> str:
    from strategy_conversation.registry.indicator_registry import REGISTRY

    spec = REGISTRY.get(_metric_id(rank))
    return spec.display_name if spec is not None else _metric_id(rank)


def render_rank(rank: Any) -> str:
    """순위 항목(LLM 출력 필드)을 평이한 한국어로 옮겨 적는다."""
    order = {"top": " 높은 순", "bottom": " 낮은 순"}.get(rank.direction or "", "")
    return f"{_name(rank)}{order}"


def _request(user_input: str, ranks: List[Any], chat: Callable[..., str], system: str) -> Optional[Dict[int, str]]:
    from observability import span
    from strategy_conversation.interpreter.output_repair import extract_json_object

    rows = "\n".join(f"{i}. {render_rank(rank)}" for i, rank in enumerate(ranks, 1))
    name = "Ranking Check · 순위 기준 재확인" if system == _CONFIRM_SYSTEM else "Ranking Check · 순위 기준 대조"
    with span(name, "chain", inputs={"ranking": [render_rank(r) for r in ranks]}) as trace:
        try:
            raw = chat(system, f"[전략 문장]\n{user_input}\n\n[순위 기준]\n{rows}",
                       max_tokens=48 + 16 * len(ranks))
            payload = json.loads(extract_json_object(raw))
            items = payload.get("items") if isinstance(payload, dict) else None
            if not isinstance(items, list) or len(items) != len(ranks):
                raise ValueError(f"항목 수 불일치: {len(ranks)}개 요청")
        except Exception as exc:  # noqa: BLE001 — 보조 판정이 턴을 깨지 않는다(fail-open)
            logger.warning("ranking check failed — ranking kept | err=%s", str(exc)[:200])
            trace.output(failed=True, error=str(exc)[:300])
            return None
        verdicts = {}
        for rank, item in zip(ranks, items):
            value = item.get("expresses") if isinstance(item, dict) else None
            verdicts[id(rank)] = value if value in EXPRESSES else None
        trace.output(verdicts=[verdicts[id(r)] for r in ranks])
        return verdicts


def drop_unrequested_rankings(intent: Any, user_input: str, chat: Callable[..., str]) -> List[str]:
    """두 판정이 모두 no인 재무 순위 항목을 빼고 안내 문구를 돌려준다."""
    if not callable(chat):
        return []
    ranks = targets(intent)
    if not ranks:
        return []
    first = _request(user_input, ranks, chat, _SYSTEM)
    rejected = [r for r in ranks if first and first.get(id(r)) == "no"]
    if not rejected:
        return []
    second = _request(user_input, rejected, chat, _CONFIRM_SYSTEM)
    confirmed = [r for r in rejected if second and second.get(id(r)) == "no"]
    strategy = intent.strategy
    if not confirmed or len(confirmed) >= len(strategy.ranking):
        return []
    strategy.ranking = [r for r in strategy.ranking if not any(r is c for c in confirmed)]
    names = ", ".join(_name(r) for r in confirmed)
    logger.info("✂ 요청되지 않은 순위 기준 제거 | %s", names)
    return [f"전략 문장에서 {names}을(를) 종목을 고르는 기준으로 확인하지 못해 순위 기준에 넣지 않았어요."]
