"""조건 인용 대조 — "이 인용 조각이 **이 조건**을 말하나"를 LLM에게 묻는다.

왜 필요한가: 인터프리터는 조건마다 근거 인용(source_text)을 남기는데, 인용이 입력에 실재한다는
것(출처 대조)만으로는 그 인용이 그 조건을 말하는지 알 수 없다.
  - "최대 보유 기간은 25거래일"을 인용으로 단 이동평균 청산 조건(2026-08-18 예시 73)
  - "-8% 손절 시 매도"를 인용으로 단 이동평균 청산 조건(2026-09-16, 3/3 재현)
  - "박스 상단 돌파"·"break above its 20-day high"를 인용으로 단 볼린저·이동평균 조건
    (2026-08-26 /us 게이트 27·69)
종전에는 한국어·영어 어휘 정규식이 인용의 의미를 판정했다(대원칙 1 위반, 2026-09-17 이관).

질문의 형태가 핵심이다(2026-09-17 9B 게이트 회귀로 교정). 처음 이관은 "인용이 어느 칸(손절·
종목 수·이동평균…)에 관한 말인가"를 물었는데, 9B는 "데드크로스가 나오면 매도"·"20일선 이탈 시
청산" 같은 **정당한 이동평균 청산**을 손절로 분류했다 — 청산 조건과 손절은 둘 다 '파는 말'이라
칸 분류로는 갈리지 않는다(예시 67 치명 4/4, 같은 39개 호출 재생에서 실제 조건 12개가 탈락 판정).
그래서 **조건 중심**으로 묻는다: 조건을 평이한 한국어로 적어 주고("매도 — 5일 이동평균선이 20일
이동평균선을 아래로 교차하면"), 인용이 그것을 말하는지 yes/no/unclear만 받는다. 신고가 오분류
교정을 위해 인용이 말하는 신호 종류(describes)를 같은 항목에 함께 받는다.
제거는 no 하나로 정하지 않는다(2026-09-19 120B 교정): 120B는 세부만 다른 이동평균 조건에도
no를 답했다. 인용이 이동평균도 볼린저도 신고가도 아닌 **다른 것(other)**을 말한다는 답이 함께
있을 때만 뺀다.

결정론 코드의 몫: ① 조건을 문장으로 옮겨 적기(LLM 출력 필드의 표기 변환) ② 응답이 정해진
enum인지 확인 ③ enum 값에 따른 분기. 인용 문자열은 읽지 않는다.

호출 범위: 결과를 바꿀 수 있는 조건(이동평균 계열·볼린저·그 밖의 기술 신호)만. 제거 판정은 별도 호출로 한 번
재확인하며 두 판정이 일치할 때만 제거한다. 그런 조건이 없으면 호출이 없다.

실패 동작: 호출 오류·JSON 불성립·항목 수 불일치는 **판정 없음(None)** — 교정도 제거도 하지 않는다
(fail-open, 조건 회수 패스와 같은 원칙). 개별 항목이 enum 밖이거나 "unclear"여도 그 조건은 남긴다.
제거는 분명한 "no"이면서 describes가 "other"(또는 순위 선정 "ranking", 2026-10-07)일 때만이다.
"""

from __future__ import annotations

from .decisions import observed_verdict

import json
import logging
from dataclasses import dataclass
from typing import Any, Callable, List, Optional, Tuple

logger = logging.getLogger(__name__)

MA_FACTORS = ("technical.ema", "technical.ma_crossover",
              "concept.golden_cross", "concept.dead_cross")
BOLLINGER_FACTOR = "technical.bollinger_bands"
# 밴드 지정 볼린저(엔진 v16.39) — 대조 문장에 밴드를 적어 인용이 그 밴드를 말하는지 묻는다.
BOLLINGER_BAND_NAMES = {
    "technical.bollinger_upper_breakout": "상단을 위로 돌파하면",
    "technical.bollinger_upper_fall": "상단 위에 있다가 상단 아래로 내려오면",
    "technical.bollinger_middle_up": "중심선을 위로 돌파하면",
    "technical.bollinger_middle_down": "중심선 아래로 이탈하면",
    "technical.bollinger_lower_touch": "하단에 닿거나 아래로 이탈하면",
    "technical.bollinger_lower_rebound": "하단 아래로 갔다가 다시 하단 위로 올라오면",
}
BOLLINGER_MIDDLE_RECOVERY = "technical.bollinger_middle_recovery"
BOLLINGER_FACTORS = (BOLLINGER_FACTOR, *BOLLINGER_BAND_NAMES, BOLLINGER_MIDDLE_RECOVERY)
# 시작일 매수(엔진 v16.45) — 2026-10-29 실측(nemotron-3.5-super): 신호 없이 필터만 말한 문장("조선 업종 중
# 영업이익 성장률이 20% 이상인 종목을 매수하고")에 인용 "매수"를 달아 이 조건을 지어냈다(거래 110→3회).
BUY_AT_START_FACTOR = "technical.buy_at_start"
# VWAP(엔진 v16.48) — 사건형 신호라 아래 일반 판정에 타되, 대조 문장은 종가와 선의 관계로 적는다.
VWAP_FACTOR = "technical.vwap"
CHECKED_FACTORS = MA_FACTORS + BOLLINGER_FACTORS + (BUY_AT_START_FACTOR,)
# 그 밖의 기술 신호·합성 개념(2026-10-30 뉴스 전략 '한미반도체'): 재무 필터만 말한 문장("영업이익 성장률이
# 30% 이상인 종목을 매수하고, 분기마다 리밸런싱")에 형태 견본의 '필터 + 신호' 두 줄을 흉내 내 MACD 골든크로스
# (인용 "매수")·종가 63거래일 연속 상승(인용 = 리밸런싱 구절)을 지어냈다(nemotron-3.5-super-vl, 거래 0회).
# 지표를 하나씩 목록에 더하는 대신 사건형 신호 계열 전체(레지스트리 value_type="event"인 기술 신호, 온톨로지의
# LLM 출력 개념)를 같은 판정에 태운다. 기준값을 갖는 지표(RSI·초과수익률)는 대상이 아니다. 필수 판정도 아니다 —
# 두 번 확인된 거절만 빼고, 판정 실패·unclear는 남긴다(값 없는 시가총액과 같은 계약).


