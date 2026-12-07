"""StrategyIntent 중간 표현 — LLM 출력과 백테스트 DSL 사이의 계약.

인터프리터 LLM(STRATEGY_INTERPRETER_MODEL, 현재 Qwen 3.5 9B)은 이 스키마의 JSON만
출력한다. LLM이 직접 백테스트 DSL(ParsedStrategy)을 생성하지 않으며, 검증 계층을
통과한 StrategyIntent만 compiler가 ParsedStrategy로 변환한다.

소형 로컬 모델의 흔한 스키마 드리프트(숫자를 문자열로, 단일 값을 배열로, "10%" 같은
단위 붙은 값 — 아래 4B 실측 주석들은 당시 모델 기준 기록)는 ValidationError로 통째로
버리지 않고 field validator에서 복구한다 — 이는 자연어 해석이 아니라 형식 정규화이므로
결정론 코드의 영역이다.
"""

from __future__ import annotations

import json
import re
from datetime import date
from typing import Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, Field, PrivateAttr, ValidationError, field_validator, model_validator

# ─── Enum 계약 ────────────────────────────────────────────────────────────────

IntentType = Literal[
    "CREATE_STRATEGY",
    "MODIFY_STRATEGY",
    "EXPLAIN_INDICATOR",
    "RUN_BACKTEST",
    "COMPARE_STRATEGIES",
    "CLARIFY_STRATEGY",
    "CONFIRM_RECOMMENDATION",
    "CANCEL_OPERATION",
    "UNSUPPORTED_REQUEST",
    "NON_STRATEGY_REQUEST",
]

IntentStatus = Literal["READY", "NEEDS_CLARIFICATION", "UNSUPPORTED", "REJECTED"]

# 값의 출처 — 추천값과 확정값을 분리한다. SYSTEM_RECOMMENDED는 사용자 확인 전까지
# 확정값으로 쓰지 않는다(무단 확정 금지).
ValueSource = Literal[
    "USER_PROVIDED",
    "USER_CONFIRMED",
    "SYSTEM_RECOMMENDED",
    "SYSTEM_DEFAULT",
    "INFERRED",
    "MISSING",
]

ConditionRole = Literal["entry", "exit"]

# 이벤트(교차/터치) 연산자 — 임계값 없이 방향만으로 신호가 성립한다.
_EVENT_OPERATORS = frozenset({"crosses_above", "crosses_below"})

# 스키마 밖 표기 → 정본 연산자. 표기 차이만 흡수한다(새 의미를 만들지 않는다).
_OPERATOR_ALIASES = {
    "above": ">", "below": "<",
    "gt": ">", "gte": ">=", "lt": "<", "lte": "<=",
    "golden_cross": "crosses_above", "dead_cross": "crosses_below",
    "cross_above": "crosses_above", "cross_below": "crosses_below",
}

# 연산자가 가리키는 방향. 같은 지표라도 진입과 방향이 반대면 서로 다른 신호다
# (골든크로스↔데드크로스, 20일선 위↔아래). 미러 복제 판정에만 쓴다.
_OPERATOR_DIRECTION = {
    "crosses_above": "up", ">": "up", ">=": "up",
    "crosses_below": "down", "<": "down", "<=": "down",
}


def _opposes_entry_direction(exit_operator: Optional[str], entry_operators: set) -> bool:
    """청산 연산자가 같은 팩터의 진입 방향과 반대인가(= 새 정보인가)."""
    direction = _OPERATOR_DIRECTION.get(exit_operator)
    if direction is None:
        return False
    entry_directions = {_OPERATOR_DIRECTION.get(op) for op in entry_operators}
    entry_directions.discard(None)
    return bool(entry_directions) and direction not in entry_directions

def _is_distinct_bollinger_exit(exit_cond: Any, entry_quotes: set) -> bool:
    """볼린저 청산이 진입과 다른 인용을 단 별개의 신호인가(역할이 밴드를 정한다 — 상단 매도)."""
    quote = (exit_cond.source_text or "").strip()
    return (exit_cond.factor == "technical.bollinger_bands"
            and bool(quote) and quote not in entry_quotes)


_NUMBER_RE = re.compile(r"^-?\d+(?:[.,]\d+)?")


def _coerce_flag(v: Any) -> Any:
    """불리언 플래그 표기 정규화 — 모델이 불리언 대신 문자열("true"/"yes")이나 null을 낸다."""
    if v is None:
        return False
    if isinstance(v, str):
        return v.strip().lower() in ("true", "yes", "y", "1")
    return v


def _coerce_number(v: Any) -> Any:
    """"10%", "12배", "1,000" 같은 문자열 수치를 float로 정규화한다(형식 정규화).

    숫자로 시작하지 않는 문자열은 그대로 반환해 pydantic이 ValidationError를 내게
    둔다 — 의미를 추측해 조용히 값을 만들지 않는다.
    """
    if isinstance(v, str):
        m = _NUMBER_RE.match(v.replace(",", "").strip())
        if m:
            return float(m.group(0))
    return v


# 보유 기간 옮겨 적기 표기("60d"·"2w"·"3m"·"1y") → 거래일 정수(형식 정규화).
# 인터프리터는 보유 기간을 **말한 단위 그대로** 옮겨 적고, 거래일 환산은 여기서 한다.
# 환산표(1개월=21, 3개월=63)를 프롬프트로 외우게 하던 시절 nemotron이 '60거래일 보유'를
# 3개월 값 63으로 끌어당겼다(2026-11-28 실측 3/3). 기간·금액 옮겨 적기와 같은 계약이다.
_HOLD_SPAN_RE = re.compile(r"^\s*(\d+)\s*([dwmy])\s*$", re.IGNORECASE)
_HOLD_SPAN_DAYS = {"d": 1, "w": 5, "m": 21, "y": 252}


def _normalize_hold_span(v: Any) -> Any:
    if isinstance(v, str):
        m = _HOLD_SPAN_RE.match(v)
        if m:
            return int(m.group(1)) * _HOLD_SPAN_DAYS[m.group(2).lower()]
    return _coerce_number(v)


# ─── 조건 표현 ────────────────────────────────────────────────────────────────

class StrategyCondition(BaseModel):
    """단일 진입/청산 조건. factor는 LLM이 추출한 지표명(자유 문자열)이며,
    실제 지원 여부·canonical ID 매핑은 IndicatorRegistry가 최종 판정한다."""

    factor: str = Field(description="지표명 (예: 'PER', 'ROE', 'RSI', '골든크로스')")
    operator: Optional[str] = Field(
        default=None,
        description="비교/이벤트 연산자: <, <=, >, >=, crosses_above, crosses_below",
    )
    value: Optional[float] = Field(default=None, description="임계값. 사용자가 말하지 않았으면 null")
    unit: Optional[str] = Field(default=None, description="값 단위: percent, ratio, 억원, point")
    parameters: Dict[str, Any] = Field(
        default_factory=dict,
        description="지표 파라미터 (예: period, short_period, long_period, lookback_period, threshold, timeframe=weekly|monthly)",
    )
    recommended_value: Optional[float] = Field(
        default=None, description="시스템 추천값(확정 아님). 사용자 확인 필요"
    )
    requires_confirmation: bool = Field(
        default=False, description="추천값이 있고 사용자 확인이 필요한지"
    )
    value_source: ValueSource = Field(
        default="USER_PROVIDED", description="값의 출처. 값이 없으면 MISSING"
    )
    source_text: Optional[str] = Field(
        default=None, description="이 조건을 추출한 사용자 원문 표현(디버깅·추적용)"
    )
    approximated: bool = Field(
        default=False,
        description=(
            "정확히 같은 지표가 없어 가장 가까운 지원 지표로 대신 반영했는가. "
            "true면 시스템이 '가깝게 반영했다'고 사용자에게 알린다(조용한 대체 방지)"
        ),
    )

    # 조건부 납입액(정액 적립식, 엔진 v16.21) — "200일선 아래면 200만 원을 매수"·"RSI 30 미만이면
    # 100만 원을 더 매수"처럼 **이 조건이 성립한 납입일의 금액**을 말한 경우만 채운다. 금액은
    # initial_capital과 같은 옮겨 적기 계약(말한 표기 그대로, 환산은 _normalize_amount).
    # set=그 회차 납입액을 이 금액으로, add=기본 납입액에 이 금액을 더한다.
    buy_amount: Optional[float] = Field(
        default=None,
        description="이 조건이 성립한 납입일의 매수 금액. 말한 표기 그대로('200만원'). 말하지 않았으면 null")
    buy_amount_mode: Optional[Literal["set", "add"]] = Field(
        default=None, description="set=그 금액으로 매수, add=기본 납입액에 추가로 더 매수")

    _coerce_value = field_validator("value", "recommended_value", mode="before")(_coerce_number)

    _coerce_approximated = field_validator("approximated", mode="before")(_coerce_flag)

    @field_validator("value_source", mode="before")
    @classmethod
    def _default_value_source(cls, v):
        # 수정 턴 패치 값에 형태 키를 전부 베끼며 "value_source": null을 낸다(2026-10-10 실측 120B,
        # '볼린저밴드 상단 닿으면 매도') — 스키마 위반으로 패치 전체가 거부돼 "해석하지 못했어요"가 됐다.
        # null은 '값 없음'이므로 기본값으로 둔다(값이 없으면 아래 검증이 MISSING으로 내린다).
        return "USER_PROVIDED" if v is None else v

    @field_validator("buy_amount", mode="before")
    @classmethod
    def _coerce_buy_amount(cls, v):
        return _normalize_amount(v)

    @field_validator("buy_amount_mode", mode="before")
    @classmethod
    def _normalize_buy_amount_mode(cls, v):
        # enum 표기 정규화(LLM 출력) — 목록 밖 표기는 null로 두어 컴파일러가 set으로 읽는다.
        key = str(v).strip().lower() if v is not None else ""
        return key if key in ("set", "add") else None

    @field_validator("operator", mode="before")
    @classmethod
    def _normalize_operator(cls, v):
        # 9B 드리프트 실측(2026-08-05): 스키마에 없는 낱말 연산자를 낸다("5일 EMA가 20일
        # EMA 위에 있을 때" → operator="above"). 그대로 두면 registry 허용 목록에 걸려
        # 조건이 통째로 미지원 처리되고, 컴파일러도 방향(mode)을 정하지 못해 신호가 빈다.
        # 표기만 보고 결정 가능한 동의어이므로 형식 정규화한다(의미 판정 아님).
        if not isinstance(v, str):
            return v
        return _OPERATOR_ALIASES.get(v.strip().lower(), v)

    @field_validator("parameters", mode="before")
    @classmethod
    def _coerce_parameters(cls, v):
        # 9B 드리프트 실측(2026-07-30): 기간을 말하지 않은 조건에 parameters를 빈 dict가
        # 아니라 null로 낸다("20일선을 깨고 내려오면 매도" → parameters=null). 그대로
        # 두면 dict_type ValidationError로 출력 전체가 버려져 복구 재요청 1회(수 초)를
        # 무조건 태우고, 재요청 결과도 기간을 채워 오지 않았다. 없음의 표기 차이일 뿐이므로
        # 형식 정규화한다(sectors·symbols의 null 처리와 동형).
        if v is None:
            return {}
        if isinstance(v, dict):
            return {k: _coerce_number(val) for k, val in v.items()}
        return v

    @model_validator(mode="after")
    def _mark_missing_value(self):
        if self.value is None and self.value_source == "USER_PROVIDED":
            self.value_source = "MISSING"
        return self


