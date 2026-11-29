"""전략 예시 QA 하니스(scripts/qa_template_detect.py)의 판정 계약 회귀 테스트.

[2026-07-29 판정 수정] 값이 빠진 팩터를 되묻는 것은 전략 에이전트의 정상 동작이다
(사용자가 말하지 않은 값을 질문 없이 기본값으로 확정하지 않는다는 계약). 하니스가
그 되묻기를 '치명(예시가 전략이 되지 못함)'으로 세는 바람에, 정상 동작하는 예시 6개가
게이트를 붉게 만들고 있었다. 하니스가 잡아야 하는 것은 **조용한** 소실 —
질문도 없이 조건이 사라지거나 빈 전략이 나가는 경우다.

이 계약이 다시 조여지면(되묻기=실패) 정상 예시가 실패로 잡히므로 테스트로 고정한다.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_HARNESS = Path(__file__).resolve().parents[2] / "scripts" / "qa_template_detect.py"


@pytest.fixture(scope="module")
def qatd():
    spec = importlib.util.spec_from_file_location("qa_template_detect", _HARNESS)
    module = importlib.util.module_from_spec(spec)
    # dataclass 처리에 sys.modules 등록이 필요하다(cls.__module__ 조회).
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop(spec.name, None)


def _template(qatd, prompt: str, expect: dict | None = None):
    return qatd.Template(category="가치투자", level="beginner", title="t",
                         prompt=prompt, expect=expect or {"coverage": []})


def test_live_cli_summarizes_result_without_replay_name_collision(qatd, tmp_path, monkeypatch):
    example = _template(qatd, "조건을 입력합니다")
    result = {"parsed": {"universe": ["KOSPI"], "max_positions": 10},
              "clarification_question": "매수 조건을 입력해 주세요."}
    report = tmp_path / "live-report.md"
    monkeypatch.setattr(qatd, "load_templates", lambda *_: [example])
    monkeypatch.setattr(qatd, "parse_strategy", lambda _: result)
    monkeypatch.setattr(qatd, "RAW_CACHE", tmp_path / "responses.json")
    monkeypatch.setattr(sys, "argv", ["qa_template_detect.py", "--out", str(report)])

    assert qatd.main() == 0
    assert "**요약**:" in report.read_text(encoding="utf-8")


def test_kr_expectation_rejects_changed_example_prompt(qatd, tmp_path, monkeypatch):
    source, anchor = qatd._SOURCES["kr"]
    text = source.read_text(encoding="utf-8")
    prompt_start = text.index('prompt: "', text.index(anchor)) + len('prompt: "')
    changed = tmp_path / "StrategyExampleTabs.tsx"
    changed.write_text(text[:prompt_start] + "다른 " + text[prompt_start:], encoding="utf-8")
    monkeypatch.setitem(qatd._SOURCES, "kr", (changed, anchor))

    with pytest.raises(ValueError, match="원문 변경"):
        qatd.load_templates("kr")


EMPTY_ENTRY = {"universe": ["KOSPI"], "max_positions": 10, "fundamental_filters": []}


def test_asking_for_missing_values_is_not_fatal(qatd):
    """값 없이 언급된 조건을 되묻는 중이면 진입 규칙 공백은 치명이 아니다."""
    prompt = "KOSPI에서 부채비율과 ROE 조건을 충족하는 종목을 대상으로 설정해 주세요."
    flags = qatd.analyze(
        _template(qatd, prompt, {"coverage": ["ROE", "부채비율"]}),
        {
            "parsed": EMPTY_ENTRY,
            "clarification_question": "부채비율과 ROE 조건을 충족하는 종목을 매수할까요?",
        },
    )
    assert flags.fatal == []
    # 되묻는 팩터는 '미탐지(소실)'로도 세지 않는다.
    assert flags.missing == []


def test_silent_empty_entry_is_still_fatal(qatd):
    """되묻지도 않고 진입 규칙이 비면 빈 전략이 그대로 나간다 — 치명 유지."""
    prompt = "KOSPI에서 부채비율과 ROE 조건을 충족하는 종목을 대상으로 설정해 주세요."
    flags = qatd.analyze(_template(qatd, prompt, {"coverage": ["ROE", "부채비율"]}),
                         {"parsed": EMPTY_ENTRY})
    assert any("진입 규칙 없음" in x for x in flags.fatal)
    # 질문 없이 사라진 조건은 미탐지로 드러나야 한다.
    assert set(flags.missing) >= {"ROE", "부채비율"}


def test_interpretation_failure_stays_fatal_even_with_question(qatd):
    """해석 실패는 되묻기가 있어도 치명이다 — 빈 전략(기본값)이 나간 경우."""
    flags = qatd.analyze(
        _template(qatd, "KOSPI에서 ROE 15% 이상인 종목"),
        {
            "parsed": EMPTY_ENTRY,
            "clarification_priority": "interpretation_failed",
            "clarification_question": "다시 말씀해 주시겠어요?",
        },
    )
    assert any("해석 실패" in x for x in flags.fatal)


def test_value_given_but_dropped_without_question_is_missing(qatd):
    """값을 명시했는데 파싱에도 없고 묻지도 않으면 조용한 소실 — 미탐지."""
    flags = qatd.analyze(
        _template(qatd, "KOSPI에서 PER 10 이하인 종목을 매수",
                  {"coverage": ["PER"], "fundamental": {"per": [10]}}),
        {"parsed": {**EMPTY_ENTRY, "entry_signals": [{"indicator": "rsi"}]}},
    )
    assert "PER" in flags.missing


def test_pending_condition_is_not_missing(qatd):
    """[2026-08-14] 값-대기 큐(pending_conditions)에 오른 조건은 순차 되묻기 대상이다.

    이번 턴 질문 텍스트에 아직 안 나왔다는 이유로 미탐지(소실)로 세면, 정상 동작(값-대기
    조건 채널)이 게이트를 붉게 만든다 — 실측: 예시 4건이 이 오탐으로 잡혔다.
    """
    prompt = "KOSPI 종목 중 PER이 낮고 부채비율이 낮은 기업만 남긴 뒤 8종목 정도 투자해 주세요."
    flags = qatd.analyze(
        _template(qatd, prompt, {"coverage": ["PER", "부채비율"], "positions": 8}),
        {
            "parsed": EMPTY_ENTRY,
            "clarification_question": "진입 조건의 PER 기준값을 얼마로 할까요?",
            "pending_conditions": [
                {"role": "entry", "label": "부채비율", "source_text": "부채비율이 낮은"},
            ],
        },
    )
    assert flags.fatal == []
    assert flags.missing == []


def test_parse_call_failure_counts_fatal(qatd, monkeypatch, tmp_path, capsys):
    """[2026-08-14] 파싱 호출 자체가 죽으면 치명으로 집계돼 종료 코드 1이어야 한다.

    실측: localhost:8000을 다른 프로세스가 선점해 81건 전부 HTTP 501이었는데
    '치명 0 · exit 0'으로 조용히 통과했다 — 검증이 성립하지 않은 실행은 실패다.
    """
    tpl = _template(qatd, "KOSPI에서 PER 10 이하 종목 매수")
    monkeypatch.setattr(qatd, "load_templates", lambda source="kr", lang="kr": [tpl])

    def _boom(prompt):
        raise RuntimeError("HTTP Error 501: Unsupported method ('POST')")

    monkeypatch.setattr(qatd, "parse_strategy", _boom)
    monkeypatch.setattr(qatd, "RAW_CACHE", tmp_path / "cache.json")
    monkeypatch.setattr(sys, "argv", ["qa_template_detect.py", "--refresh"])
    assert qatd.main() == 1
    assert "파싱 호출 실패" in capsys.readouterr().out


def test_missing_cache_cannot_pass(qatd, monkeypatch, tmp_path, capsys):
    tpl = _template(qatd, "synthetic template")
    monkeypatch.setattr(qatd, "load_templates", lambda *a: [tpl])
    monkeypatch.setattr(qatd, "RAW_CACHE", tmp_path / "absent.json")
    monkeypatch.setattr(sys, "argv", ["qa_template_detect.py", "--use-cache"])
    assert qatd.main() == 1
    assert "HARNESS_INVALID" in capsys.readouterr().out


def test_notice_covered_condition_is_not_missing(qatd):
    """[2026-08-14] 안내(notices)로 알린 조건은 조용한 소실이 아니다 — 미탐지 제외.

    실측: '최근 거래대금이 30일 평균보다 높은'을 거래량 급증 조건으로 근사 반영하면서
    안내를 냈는데도 하니스가 '거래대금 미탐지'로 세어 게이트를 붉게 만들었다. 백엔드
    본경로가 제외 조건의 '설명됨' 판정에 notices를 쓰는 것과 같은 계약이다.
    """
    prompt = "KOSDAQ에서 최근 거래대금이 30일 평균보다 높은 경우만 진입해 주세요."
    flags = qatd.analyze(
        _template(qatd, prompt, {"coverage": ["거래대금"]}),
        {
            "parsed": {**EMPTY_ENTRY, "entry_signals": [{"indicator": "volume_spike"}]},
            "notices": ["'최근 거래대금이 30일 평균보다 높은 경우' 조건은 거래대금의 평균"
                        " 대비 비교를 지원하지 않아 거래량 급증 조건으로 반영했어요."],
        },
    )
    assert flags.missing == []
    assert flags.fatal == []


# ── 금액 임계값 대조(2026-08-18) ────────────────────────────────────────────────

_AMOUNT_PROMPT = ("KOSPI에서 시가총액 1조 원 이상 대형주 중 PBR 1배 이하, ROE 10% 이상인 "
                  "종목만 10종목으로 추려 주세요.")
_AMOUNT_EXPECT = {"coverage": ["시가총액", "PBR", "ROE"],
                  "fundamental": {"market_cap": [10000], "pbr": [1], "roe_or_gpa": [10]},
                  "positions": 10}


def _amount_parsed(qatd, market_cap: float):
    return {"universe": ["KOSPI"], "max_positions": 10, "fundamental_filters": [
        {"metric": "market_cap", "operator": ">=", "value": market_cap},
        {"metric": "pbr", "operator": "<=", "value": 1.0},
        {"metric": "roe_or_gpa", "operator": ">=", "value": 10.0},
    ]}


def test_amount_threshold_magnitude_error_is_fatal(qatd):
    """사고(2026-08-18): "시가총액 1조 원 이상"이 100000(=10조, 10배)으로 파싱됐는데
    커버리지 검사가 `_has_fund`로 **지표 존재만** 봐서 08-14 전수 검증을 치명 0으로
    통과했다. 억원 단위 임계값은 자릿수 하나가 전략을 10배 바꾸므로 값까지 대조한다."""
    flags = qatd.analyze(_template(qatd, _AMOUNT_PROMPT, _AMOUNT_EXPECT),
                         {"parsed": _amount_parsed(qatd, 100000.0)})
    assert any("시가총액 임계값 오차" in x for x in flags.fatal)


def test_amount_threshold_match_is_clean(qatd):
    """정상 값(1조=10000억)은 아무 판정도 남기지 않는다."""
    flags = qatd.analyze(_template(qatd, _AMOUNT_PROMPT, _AMOUNT_EXPECT),
                         {"parsed": _amount_parsed(qatd, 10000.0)})
    assert flags.fatal == [] and flags.missing == []


def test_amount_threshold_absent_metric_is_left_to_missing_lane(qatd):
    """지표 자체가 없으면 값 대조는 침묵한다 — 부재 판정은 미탐지 레인(되묻기 예외 포함)
    소관이며, 두 레인이 같은 결손을 이중으로 세면 되묻기 예외가 무력해진다."""
    parsed = {"universe": ["KOSPI"], "max_positions": 10, "fundamental_filters": [
        {"metric": "pbr", "operator": "<=", "value": 1.0}]}
    flags = qatd.analyze(_template(qatd, _AMOUNT_PROMPT, _AMOUNT_EXPECT),
                         {"parsed": parsed,
                          "clarification_question": "시가총액 기준을 얼마로 할까요?"})
    assert not any("임계값 오차" in x for x in flags.fatal)


def test_amount_threshold_partial_extraction_does_not_false_alarm(qatd):
    """정규식은 지표명 뒤 금액 하나만 잡는다("3000억 이상 3조 이하"→3000). 파싱에만 있는
    값(상한 30000)을 문제 삼으면 정상 예시가 붉어지므로, 대조는 기대값 포함 여부로만 한다."""
    prompt = "코스피에서 시가총액 3000억 원 이상 3조 원 이하 중형주만 8종목 담고 싶어요."
    parsed = {"universe": ["KOSPI"], "max_positions": 8, "fundamental_filters": [
        {"metric": "market_cap", "operator": ">=", "value": 3000.0},
        {"metric": "market_cap", "operator": "<=", "value": 30000.0}]}
    flags = qatd.analyze(_template(qatd, prompt, {"coverage": ["시가총액"],
                                                 "fundamental": {"market_cap": [3000, 30000]},
                                                 "positions": 8}), {"parsed": parsed})
    assert flags.fatal == []


def test_human_authored_amount_expectations_include_both_bounds(qatd):
    """명시적인 금액 기대값은 원문 추출기 없이 억원 단위로 기록한다."""
    assert _AMOUNT_EXPECT["fundamental"]["market_cap"] == [10000]
    assert qatd.KR_EXPECTATIONS["중형주 퀄리티-밸류-모멘텀 결합"]["fundamental"]["market_cap"] == [3000, 30000]


# ── 값 대조 확장: 스칼라 설정·신호 수치(2026-08-18) ────────────────────────────

def test_risk_percent_value_error_is_fatal(qatd):
    """손절·익절은 '설정됐는지'가 아니라 '얼마인지'까지 본다."""
    prompt = "KOSPI에서 PBR 1배 이하 종목을 매수하고 손절은 -10%, 익절은 +20%로 해주세요."
    parsed = {"universe": ["KOSPI"], "max_positions": 10,
              "fundamental_filters": [{"metric": "pbr", "operator": "<=", "value": 1.0}],
              "stop_loss_pct": 1.0, "take_profit_pct": 20.0}
    flags = qatd.analyze(_template(qatd, prompt, {"coverage": ["PBR"],
                                                 "fundamental": {"pbr": [1]},
                                                 "scalar": {"stop_loss_pct": 10, "take_profit_pct": 20}}),
                         {"parsed": parsed})
    assert any("손절 값 오차" in x for x in flags.fatal)
    assert not any("익절" in x for x in flags.fatal)


def test_rebalancing_value_error_is_fatal(qatd):
    """'매월 한 번'이 quarterly로 파싱되면 주기가 3배 달라진다 — 존재만 보면 통과한다."""
    prompt = "KOSPI에서 PBR 1배 이하 종목을 10종목 담고 매월 한 번 리밸런싱해 주세요."
    parsed = {"universe": ["KOSPI"], "max_positions": 10,
              "fundamental_filters": [{"metric": "pbr", "operator": "<=", "value": 1.0}],
              "rebalancing_period": "quarterly"}
    flags = qatd.analyze(_template(qatd, prompt, {"coverage": ["PBR"],
                                                 "fundamental": {"pbr": [1]},
                                                 "scalar": {"rebalancing_period": "monthly"},
                                                 "positions": 10}), {"parsed": parsed})
    assert any("리밸런싱 값 오차" in x for x in flags.fatal)


def test_moving_average_period_loss_is_fatal(qatd):
    """실측(2026-08-18): "20일 EMA가 60일 EMA 위에"가 `ema(long=60, above)` 하나로 파싱돼
    20일 EMA가 사라졌다 — 가격이 60일선 위인지를 보는 다른 전략이 된다. 지표 귀속은 묻지
    않고 말한 기간이 신호 어딘가에 남았는지만 본다."""
    prompt = "KOSPI에서 20일 EMA가 60일 EMA 위에 있는 종목을 매수해 주세요."
    parsed = {"universe": ["KOSPI"], "max_positions": 10,
              "entry_signals": [{"indicator": "ema", "long_period": 60, "mode": "above"}]}
    flags = qatd.analyze(_template(qatd, prompt, {"coverage": ["EMA"],
                                                 "signal_numbers": {"이동평균 기간": [20, 60]}}),
                         {"parsed": parsed})
    assert any("이동평균 기간 소실" in x and "20" in x for x in flags.fatal)


def test_moving_average_periods_present_anywhere_is_clean(qatd):
    """두 기간이 신호 어딘가에 남아 있으면 통과한다(칸 귀속을 따지면 오탐이 된다)."""
    prompt = "KOSPI에서 5일 이동평균선이 20일 이동평균선을 위로 뚫으면 매수해 주세요."
    parsed = {"universe": ["KOSPI"], "max_positions": 10, "entry_signals": [
        {"indicator": "ma_crossover", "short_period": 5, "long_period": 20}]}
    flags = qatd.analyze(_template(qatd, prompt, {"coverage": ["이동평균"],
                                                 "signal_numbers": {"이동평균 기간": [5, 20]}}),
                         {"parsed": parsed})
    assert flags.fatal == []


def test_trading_value_average_window_is_not_compared(qatd):
    """'20일 평균 거래대금 30억 이상'의 20일은 지표 정의(일평균거래대금)에 내장된 창이라
    파싱 결과에 담길 칸이 없다 — 대조 대상에 넣으면 정상 예시가 붉어진다(실측 3건)."""
    prompt = "KOSPI에서 최근 20일 평균 거래대금이 30억 원 이상인 종목만 매수해 주세요."
    parsed = {"universe": ["KOSPI"], "max_positions": 10, "entry_signals": [
        {"indicator": "trading_value", "operator": ">=", "value": 30.0}]}
    flags = qatd.analyze(_template(qatd, prompt, {"coverage": ["거래대금"],
                                                 "fundamental": {"trading_value": [30]}}),
                         {"parsed": parsed})
    assert flags.fatal == []


def test_duplicated_identical_exit_condition_is_fatal(qatd):
    """실측(2026-08-18, 예시 51): 'EMA 데드크로스 청산'이 exit_signals에 완전히 같은 신호로
    2개 실렸는데 08-17 전수 검증이 치명 0으로 통과했다 — 판정이 소실·값 오차만 보고 잉여를
    안 봤다(리포트엔 '청산=ema,ema'로 찍혀 있었다). 같은 역할 안 동일 조건 반복은 치명이다."""
    prompt = ("KOSPI 종목 중 ADX가 25 이상으로 추세 강도가 확인된 상태에서 5일 EMA가 20일 EMA를 "
              "위로 돌파할 때 매수하고 싶습니다. EMA 데드크로스가 나오면 청산하고, 10종목, "
              "손절 -8%로 부탁드립니다.")
    ema_sell = {"indicator": "ema", "signal_type": "sell", "short_period": 5, "long_period": 20,
                "period": None, "operator": None, "value": None, "mode": None}
    parsed = {"universe": ["KOSPI"], "max_positions": 10, "stop_loss_pct": 8.0,
              "entry_signals": [
                  {"indicator": "adx", "signal_type": "buy", "period": 14, "operator": ">=", "value": 25.0},
                  {"indicator": "ema", "signal_type": "buy", "short_period": 5, "long_period": 20}],
              "exit_signals": [ema_sell, dict(ema_sell)]}
    flags = qatd.analyze(_template(qatd, prompt), {"parsed": parsed})
    assert any("청산 신호 중복" in x and "ema" in x for x in flags.fatal)


def test_distinct_same_indicator_conditions_are_not_duplicates(qatd):
    """기간이 다른 같은 지표(EMA 5/20·20/60 데드크로스)는 서로 다른 신호 — 중복이 아니다.
    null 필드는 없는 것으로 보고 비교하므로 직렬화 차이(누락 vs null)로 오탐하지 않는다."""
    prompt = "KOSPI에서 5일 EMA가 20일 EMA를 하향 돌파하거나 20일 EMA가 60일 EMA를 하향 돌파하면 청산해 주세요."
    parsed = {"universe": ["KOSPI"], "max_positions": 10,
              "entry_signals": [{"indicator": "rsi", "operator": "<=", "value": 30.0}],
              "exit_signals": [
                  {"indicator": "ema", "signal_type": "sell", "short_period": 5, "long_period": 20, "value": None},
                  {"indicator": "ema", "signal_type": "sell", "short_period": 20, "long_period": 60}]}
    flags = qatd.analyze(_template(qatd, prompt), {"parsed": parsed})
    assert not any("중복" in x for x in flags.fatal)


def test_stated_scalar_lost_entirely_is_fatal(qatd):
    """[회귀] 사용자가 말한 스칼라 설정이 통째로 사라지면 치명이다.

    사고(2026-08-18): 예시 32의 '보유 기간 상한 40거래일'이 파싱에서 사라졌는데도 전수
    검증이 `치명 0`이었다. 구멍은 둘이었다 — ① 기대값 추출기가 '보유 기간 상한 N거래일'
    표기를 읽지 못해 기대값 목록에 오르지도 못했고, ② 대조 루프가 파싱값이 None이면
    건너뛰어 **값 오차는 잡고 소실은 침묵**했다. 기대값 목록에는 사용자가 말한 값만
    오르므로(값 없는 항목은 애초에 제외) 비어 있으면 소실로 세운다.
    """
    prompt = ("KOSPI 종목 중 20일 신고가 경신 종목만 편입하고 월간 리밸런싱으로 최대 12종목"
              " 포트폴리오를 유지하겠습니다. 손절 -7%, 보유 기간 상한 40거래일을 추가해 주세요.")
    # The fixed example expectation records the stated upper holding period.
    expect = {"coverage": ["신고가돌파"],
              "scalar": {"hold_period_days": 40, "rebalancing_period": "monthly",
                         "stop_loss_pct": 7}, "positions": 12,
              "signal_numbers": {"신고가 룩백": [20]}}
    assert expect["scalar"]["hold_period_days"] == 40

    parsed = {
        "universe": ["KOSPI"],
        "max_positions": 12,
        "rebalancing_period": "monthly",
        "stop_loss_pct": 7.0,
        "entry_signals": [{"indicator": "breakout", "lookback_period": 20}],
        "fundamental_filters": [],
        "hold_period_days": None,
    }
    flags = qatd.analyze(_template(qatd, prompt, expect), {"parsed": parsed})
    assert any("보유기간 소실" in x for x in flags.fatal), flags.fatal

    # 값이 살아 있으면 조용하다(정상 예시를 붉히지 않는다).
    parsed_ok = {**parsed, "hold_period_days": 40}
    assert qatd.analyze(_template(qatd, prompt, expect), {"parsed": parsed_ok}).fatal == []


# ── --lang en (US 영어 레인, 2026-08-25) ──────────────────────────────────
# /us는 예시의 en.ts 번역을 파서에 그대로 전송한다(t(example.prompt)). 하니스의
# 영어 모드 계약: 파서 입력=영어 번역, 판정 기대값=한국어 원문, asked(되묻기·안내)는
# 영어로 오므로 커버리지 패턴이 한·영 겸용이고 asked 대조는 대소문자 무시.


def test_us_en_templates_all_translated(qatd):
    """US 예시 82개 전부에 en.ts 번역이 있고, 파서 입력이 영어로 실린다."""
    templates = qatd.load_templates("us", "en")
    assert templates, "US 예시가 비어 있다"
    for t in templates:
        assert t.input and t.input != t.prompt, f"번역 미적재: {t.title}"
        # 번역이 실제 영어인지(한글이 남아 있으면 en.ts 값이 잘못 실린 것).
        assert not any("가" <= ch <= "힣" for ch in t.input), t.title


def test_en_asked_exclusion_matches_english(qatd):
    """[계약] 영어 되묻기가 그 팩터를 묻고 있으면 미탐지·소실로 세지 않는다.

    한국어 원문이 손절·PBR을 말했고 파싱에 아직 없지만, 에이전트가 영어로
    "stop-loss"·"P/B"를 묻는 중이면 조용한 소실이 아니다(되묻기=실패 아님 계약의
    영어 판). LANG=kr였다면 영어 asked를 읽지 못해 오탐이 났을 자리다.
    """
    prompt = "S&P500에서 PBR이 낮은 종목을 사고 손절도 걸어 주세요."
    res = {
        "parsed": {"universe": ["SP500"], "max_positions": 10,
                   "entry_signals": [{"indicator": "rsi", "operator": "<=", "value": 30.0}],
                   "fundamental_filters": []},
        "clarification_question": "What P/B threshold and Stop-Loss percentage would you like?",
    }
    old = qatd.LANG
    qatd.LANG = "en"
    try:
        flags = qatd.analyze(_template(qatd, prompt, {"coverage": ["PBR"]}), res)
    finally:
        qatd.LANG = old
    assert "PBR" not in flags.missing, flags.missing
    assert "손절" not in flags.missing, flags.missing


def test_kr_lang_keeps_case_sensitive_asked(qatd):
    """[가드] 한국어 모드 판정은 종전과 동일 — 영어 asked 대소문자 완화는 en 전용이다."""
    prompt = "KOSPI에서 PBR이 낮은 종목을 담아 주세요."
    res = {
        "parsed": {"universe": ["KOSPI"], "max_positions": 10,
                   "entry_signals": [{"indicator": "rsi", "operator": "<=", "value": 30.0}],
                   "fundamental_filters": []},
        "clarification_question": "pbr 기준값을 알려 주세요.",  # 소문자 — kr 모드는 민감 대조
    }
    assert qatd.LANG == "kr"
    flags = qatd.analyze(_template(qatd, prompt, {"coverage": ["PBR"]}), res)
    assert "PBR" in flags.missing


def test_signal_number_pending_in_ask_is_not_fatal(qatd):
    """되묻기·값-대기에 오른 신호 수치는 소실이 아니다(2026-09-03).

    "ADX 20 하향 이탈" 청산이 값 대기(pending_conditions source_text)로 제외되고 기준값을
    묻는 중이면 20은 조용히 사라진 게 아니다 — 컴파일러 침묵 왜곡 수리 뒤 정상 되묻기를
    ③ 신호 수치 검사가 계속 치명으로 세던 오탐."""
    prompt = ("KOSPI200 종목 중 ADX가 23 이상이면 매수하고, 청산은 ADX 20 하향 이탈로 해주세요.")
    parsed = {
        "universe": ["KOSPI200"],
        "entry_signals": [{"indicator": "adx", "signal_type": "buy", "operator": ">=",
                           "value": 23.0, "period": 14}],
        "exit_signals": [],
        "fundamental_filters": [],
    }
    asked = {
        "parsed": parsed,
        "clarification_question": "청산 조건의 ADX 기준값을 얼마로 할까요?",
        "pending_conditions": [{"role": "exit", "label": "ADX", "source_text": "ADX 20 하향 이탈"}],
    }
    expect = {"coverage": ["ADX"], "signal_numbers": {"ADX 기준값": [20, 23]}}
    assert not any("ADX 기준값 소실" in x for x in qatd.analyze(_template(qatd, prompt, expect), asked).fatal)
    # 질문도 값 대기도 없이 20이 사라지면 종전대로 치명이다.
    silent = {"parsed": parsed}
    assert any("ADX 기준값 소실" in x for x in qatd.analyze(_template(qatd, prompt, expect), silent).fatal)


# ── 미지원 안내는 치명(2026-09-14) ───────────────────────────────────────────

def test_unsupported_notice_is_fatal(qatd):
    """[2026-09-14] "'X' 조건은 지원하지 않아 전략에 반영하지 못했어요" 안내는 사용자
    화면에서 '전략을 이해하지 못했다'로 읽힌다 — 우리가 내보내는 예시가 이 안내를 내면
    결함이다. 실측: "KOSPI 중형주" 예시가 섹터 '중형주' 미지원 안내를 냈는데 하니스는
    '안내됨'으로만 처리해 게이트가 초록이었다.
    """
    prompt = "KOSPI 중형주 유니버스에서 PBR 1.2배 이하인 기업을 10종목 담아 주세요."
    flags = qatd.analyze(
        _template(qatd, prompt),
        {
            "parsed": {**EMPTY_ENTRY, "fundamental_filters": [
                {"metric": "pbr", "operator": "<=", "value": 1.2}]},
            "notices": ["'섹터 '중형주'' 조건은 지원하지 않아 전략에 반영하지 못했어요."],
        },
    )
    assert any(x.startswith("미지원 안내(") and "중형주" in x for x in flags.fatal)


def test_unsupported_notice_english_is_fatal(qatd):
    """--lang en 경로의 영어 판 안내도 같은 판정이다."""
    prompt = "Mid-cap stocks in KOSPI with PBR at or below 1.2, hold 10 names."
    flags = qatd.analyze(
        _template(qatd, prompt),
        {
            "parsed": {**EMPTY_ENTRY, "fundamental_filters": [
                {"metric": "pbr", "operator": "<=", "value": 1.2}]},
            "notices": ["The condition 'sector 'mid-cap'' is not supported, so it was not "
                        "reflected in the strategy."],
        },
    )
    assert any(x.startswith("미지원 안내(") for x in flags.fatal)


def test_approximation_notice_is_not_unsupported_fatal(qatd):
    """근사 반영 안내는 조건이 전략에 남는다 — 미지원 치명으로 세지 않는다."""
    prompt = "KOSDAQ에서 최근 거래대금이 30일 평균보다 높은 경우만 진입해 주세요."
    flags = qatd.analyze(
        _template(qatd, prompt),
        {
            "parsed": {**EMPTY_ENTRY, "entry_signals": [{"indicator": "volume_spike"}]},
            "notices": ["'최근 거래대금이 30일 평균보다 높은 경우'은(는) 정확히 표현할 수 없어 "
                        "거래량 급증(으)로 가깝게 반영했어요. 전략 요약을 확인해 주세요."],
        },
    )
    assert not any(x.startswith("미지원 안내(") for x in flags.fatal)


def test_trading_value_ratio_counts_as_trading_value_coverage(qatd):
    """거래대금 배수(엔진 v16.13)도 거래대금 조건의 반영이다 — 새 지표를 모르면 정본 착지가
    '미탐지[거래대금]'으로 세진다(2026-09-18 게이트 실측)."""
    prompt = "KOSDAQ에서 최근 거래대금이 30일 평균보다 높은 경우만 진입해 주세요."
    flags = qatd.analyze(
        _template(qatd, prompt, {"coverage": ["거래대금"]}),
        {"parsed": {**EMPTY_ENTRY, "entry_signals": [
            {"indicator": "trading_value_ratio", "period": 30, "operator": ">", "value": 1}]}},
    )
    assert "거래대금" not in flags.missing


def test_volume_ratio_counts_as_volume_coverage(qatd):
    """거래량 배수(엔진 v16.10)도 거래량 조건의 반영이다 — 술어가 volume_spike만 알아 9B 전수
    게이트에서 정본 착지(volume_ratio 20일 >1)가 '미탐지[거래량]'으로 세졌다(2026-09-18)."""
    prompt = "KOSDAQ에서 종가가 20일 이동평균선 위에 있고 거래량이 최근 평균보다 늘어난 종목을 매수"
    flags = qatd.analyze(
        _template(qatd, prompt, {"coverage": ["이동평균", "거래량"]}),
        {"parsed": {**EMPTY_ENTRY, "entry_signals": [
            {"indicator": "ma_crossover"},
            {"indicator": "volume_ratio", "period": 20, "operator": ">", "value": 1}]}},
    )
    assert "거래량" not in flags.missing


def test_uncompilable_drop_notice_is_fatal(qatd):
    """조건이 통째로 빠졌다는 안내("'X' 조건은 전략에 반영하지 못했어요")도 예시 결함이다
    (2026-09-14 실측: ADX 조건이 'fundamental.adx' 표기로 빠졌는데 게이트는 초록)."""
    prompt = "KOSPI200 종목 중 ADX가 23 이상일 때 10일 고가 돌파 시점에 매수해 주세요."
    flags = qatd.analyze(
        _template(qatd, prompt),
        {
            "parsed": {**EMPTY_ENTRY, "entry_signals": [{"indicator": "breakout"}]},
            "notices": ["'ADX가 23 이상' 조건은 전략에 반영하지 못했어요."],
        },
    )
    assert any(x.startswith("미지원 안내(") and "ADX" in x for x in flags.fatal)


def test_value_pending_notice_is_not_fatal(qatd):
    """값 확인 전까지 반영되지 않았다는 안내는 되묻기 진행 중 — 치명 아님."""
    prompt = "KOSPI에서 PER이 낮은 종목을 8종목 담아 주세요."
    flags = qatd.analyze(
        _template(qatd, prompt),
        {
            "parsed": EMPTY_ENTRY,
            "clarification_question": "진입 조건의 PER 기준값을 얼마로 할까요?",
            "notices": ["'PER' 조건은 값 확인 전까지 전략에 반영되지 않았어요."],
        },
    )
    assert not any(x.startswith("미지원 안내(") for x in flags.fatal)


# ── 볼린저 방향 대조(2026-10-10) ──────────────────────────────────────────────
# 커버리지 검사는 볼린저 '존재'만 봐서 '상단 돌파 매수·하단 닿으면 청산'이 정반대로 컴파일돼도
# 통과했다. 정답표(BOLLINGER_EXPECTED)가 있는 예시는 밴드·방향까지 대조한다.

_BB_TITLE = "볼린저 상단 돌파 거래량 확인"


def _bb(signal_type, band=None, cross=None, touch=None):
    return {"indicator": "bollinger_bands", "signal_type": signal_type,
            "band": band, "cross": cross, "touch_lookback": touch}


def test_inverted_bollinger_signals_are_fatal(qatd):
    legacy = {"entry_signals": [_bb("buy")], "exit_signals": [_bb("sell")]}
    flags = qatd.bollinger_mismatches(_BB_TITLE, legacy, "")
    assert flags and any("기대 신호 없음" in x for x in flags)


def test_expected_bollinger_signals_pass(qatd):
    good = {"entry_signals": [_bb("buy", "upper", "above")],
            "exit_signals": [_bb("sell", "lower", "below")]}
    assert qatd.bollinger_mismatches(_BB_TITLE, good, "") == []


def test_touch_lookback_waiting_is_not_fatal(qatd):
    """하단 터치 인정 기간을 되묻는 중이면 중심선 회복 신호는 값 대기라 parsed에 없다."""
    waiting = {"entry_signals": [], "exit_signals": [_bb("sell", "upper", "above")]}
    asked = "볼린저 밴드 하단 터치 후 중심선 회복의 하단 터치 인정 기간(거래일)을(를) 몇으로 할까요?"
    assert qatd.bollinger_mismatches("볼린저 하단 반등 스윙", waiting, asked) == []
    assert qatd.bollinger_mismatches("볼린저 하단 반등 스윙", waiting, "")  # 묻지도 않았으면 소실


def test_bollinger_table_titles_exist_in_examples(qatd):
    """정답표 키가 실제 예시 제목과 어긋나면 대조가 조용히 꺼진다."""
    root = Path(__file__).resolve().parents[2] / "components" / "strategy"
    source = (root / "strategyExamples.ts").read_text() + (root / "usExamples.ts").read_text()
    for title in qatd.BOLLINGER_EXPECTED:
        assert f'title: "{title}"' in source


@pytest.mark.parametrize(("changes", "status"), [
    ({}, "omitted"),
    ({"clarification_suggestions": ["PER 10 이하"]}, "omitted"),
    ({"clarification_question": "PER 기준은 얼마인가요?"}, "clarification"),
    ({"pending_ask": {"queue": [{"question": "PER 기준은 얼마인가요?"}]}}, "clarification"),
    ({"notices": ["PER 조건은 지원하지 않아 전략에 반영하지 못했어요"]}, "unsupported"),
    ({"parsed": {"fundamental_filters": [{"metric": "per", "operator": ">", "value": 10}]}}, "mismatch"),
    ({"parsed": {"fundamental_filters": [{"metric": "per", "operator": "<=", "value": 10}]}}, "applied"),
])
def test_annotated_condition_outcomes(qatd, changes, status):
    template = next(t for t in qatd.load_templates() if t.title == "PER·RSI 반등 조건")
    outcome = qatd.condition_outcomes(template, {"parsed": {}, **changes})[0]
    assert outcome == {"quote": "PER 10 이하", "status": status}


def test_composite_ranking_components_count_as_detected(qatd):
    """2026-11-28 예시 25: PER·PBR이 복합 랭킹 성분(ranking_components)으로 반영됐는데 미탐지로 셌다."""
    parsed = {"ranking_metric": "composite", "fundamental_filters": [], "ranking_components": [
        {"metric": "per", "direction": "bottom"}, {"metric": "pbr", "direction": "bottom"},
        {"metric": "relative_return", "direction": "top", "lookback_days": 60}]}
    checks = {name: check for name, _pattern, check in qatd.COVERAGE_CHECKS}
    assert checks["PER"](parsed) and checks["PBR"](parsed)
    assert not checks["ROE"](parsed)