def is_generic_signal(factor: Optional[str]) -> bool:
    """위 전용 목록 밖의 사건형 기술 신호·합성 개념인가 — LLM 출력 factor ID로 정본 선언만 조회한다."""
    from strategy_conversation.registry.concept_ontology import concept_spec
    from strategy_conversation.registry.indicator_registry import REGISTRY

    factor = _canonical_factor(factor)
    if not factor or factor in CHECKED_FACTORS:
        return False
    concept = concept_spec(factor)
    if concept is not None:
        return bool(concept.llm_output)
    spec = REGISTRY.get(factor)
    return spec is not None and spec.category == "technical" and spec.value_type == "event"
# 값 없는 시가총액 조건(2026-10-28): 인터프리터가 "KOSPI 종목"을 인용으로 달아 시총 조건을 지어내고
# (nemotron-3.5-super-vl 3회 중 2회) 사용자에게 시총 기준값을 되물었다. 값이 있으면 사용자가 수치를
# 말한 것이라 묻지 않는다.
MARKET_CAP_FACTOR = "fundamental.market_cap"
# 값 없는 그 밖의 재무 조건(2026-11-28 예시 25): "너무 단순한 저평가 함정은 피하고 싶은 의도"를 인용으로 단
# ROE 조건을 지어내고(nemotron-3.5-super-vl 2/2) "ROE 기준값을 얼마로 할까요?"를 되물었다. 시가총액과 같은
# 계약(생성 턴만, 두 번 확인된 거절만 빼고 판정 실패·unclear는 남김). 거래대금은 전용 판정(trading_value_check) 소관.
_VALUELESS_FUNDAMENTAL_EXCLUDED = (MARKET_CAP_FACTOR, "fundamental.trading_value")


def is_valueless_fundamental(cond: Any) -> bool:
    """값 없는 재무 조건인가(시가총액·거래대금 제외) — LLM 출력 factor ID와 value 칸만 본다."""
    factor = _canonical_factor(getattr(cond, "factor", None)) or ""
    return (getattr(cond, "value", None) is None and factor.startswith("fundamental.")
            and factor not in _VALUELESS_FUNDAMENTAL_EXCLUDED)

EXPRESSES = frozenset({"yes", "no", "unclear"})
DESCRIBES = frozenset({"moving_average", "bollinger", "new_high_breakout", "ranking",
                       "market_size", "intraday", "other"})

_SYSTEM = """당신은 **대조기**입니다. 전략 문장에서 뽑은 조건마다, 함께 적힌 인용 조각이 그 조건을 말하는지 답하세요.

항목마다 두 값을 채웁니다.
expresses — [전략 문장]이 실제로 그 조건을 요청하고 인용 조각도 같은 조건을 말하면 "yes".
인용이 다른 설정(종목 수·손절·기간 등)이거나 [전략 문장]에 없는 조건을 지어낸 것이면 "no",
판단이 어려우면 "unclear". 인용만 따로 읽어 원문에 없는 매도 규칙을 추론하지 마세요.
describes — 실제 요청과 인용이 함께 가리키는 신호: 이동평균선·골든크로스·데드크로스면 "moving_average", 볼린저 밴드면 "bollinger", 신고가·N일 고점 돌파·N일 저가 이탈·박스권 돌파면 "new_high_breakout", 수익률·상대강도 순위로 상위 종목을 고르는 말이면 "ranking", 소형주·중형주·시가총액처럼 회사 규모로 대상을 좁히는 말이면 "market_size", 'N분'·'분봉'·'장 시작 후 첫 N분'처럼 하루 안의 시간을 기준으로 삼는 말이면 "intraday", 그 밖이거나 원문에 없는 조작 인용이면 "other".
'KOSPI 종목'·'코스닥 종목'처럼 시장 이름만 말한 인용은 회사 규모가 아니므로 시가총액 조건에 대해 no/other입니다.
재무 지표 조건은 원문이 그 지표나 그 성질(수익성·저평가·부채 등)을 종목의 조건으로 말하면 yes, 지표를 정하지 않고 바람·의도만 말한 인용이면 no/other입니다.
인용 자체가 '최근 60거래일 수익률 상위'처럼 수익률 순위로 종목을 고르는 말이면 조건과 맞지 않아도 describes는 "ranking"입니다(expresses는 "no").

N일선은 N일 이동평균선의 줄임말입니다. '20일선 이탈 시 청산'은 종가가 20일 이동평균선을
하향 교차할 때 매도하는 조건이므로 yes/moving_average입니다. '20일선 이탈 시 손절'도 같습니다.
'20일 이동평균선 근처에 있는' 매수는 종가가 20일 이동평균선 위에 있는 조건으로 반영하므로 yes/moving_average입니다.
'손절 -8%' 같은 고정 손실률이나 '최대 20일 보유' 같은 보유 기간만 인용한 이동평균 조건은
no/other입니다. 원문에 손절 설정이 함께 있어도 이동평균 청산 인용을 손절 설정으로 분류하지 마세요.
반대로 '20일 저가 아래로 내려오면 매도'는 이동평균선이 아니라 최근 20일 가격 저점 이탈이므로
no/new_high_breakout입니다. '20일선 이탈 시 청산'과 구별하세요.

[전략 문장]이 'MACD 골든크로스와 종가가 20일 이동평균선 위일 때 매수, MACD 데드크로스면
매도'라고만 했다면 이동평균 매수는 yes/moving_average입니다. 여기에 별도로 뽑힌
'20일 이동평균선 이탈 시 매도'는 원문에 **없는** 청산 규칙이므로 no/other입니다.
위에 있을 때만 매수한다는 말에서 이탈 시 매도를 만들어내지 마세요.

출력 형식(JSON만, 항목 순서대로):
{"items": [{"expresses": "yes", "describes": "moving_average"}]}"""