class RankingSpec(BaseModel):
    """횡단면 랭킹 선정 (예: 최근 수익률 상위 N종목 = 모멘텀)."""

    metric: str = Field(description="랭킹 기준 (예: 'return')")
    lookback_days: Optional[int] = Field(default=None, description="산정 기간(거래일)")
    # 기본값을 "top"으로 두면 **LLM이 방향을 말하지 않은 것**과 사용자가 높은 순을
    # 지정한 것이 구별되지 않는다 — PER처럼 낮을수록 저평가인 지표에서 무언의 top은
    # '가장 비싼 종목 선정'이 되어 전략이 뒤집힌다(물질화 기본값이 명시로 둔갑하는
    # 것과 같은 함정). 미지정은 None으로 남기고, 컴파일러가 지표의 자연 방향
    # (concept_ontology.natural_ranking_direction)으로 채운다.
    direction: Optional[Literal["top", "bottom"]] = Field(default=None)
    # 조건의 approximated와 같은 계약 — '시장보다 덜 떨어진 종목'처럼 시장지수 시계열이
    # 없어 정확히 표현할 수 없는 선별을 기간 수익률 랭킹으로 대신 반영했을 때 LLM이
    # 신고하고, 시스템이 '가깝게 반영했다'고 알린다(조용한 대체 방지).
    approximated: bool = Field(default=False)
    quantile_groups: Optional[int] = Field(
        default=None,
        description=(
            "분위 그룹 수 — '10개 그룹으로 나눠 비교'/'십분위 분석'=10. "
            "그룹별로 각각 백테스트해 비교하는 요청일 때만. 언급 없으면 null"
        ),
    )
    # 최근 N거래일 제외(엔진 v16.14) — '12개월 수익률에서 최근 1개월 제외'(12-1 모멘텀)는
    # lookback_days=252, skip_days=21. 수익률 랭킹(ranking.return)에서만 의미가 있다.
    skip_days: Optional[int] = Field(
        default=None,
        description="산정 기간 중 제외할 최근 거래일 수 — '최근 1개월 제외'=21. 언급 없으면 null",
    )
    # 잔차 누적 기간(엔진 v16.17) — 잔차 반전 시그널(ranking.residual_reversal)에서만 의미가 있다.
    # 회귀 기간은 lookback_days를 쓴다. 허용값(3·5·10·20)·기본값(5)의 정본은 검증기·컴파일러다.
    accumulation_days: Optional[int] = Field(
        default=None,
        description="잔차 반전 시그널의 잔차 누적 기간(거래일) — '최근 5영업일 잔차 누적'=5. 언급 없으면 null",
    )
    # 발표 자격 창(엔진 v16.19) — 실적 서프라이즈 시그널(ranking.pead)에서만 의미가 있다.
    # 기본값(2·60)의 정본은 컴파일러다(여기서는 말한 값만 옮겨 적는다).
    entry_delay_days: Optional[int] = Field(
        default=None,
        description="실적 발표 후 편입까지 기다리는 거래일 — '발표일로부터 2영업일이 지난 종목만 편입'=2. 언급 없으면 null",
    )
    expiry_days: Optional[int] = Field(
        default=None,
        description="실적 발표 후 제외까지의 거래일 — '발표일로부터 60영업일이 지나면 제외'=60. 언급 없으면 null",
    )
    # 묶음 점수(엔진 v16.14) — 여러 지표를 '종합한 품질 점수'처럼 한 점수로 묶은 뒤 다른
    # 기준과 합산할 때, 묶인 항목에 같은 이름을 적는다. 엔진이 묶음 안을 먼저 평균한다.
    group: Optional[str] = Field(
        default=None,
        description="여러 지표를 한 점수로 묶었을 때의 묶음 이름(예: 'quality'). 묶음이 아니면 null",
    )
    # 지표별 가중치(엔진 v16.24) — 사용자가 말한 숫자만 옮겨 적는다('PER 2, ROE 1' → 2와 1,
    # 'PER 60%, ROE 40%' → 60과 40). 말하지 않으면 null(시스템이 동일 가중으로 실행).
    weight: Optional[float] = Field(
        default=None,
        description="이 지표의 순위 합산 가중치 — 사용자가 말한 숫자 그대로. 언급 없으면 null",
    )
    source_text: Optional[str] = None

    _coerce_approximated = field_validator("approximated", mode="before")(_coerce_flag)
    _coerce_skip = field_validator(
        "skip_days", "accumulation_days", "entry_delay_days", "expiry_days", "weight", mode="before"
    )(_coerce_number)

    @field_validator("weight")
    @classmethod
    def _positive_weight(cls, v):
        # 0·음수 가중은 뜻이 없다 — 지어내지 않고 '말하지 않음'으로 되돌린다(전체 해석을 깨지 않는다).
        return v if (v is not None and v > 0) else None

    @field_validator("group", mode="before")
    @classmethod
    def _coerce_group(cls, v):
        # 빈 문자열·공백은 묶음 없음(표기 정규화).
        if isinstance(v, str):
            v = v.strip()
            return v or None
        return v


class MacroFilterSpec(BaseModel):
    """매크로 조건 필터(엔진 v16.31) — 'VIX가 30을 넘으면 현금', '환율이 1400원 이상이면 비중 절반'.

    series는 사용자가 말한 지표 표기 그대로(정본 id 변환은 시스템). 어느 금리인지 불분명하면 '금리'라고만
    적는다(시스템이 되묻는다). 값·비율을 말하지 않았으면 null(되묻기)."""
    role: Optional[Literal["entry", "exit"]] = Field(
        default=None, description="entry=국면 진입(모두 충족), exit=국면 종료(하나라도 충족), null=기존 비중 축소")
    series: Optional[str] = Field(default=None, description="지표 표기 — 'VIX'·'환율'·'미국 10년물 금리'·'금리'")
    mode: Optional[str] = Field(default="level", description="level=수준 비교 / change=N일 변화율(%) / ma=이동평균 대비")
    operator: Optional[str] = Field(default=None, description=">, >=, <, <=, crosses_above, crosses_below")
    value: Optional[float] = Field(default=None, description="수준 임계값 또는 변화율(%) — 말했을 때만")
    period: Optional[int] = Field(default=None, description="변화율 기간 또는 이동평균 일수 — 말했을 때만")
    exposure_pct: Optional[float] = Field(default=None, description="조건 충족일 투자 비중(%) — 전량 현금=0, 말하지 않았으면 null")
    source_text: Optional[str] = None

    _coerce = field_validator("value", "period", "exposure_pct", mode="before")(_coerce_number)


class SeasonalitySpec(BaseModel):
    """계절 필터(엔진 v16.25) — '11월부터 4월까지만 투자하고 5~10월은 현금'(할로윈 전략).

    투자하는 달을 그대로 옮겨 적는다(달력 숫자 1~12). 그 밖의 달은 시스템이 전량 현금으로 둔다."""
    invest_months: List[int] = Field(
        default_factory=list,
        description="투자하는 달(1~12) — '11월부터 4월까지'=[11,12,1,2,3,4]. 말한 달만",
    )
    source_text: Optional[str] = None

    @field_validator("invest_months", mode="before")
    @classmethod
    def _coerce_months(cls, v):
        # 형식 정규화 — 숫자 문자열·실수를 정수로, 범위 밖·중복은 버린다(의미 추측 없음).
        if not isinstance(v, (list, tuple)):
            return []
        out: List[int] = []
        for item in v:
            try:
                m = int(float(str(item).strip().rstrip("월")))
            except (TypeError, ValueError):
                continue
            if 1 <= m <= 12 and m not in out:
                out.append(m)
        return out


class VolatilityTargetSpec(BaseModel):
    """목표 변동성(엔진 v16.25) — '목표 연변동성 10%에 맞춰 노출(비중)을 조정'.

    개념(변동성 타깃을 쓴다)과 값(목표 %)을 분리한다 — 값을 말하지 않았으면 null로 두고 시스템이
    되묻는다(시장 국면 필터의 exposure_pct와 같은 계약)."""
    target_percent: Optional[float] = Field(
        default=None, description="목표 연변동성(%) — '연 10%'=10. 말하지 않았으면 null",
    )
    source_text: Optional[str] = None

    _coerce = field_validator("target_percent", mode="before")(_coerce_number)


class PartialTakeProfitSpec(BaseModel):
    """분할 익절 단계(엔진 v16.28) — '+10%에 절반 매도'. 값을 말하지 않은 칸은 null(시스템이 되묻는다)."""
    profit_percent: Optional[float] = Field(default=None, description="수익률 단계(%) — '+10%'=10")
    sell_percent: Optional[float] = Field(default=None, description="매도 비율(%) — '절반'=50")
    source_text: Optional[str] = None

    _coerce = field_validator("profit_percent", "sell_percent", mode="before")(_coerce_number)


class PositionSizingSpec(BaseModel):
    """포지션 사이징(엔진 v16.28) — atr_risk(거래당 위험 % ÷ ATR 배수) / kelly(켈리 × 배수)."""
    method: Literal["atr_risk", "kelly"]
    risk_per_trade_percent: Optional[float] = Field(default=None, description="거래당 위험(%) — '1% 리스크'=1")
    atr_period: Optional[int] = Field(default=None, description="ATR 기간(거래일) — 말했을 때만")
    atr_multiple: Optional[float] = Field(default=None, description="ATR 배수 — '2ATR'=2, 말했을 때만")
    kelly_fraction: Optional[float] = Field(default=None, description="켈리 배수 — '하프 켈리'=0.5")
    source_text: Optional[str] = None

    _coerce = field_validator("risk_per_trade_percent", "atr_period", "atr_multiple", "kelly_fraction",
                              mode="before")(_coerce_number)


class TrancheLevelSpec(BaseModel):
    """분할 매수 사다리 한 칸(엔진 v16.36) — '-15% 하락하면 최대 투자금의 10% 추가 매수'."""
    drop_percent: Optional[float] = Field(default=None, description="첫 매수가 대비 하락 폭(%) — '-15%'=15")
    buy_percent: Optional[float] = Field(default=None, description="추가 매수 비중(최대 투자금 대비 %) — '10%'=10")
    source_text: Optional[str] = None

    _coerce = field_validator("drop_percent", "buy_percent", mode="before")(_coerce_number)

    @field_validator("drop_percent")
    @classmethod
    def _abs_drop(cls, v):
        # 방향(하락)이 필드 의미에 내장돼 있어 크기만 유효 ("-15%" → 15.0)
        return abs(v) if v is not None else None


def _coerce_tranche_levels(v: Any) -> list:
    """사다리 단계 목록 형식 정규화 — 추가 매수 0%('-5%면 그대로 보유')는 아무 주문도 아니므로 뺀다
    (값만 보고 결정)."""
    if not isinstance(v, list):
        return []
    out = []
    for item in v:
        if isinstance(item, TrancheLevelSpec):
            item = item.model_dump()
        if not isinstance(item, dict):
            continue
        if _coerce_number(item.get("buy_percent")) in (0, 0.0):
            continue
        out.append(item)
    return out


