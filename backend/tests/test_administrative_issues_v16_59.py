"""관리종목 제외(엔진 v16.59).

배경(2026-12-06): 소형주 멀티팩터 요청의 '관리종목 제외'를 엔진이 표현하지 못했다. 과거 시점의
지정 여부가 필요해 KIND 지정·해제 공시로 종목별 지정 구간을 만든다(DART에는 2010년대 이후
지정·해제 공시가 넘어오지 않는다).

고정하는 것: ① 시점별 판정(구간 [시작, 해제) — 해제 없으면 상폐까지) ② 공시 분류·적용일·코드 재사용 규칙
③ 해석 레인 관통(검증·컴파일·디컴파일·정본 DSL·엔진 요청) ④ 한국 주식 밖 유니버스는 알리고 버린다.
"""

from __future__ import annotations

import pandas as pd

from engine import administrative_issues as admin
from scripts import build_administrative_issue_history as build
from engine.strategy_converter import to_backtest_request, to_canonical_strategy_dsl
from strategy_conversation.compiler.strategy_compiler import compile_partial
from strategy_conversation.compiler.strategy_decompiler import decompile_strategy
from strategy_conversation.interpreter.models import StrategyIntent
from strategy_conversation.validation.pipeline import run_validation

_IDX = pd.bdate_range("2024-01-01", periods=6)   # 1/1(월) ~ 1/8(월)


# ── ① 시점별 판정 ──────────────────────────────────────────────────────────────

def test_designated_only_inside_interval():
    intervals = {
        "A": [(pd.Timestamp("2024-01-02"), pd.Timestamp("2024-01-04"))],  # 1/2·1/3만 지정
        "B": [(pd.Timestamp("2024-01-05"), None)],                          # 해제 없음 = 끝까지
    }

    panel = admin.allowed_panel(["A", "B", "C"], _IDX, intervals)

    assert panel["A"].tolist() == [True, False, False, True, True, True]
    assert panel["B"].tolist() == [True, True, True, True, False, False]
    assert panel["C"].all()   # 지정 이력 없는 종목은 남긴다


# ── ② 공시 분류·적용일·구간 규칙 ───────────────────────────────────────────────

def _row(time, title, code="12345"):
    return {"time": time, "code": code, "rcept_no": time, "title": title}


def test_titles_classify_into_designate_release_hold_and_skip_preferred():
    assert build.classify_title("관리종목지정(시가총액 미달)") == build.DESIGNATE
    assert build.classify_title("관리종목 해제(상장폐지사유 해소)") == build.RELEASE
    assert build.classify_title("관리종목지정해제") == build.RELEASE
    assert build.classify_title("관리종목지정사유추가및일부해제") == build.HOLD
    assert build.classify_title("관리종목지정사유 및 상장폐지기준일 변경") == build.HOLD
    assert build.classify_title("관리종목지정해제(현대비앤지스틸1우선주)") is None
    assert build.classify_title("관리종목 해제(종류주식의 상장주식수 요건 미달 사유해소)") is None


def test_disclosure_after_market_close_applies_next_day():
    assert str(build.effective_date("2024-03-21 15:29")) == "2024-03-21"
    assert str(build.effective_date("2024-03-21 18:31")) == "2024-03-22"


def test_intervals_open_close_and_never_reach_back_before_evidence():
    rows = [
        _row("2008-03-20 17:45", "관리종목지정사유추가"),          # 지정 공시 없음 — 이 날부터만
        _row("2009-04-01 10:00", "관리종목해제"),
        _row("2012-05-02 18:00", "관리종목지정(주가 미달)"),       # 해제 없음 = 끝까지
    ]

    assert build.build_intervals(rows) == {
        "123450": [["2008-03-21", "2009-04-01"], ["2012-05-03", None]],
    }


def test_reused_code_drops_previous_companys_disclosures():
    rows = [
        _row("2002-10-31 18:29", "관리종목지정"),                  # 옛 회사, 해제 없이 상폐
        _row("2026-08-12 18:29", "관리종목지정(주가 미달)"),       # 같은 코드로 상장한 새 회사
    ]

    assert build.build_intervals(rows, {"123450": "2006-04-11"}) == {"123450": [["2026-08-13", None]]}


def test_shipped_history_has_intervals_in_order():
    intervals = admin.load_intervals()

    assert len(intervals) > 100
    for spans in intervals.values():
        for start, end in spans:
            assert end is None or start < end


# ── ③ 해석 레인 관통 ───────────────────────────────────────────────────────────

def _compile(universe):
    intent, report = run_validation(StrategyIntent(intent="CREATE_STRATEGY", strategy={
        "universe": universe,
        "entry_conditions": [{"factor": "fundamental.per", "operator": "<=", "value": 10,
                              "source_text": "PER 10 이하"}],
        "portfolio": {"selection_count": 20, "rebalance_frequency": "quarterly"},
    }))
    return compile_partial(intent, report, "PER 10 이하")[0], report


def test_exclusion_reaches_engine_request_and_round_trips():
    parsed, report = _compile({"markets": ["KOSPI", "KOSDAQ"], "exclude_administrative_issues": True})

    assert report.errors == []
    assert parsed.universe_exclude_administrative_issues is True
    assert to_canonical_strategy_dsl(parsed)["universe_exclude_administrative_issues"] is True
    risk = to_backtest_request(parsed, resolve_symbols=False)["risk"]
    assert risk["universe_exclude_administrative_issues"] is True
    assert decompile_strategy(parsed).universe.exclude_administrative_issues is True


def test_unspoken_or_false_leaves_no_key():
    for value in (None, False):
        parsed, _ = _compile({"markets": ["KOSPI"], "exclude_administrative_issues": value})

        assert parsed.universe_exclude_administrative_issues is None
        assert "universe_exclude_administrative_issues" not in to_canonical_strategy_dsl(parsed)


# ── ④ 한국 주식 밖은 알리고 버린다 ─────────────────────────────────────────────

def test_etf_universe_cannot_exclude_administrative_issues():
    parsed, report = _compile({"markets": ["ETF"], "exclude_administrative_issues": True})

    assert parsed.universe_exclude_administrative_issues is None
    assert any("관리종목" in item for item in report.unsupported_features)


def test_non_kr_universe_saying_false_gets_no_unsupported_notice():
    parsed, report = _compile({"markets": ["ETF"], "exclude_administrative_issues": False})

    assert parsed.universe_exclude_administrative_issues is None
    assert not any("관리종목" in item for item in report.unsupported_features)