_CONFIRM_SYSTEM = _SYSTEM + """
이 검사는 조건을 제거하기 전의 독립 재확인입니다. 각 인용이 가리키는 지표와 조건을 다시 대조하세요.
매도·청산·손절이라는 동사 자체는 신호 종류가 아닙니다. 청산을 유발하는 기준으로 판단하세요.
이동평균 신호의 기간이나 연산자만 다르면 describes는 moving_average이며 other가 아닙니다.
시가총액 조건은 인용이 회사 규모(소형·중형·대형·시가총액)를 말하면 yes/market_size입니다.
인용이 이동평균과 무관한 다른 설정이거나 원문에 없는 조작 인용임이 명확할 때만
no/other로 답하세요. 매수 조건의 역방향 청산을 원문에 없는데 만들어낸 것은 조작 인용입니다."""

_ROLE_SYSTEM = """당신은 전략 원문에 없는 매수·청산 규칙을 찾는 대조기입니다.
[전략 문장]만 보고 [후보 조건]을 사용자가 그 역할로 실제 요청했는지 답하세요.
매수 조건에서 자동 청산을, 청산 조건에서 자동 매수를 추론하지 마세요.
매도 문장에 MACD만 있으면 이동평균 매도 조건은 요청되지 않았습니다.
후보가 원문에 없으면 {"items":[{"expresses":"no","describes":"other"}]},
있으면 {"items":[{"expresses":"yes","describes":"moving_average"}]}처럼 JSON만 출력하세요."""

_ROLE_CONFIRM_SYSTEM = _ROLE_SYSTEM + """
조건을 제거하기 전의 독립 재확인입니다. 반대 역할의 조건에서 후보를 역으로 추론하지 말고,
원문이 명시적으로 그 역할의 조건을 요청했는지만 다시 판정하세요."""


_SIDE_SYSTEM = """당신은 전략 문장 속 인용 조각의 역할을 가리는 대조기입니다.
[전략 문장]에서 각 인용 조각이 사는 규칙(매수·진입)인지 파는 규칙(매도·청산·정리)인지 답하세요.
둘 다 아니거나 판단이 어려우면 "unclear"입니다.
출력 형식(JSON만, 항목 순서대로): {"items": [{"side": "buy"}, {"side": "sell"}]}"""

_SIDE_CONFIRM_SYSTEM = _SIDE_SYSTEM + """
조건을 다른 칸으로 옮기기 전의 독립 재확인입니다. 인용 조각이 문장에서 맡은 역할만 다시 판정하세요."""

SIDES = frozenset({"buy", "sell", "unclear"})

# 제거가 확정된 조건의 인용이 설정 문구인지(2026-10-28 속설 #29): "120거래일 보유한 뒤 매도"로 지어낸
# 이동평균 매수 조건은 빼는 것이 맞지만, 그 구절은 보유 기간으로 이미 반영됐는데 "매수 신호의 근거로
# 확인되지 않아…" 안내가 나갔다. 어느 설정인지 enum만 받고, 그 칸이 채워졌는지는 호출부가 구조로 본다.
_KIND_SYSTEM = """당신은 전략 문장 속 인용 조각이 무엇을 정하는 말인지 가리는 대조기입니다.
[전략 문장]에서 각 인용 조각이 언제 사고팔지를 정하는 지표·가격 신호면 "signal",
보유 기간이면 "hold_period", 손절이면 "stop_loss", 익절이면 "take_profit", 종목 수면 "selection_count",
리밸런싱 주기면 "rebalance", 백테스트 기간이면 "backtest_period", 투자금이면 "initial_capital",
판단이 어려우면 "unclear"입니다.
출력 형식(JSON만, 항목 순서대로): {"items": [{"kind": "hold_period"}]}"""

SETTING_KINDS = frozenset({"hold_period", "stop_loss", "take_profit", "selection_count",
                           "rebalance", "backtest_period", "initial_capital"})
KINDS = SETTING_KINDS | {"signal", "unclear"}

# 덧붙은 조건 판정(2026-11-09 사용자 결정): 적립 문구·대피 자산·미지원 표현을 인용으로 단 조건을 표기 대조로
# 지우면 'RSI가 낮을 때만' 같은 진짜 조건도 함께 사라졌다. 표기는 물어볼 후보만 고르고, 빼는 판정은 여기서 한다.
_FILLER_SYSTEM = """당신은 전략 문장에서 뽑은 조건이 사용자가 말한 조건인지, 다른 말을 조건 칸에 덧붙인 것인지 가리는 대조기입니다.
[전략 문장]을 읽고 항목마다 인용 조각이 무엇인지 kind 하나로 답하세요.
"condition" — 특정 상황·지표·수급·가격일 때만 사거나 파는 제한을 말함. 표시된 지표와 다르거나 기준값이 없어도 이것입니다. 예: 'RSI가 낮을 때만', '외국인이 순매수일 때만', 'RSI 70 이하이면 A, 아니면 B'
"plan" — 정기 납입의 금액·주기·대상 상품 이름만 말하거나 조건 없이 사 모은다는 말. 예: '매달 100만 원씩', 'TIGER 미국S&P500'
"cash_switch" — 조건이 맞지 않을 때 옮겨 갈 자산만 말함. 예: '그렇지 않으면 전액 KODEX 단기채권으로 옮기는'
"unsupported" — [지원하지 않는 표현]에 적힌 개념을 말하는데 표시된 지표는 그 개념이 아님. 예: 표현 '이자보상배율', 인용 '이자보상배율이 3배 이상', 지표 부채비율
"unclear" — 판단이 어려움
제한을 말하는 부분과 다른 말이 섞였으면 "condition"입니다.
출력 형식(JSON만, 항목 순서대로): {"items": [{"kind": "plan"}]}"""