class EntryTranchesSpec(BaseModel):
    """분할 매수(엔진 v16.28) — '3번에 나눠 5%씩 떨어질 때마다'. 말하지 않은 칸은 null.

    v16.36: 단계마다 폭·비중이 다르면 ``levels``(있으면 count/step_percent 대신 쓴다). 첫 매수 비중을
    말했을 때만 ``first_percent`` — 없으면 시스템이 되묻는다(추가 회차 합에서 역산하지 않는다)."""
    count: Optional[int] = Field(default=None, description="회차 수")
    step_percent: Optional[float] = Field(default=None, description="회차 간격(%) — 기준가 대비 하락 폭")
    levels: List[TrancheLevelSpec] = Field(default_factory=list, description="단계별 사다리")
    first_percent: Optional[float] = Field(default=None, description="첫 매수 비중(%) — 말했을 때만")
    source_text: Optional[str] = None

    _coerce = field_validator("count", "step_percent", "first_percent", mode="before")(_coerce_number)

    @field_validator("levels", mode="before")
    @classmethod
    def _coerce_levels(cls, v):
        return _coerce_tranche_levels(v)


class TaaModelSpec(BaseModel):
    """전술 자산배분 템플릿(엔진 v16.29) — VAA/DAA/PAA. 자산은 사용자가 말한 표기 그대로(코드 변환은 시스템)."""
    model: str = Field(description="vaa | daa | paa")
    offensive: List[str] = Field(default_factory=list, description="공격 자산 표기 목록")
    defensive: List[str] = Field(default_factory=list, description="방어 자산 표기 목록")
    canary: List[str] = Field(default_factory=list, description="카나리아 자산 표기 목록(DAA)")
    top_n: Optional[int] = Field(default=None, description="공격 자산 중 편입할 상위 개수 — 말했을 때만")
    source_text: Optional[str] = None

    _coerce_n = field_validator("top_n", mode="before")(_coerce_number)

    @field_validator("offensive", "defensive", "canary", mode="before")
    @classmethod
    def _coerce_list(cls, v):
        if v is None:
            return []
        if isinstance(v, str):
            return [v]
        return [str(x).strip() for x in v if str(x).strip()] if isinstance(v, list) else []


class UniverseSpec(BaseModel):
    markets: List[Literal["KOSPI", "KOSDAQ", "KOSPI200", "KOSDAQ150", "ETF",
                          "SP500", "NASDAQ100", "NASDAQ", "DOW30", "US", "US_ETF"]] = Field(
        default_factory=list,
        description=(
            "투자 대상 시장. **언급이 없으면 빈 배열** — 기본값은 시스템이 정하므로 "
            "지어내지 말 것(빈 배열이 '사용자가 시장을 말하지 않았다'는 신호다). "
            "ETF/ETN/상장지수펀드 상품 대상이면 ['ETF'] 단독(주식 시장과 혼합 금지). "
            "미국: S&P500=['SP500'], 나스닥100=['NASDAQ100'], 나스닥 전체=['NASDAQ'], "
            "다우=['DOW30'], 미국 전체=['US'], 미국 ETF=['US_ETF'] 단독. "
            "한국·미국 시장은 혼합 금지(둘 다 언급되면 되묻기)"
        ),
    )
    sectors: List[str] = Field(
        default_factory=list, description="업종/섹터 제한. 언급 없으면 빈 배열"
    )
    # 업종 제외(엔진 v16.24) — '금융주 제외'·'지주사는 뺀다'. 표현 그대로(정본화는 시스템).
    exclude_sectors: List[str] = Field(
        default_factory=list,
        description="대상에서 뺄 업종 표현 — '금융주 제외'=['금융주'], '지주사는 빼고'=['지주사']. 언급 없으면 빈 배열",
    )
    symbols: List[str] = Field(
        default_factory=list,
        description=(
            "지정 종목(단일/지정 종목 백테스트). 사용자가 특정 종목을 지목하면 그 표현을 "
            "그대로 넣는다('삼성전자', 'SK하이닉스', '005930'). 종목코드 변환은 시스템이 "
            "하므로 코드를 지어내지 말 것. 언급 없으면 빈 배열"
        ),
    )
    market_cap_top_n: Optional[int] = Field(
        default=None,
        description=(
            "시가총액 상위 N종목으로 대상을 좁힐 때의 N — '시가총액 상위 500종목 중'=500. "
            "코스피200·코스닥150처럼 **지수 이름**을 말한 것은 markets이지 이 칸이 아닙니다. 언급 없으면 null"
        ),
    )
    liquidity_exclude_bottom_percent: Optional[float] = Field(
        default=None,
        description=(
            "평균 거래대금 하위 몇 %를 대상에서 뺄지 — '최근 20일 평균 거래대금 하위 20%를 제외'=20. "
            "언급 없으면 null"
        ),
    )
    liquidity_lookback_days: Optional[int] = Field(
        default=None,
        description="그 평균 거래대금의 기간(거래일) — '최근 20일 평균 거래대금'=20. 언급 없으면 null",
    )
    # 유니버스 사전 필터 확장(엔진 v16.32).
    market_cap_exclude_bottom_percent: Optional[float] = Field(
        default=None,
        description=(
            "시가총액 하위 몇 %를 대상에서 뺄지 — '시가총액 하위 20% 제외'·'소형주 하위 20%는 빼고'=20. "
            "상위 N종목만 남기라는 말은 market_cap_top_n입니다. 언급 없으면 null"
        ),
    )
    exclude_loss_making: Optional[str] = Field(
        default=None,
        description=(
            "적자기업을 뺄 때의 기준 — '적자기업 제외'='net', '영업적자 기업 제외'='operating', "
            "'영업적자나 당기순손실 기업 제외'='both'. 언급 없으면 null"
        ),
    )
    # 소형주 멀티팩터 사전 필터(엔진 v16.57).
    only_smallest_market_cap_percent: Optional[float] = Field(
        default=None,
        description=(
            "시가총액 하위 몇 %만 대상으로 남길지 — '시가총액 하위 20%만 투자 대상'=20. "
            "하위 X%를 빼라는 말은 market_cap_exclude_bottom_percent입니다. 언급 없으면 null"
        ),
    )
    exclude_quarterly_loss_making: Optional[str] = Field(
        default=None,
        description=(
            "최근 분기 적자기업을 뺄 때의 기준 — '최근 분기 적자기업 제외'='net', '분기 영업적자'='operating', "
            "둘 다='both'. 연간·분기 구분 없는 적자는 exclude_loss_making. 언급 없으면 null"
        ),
    )
    exclude_foreign_companies: Optional[str] = Field(
        default=None,
        description="국내 상장 해외기업 제외 — '중국기업 제외'='china', '해외기업 제외'='all'. 언급 없으면 null",
    )
    # 관리종목 제외(엔진 v16.59).
    exclude_administrative_issues: Optional[bool] = Field(
        default=None,
        description="그 시점에 관리종목으로 지정돼 있던 종목 제외 — '관리종목 제외'=true. 언급 없으면 null",
    )
    etf_theme: Optional[str] = Field(
        default=None,
        description=(
            "ETF 전용 테마/상품명 키워드. markets=['ETF']이고 '반도체 ETF'·'미국 ETF'·"
            "'KODEX 200' 등 테마/상품명이 언급되면 그 키워드('반도체', '미국', 'KODEX 200'). "
            "엔진이 ETF 상품명과 매칭해 유니버스를 좁힌다. 언급 없으면 null"
        ),
    )
    # 테마 유니버스 **출처 표기**(FR-STR-071 ⑤) — 시스템이 채우고 시스템이 읽는다.
    # symbols에는 이미 해석된 종목코드만 있어서, 이 표기가 없으면 초안만 보고는 "이
    # 종목들이 어느 테마에서 왔는지"를 알 수 없다. 그러면 테마를 바꾸라는 요청에
    # 이전 테마의 종목을 비워도 되는지 판정할 근거가 사라진다(2026-07-30 사고).
    # LLM은 채우지 않는다 — 테마 교체 요청도 sectors 패치로 표현한다(규칙 10-2).
    theme: Optional[str] = Field(
        default=None,
        description=(
            "지정 종목이 어느 테마 조회에서 왔는지(시스템이 채움). 초안에서 참고만 하고 "
            "직접 채우거나 패치하지 말 것 — 업종·테마 지정·교체는 sectors로 표현한다"
        ),
    )
    # theme이 '무엇에서 왔나'라면 이 필드는 '어느 축의 조회였나'다(2026-08-27). 검증기가
    # 전개한 유니버스도 컴파일 뒤 출처 축(ParsedStrategy.universe_source)을 잃지 않게
    # 한다 — 같은 유니버스가 어느 레인이 먼저 확정했느냐에 따라 다른 출처를 보고하면
    # 근거 대조가 성립하지 않는다.
    theme_source: Optional[Literal["theme_catalog", "company_related"]] = Field(
        default=None,
        description="theme의 출처 축(시스템이 채움). LLM은 채우지 말 것",
    )

    # 신규 상장 유니버스(FR-STR-073)는 '개념'과 '값'을 분리한다 — 조건의 factor/value와
    # 같은 이유다. "신규 상장 종목"에는 기간 수치가 없으므로 값을 지어내면 무단 확정이
    # 되고, 개념까지 비우면 사용자가 말한 제한이 조용히 사라진다.
    new_listing_only: bool = Field(
        default=False,
        description=(
            "신규 상장(IPO) 종목만 대상으로 하는지. '신규 상장 종목', '최근 상장한 종목', "
            "'상장한 지 얼마 안 된 종목', '공모주' 언급 시 true. 기간 수치가 없어도 true"
        ),
    )
    listing_from: Optional[str] = Field(
        default=None,
        description=(
            "그 '신규'의 시기 — 상장일 하한(YYYY-MM-DD, 포함). "
            "'2026년 신규 상장'=2026-01-01, '최근 1년 내 상장'=오늘로부터 1년 전 날짜. "
            "시기를 말하지 않았으면 null(시스템이 되묻는다 — 날짜를 지어내지 말 것)"
        ),
    )
    listing_to: Optional[str] = Field(
        default=None,
        description=(
            "상장일 상한(YYYY-MM-DD, 포함). '2026년 신규 상장'=2026-12-31. "
            "'최근 N개월 내 상장'처럼 상한이 없는 표현이면 null"
        ),
    )

    @field_validator("etf_theme", mode="before")
    @classmethod
    def _coerce_etf_theme(cls, v):
        if isinstance(v, list):
            v = v[0] if v else None
        if isinstance(v, str):
            v = v.strip()
            return v or None
        return v

    @field_validator("markets", mode="before")
    @classmethod
    def _coerce_markets(cls, v):
        # 문자열 단일 값·한글 시장명 드리프트 정규화 (nl_parser 스키마 드리프트 복구와 동형)
        if isinstance(v, str):
            v = [v]
        if isinstance(v, list):
            market_map = {
                "KOSPI": "KOSPI", "KOSDAQ": "KOSDAQ", "KOSPI200": "KOSPI200",
                "코스피": "KOSPI", "코스닥": "KOSDAQ", "코스피200": "KOSPI200",
                "KOSDAQ150": "KOSDAQ150", "코스닥150": "KOSDAQ150",
                "ETF": "ETF", "ETN": "ETF", "이티에프": "ETF", "상장지수펀드": "ETF",
                "KOSPI_KOSDAQ": None,  # 아래에서 양시장으로 전개
                # 미국 시장 — 표기 드리프트만 정규화한다(의미 선택은 LLM 몫)
                "SP500": "SP500", "S&P500": "SP500", "SNP500": "SP500",
                "에스앤피500": "SP500", "에스앤피": "SP500",
                "NASDAQ100": "NASDAQ100", "나스닥100": "NASDAQ100",
                "NASDAQ": "NASDAQ", "나스닥": "NASDAQ",
                "DOW30": "DOW30", "DOW": "DOW30", "DOWJONES": "DOW30",
                "다우30": "DOW30", "다우": "DOW30", "다우존스": "DOW30",
                "US": "US", "미국": "US", "USETF": "US_ETF",
                "US_ETF": "US_ETF", "미국ETF": "US_ETF",
            }
            out: list[str] = []
            for item in v:
                if not isinstance(item, str):
                    continue
                key = item.replace(" ", "").upper() if item.isascii() else item.replace(" ", "")
                if key == "KOSPI_KOSDAQ":
                    out.extend(m for m in ("KOSPI", "KOSDAQ") if m not in out)
                    continue
                token = market_map.get(key)
                if token and token not in out:
                    out.append(token)
            if "ETF" in out:
                return ["ETF"]  # ETF는 주식 시장과 혼합하지 않는 독립 유니버스
            if out:
                return out
        return v

    @model_validator(mode="after")
    def _imply_new_listing_concept(self):
        # 구간만 내고 개념 플래그를 빠뜨리는 드리프트("2026년 상장"→listing_from만) 정규화 —
        # 구간이 있으면 개념은 자명하다(형식 정규화, 의미 추론 아님).
        if self.listing_from is not None or self.listing_to is not None:
            self.new_listing_only = True
        return self

    @field_validator("sectors", "symbols", mode="before")
    @classmethod
    def _coerce_str_list(cls, v):
        # 단일 문자열·null 드리프트 정규화. 조건형 객체 드리프트 — /universe/symbols/- 패치
        # 값을 {"factor":null,...,"source_text":"..."} 객체로 내는 실측(2026-07-26) — 는
        # 그 인용(source_text)을 표현 문자열로 구제한다. 여기서 조용히 버리면 항목이
        # universe_resolver에 도달하지 못해 unresolved 보고조차 안 되고, 종목 추가 수정이
        # '변경 없음'으로 끝난다(테마 유니버스 종목 추가 소실 사고).
        if v is None:
            return []
        if isinstance(v, str):
            return [v]
        if isinstance(v, list):
            out = []
            for item in v:
                if isinstance(item, dict):
                    item = item.get("source_text") or item.get("value")
                if isinstance(item, str):
                    out.append(item)
            return out
        return v