_FILLER_CONFIRM_SYSTEM = _FILLER_SYSTEM + """
조건을 빼기 전의 독립 재확인입니다. 사용자가 말한 제한을 조금이라도 담고 있으면 "condition"으로 답하세요."""

FILLER_KINDS = frozenset({"plan", "cash_switch", "unsupported"})
FILLER_ANSWERS = FILLER_KINDS | {"condition", "unclear"}


def build_system_prompt() -> str:
    return _SYSTEM


@dataclass(frozen=True)
class Verdict:
    expresses: Optional[str]   # yes / no / unclear / None(enum 밖)
    describes: Optional[str]   # moving_average / bollinger / new_high_breakout / ranking / other / None
    # 반대 칸 교정(2026-10-22): 인용이 같은 신호의 반대 역할(매수 칸의 매도 문구 등)이라고 두 판정이
    # 일치하면 옮길 칸("entry_conditions"/"exit_conditions"). 그 밖은 None.
    move_to: Optional[str] = None
    # 제거 확정 조건의 인용이 설정 문구라고 판정되면 그 설정 종류(SETTING_KINDS). 그 밖은 None.
    setting: Optional[str] = None


class QuoteVerdicts:
    """조건 객체 → 판정. 조회는 객체 동일성(is)뿐이다 — 인용이 같은 두 조건(진입·청산 미러)도
    조건마다 따로 판정하기 때문이고, 강한 참조로 들고 있어 id 재사용 충돌이 없다."""

    def __init__(self, pairs: List[Tuple[Any, Verdict]]):
        self._pairs = pairs

    def get(self, cond: Any) -> Optional[Verdict]:
        for held, verdict in self._pairs:
            if held is cond:
                return verdict
        return None

    def __len__(self) -> int:
        return len(self._pairs)


def _canonical_factor(factor: Optional[str]) -> Optional[str]:
    from strategy_conversation.registry.indicator_registry import REGISTRY

    spec = REGISTRY.get(factor) if factor else None
    return spec.id if spec is not None else factor


def _period(value: Any) -> Optional[int]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return int(number) if number > 0 else None


def render_condition(cond: Any, role: str) -> str:
    """조건(LLM 출력 필드)을 평이한 한국어로 옮겨 적는다 — 표기 변환뿐, 인용은 읽지 않는다."""
    factor = _canonical_factor(cond.factor)
    params = cond.parameters or {}
    side = "매수" if role == "entry_conditions" else "매도"
    op = cond.operator or ""
    if op == "crosses_above":
        motion = "위로 교차하면"
    elif op == "crosses_below":
        motion = "아래로 교차하면"
    elif op in (">", ">="):
        motion = "위에 있으면"
    elif op in ("<", "<="):
        motion = "아래에 있으면"
    else:
        motion = "관계가 성립하면"
    if factor in BOLLINGER_FACTORS:
        period = _period(params.get("period"))
        band = f"{period}일 볼린저 밴드" if period else "볼린저 밴드"
        if factor == BOLLINGER_MIDDLE_RECOVERY:
            return f"{side} — 종가가 {band} 하단을 터치한 뒤 중심선을 위로 교차하면"
        if factor in BOLLINGER_BAND_NAMES:
            return f"{side} — 종가가 {band} {BOLLINGER_BAND_NAMES[factor]}"
        return f"{side} — 종가가 {band}를 {motion}"
    if factor in ("concept.golden_cross", "concept.dead_cross"):
        name = "골든크로스" if factor == "concept.golden_cross" else "데드크로스"
        return f"{side} — {name}(단기 이동평균선이 장기 이동평균선을 교차)가 나오면"
    if factor == BUY_AT_START_FACTOR:
        return f"{side} — 백테스트 시작일에 한 번 매수하고 계속 보유"
    if factor == VWAP_FACTOR:
        period = _period(params.get("period"))
        line = f"{period}일 VWAP(거래량가중 평균가)" if period else "VWAP(거래량가중 평균가)"
        return f"{side} — 종가가 {line}을 {motion}"
    if factor == MARKET_CAP_FACTOR:
        bound = "이하" if op in ("<", "<=") else "이상"
        return f"{side} 대상 — 시가총액(회사 규모)이 기준값 {bound}인 종목만"
    if is_valueless_fundamental(cond):
        from strategy_conversation.registry.indicator_registry import REGISTRY

        bound = "이하" if op in ("<", "<=") else "이상"
        spec = REGISTRY.get(factor)
        return f"{side} 대상 — {spec.display_name if spec else '재무 지표'}이(가) 기준값 {bound}인 종목만"
    if is_generic_signal(factor):
        return f"{side} — {_signal_phrase(factor, cond)}"
    line = "지수이동평균선(EMA)" if factor == "technical.ema" else "이동평균선"
    short, long_ = _period(params.get("short_period")), _period(params.get("long_period"))
    subject = "종가가" if short in (None, 1) else f"{short}일 {line}이"
    target = f"{long_}일 {line}" if long_ else line
    return f"{side} — {subject} {target}을 {motion}"