class PortfolioSpec(BaseModel):
    selection_count: Optional[int] = Field(default=None, description="선택 종목 수. 언급 없으면 null")
    selection_percent: Optional[float] = Field(
        default=None,
        description="선택 비율(%) — '상위 10% 종목 편입'=10. 최대 종목 수도 함께 말했으면 selection_count와 이 값을 모두 채움. 언급 없으면 null",
    )
    weighting: Optional[str] = Field(
        default=None,
        description=(
            "비중 방식: equal(동일 비중) / inverse_volatility(변동성 역비중·리스크 패리티 — "
            "변동성이 낮을수록 큰 비중). 언급 없으면 null"
        ),
    )
    weighting_lookback_days: Optional[int] = Field(
        default=None,
        description="변동성 역비중의 변동성 산정 기간(거래일). 사용자가 말했을 때만. 없으면 null",
    )
    # 종목당 비중 상한(엔진 v16.18) — 편입·리밸런싱 시점 목표 비중에 거는 상한(%).
    max_weight_percent: Optional[float] = Field(
        default=None,
        description="종목당 비중 상한(%) — '종목당 비중은 2%를 상한으로'=2. 언급 없으면 null",
    )
    max_sector_weight_percent: Optional[float] = Field(
        default=None,
        description=(
            "섹터별 비중 상한(%) — 같은 업종 종목을 합쳐 총자산의 몇 %까지만 담을지. "
            "'섹터별 비중은 총자산의 25%를 상한으로'=25. 언급 없으면 null"
        ),
    )
    rebalance_frequency: Optional[str] = Field(
        default=None,
        description="리밸런싱 주기: daily/weekly/monthly/bimonthly/quarterly/semiannual/yearly. 언급 없으면 null",
    )
    rebalance_method: Optional[str] = Field(
        default=None,
        description=(
            "리밸런싱 방식: reconstitute(리밸런싱일마다 종목을 다시 고름 — '종목 교체', "
            "'갈아탄다', '새로 고른다') / weights_only(종목은 그대로 두고 비중만 균등으로 "
            "되돌림 — '비중만 조정', '오른 건 팔고 내린 건 더 산다', '균등 비중 유지'). "
            "언급 없으면 null"
        ),
    )
    hold_period_days: Optional[int] = Field(default=None, description="최대 보유 기간(거래일)")
    # ── 경쟁 격차 1차(엔진 v16.28) ──
    target_weights: Optional[Dict[str, float]] = Field(
        default=None,
        description="고정 배분 {종목 표기: 비중 %} — '코스피200 ETF 60%, 국채 ETF 40%'. weighting='fixed'일 때만",
    )
    rebalance_band_percent: Optional[float] = Field(
        default=None, description="밴드 리밸런싱 임계(%p) — '비중이 5%p 벗어나면 되돌림'=5. 말하지 않았으면 null",
    )
    min_hold_period_days: Optional[int] = Field(default=None, description="최소 보유 기간(거래일)")
    cash_asset: Optional[str] = Field(
        default=None, description="현금 대체 자산(안전자산) 종목 표기 — '나머지는 국채 ETF로'. 없으면 null",
    )
    absolute_momentum_threshold_percent: Optional[float] = Field(
        default=None, description="절대 모멘텀 임계(%) — '수익률이 0 이하면 편입 안 함'=0. 없으면 null",
    )

    _coerce_count = field_validator(
        "selection_count", "weighting_lookback_days", mode="before")(_coerce_number)
    _coerce_hold = field_validator(
        "hold_period_days", "min_hold_period_days", mode="before")(_normalize_hold_span)
    _coerce_pct = field_validator(
        "selection_percent", "max_weight_percent", "max_sector_weight_percent", "rebalance_band_percent",
        "absolute_momentum_threshold_percent", mode="before"
    )(_coerce_number)

    @field_validator("target_weights", mode="before")
    @classmethod
    def _coerce_weights(cls, v):
        # 형식 정규화 — 값의 "60%" 표기를 숫자로. 빈 dict·비dict는 None.
        if not isinstance(v, dict) or not v:
            return None
        out = {}
        for key, val in v.items():
            num = _coerce_number(val)
            if isinstance(num, (int, float)) and str(key).strip():
                out[str(key).strip()] = float(num)
        return out or None


class MarketFilterSpec(BaseModel):
    """시장 국면 필터(엔진 v16.14) — '코스피가 200일 이동평균 아래면 비중을 줄여 현금 보유'.

    개념(지수·이동평균 기간)과 값(줄일 비율)을 분리한다 — 비율을 말하지 않았으면 null로 두고
    시스템이 되묻는다(조건의 factor/value와 같은 이유: 지어내면 무단 확정, 비우면 조용한 소실).
    """

    index: Literal["KOSPI", "KOSDAQ"] = Field(default="KOSPI", description="기준 지수")
    triggers: List[Literal["below_ma", "volatility_spike"]] = Field(
        default_factory=lambda: ["below_ma"],
        description=(
            "약세 판정으로 말한 것 — below_ma='지수가 이동평균선 아래', "
            "volatility_spike='시장 변동성이 급등·급격히 확대'. 둘 다 말했으면(…이거나 …) 둘 다"
        ),
    )
    ma_period: Optional[int] = Field(default=None, description="이동평균 기간(거래일) — '200일선'=200")
    volatility_period: Optional[int] = Field(
        default=None, description="변동성 산정 기간(거래일) — 말하지 않았으면 null")
    volatility_multiple: Optional[float] = Field(
        default=None,
        description="변동성 급등 기준 배수 — '평소의 2배 이상'=2. 배수를 말하지 않았으면 null",
    )
    exposure_pct: Optional[float] = Field(
        default=None,
        description=(
            "지수가 이동평균 **아래**일 때 유지할 투자 비중(%) — '비중을 30%로'=30, "
            "'전량 현금'·'투자 중단'=0. 줄일 비율을 말하지 않았으면 null"
        ),
    )
    source_text: Optional[str] = None

    _coerce = field_validator(
        "ma_period", "volatility_period", "volatility_multiple", "exposure_pct",
        mode="before")(_coerce_number)

    @model_validator(mode="before")
    @classmethod
    def _fill_triggers(cls, data):
        # 형식 정규화 — triggers 키를 빠뜨린 출력은 채워진 값 자리로 판정 종류를 정한다(변동성
        # 자리만 채웠으면 변동성 급등, 그 밖은 종전 계약대로 이동평균). 의미 선택은 LLM 몫.
        if isinstance(data, dict) and not data.get("triggers"):
            has_vol = data.get("volatility_multiple") is not None or data.get("volatility_period") is not None
            has_ma = data.get("ma_period") is not None
            data = {**data, "triggers": (
                ["volatility_spike"] if has_vol and not has_ma
                else ["below_ma", "volatility_spike"] if has_vol else ["below_ma"]
            )}
        return data

    @field_validator("index", mode="before")
    @classmethod
    def _coerce_index(cls, v):
        # 표기 정규화(한글 지수명·소문자) — 의미 선택은 LLM 몫.
        if v is None:
            return "KOSPI"
        if isinstance(v, str):
            key = v.replace(" ", "").upper()
            return {"코스피": "KOSPI", "코스닥": "KOSDAQ", "KOSPI200": "KOSPI",
                    "코스피200": "KOSPI"}.get(key, key)
        return v


# 사용자가 '안 함'이라고 **말한** 설정 — 값이 없는 것이 사용자의 결정임을 나른다
# (engine.strategy_slots.DECLINABLE_FIELDS와 같은 이름). 칩 거부('손절 안 함' 클릭)와 같은 축을
# 자유 서술에서도 표현하기 위한 자리다 — 없으면 "손절매는 적용하지 않는다"가 미지원 안내로 나갔다
# (2026-09-19 실측).
# exit(매도 조건)는 2026-11-15 사용자 결정으로 추가 — "매도 조건은 안 정할게요"를 담을 자리가 없어 같은 질문이 반복됐다.
DeclinableField = Literal["stop_loss", "take_profit", "rebalancing", "exit"]