def _signal_phrase(factor: str, cond: Any) -> str:
    """사건형 신호 조건의 평이한 문장 — 정본 이름 + 파라미터 표기 변환."""
    from strategy_conversation.registry.concept_ontology import concept_spec
    from strategy_conversation.registry.indicator_registry import REGISTRY

    concept = concept_spec(factor)
    spec = REGISTRY.get(factor)
    name = concept.name if concept is not None else (spec.display_name if spec is not None else factor)
    params = ", ".join(f"{k}={v}" for k, v in (cond.parameters or {}).items() if v is not None)
    return f"{name}({params}) 신호가 나오면" if params else f"{name} 신호가 나오면"


def conditions_to_check(
    strategy: Any, only: Optional[List[Any]] = None,
    skip: Callable[[Any], bool] = lambda _c: False,
) -> List[Tuple[Any, str]]:
    """물어볼 (조건, 역할) 목록 — 이동평균 계열·볼린저·시작일 매수·그 밖의 기술 신호·값 없는 시가총액이고
    인용이 있는 조건만."""
    targets: List[Tuple[Any, str]] = []
    for role in ("entry_conditions", "exit_conditions"):
        for cond in getattr(strategy, role):
            if only is not None and not any(cond is c for c in only):
                continue
            factor = _canonical_factor(cond.factor)
            # 그 밖의 기술 신호는 생성 턴만 — 형태 견본 흉내는 1차 해석의 사고이고, 수정 턴의 추가 조건은
            # 패치 환각 게이트가 맡는다.
            checked = (factor in CHECKED_FACTORS or (only is None and is_generic_signal(factor))
                       or (factor == MARKET_CAP_FACTOR and cond.value is None)
                       or (only is None and is_valueless_fundamental(cond)))
            if checked and cond.source_text and not skip(cond):
                targets.append((cond, role))
    return targets


def targets_for_intent(intent, user_input, only=None):
    from .output_repair import whole_input_quote_fields

    strategy = getattr(intent, "strategy", None)
    if strategy is None:
        return []
    violating = set(whole_input_quote_fields(intent, user_input)) if only is None else set()
    excluded = [c for role in ("entry_conditions", "exit_conditions")
                for index, c in enumerate(getattr(strategy, role))
                if f"strategy.{role}[{index}].source_text" in violating]
    return conditions_to_check(strategy, only=only, skip=lambda c: any(c is x for x in excluded))


def build_request(user_input, targets):
    rows = "\n".join(
        f'{i}. 조건: {render_condition(cond, role)}\n   인용: "{cond.source_text}"'
        for i, (cond, role) in enumerate(targets, 1)
    )
    return _SYSTEM, f"[전략 문장]\n{user_input}\n\n[조건]\n{rows}", 64 + 32 * len(targets)


@observed_verdict("quote")
def check_quotes(
    user_input: str, targets: List[Tuple[Any, str]], chat: Callable[..., str],
    classify_settings: bool = False,
) -> Optional[QuoteVerdicts]:
    """Confirm destructive verdicts once; disagreement or failure preserves the condition.

    classify_settings: 제거가 확정된 이동평균 조건의 인용이 설정 문구인지 한 번 더 묻는다(생성 턴만 —
    수정 턴은 그 칸의 값이 이번 문구로 채워졌는지 이전 값인지 구조로 가릴 수 없다)."""
    verdicts = _check_quotes(user_input, targets, chat)
    if not classify_settings or verdicts is None:
        return verdicts
    from engine.nl_parser import _compact

    compact_input = _compact(user_input)
    removed = [(c, role) for c, role in targets
               if quote_does_not_express(verdicts, c)
               and (_canonical_factor(c.factor) in MA_FACTORS or is_generic_signal(c.factor))
               and _compact(c.source_text or "") in compact_input]
    kinds = _request_kinds(user_input, removed, chat) if removed else None
    if not kinds:
        return verdicts
    from dataclasses import replace

    return QuoteVerdicts([
        (cond, replace(verdict, setting=kinds.get(id(cond)))
         if kinds.get(id(cond)) in SETTING_KINDS else verdict)
        for cond, verdict in verdicts._pairs
    ])


def _check_quotes(
    user_input: str, targets: List[Tuple[Any, str]], chat: Callable[..., str],
) -> Optional[QuoteVerdicts]:
    from engine.nl_parser import _compact

    verdicts = _request_verdicts(user_input, targets, chat)
    rejected = [(c, role) for c, role in targets if quote_does_not_express(verdicts, c)]
    confirmed = (_request_verdicts(user_input, rejected, chat, system=_CONFIRM_SYSTEM)
                 if rejected else None)
    resolved = []
    for cond, _ in targets:
        initial = verdicts.get(cond) if verdicts is not None else None
        confirmation = confirmed.get(cond) if confirmed is not None else None
        if quote_does_not_express(verdicts, cond) and not quote_does_not_express(confirmed, cond):
            # Conflicting verdicts remain unresolved. Retain only the independently
            # confirmed signal family so the semantic batch can verify changed fields.
            family = ("moving_average" if confirmation is not None
                      and confirmation.expresses == "yes"
                      and confirmation.describes == "moving_average" else None)
            resolved.append((cond, Verdict(None, family)))
        else:
            resolved.append((cond, initial or Verdict(None, None)))

    # 신호 종류는 맞는데(이동평균·볼린저) 이 칸의 조건이 아니라는 답은 인용이 반대 역할(매수 칸에
    # 들어간 '60일선 아래로 내려오면 정리')일 수 있다 — 종전엔 판정 보류로 잡혀 조건이 통째로
    # 빠지고 "보류한 조건을 다시 알려 달라"만 남았다(2026-10-22 예시 55·68·69). 역할을 두 번 묻고
    # 일치하는 반대 역할일 때만 옮긴다. 판정 불일치·실패는 종전대로 둔다.
    misplaced = [(c, role) for c, role in targets
                 if (v := _verdict(verdicts, c)) is not None and v.expresses == "no"
                 and v.describes in ("moving_average", "bollinger")]
    if misplaced:
        first = _request_sides(user_input, misplaced, chat, _SIDE_SYSTEM)
        second = _request_sides(user_input, misplaced, chat, _SIDE_CONFIRM_SYSTEM) if first else None
        for cond, role in misplaced:
            opposite = {"entry_conditions": ("sell", "exit_conditions"),
                        "exit_conditions": ("buy", "entry_conditions")}[role]
            if first and second and first.get(id(cond)) == second.get(id(cond)) == opposite[0]:
                index = next(i for i, (held, _) in enumerate(resolved) if held is cond)
                family = resolved[index][1].describes or _verdict(verdicts, cond).describes
                resolved[index] = (cond, Verdict("yes", family, move_to=opposite[1]))

    compact_input = _compact(user_input)
    suspect_roles = [
        (c, role) for c, role in targets
        if _compact(c.source_text or "") not in compact_input
        and any(other_role != role and _canonical_factor(c.factor) == _canonical_factor(other.factor)
                for other, other_role in targets)
    ]
    if verdicts is None and not suspect_roles:
        return None
    # A quote can invent a plausible condition in the opposite role. Ask
    # about the original sentence without that quote; two no verdicts are required.
    if suspect_roles:
        first = _request_verdicts(user_input, suspect_roles, chat, system=_ROLE_SYSTEM)
        second = _request_verdicts(user_input, suspect_roles, chat, system=_ROLE_CONFIRM_SYSTEM)
        for index, (cond, _role) in enumerate(targets):
            if any(cond is candidate for candidate, _ in suspect_roles):
                a = first.get(cond) if first else None
                b = second.get(cond) if second else None
                if a and b and a.expresses == b.expresses == "no":
                    resolved[index] = (cond, Verdict("no", "other"))
    return QuoteVerdicts(resolved) if targets else verdicts


def _request_verdicts(
    user_input: str, targets: List[Tuple[Any, str]], chat: Callable[..., str],
    system: Optional[str] = None,
) -> Optional[QuoteVerdicts]:
    """조건마다 인용 대조 판정을 받는다. 실패는 None(fail-open)."""
    from observability import span
    from strategy_conversation.interpreter.output_repair import extract_json_object

    if not targets:
        return QuoteVerdicts([])
    default_system, user, max_tokens = build_request(user_input, targets)
    system = system or default_system
    if system in (_ROLE_SYSTEM, _ROLE_CONFIRM_SYSTEM):
        rows = "\n".join(f"{i}. {render_condition(cond, role)}"
                         for i, (cond, role) in enumerate(targets, 1))
        user = f"[전략 문장]\n{user_input}\n\n[후보 조건]\n{rows}"
    trace_name = ("Quote Check · 원문 역할 재확인" if system == _ROLE_CONFIRM_SYSTEM
                  else "Quote Check · 원문 역할 대조" if system == _ROLE_SYSTEM
                  else "Quote Check · 제거 재확인" if system == _CONFIRM_SYSTEM
                  else "Quote Check · 조건 인용 대조")
    with span(trace_name, "chain",
              inputs={"conditions": [render_condition(c, r) for c, r in targets],
                      "quotes": [c.source_text for c, _ in targets]}) as trace:
        try:
            raw = chat(system, user, max_tokens=max_tokens)
            payload = json.loads(extract_json_object(raw))
            items = payload.get("items") if isinstance(payload, dict) else None
            if not isinstance(items, list) or len(items) != len(targets):
                raise ValueError(f"항목 수 불일치: {len(targets)}개 요청")
        except Exception as exc:  # noqa: BLE001 — 보조 판정이 턴을 깨지 않는다(fail-open)
            logger.warning("quote check pass failed — no verdicts | err=%s", str(exc)[:200])
            trace.output(failed=True, error=str(exc)[:300])
            return None
        pairs: List[Tuple[Any, Verdict]] = []
        for (cond, _role), item in zip(targets, items):
            item = item if isinstance(item, dict) else {}
            expresses = item.get("expresses")
            describes = item.get("describes")
            pairs.append((cond, Verdict(
                expresses=expresses if expresses in EXPRESSES else None,
                describes=describes if describes in DESCRIBES else None,
            )))
        trace.output(verdicts=[
            {"quote": c.source_text, "expresses": v.expresses, "describes": v.describes}
            for c, v in pairs
        ])
        return QuoteVerdicts(pairs)


def _request_sides(user_input, targets, chat, system):
    """인용 조각마다 매수/매도 역할 판정. 실패는 None(fail-open — 옮기지 않는다)."""
    from observability import span
    from strategy_conversation.interpreter.output_repair import extract_json_object

    rows = "\n".join(f'{i}. "{cond.source_text}"' for i, (cond, _r) in enumerate(targets, 1))
    name = "Quote Check · 칸 역할 재확인" if system == _SIDE_CONFIRM_SYSTEM else "Quote Check · 칸 역할 대조"
    with span(name, "chain", inputs={"quotes": [c.source_text for c, _ in targets]}) as trace:
        try:
            raw = chat(system, f"[전략 문장]\n{user_input}\n\n[인용 조각]\n{rows}",
                       max_tokens=48 + 16 * len(targets))
            payload = json.loads(extract_json_object(raw))
            items = payload.get("items") if isinstance(payload, dict) else None
            if not isinstance(items, list) or len(items) != len(targets):
                raise ValueError(f"항목 수 불일치: {len(targets)}개 요청")
        except Exception as exc:  # noqa: BLE001 — 보조 판정이 턴을 깨지 않는다(fail-open)
            logger.warning("quote side pass failed — no move | err=%s", str(exc)[:200])
            trace.output(failed=True, error=str(exc)[:300])
            return None
        sides = {}
        for (cond, _r), item in zip(targets, items):
            side = item.get("side") if isinstance(item, dict) else None
            sides[id(cond)] = side if side in SIDES else None
        trace.output(sides=[sides[id(c)] for c, _ in targets])
        return sides