class RiskSpec(BaseModel):
    stop_loss: Optional[float] = Field(default=None, description="손절 비율(%). 크기만(부호 무시)")
    take_profit: Optional[float] = Field(default=None, description="익절 비율(%)")
    trailing_stop: Optional[float] = Field(default=None, description="트레일링 스탑 비율(%)")
    max_mdd_limit: Optional[float] = Field(default=None, description="포트폴리오 MDD 한도(%)")
    max_position_weight: Optional[float] = Field(default=None, description="종목당 최대 비중(%)")
    # ── 경쟁 격차 1차(엔진 v16.28) ──
    stop_cooldown_days: Optional[int] = Field(
        default=None, description="손절·익절 뒤 재진입 금지 기간(거래일) — '손절 후 10일간 재매수 금지'=10")
    trailing_stop_activation: Optional[float] = Field(
        default=None, description="트레일링 스탑 활성화 수익률(%) — '10% 오른 뒤부터 트레일링'=10")
    partial_take_profits: List[PartialTakeProfitSpec] = Field(default_factory=list, description="분할 익절 단계")
    # 하락 단계별 추가 매수(엔진 v16.36 사다리) — 분할 익절의 대칭 자리. 인터프리터 출력 형태일 뿐이고
    # StrategySpec 검증기가 backtest.entry_tranches.levels로 옮긴다(엔진 계약의 자리는 그쪽 하나).
    # 백테스트 설정 칸에 두었더니 120B가 '최대 투자금의 10% 추가 매수'를 바로 옆 position_sizing(ATR)에
    # 적어 분할 매수가 사라지고 ATR 위험 %를 되물었다(2026-09-28 실측) — 규칙 문구 대신 자리를 옮겼다.
    scale_in_buys: List[TrancheLevelSpec] = Field(default_factory=list, description="하락 단계별 추가 매수")
    position_sizing: Optional[PositionSizingSpec] = Field(default=None, description="포지션 사이징")

    _coerce = field_validator(
        "stop_loss", "take_profit", "trailing_stop", "max_mdd_limit", "max_position_weight",
        "stop_cooldown_days", "trailing_stop_activation",
        mode="before",
    )(_coerce_number)

    @field_validator("scale_in_buys", mode="before")
    @classmethod
    def _coerce_scale_in(cls, v):
        return _coerce_tranche_levels(v)

    @field_validator("partial_take_profits", mode="before")
    @classmethod
    def _coerce_partials(cls, v):
        if v is None:
            return []
        return ([item for item in v if isinstance(item, (dict, PartialTakeProfitSpec))]
                if isinstance(v, list) else [])

    @field_validator("stop_loss", "take_profit", "trailing_stop", "max_mdd_limit")
    @classmethod
    def _abs_ratio(cls, v):
        # 방향이 필드 의미에 내장돼 있어 크기만 유효 ("-8% 손절" → 8.0)
        return abs(v) if v is not None else None

    @model_validator(mode="after")
    def _normalize_partial_stages(self):
        """분할 익절 단계의 끝값 정규화(LLM 출력 값만 보고 결정).

        매도 0%('+5%에서는 계속 보유')는 아무 주문도 아니므로 뺀다. 매도 100%('+100%면 남은 수량 전량
        매도')는 분할이 아니라 익절 청산이다 — 익절 칸으로 옮긴다(이미 익절이 있으면 먼저 닿는 쪽).
        수익률 단계를 말하지 않은 전량 매도는 옮길 값이 없어 단계로 남기고 매도 비율만 비운다(되묻기).
        옮기지 않으면 분할 익절(매도 < 100%) 스키마에서 조립이 실패해 요청 전체가 '해석 실패'로
        끝났다(2026-09-28 실측)."""
        kept = []
        for p in self.partial_take_profits:
            if p.sell_percent is not None and p.sell_percent <= 0:
                continue
            if p.sell_percent is not None and p.sell_percent >= 100:
                if p.profit_percent is None:
                    kept.append(p.model_copy(update={"sell_percent": None}))
                    continue
                profit = abs(p.profit_percent)
                self.take_profit = profit if self.take_profit is None else min(self.take_profit, profit)
                continue
            kept.append(p)
        self.partial_take_profits = kept
        return self


# ── backtest.period 정규화 — LLM은 "말한 그대로", 변환은 여기서 ─────────────────────
# 출력 형태 계약(프롬프트 규칙 12-1, 2026-09-07 개정): 인터프리터는 사용자가 말한 기간을
# "<정수>y"(년) / "<정수>m"(개월) / "full" 로 **옮겨 적기만** 한다. 어느 값이 지원 버킷인지,
# 버킷 밖이면 오늘 기준 날짜가 어떻게 되는지는 LLM이 알 필요가 없다 — 그 조건 분기와
# 날짜 산술을 LLM에 시키던 구 규칙("넷뿐, 아니면 start_date/end_date를 계산하라")은 9B·
# nemotron-120b 모두 안 지키고 "10년"을 합법 버킷 "full"로 뭉갰다(2026-09-07 사고,
# 7회 중 6회). 합법 값이라 어떤 검증기도 못 잡는다 — 그래서 규칙이 아니라 형태로 막는다.
#
# 여기서 하는 일은 LLM 출력의 **표기 정규화뿐**이다(원문을 읽지 않는다):
#   · 버킷(1/3/5년·full)과 그 표기 변형("5년"·"3 years"·"전체") → 정본 버킷 문자열
#   · 버킷 밖 연·월("10y"·"18개월"·"2 years") → 오늘 기준 명시 날짜 창(길이 보존)
#   · 일수 숫자(구 4B 드리프트 "10년간"→1080) → 버킷 근사치면 버킷, 아니면 날짜 창
# "가장 가까운 버킷으로 올리기"는 쓰지 않는다 — 사용자가 말한 적 없는 창이 된다.
_RELATIVE_YEARS_RE = re.compile(r"^(\d{1,2})\s*(?:y|yr|yrs|years?|년)$")
_RELATIVE_MONTHS_RE = re.compile(r"^(\d{1,3})\s*(?:m|mo|mos|months?|개월|달)$")
_FULL_PERIOD_ALIASES = frozenset({
    "full", "all", "entire", "max", "full period", "the full period", "entire period",
    "전체", "전체기간", "전체 기간", "가능한 전체", "사용 가능한 전체",
})
_BUCKET_DAYS = {"1y": 365, "3y": 1095, "5y": 1825}
_BUCKET_DAYS_TOLERANCE = 31   # 달력일 환산 오차(윤년·월 길이) 안이면 같은 버킷


def _months_to_window(months: int) -> tuple[str, str]:
    """오늘 기준 months개월 전 ~ 오늘(말일 클램프)."""
    today = date.today()
    start_year = today.year - months // 12
    start_month = today.month - months % 12
    if start_month <= 0:
        start_month += 12
        start_year -= 1
    try:
        start = date(start_year, start_month, today.day)
    except ValueError:            # 2월 29일 등 존재하지 않는 날짜 보정
        start = date(start_year, start_month, 28)
    return start.isoformat(), today.isoformat()


# ── 금액 표기 → 원/달러 숫자 (초기 자본) ──────────────────────────────────────
# 인터프리터는 금액을 **말한 그대로 옮겨 적고**("2억5000만원"), 숫자 환산은 여기서 한다.
# 규칙으로 환산표를 외우게 하던 시절 120B가 "2억5000만원"을 2,500만원으로 냈다(10배 축소,
# 되묻기 하니스 FAIL — 문장 안에서는 맞히고 금액만 던진 답변 턴에서 틀렸다). 기간 표기를
# "<N>y"로 옮겨 적게 하고 변환은 결정론 코드가 맡은 것(_normalize_period)과 같은 계약이다.
_AMOUNT_UNITS = (("조", 1_000_000_000_000), ("억", 100_000_000),
                 ("천만", 10_000_000), ("백만", 1_000_000), ("만", 10_000))
# 자릿수 앞의 한글 수사(오천만·삼억)와 수사 없는 단위(천만원=1천만)도 받는다 — 표기
# 변환표일 뿐 의미 판단이 아니다(_OPERATOR_ALIASES와 같은 레인). 이걸 빼면 "천만원"·
# "오천만원" 같은 흔한 표기가 환산 불가로 떨어져 값이 통째로 사라진다.
_SINO_DIGITS = {"일": 1, "이": 2, "삼": 3, "사": 4, "오": 5,
                "육": 6, "칠": 7, "팔": 8, "구": 9, "십": 10}
_AMOUNT_TOKEN_RE = re.compile(
    r"(\d+(?:\.\d+)?|[일이삼사오육칠팔구십])?\s*(조|억|천만|백만|만)"
)
_AMOUNT_TRAILING_RE = re.compile(r"(\d+(?:\.\d+)?)\s*원?$")
_AMOUNT_STRIP_RE = re.compile(r"[\s,원￦₩\$]|달러|dollars?|usd|krw", re.IGNORECASE)
_AMOUNT_SCALE_SUFFIX = (("million", 1_000_000), ("mn", 1_000_000), ("m", 1_000_000),
                        ("thousand", 1_000), ("k", 1_000))


def _normalize_amount(value: Any) -> Any:
    """금액 표기를 숫자로 환산한다(표기 정규화 — 원문이 아니라 LLM이 옮겨 적은 짧은 문자열).

    한글 단위는 자리마다 더한다("2억5000만"=2억+5000만). 단위가 없으면 숫자 그대로다
    (달러 금액·원 단위 정수 모두 이 경로). 풀 수 없는 표기는 **손대지 않고 돌려보내**
    스키마 검증이 실패하게 둔다 — 의미를 추측해 값을 지어내지 않는다.
    """
    if not isinstance(value, str):
        return value
    text = _AMOUNT_STRIP_RE.sub("", value).strip().lower()
    if not text:
        return value
    total = 0.0
    matched = False
    rest = text
    for token in _AMOUNT_TOKEN_RE.finditer(text):
        count = token.group(1)
        if count is None:
            number = 1.0                       # 단위만 있으면 1("천만원"=1천만)
        elif count in _SINO_DIGITS:
            number = float(_SINO_DIGITS[count])
        else:
            number = float(count)
        total += number * dict(_AMOUNT_UNITS)[token.group(2)]
        matched = True
    if matched:
        rest = _AMOUNT_TOKEN_RE.sub("", text)
        trailing = _AMOUNT_TRAILING_RE.match(rest.strip()) if rest.strip() else None
        if rest.strip() and not trailing:
            return value  # 알 수 없는 꼬리 표기 — 추측하지 않는다
        if trailing:
            total += float(trailing.group(1))
        return total
    for suffix, scale in _AMOUNT_SCALE_SUFFIX:
        if text.endswith(suffix):
            head = text[: -len(suffix)].strip()
            if _AMOUNT_TRAILING_RE.match(head):
                return float(head.rstrip("원")) * scale
    plain = _AMOUNT_TRAILING_RE.match(text)
    return float(plain.group(1)) if plain else value


def _normalize_period(value: Any) -> Any:
    """period 표기를 (정본 버킷 | ("window", months) | 원값)으로 판정한다.

    반환이 문자열이면 정본 버킷, 튜플이면 버킷 밖 창(개월수), None이면 최소 기간(1년)
    미달이라 표현 불가 — 값을 버려 슬롯이 빈 채로 되묻기에 오르게 한다(300일을 "1y"로
    올리던 구 매핑은 사용자가 말한 적 없는 창이라 폐기). 그 밖은 손대지 않은 원값이다
    (Literal 검증이 최종 판정).
    """
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("1y", "3y", "5y"):
            return s
        if s in _FULL_PERIOD_ALIASES:
            return "full"
        years_match = _RELATIVE_YEARS_RE.match(s)
        if years_match:
            years = int(years_match.group(1))
            if years in (1, 3, 5):
                return f"{years}y"
            if 1 <= years <= 30:
                return ("window", years * 12)
            return None if years < 1 else value
        months_match = _RELATIVE_MONTHS_RE.match(s)
        if months_match:
            months = int(months_match.group(1))
            if months in (12, 36, 60):
                return f"{months // 12}y"
            if 12 <= months <= 360:
                return ("window", months)
            return None if months < 12 else value
        if not s.replace(",", "").replace(".", "", 1).isdigit():
            return value
    number = _coerce_number(value)
    if isinstance(number, (int, float)) and not isinstance(number, bool):
        days = float(number)
        for bucket, bucket_days in _BUCKET_DAYS.items():
            if abs(days - bucket_days) <= _BUCKET_DAYS_TOLERANCE:
                return bucket
        if 365 <= days <= 30 * 366:
            return ("window", int(round(days / 30.4375)))
        if 0 <= days < 365:
            return None
    return value


class CashPoolSpec(BaseModel):
    """현금 풀 설정(엔진 v16.22) — ParsedStrategy.CashPool의 해석 쪽 거울. source_texts는 이 설정을
    말한 사용자 표현(LLM 인용)으로, 같은 표현의 미지원 보고·지어낸 조건을 걷는 대조에 쓴다."""
    reserve_pct: Optional[float] = None
    reserve_amount: Optional[float] = None
    reserve_stated: bool = False
    max_buy_pct: Optional[float] = None
    source_texts: List[str] = Field(default_factory=list)

    def is_complete(self) -> bool:
        return (not self.reserve_stated) or self.reserve_pct is not None or self.reserve_amount is not None


class BacktestSpec(BaseModel):
    period: Optional[Literal["1y", "3y", "5y", "full"]] = Field(default=None)

    @model_validator(mode="before")
    @classmethod
    def _relative_period_to_dates(cls, data):
        """버킷 밖 상대 기간("10y"·"18개월"·일수)을 오늘 기준 명시 날짜 창으로 바꾼다.

        period가 가질 수 있는 값은 넷뿐이라 그 밖의 표기는 Literal 검증에서 탈락하고,
        수정 턴에서는 패치가 통째로 폐기돼 "해석하지 못했어요"로 끝났다(2026-07-31 QA:
        '10년' 2/2 실패). 명시 날짜 변환은 `nl_parser._extract_backtest_dates`가 같은
        입력에 이미 쓰는 정본 정책이며, 창의 길이가 사용자가 말한 그대로 보존된다.
        """
        if not isinstance(data, dict):
            return data
        period = data.get("period")
        if period is None:
            return data
        normalized = _normalize_period(period)
        if normalized is None:
            return {**data, "period": None}
        if not isinstance(normalized, tuple):
            return data
        if data.get("start_date") or data.get("end_date"):
            # 명시 날짜가 이미 창을 정했다 — 버킷 밖 표기를 남겨 Literal 검증을
            # 실패시키느니 비운다(날짜가 우선이라는 기존 계약과 같은 방향).
            return {**data, "period": None}
        start, end = _months_to_window(normalized[1])
        return {**data, "period": None, "start_date": start, "end_date": end}

    @field_validator("period", mode="before")
    @classmethod
    def _coerce_period(cls, v):
        # 표기 변형("5년"·"3 years"·"전체"·"all"·일수 1095)을 정본 버킷으로 맞춘다 —
        # 뜻이 같은 표기를 정본 값으로 맞추는 것뿐이므로 의미 판단이 아니다(9B 드리프트
        # 실측 2026-07-31: '전체 기간'에 period="all"을 내 패치가 통째로 폐기됐다).
        # 버킷 밖 창은 위 model_validator가 이미 날짜로 바꿨으므로 여기 오지 않는다.
        normalized = _normalize_period(v)
        return v if isinstance(normalized, tuple) else normalized
    start_date: Optional[str] = Field(default=None, description="YYYY-MM-DD")
    end_date: Optional[str] = Field(default=None, description="YYYY-MM-DD")
    execution_timing: Optional[Literal["next_open", "current_close", "next_avg"]] = Field(
        default=None,
        description=(
            "체결 시점. '당일 종가에 매수/체결'처럼 종가 체결을 명시하면 'current_close', "
            "'다음 날 평균가'는 'next_avg', 언급이 없으면 null(시스템 기본 next_open=다음 날 시가)"
        ),
    )
    # ── 경쟁 격차 1차(엔진 v16.28) ──
    entry_limit_percent: Optional[float] = Field(
        default=None, description="매수 지정가 — 전일 종가 대비 -x% ('전일 종가보다 2% 낮게 지정가 매수'=2)")
    exit_limit_percent: Optional[float] = Field(
        default=None, description="매도 지정가 — 전일 종가 대비 +y%")
    entry_tranches: Optional[EntryTranchesSpec] = Field(default=None, description="분할 매수 설정")
    volatility_breakout_k: Optional[float] = Field(
        default=None, description="변동성 돌파 체결(v16.46) — 시가 + 전일 고저폭 × k 돌파 시 매수, 다음 거래일 시가 매도")

    @field_validator("entry_tranches", mode="before")
    @classmethod
    def _coerce_tranche_list(cls, v):
        # 형식 정규화 — 단계 목록을 객체로 감싸지 않고 그대로 낸 출력은 사다리 단계 목록이다
        # (120B 실측 2026-09-28: 두 번 연속 [{drop_percent, buy_percent}, …]를 바로 냈다).
        if isinstance(v, list):
            return {"levels": v} if v else None
        return v

    slippage_model: Optional[str] = Field(
        default=None, description="슬리피지 모델 — '거래량에 비례하는 슬리피지'·'시장 충격 반영'=volume_impact")
    slippage_impact_coeff: Optional[float] = Field(default=None, description="거래량 비례 슬리피지 계수(말했을 때만)")
    initial_capital: Optional[float] = Field(
        default=None,
        description="초기 자본금. 사용자가 말한 표기를 그대로 적는다('2억5000만원'·'$10,000')",
    )
    fee_rate: Optional[float] = Field(default=None, description="수수료율(%)")
    slippage_rate: Optional[float] = Field(default=None, description="슬리피지율(%)")
    # 증권거래세율(%, 매도측). 언급 없으면 null = 봉 날짜의 시행일 기준 법정 세율(engine/transaction_tax.py).
    sell_tax_rate: Optional[float] = Field(default=None, description="증권거래세율(%)")
    # 정액 적립식(엔진 v16.20) — 회차 납입액(말한 표기 그대로, initial_capital과 같은 옮겨 적기
    # 계약)과 납입 주기. 주기 표기는 capability_validator가 리밸런싱 주기와 같은 표로 정규화한다.
    contribution_amount: Optional[float] = Field(
        default=None, description="정기 납입액. 사용자가 말한 표기를 그대로 적는다('50만원'·'$500')")
    contribution_period: Optional[str] = Field(default=None, description="납입 주기")
    # 정기 인출(엔진 v16.33) — 납입과 같은 옮겨 적기 계약. 주기 표기 정규화도 납입과 같은 표를 쓴다.
    withdrawal_amount: Optional[float] = Field(
        default=None, description="정기 인출액. 사용자가 말한 표기를 그대로 적는다('200만원'·'$2000')")
    withdrawal_period: Optional[str] = Field(default=None, description="인출 주기")
    # 비교 지수(엔진 v16.33) — 사용자가 성과를 견줄 지수를 직접 말한 경우의 정본 id.
    benchmark: Optional[str] = Field(
        default=None, description="비교 지수 id(kospi·kospi200·kosdaq·sp500·nasdaq100·dow·russell2000)")
    # 현금 풀(엔진 v16.22) — 전용 보조 판정(cash_pool_check)이 채운다. 메인 프롬프트에는 자리를
    # 만들지 않는다(조건부 납입액과 같은 이유 — 프롬프트 분량 회귀, contribution_amount_check 참조).
    cash_pool: Optional["CashPoolSpec"] = Field(default=None, description="보유 현금에서 꺼내 사는 적립 설정")

    _coerce = field_validator("fee_rate", "slippage_rate", "sell_tax_rate", "entry_limit_percent",
                              "volatility_breakout_k", "exit_limit_percent", "slippage_impact_coeff", mode="before")(_coerce_number)
    # 금액은 앞자리 숫자만 떼는 _coerce_number로 읽을 수 없다("2억5000만원"→2) — 자리마다
    # 더하는 금액 환산기를 쓴다(위 _normalize_amount, 옮겨 적기 계약).
    _coerce_capital = field_validator(
        "initial_capital", "contribution_amount", "withdrawal_amount", mode="before")(_normalize_amount)


# 조건 목록에 미러된 스칼라 설정 슬롯의 정본 자리. 트레이스 전수 조사(2026-08-06,
# 4일치 조건 관측 2,366건)에서 Registry 밖 factor 7종 중 6종이 이 미러였다:
#   risk_management.stop_loss(1) · stop_loss(8) · fundamental.stop_loss(4, 오염
#   네임스페이스) · portfolio.hold_period_days(8) · hold_period_days(8) ·
#   time.days_held(16 — 프롬프트가 금지해도 낸다). 나머지 1종(technical.beta)만
#   진짜 미지원 개념이라 "반영하지 못했어요" 안내가 정당하다.
# 맨 이름은 세 스펙에 걸쳐 유일할 때만 등록한다. "period"만 제외 — 지표 파라미터 이름
# (RSI period 등)과 겹쳐, 흡수하면 사용자가 말한 적 없는 백테스트 창을 지어낸다.
_SCALAR_SLOT_SPECS: tuple = (
    ("risk_management", RiskSpec),
    ("portfolio", PortfolioSpec),
    ("backtest", BacktestSpec),
)
_SLOT_FACTOR_MAP: Dict[str, tuple] = {}
for _attr, _spec_cls in _SCALAR_SLOT_SPECS:
    for _field in _spec_cls.model_fields:
        _SLOT_FACTOR_MAP[f"{_attr}.{_field}"] = (_attr, _field)
        if _field != "period" and _field not in _SLOT_FACTOR_MAP:
            _SLOT_FACTOR_MAP[_field] = (_attr, _field)
# 같은 슬롯의 다른 표기 — LLM 실측(time.days_held)과 엔진 DSL 이름(max_holding_days).
# 표기만 보고 결정 가능한 동의어라 _OPERATOR_ALIASES와 같은 형식 정규화 레인이다.
_SLOT_FACTOR_MAP["days_held"] = ("portfolio", "hold_period_days")
_SLOT_FACTOR_MAP["max_holding_days"] = ("portfolio", "hold_period_days")


def _scalar_slot_target(factor: Any) -> Optional[tuple]:
    """factor 표기 → (스펙 attr, 필드명). 미러가 아니면 None.

    정확 일치 후 마지막 세그먼트로 재조회한다 — 9B가 네임스페이스를 지어내거나
    (fundamental.stop_loss, time.days_held) 틀리게 붙인 실측 대응. Registry 정본 id
    68종의 마지막 세그먼트와 슬롯 필드명은 겹치지 않음을 확인했다(2026-08-06) —
    겹치는 지표가 새로 생기면 여기 판정보다 Registry 등재가 우선이 되도록
    capability_validator가 먼저 factor를 정본화하지 않는 현 순서(모델 검증이 먼저)를
    감안해 이름을 피해서 등재한다.
    """
    name = str(factor or "")
    target = _SLOT_FACTOR_MAP.get(name)
    if target is not None:
        return target
    if "." in name:
        return _SLOT_FACTOR_MAP.get(name.rsplit(".", 1)[-1])
    return None


def scale_in_view(doc: dict) -> dict:
    """수정 턴 초안(dict)의 사다리 단계를 인터프리터 출력 형태(risk_management.scale_in_buys)로 옮긴다(제자리).

    메인 프롬프트는 추가 매수를 scale_in_buys로 가르치는데 초안에는 엔진 자리(backtest.entry_tranches.levels)로
    보이면, 수정 LLM이 답('첫 매수는 50%')을 옮길 자리를 못 찾고 칸을 지어냈다(2026-09-28 실측:
    `/position_sizing` `fixed_first_tranche`). 보여 주는 초안과 패치를 적용하는 사본이 같은 모양이어야
    경로가 맞는다 — StrategySpec 검증기(_relocate_scale_in_buys)가 적용 뒤 엔진 자리로 되돌린다.
    첫 매수 비중(first_percent)은 제자리에 둔다."""
    tr = (doc.get("backtest") or {}).get("entry_tranches")
    if isinstance(tr, dict) and tr.get("levels"):
        risk = doc.setdefault("risk_management", {})
        risk["scale_in_buys"] = list(risk.get("scale_in_buys") or []) + list(tr["levels"])
        tr["levels"] = []
    return doc