def _request_kinds(user_input, targets, chat):
    """인용 조각마다 설정 종류 판정. 실패는 None(fail-open — 안내를 종전대로 낸다)."""
    from observability import span
    from strategy_conversation.interpreter.output_repair import extract_json_object

    rows = "\n".join(f'{i}. "{cond.source_text}"' for i, (cond, _r) in enumerate(targets, 1))
    with span("Quote Check · 인용 설정 종류", "chain",
              inputs={"quotes": [c.source_text for c, _ in targets]}) as trace:
        try:
            raw = chat(_KIND_SYSTEM, f"[전략 문장]\n{user_input}\n\n[인용 조각]\n{rows}",
                       max_tokens=48 + 16 * len(targets))
            payload = json.loads(extract_json_object(raw))
            items = payload.get("items") if isinstance(payload, dict) else None
            if not isinstance(items, list) or len(items) != len(targets):
                raise ValueError(f"항목 수 불일치: {len(targets)}개 요청")
        except Exception as exc:  # noqa: BLE001 — 보조 판정이 턴을 깨지 않는다(fail-open)
            logger.warning("quote kind pass failed — notice kept | err=%s", str(exc)[:200])
            trace.output(failed=True, error=str(exc)[:300])
            return None
        kinds = {}
        for (cond, _r), item in zip(targets, items):
            kind = item.get("kind") if isinstance(item, dict) else None
            kinds[id(cond)] = kind if kind in KINDS else None
        trace.output(kinds=[kinds[id(c)] for c, _ in targets])
        return kinds


def _request_filler_kinds(user_input, targets, unsupported, chat, system):
    """인용 조각마다 덧붙은 조건 종류 판정. 실패는 None(fail-open — 조건을 남긴다)."""
    from observability import span
    from strategy_conversation.interpreter.output_repair import extract_json_object
    from strategy_conversation.registry.indicator_registry import REGISTRY

    def _name(cond):
        spec = REGISTRY.get(cond.factor)
        return spec.display_name if spec is not None else cond.factor

    rows = "\n".join(f'{i}. 지표: {_name(cond)}\n   인용: "{cond.source_text}"'
                     for i, (cond, _r) in enumerate(targets, 1))
    reported = f"[지원하지 않는 표현]\n{', '.join(unsupported)}\n\n" if unsupported else ""
    name = "Quote Check · 덧붙은 조건 재확인" if system == _FILLER_CONFIRM_SYSTEM else "Quote Check · 덧붙은 조건 대조"
    with span(name, "chain", inputs={"quotes": [c.source_text for c, _ in targets]}) as trace:
        try:
            raw = chat(system, f"[전략 문장]\n{user_input}\n\n{reported}[조건]\n{rows}",
                       max_tokens=48 + 16 * len(targets))
            payload = json.loads(extract_json_object(raw))
            items = payload.get("items") if isinstance(payload, dict) else None
            if not isinstance(items, list) or len(items) != len(targets):
                raise ValueError(f"항목 수 불일치: {len(targets)}개 요청")
        except Exception as exc:  # noqa: BLE001 — 보조 판정이 턴을 깨지 않는다(fail-open)
            logger.warning("filler quote pass failed — conditions kept | err=%s", str(exc)[:200])
            trace.output(failed=True, error=str(exc)[:300])
            return None
        kinds = {}
        for (cond, _r), item in zip(targets, items):
            kind = item.get("kind") if isinstance(item, dict) else None
            kinds[id(cond)] = kind if kind in FILLER_ANSWERS else None
        trace.output(kinds=[kinds[id(c)] for c, _ in targets])
        return kinds


def check_filler_quotes(user_input, targets, unsupported, chat) -> List[Any]:
    """두 판정이 같은 '덧붙은 말' 종류로 일치한 조건만 돌려준다 — 불일치·unclear·실패는 남긴다."""
    first = _request_filler_kinds(user_input, targets, unsupported, chat, _FILLER_SYSTEM)
    fillers = [(c, r) for c, r in targets if first and first.get(id(c)) in FILLER_KINDS]
    if not fillers:
        return []
    second = _request_filler_kinds(user_input, fillers, unsupported, chat, _FILLER_CONFIRM_SYSTEM)
    return [c for c, _ in fillers if second and second.get(id(c)) == first.get(id(c))]


def quote_setting_kind(verdicts: Optional[QuoteVerdicts], cond: Any) -> Optional[str]:
    """제거 확정 조건의 인용이 가리키는 설정 종류(SETTING_KINDS), 판정이 없으면 None."""
    verdict = _verdict(verdicts, cond)
    return verdict.setting if verdict is not None else None


def has_same_quote_condition(conditions: List[Any], cond: Any) -> bool:
    """conditions에 cond와 같은 인용·같은 지표의 다른 조건이 있는가(LLM 출력 칸끼리의 비교)."""
    from engine.nl_parser import _compact

    quote = _compact(getattr(cond, "source_text", None) or "")
    factor = _canonical_factor(getattr(cond, "factor", None))
    return bool(quote) and any(
        other is not cond
        and _compact(getattr(other, "source_text", None) or "") == quote
        and _canonical_factor(getattr(other, "factor", None)) == factor
        for other in conditions
    )


def quote_move_target(verdicts: Optional[QuoteVerdicts], cond: Any) -> Optional[str]:
    """두 역할 판정이 일치해 옮겨야 할 칸(entry_conditions/exit_conditions), 아니면 None."""
    verdict = _verdict(verdicts, cond)
    return verdict.move_to if verdict is not None else None