class StrategySpec(BaseModel):
    """전략 초안 본체. 값이 null인 필드는 '사용자가 말하지 않음'을 뜻하며,
    compiler가 기본값을 적용하기 전까지 확정값이 아니다."""

    name: Optional[str] = None
    universe: UniverseSpec = Field(default_factory=UniverseSpec)
    entry_conditions: List[StrategyCondition] = Field(default_factory=list)
    exit_conditions: List[StrategyCondition] = Field(default_factory=list)
    # entry_conditions가 여러 개일 때의 결합 방식. 기본 AND — "동시에"·"그리고"처럼
    # 자연어에서 여러 기술적 조건은 모두 성립해야 하는 것이 일반적 의미다. "또는"·
    # "둘 중 하나"처럼 대안 관계를 명시했을 때만 OR(스펙 § entry_logic).
    entry_logic: Literal["AND", "OR"] = "AND"

    @field_validator("entry_conditions", "exit_conditions", mode="before")
    @classmethod
    def _drop_factorless_conditions(cls, v):
        # 4B 드리프트 실측(2026-07-16): 미지원 개념(FCF 등)을 unsupported_features에
        # 넣으면서 factor=null인 조건 껍데기를 함께 출력 → 조건으로 표현 불가하므로
        # 버린다(개념 자체는 unsupported_features 채널이 보존).
        if isinstance(v, list):
            return [
                item for item in v
                if not (isinstance(item, dict) and not item.get("factor"))
            ]
        return v
    ranking: List[RankingSpec] = Field(default_factory=list)
    portfolio: PortfolioSpec = Field(default_factory=PortfolioSpec)
    risk_management: RiskSpec = Field(default_factory=RiskSpec)
    backtest: BacktestSpec = Field(default_factory=BacktestSpec)
    market_filter: Optional[MarketFilterSpec] = None
    # 계절 필터·목표 변동성(엔진 v16.25) — 시장 국면 필터와 같은 자리(전략 수준 설정).
    seasonality: Optional[SeasonalitySpec] = None
    volatility_target: Optional[VolatilityTargetSpec] = None
    # 전술 자산배분 템플릿(엔진 v16.29).
    taa: Optional[TaaModelSpec] = None
    # 매크로 조건 필터(엔진 v16.31) — 여러 개 가능(OR).
    macro_filters: List[MacroFilterSpec] = Field(default_factory=list)

    @field_validator("macro_filters", mode="before")
    @classmethod
    def _coerce_macro(cls, v):
        if v is None:
            return []
        if isinstance(v, dict):
            v = [v]
        return [x for x in v if isinstance(x, (dict, MacroFilterSpec))] if isinstance(v, list) else []
    declined: List[DeclinableField] = Field(
        default_factory=list,
        description="사용자가 명시적으로 쓰지 않겠다고 한 설정(stop_loss/take_profit/rebalancing/exit)",
    )

    @field_validator("declined", mode="before")
    @classmethod
    def _coerce_declined(cls, v):
        # 단일 문자열·null·허용 밖 이름 드리프트 정규화 — 모르는 이름은 버린다(신뢰 경계).
        if v is None:
            return []
        if isinstance(v, str):
            v = [v]
        if isinstance(v, list):
            allowed = ("stop_loss", "take_profit", "rebalancing", "exit")
            out = []
            for item in v:
                # 출력 형태(프롬프트 6.2): {"field": ..., "source_text": 사용자 말 그대로} —
                # 인용 없는 항목은 '말했다'는 근거가 없으므로 받지 않는다(2026-09-19 실측:
                # 손절만 말했는데 120B가 익절까지 '안 함'으로 냈다). 문자열 표기도 하위 호환.
                if isinstance(item, dict):
                    if not str(item.get("source_text") or "").strip():
                        continue
                    item = item.get("field")
                name = str(item or "").strip().lower().rsplit(".", 1)[-1]
                if name in allowed and name not in out:
                    out.append(name)
            return out
        return v

    @model_validator(mode="after")
    def _relocate_scale_in_buys(self):
        # 출력 형태(risk_management.scale_in_buys) → 엔진 계약 자리(backtest.entry_tranches.levels).
        # 자리만 옮기는 형식 정규화다 — 첫 매수 비중(first_percent)·기존 단계는 보존한다.
        # 하락 폭 0% 단계('처음에는 30%만 매수')는 첫 매수 비중이다.
        buys = self.risk_management.scale_in_buys
        if buys:
            tr = self.backtest.entry_tranches or EntryTranchesSpec()
            first = tr.first_percent
            levels = list(tr.levels)
            for lv in buys:
                if lv.drop_percent == 0:
                    first = lv.buy_percent if first is None else first
                else:
                    levels.append(lv)
            self.backtest.entry_tranches = tr.model_copy(update={"levels": levels, "first_percent": first})
            self.risk_management.scale_in_buys = []
        return self

    @model_validator(mode="after")
    def _drop_mirrored_valueless_exits(self):
        # 4B 드리프트 실측(2026-07-20): 진입 조건(PER<=10, RSI 등)을 임계값 없이 청산
        # 조건에 그대로 복제해 출력 → 사용자가 진입에서 이미 준 값을 "청산 조건의 PER
        # 기준값?"이라며 되묻는 사고. 값이 없고 진입 팩터를 중복하는 청산 조건은 새 정보가
        # 없으므로 버린다(사용자가 실제 청산 임계값을 줬다면 value가 채워져 보존된다).
        #
        # 단, **반대 방향** 청산은 정상적인 짝이다 — 골든크로스 진입/데드크로스 청산,
        # 볼린저 하단 매수/상단 매도는 둘 다 value가 없고 factor도 같지만 서로 다른
        # 신호다(2026-07-26 A/B 실측: 이 가드가 정당한 청산을 삼켰고, 원문 정규식 재추출이
        # 그것을 가리고 있었다).
        #
        # 방향은 교차(crosses_*)뿐 아니라 부등호로도 표현된다 — "5일 EMA가 20일 EMA 위에
        # 있으면 매수, 아래로 내려오면 매도"의 청산은 `<`다. 예외를 교차 연산자에만 열어
        # 두면 이 부등호 짝이 미러로 오인돼 사용자가 명시한 청산이 조용히 사라진다
        # (2026-08-05 전수 QA 치명 2건). 연산자를 방향(up/down)으로 환산해 판정한다.
        #
        # 볼린저는 방향이 아니라 **역할**이 밴드를 정한다(엔진: 매수=하단, 매도=상단, compiler는
        # 연산자를 읽지 않는다). "하단 이탈 뒤 밴드 안으로 재진입하면 매수, 상단 상향 돌파하면
        # 매도"는 두 조건 모두 crosses_above가 정당한 표기라 방향 판정이 청산을 미러로 오인해
        # 삼켰고, 명시한 매도 규칙을 다시 묻는 되묻기가 났다(2026-09-30 실측, 120B). 볼린저
        # 청산은 진입과 다른 인용을 달고 있으면 새 정보로 남긴다 — 조작 인용은 하류의 출처
        # 대조·조건 인용 대조가 거른다. 인용이 없거나 진입 인용을 그대로 복제한 것만 미러다.
        if self.exit_conditions and self.entry_conditions:
            def is_mirrored(exit_cond: StrategyCondition) -> bool:
                if exit_cond.value is not None:
                    return False
                # Explicitly different indicator parameters identify separate signals.
                # Missing parameters retain the existing drift recovery behavior.
                matching = [
                    entry for entry in self.entry_conditions
                    if entry.factor == exit_cond.factor
                    and not (
                        entry.parameters and exit_cond.parameters
                        and entry.parameters != exit_cond.parameters
                    )
                ]
                if not matching:
                    return False
                entry_ops = {entry.operator for entry in matching}
                entry_quotes = {(entry.source_text or "").strip() for entry in matching}
                return (
                    not _opposes_entry_direction(exit_cond.operator, entry_ops)
                    and not _is_distinct_bollinger_exit(exit_cond, entry_quotes)
                )

            self.exit_conditions = [c for c in self.exit_conditions if not is_mirrored(c)]
        return self

    @model_validator(mode="after")
    def _absorb_scalar_slot_conditions(self):
        # 9B 드리프트 실측(2026-08-05): "손절 -8%"를 risk_management.stop_loss에 채우고
        # **같은 사실을** exit_conditions에 factor="risk_management.stop_loss"로 한 번 더
        # 출력. 손절·보유 기간은 의미상 청산 규칙이 맞지만 스키마 자리는 하나다
        # (사용자 판정: 중복은 환각이 아니라 자리 문제) — 조건 목록의 스칼라 슬롯 항목은
        # 값을 빈 슬롯으로 흡수한 뒤 제거해 한 번만 남긴다. 값도 없고 슬롯도 비어 있으면
        # 남긴다(미지원 팩터 레인이 안내를 담당 — 조용한 누락 금지).
        #
        # 2026-08-06 확장(보유 기간 사고 2건): 종전에는 risk_management.*만 판정해
        # factor="hold_period_days"(맨 이름)·"portfolio.hold_period_days" 미러가
        # Registry 부재로 컴파일에서 버려지고, portfolio.hold_period_days에 정상 반영된
        # 값이 "'보유는 최대 25거래일' 조건은 반영하지 못했어요"라는 거짓 안내를 받았다.
        # 판정을 _SLOT_FACTOR_MAP(risk/portfolio/backtest 스칼라 슬롯 전부 + 유일한
        # 맨 이름)으로 넓힌다. 값 흡수는 스펙 자체 검증(model_validate)을 통과할 때만 —
        # RiskSpec._abs_ratio(크기만)·BacktestSpec 버킷 정규화가 그대로 적용되고,
        # Literal 밖 값은 흡수하지 않고 조건으로 남겨 안내 레인으로 보낸다.
        for attr in ("entry_conditions", "exit_conditions"):
            kept = []
            for cond in getattr(self, attr):
                target = _scalar_slot_target(cond.factor)
                absorbed = cond.value
                if target is None:
                    # 지어낸 factor 이름(concept.time_based_exit 등) 아래에 **우리 필드
                    # 이름**을 파라미터로 적어 오는 드리프트 — 이름은 매번 달라도 파라미터
                    # 키는 스키마 이름 그대로다(실측 2026-09-10: '한 달 지나면 정리' →
                    # factor=concept.time_based_exit, parameters={"hold_period_days":21}).
                    # 이름을 쫓지 않고 **키**로 흡수한다(표기 대조 — 지표 파라미터는
                    # short_period·period 등이라 스칼라 슬롯 이름과 겹치지 않는다).
                    for pname, pvalue in (cond.parameters or {}).items():
                        candidate = _scalar_slot_target(pname)
                        if candidate is not None and pvalue is not None:
                            target, absorbed = candidate, pvalue
                            break
                if target is not None:
                    slot_attr, field = target
                    spec_obj = getattr(self, slot_attr)
                    current = getattr(spec_obj, field)
                    if current is None and absorbed is not None:
                        try:
                            setattr(self, slot_attr, spec_obj.__class__.model_validate(
                                {**spec_obj.model_dump(), field: absorbed}))
                            current = getattr(getattr(self, slot_attr), field)
                        except ValidationError:
                            current = None
                    if current is not None:
                        continue
                kept.append(cond)
            setattr(self, attr, kept)
        return self