def _verdict(verdicts: Optional[QuoteVerdicts], cond: Any) -> Optional[Verdict]:
    return verdicts.get(cond) if verdicts is not None else None


def quote_does_not_express(verdicts: Optional[QuoteVerdicts], cond: Any) -> bool:
    """이동평균 조건인데 LLM이 인용이 그 조건을 말하지 **않고**, 인용이 말하는 것이 이동평균·
    볼린저·신고가가 아닌 다른 것(other — 종목 수·손절·보유 기간 같은 설정 문구)이라고 답했는가.

    no만으로는 빼지 않는다(2026-09-19 120B 게이트): 120B는 세부만 다른 이동평균 조건(20일선
    '근처' vs '위', 기간을 잘못 옮긴 EMA)에 no/moving_average를 답했고, 예시 53의 청산 규칙이
    "이동평균 조건이 아니어서"라는 거짓 안내와 함께 지워졌다(4회 중 2회). 트레이스 재생 비교
    (같은 입력·프롬프트 불변): 120B 거짓 제거 17/104 → 1/104, 설정 문구 조작 제거 12/12 유지 /
    9B 거짓 제거 2/106 → 0/106, 조작 제거 12/12 → 8/12(9B가 '5종목'·'-15% 손절' 인용에
    moving_average를 답한다). 낱말 옮겨 적기 형태(signal_words)는 9B가 설정 문구를 통째로
    옮겨 적어 조작 제거 0/12라 기각했다. unclear·enum 밖·판정 없음은 False(남긴다). 신고가
    돌파는 제거가 아니라 교정 대상이다(quote_describes_breakout). 값 없는 시가총액 조건도
    같은 규칙으로 뺀다(인용이 회사 규모가 아닌 시장 이름일 때 — MARKET_CAP_FACTOR). 시작일 매수도
    같다(인용이 '매수'처럼 다른 매수 기준을 받는 말일 때 — BUY_AT_START_FACTOR). 그 밖의 기술 신호도
    같다(is_generic_signal — 형태 견본을 흉내 내 지어낸 신호, 2026-10-30).
    """
    verdict = _verdict(verdicts, cond)
    return (verdict is not None and verdict.expresses == "no"
            and verdict.describes in ("other", "ranking")
            and (_canonical_factor(cond.factor) in (*MA_FACTORS, MARKET_CAP_FACTOR, BUY_AT_START_FACTOR)
                 or is_generic_signal(cond.factor) or is_valueless_fundamental(cond)))


def quote_duplicates_confirmed(verdicts: Optional[QuoteVerdicts], cond: Any, siblings: List[Any]) -> bool:
    """LLM이 인용이 이 이동평균 조건을 말하지 않는다(no·moving_average)고 답했고, 같은 칸에 같은
    인용·같은 지표·같은 파라미터로 만든 사본이 yes로 확인돼 있는가 — 연산자만 다른 중복 사본이다.

    no만으로는 빼지 않는다는 규칙(quote_does_not_express)의 좁은 예외다(2026-11-07 사용자 승인):
    "주가가 200일선 위"를 120B가 `>`와 `crosses_above` 두 조건으로 적었고, 판정이 후자에 no를 답해
    보류 질문만 남았다. 같은 인용의 확인된 사본이 사용자의 뜻을 이미 담고 있어 빼도 잃는 것이 없다.
    판정은 LLM, 결정론은 출력 필드(factor·parameters·source_text) 대조뿐이다."""
    verdict = _verdict(verdicts, cond)
    if (verdict is None or verdict.expresses != "no" or verdict.describes != "moving_average"
            or _canonical_factor(cond.factor) not in MA_FACTORS):
        return False
    quote = (cond.source_text or "").strip()
    return bool(quote) and any(
        other is not cond
        and _canonical_factor(other.factor) == _canonical_factor(cond.factor)
        and (other.parameters or {}) == (cond.parameters or {})
        and (other.source_text or "").strip() == quote
        and (_verdict(verdicts, other) is not None and _verdict(verdicts, other).expresses == "yes")
        for other in siblings
    )


def quote_describes_intraday(verdicts: Optional[QuoteVerdicts], cond: Any) -> bool:
    """인용이 장중·분봉 기준인가 — 일봉 엔진이 표현할 수 없어 N일 신호로 남기면 다른 전략이 된다.
    VWAP은 예외다: '장중 VWAP'은 일봉 N일 누적으로 근사 반영하고 알린다(2026-11-06 사용자 결정)."""
    verdict = _verdict(verdicts, cond)
    return (verdict is not None and verdict.describes == "intraday"
            and _canonical_factor(cond.factor) != VWAP_FACTOR)


def quote_describes_ranking(verdicts: Optional[QuoteVerdicts], cond: Any) -> bool:
    """LLM이 인용을 수익률·상대강도 **순위 선정**을 말한다고 답했는가(2026-10-07 예시 57·70:
    형태 견본의 이동평균 조건을 베끼며 랭킹 구절을 인용으로 붙였다). 그 구절이 랭킹으로
    반영됐는지는 호출부가 전략의 랭킹 칸으로 확인한다."""
    verdict = _verdict(verdicts, cond)
    return verdict is not None and verdict.describes == "ranking"


def quote_describes_breakout(verdicts: Optional[QuoteVerdicts], cond: Any) -> bool:
    """볼린저·단순이동평균 조건인데 LLM이 인용을 신고가·고점·박스권 돌파로 답했는가."""
    verdict = _verdict(verdicts, cond)
    return (verdict is not None and verdict.describes == "new_high_breakout"
            and _canonical_factor(cond.factor) in (*BOLLINGER_FACTORS, "technical.ma_crossover"))