# ─── 되묻기·패치 ──────────────────────────────────────────────────────────────

class ClarificationQuestion(BaseModel):
    # 가리킬 필드가 **없는** 질문이 있다(2026-08-16 실측). intent=NON_STRATEGY_REQUEST는
    # 전략 필드가 아예 없어 9B가 정직하게 field=null을 내는데, 종전 `field: str`이 그걸
    # 튕겨 스키마 실패 → 수리 재요청으로 넘어갔고, 재요청이 없는 필드를 지어냈다:
    # "내 돈 3천만원 대신 투자해줘"가 field="backtest.initial_capital",
    # recommended_value=30000000 인 초기자본 질문으로 바뀌어 **대리투자 요청을 전략
    # 설정으로 받아 적었다**. 1차 출력이 더 옳았다 — 스키마가 그걸 거부한 것이 원인이다.
    # (같은 구조의 선례: output_repair.salvage_clarification_questions docstring)
    # 다만 **키 누락은 여전히 거부한다**(기본값 없는 Optional = 필수·nullable).
    # 2026-07-30 사고가 그 반대편이다: 출력 형태에서 field 예시가 사라지자 9B가 키를
    # 통째로 빠뜨렸고, 검증·복구가 모두 실패해 파싱 가능한 입력까지 빈 전략으로 끝났다.
    # 그 사고의 회귀 가드(test_output_shape_declares_clarification_question_field_key)는
    # 스키마가 누락을 거부한다는 전제 위에 서 있다 — 관대화하면 프롬프트에서 예시가
    # 지워져도 아무 테스트가 깨지지 않는다. 그래서 '없음'은 명시적 null로만 받는다.
    field: Optional[str] = Field(
        description="누락 필드 경로 (예: 'strategy.entry_conditions[0].value'). "
                    "가리킬 필드가 없는 질문은 null(키 자체는 반드시 포함).",
    )
    question: str
    recommended_value: Optional[Union[float, str]] = None
    recommendation_reason: Optional[str] = None

    @field_validator("recommended_value", mode="before")
    @classmethod
    def _coerce_recommended(cls, v):
        # 4B 드리프트 실측(2026-07-16): 유니버스 질문에 ["KOSPI","KOSDAQ"] 리스트 추천 —
        # 표시용 문자열로 정규화(형식 정규화)
        if isinstance(v, list):
            return ", ".join(str(item) for item in v)
        if isinstance(v, dict):
            return json.dumps(v, ensure_ascii=False)
        return _coerce_number(v)


# Planner/Interpreter가 제안할 수 있는 연산의 전부(2026-07-30 하이브리드 상태 모델).
# **상태를 바꾸는 연산은 여기 없다.** MARK_NOT_APPLICABLE·MARK_INVALID·MARK_CONFLICT·
# REVALIDATE를 추가하지 않는 것은 누락이 아니라 계약이다:
#   · NOT_APPLICABLE·INVALID·CONFLICTED는 저장하지 않는 파생 상태이고, 판정은 매 턴
#     결정론 evaluator(validation/pipeline.py → field_state.py → strategy_slots.py)가
#     현재 전략 전체를 보고 다시 내린다. 패치로 기록하면 같은 판정이 두 곳에서 갈라지고,
#     되돌림 패치를 LLM이 빠뜨리는 순간 멀쩡한 조건에 '적용 불가'가 영구히 남는다.
#   · REVALIDATE는 파이프라인이 무조건 수행하는 일이라 지시할 대상이 없다 — 필드를
#     만들면 LLM이 그것을 **빠뜨릴 수 있게** 되어 없을 때보다 나빠진다.
# 도메인 의미가 더 분명한 Patch DSL이 필요해지면 별도 마이그레이션으로 분리한다
# (지금 개명하면 수정 RAG 코퍼스·프롬프트 예시·9B 수정 레인을 전부 재검증해야 한다).
ALLOWED_PATCH_OPS: frozenset[str] = frozenset({"add", "replace", "remove"})


class PatchOp(BaseModel):
    """기존 StrategyDraft에 적용할 수정 연산(JSON Patch 부분집합).

    wire format은 JSON Patch를 유지한다 — 코퍼스와 프롬프트 예시가 이 어휘를 가르친다.
    허용 연산은 ALLOWED_PATCH_OPS가 정본이며, 상태 표시 연산은 포함하지 않는다.
    """

    op: Literal["replace", "add", "remove"]
    path: str = Field(description="JSON Pointer 경로 (예: '/portfolio/rebalance_frequency')")
    value: Any = None
    source_text: Optional[str] = Field(
        default=None,
        description="이 패치를 요청한 사용자 원문 조각(그대로 인용). 환각 게이트의 출처 대조에 쓰인다",
    )

    @model_validator(mode="after")
    def _normalize_hold_value(self):
        # 보유 기간 패치도 옮겨 적기 표기("60d")로 올 수 있다 — 거래일 정수로 맞춘다.
        if self.path in ("/portfolio/hold_period_days", "/portfolio/min_hold_period_days"):
            self.value = _normalize_hold_span(self.value)
        return self


# ─── 최상위 계약 ──────────────────────────────────────────────────────────────

class StrategyIntent(BaseModel):
    """LLM Strategy Interpreter의 출력 계약(schema_version 1.0)."""

    schema_version: str = "1.0"
    intent: IntentType
    status: IntentStatus = "NEEDS_CLARIFICATION"
    strategy: Optional[StrategySpec] = None
    patches: List[PatchOp] = Field(
        default_factory=list, description="MODIFY_STRATEGY일 때 기존 draft에 적용할 패치"
    )
    missing_fields: List[str] = Field(default_factory=list)
    unsupported_features: List[str] = Field(default_factory=list)
    assumptions: List[str] = Field(default_factory=list)
    clarification_questions: List[ClarificationQuestion] = Field(default_factory=list)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)

    _unresolved_operands: dict = PrivateAttr(default_factory=dict)

    @model_validator(mode="wrap")
    @classmethod
    def _retain_unresolved_conditions(cls, data, handler):
        intent = handler(data)
        if not isinstance(data, dict) or intent.intent != "CREATE_STRATEGY":
            return intent
        strategy = data.get("strategy")
        if not isinstance(strategy, dict):
            return intent
        for field, role in (("entry_conditions", "매수"), ("exit_conditions", "매도")):
            conditions = strategy.get(field, data.get(field))
            if not isinstance(conditions, list):
                continue
            for index, item in enumerate(conditions):
                if not isinstance(item, dict) or item.get("factor"):
                    continue
                quote = item.get("source_text")
                if not isinstance(quote, str) or not quote.strip():
                    continue
                quote = quote.strip()
                if any(quote in label for label in intent.unsupported_features):
                    continue
                path = f"strategy.{field}[{index}].factor"
                question = next((q for q in intent.clarification_questions
                                 if q.field == path or quote in q.question), None)
                # The source index belongs to the original output. It must not
                # point at a different, surviving item after normalization.
                unresolved = f"unresolved.{field}[{index}].factor"
                intent._unresolved_operands[unresolved] = {
                    "field": field, "source_text": quote, "operator": item.get("operator"),
                    "value": item.get("value"), "unit": item.get("unit"),
                }
                intent.missing_fields.append(unresolved)
                intent.clarification_questions.append(ClarificationQuestion(
                    field=unresolved, question=question.question if question else
                    f"‘{quote}’ {role} 조건에 사용할 지표는 무엇인가요?",
                ))
        return intent

    @field_validator("confidence", mode="before")
    @classmethod
    def _coerce_confidence(cls, v):
        v = _coerce_number(v)
        if isinstance(v, (int, float)):
            # 4B가 0~100 스케일로 내는 드리프트 정규화
            return v / 100.0 if v > 1.0 else max(0.0, float(v))
        return 0.0 if v is None else v

    @model_validator(mode="before")
    @classmethod
    def _repair_common_drift(cls, data):
        if not isinstance(data, dict):
            return data
        # intent가 소문자/미지 값이면 대문자 정규화 후 그대로 검증에 맡긴다
        intent = data.get("intent")
        if isinstance(intent, str):
            data = {**data, "intent": intent.strip().upper()}
        status = data.get("status")
        if isinstance(status, str):
            data = {**data, "status": status.strip().upper()}
        # strategy 괄호가 일찍 닫혀 전략 칸이 최상위로 밀린 드리프트(2026-10-30 실측
        # nemotron-3.5-super-vl: entry_conditions 뒤에서 닫혀 portfolio.hold_period_days가
        # 버려짐) → strategy 안에 없는 칸만 되돌린다.
        strategy = data.get("strategy")
        if isinstance(strategy, dict):
            stray = {k: v for k, v in data.items()
                     if k in StrategySpec.model_fields and k not in cls.model_fields and k not in strategy}
            if stray:
                data = {k: v for k, v in data.items() if k not in stray}
                data["strategy"] = {**strategy, **stray}
        # clarification_questions가 문자열 배열이면 구조화 형태로 승격
        cq = data.get("clarification_questions")
        if isinstance(cq, list):
            promoted = []
            for item in cq:
                if isinstance(item, str):
                    promoted.append({"field": "", "question": item})
                else:
                    promoted.append(item)
            data = {**data, "clarification_questions": promoted}
        # assumptions/missing_fields/unsupported_features에 dict 등 비문자열을 내는
        # 드리프트(실측: {"text": "...", "field": "..."}) → 문자열로 정규화
        for key in ("assumptions", "missing_fields", "unsupported_features"):
            items = data.get(key)
            if isinstance(items, list) and any(not isinstance(i, str) for i in items):
                coerced = []
                for item in items:
                    if isinstance(item, str):
                        coerced.append(item)
                    elif isinstance(item, dict):
                        coerced.append(
                            str(item.get("text") or item.get("field")
                                or json.dumps(item, ensure_ascii=False))
                        )
                    else:
                        coerced.append(str(item))
                data = {**data, key: coerced}
        return data


class ValidationReport(BaseModel):
    """검증 계층의 통합 결과. 오류/경고/누락/지원불가를 구분한다."""

    is_valid: bool = False
    # Internal notice evidence must not extend serialized validation/API contracts.
    _universe_findings: List[Dict[str, Any]] = PrivateAttr(default_factory=list)
    status: IntentStatus = "NEEDS_CLARIFICATION"
    errors: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    missing_fields: List[str] = Field(default_factory=list)
    unsupported_features: List[str] = Field(default_factory=list)
    # 기능은 있으나 **데이터 적재가 끝나지 않은** 지표(indicator_registry.DATA_PENDING_METRICS).
    # 미지원과 문구가 달라야 한다 — 이쪽은 곧 쓸 수 있게 되는 '준비 중'이고, 미지원은
    # 계획이 없는 개념이다(지키지 못할 약속 금지, 2026-09-20 사용자 결정).
    preparing_features: List[str] = Field(default_factory=list)
    suggested_fixes: List[str] = Field(default_factory=list)
    clarification_questions: List[ClarificationQuestion] = Field(default_factory=list)
    # 모순이 발견된 진행 골격 슬롯 필드(engine.strategy_slots 어휘: 'entry'/'exit').
    # 오류 문장만으로는 어느 필드가 모순인지 알 수 없어 상태 축(§ 5 CONFLICTED)을
    # 붙일 수 없다 — 판정한 자리에서 함께 기록한다.
    conflicted_slots: List[str] = Field(default_factory=list)
