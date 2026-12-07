"""매출총이익 분기성장률(QoQ·YoY, 엔진 v16.61).

배경(2026-12-06): 소형주 가치·성장 멀티팩터 요청의 '매출총이익 성장률'을 엔진이 표현하지 못했다.
분기 손익 수집(DART fnlttSinglAcntAll)의 같은 응답에 손익계산서 소계 매출총이익이 있어 항목 하나를
더하고 기존 수집분을 다시 받는다(사용자 결정: DART 재수집).

고정하는 것: ① 수집(매출총이익 계정만, 4분기=연간−3분기 누적, 계정 없는 회사는 값 없음)
② 재수집 대상 판별(캐시의 income_items 기록) ③ 엔진 해결 ④ 해석 레인 관통.
"""

from __future__ import annotations

import pandas as pd
import polars as pl
import pytest

from engine import quarterly_earnings as qe
from engine.data_resolver import DataResolver
from engine.nl_parser import FundamentalFilter
from strategy_conversation.compiler.strategy_compiler import compile_partial
from strategy_conversation.interpreter.models import StrategyIntent
from strategy_conversation.registry.concept_ontology import natural_ranking_direction
from strategy_conversation.registry.indicator_registry import REGISTRY
from strategy_conversation.validation.pipeline import run_validation


# ── ① 수집 ─────────────────────────────────────────────────────────────────────

def _rows(eps, eps_cum, gp, gp_cum, rcept="20240515000000", gp_id="ifrs-full_GrossProfit"):
    rows = [{"sj_div": "IS", "account_id": "ifrs-full_BasicEarningsLossPerShare", "account_detail": "-",
             "thstrm_amount": str(eps), "thstrm_add_amount": str(eps_cum), "rcept_no": rcept}]
    if gp is not None:
        rows.append({"sj_div": "IS", "account_id": gp_id, "account_detail": "-",
                     "thstrm_amount": str(gp), "thstrm_add_amount": str(gp_cum), "rcept_no": rcept})
    return rows


def test_gross_profit_is_collected_and_q4_is_annual_minus_q3_cumulative(monkeypatch):
    responses = {"11013": _rows(100, 100, 300, 300), "11012": _rows(110, 210, 330, 630),
                 "11014": _rows(120, 330, 360, 990, gp_id="ifrs_GrossProfit"),       # 구 택소노미
                 "11011": _rows(500, 500, 1500, 1500, "20250320000000")}
    monkeypatch.setattr(qe, "_fetch_report_rows", lambda c, y, code, fs: responses.get(code))

    got = qe._collect_year("X", 2024, "CFS")

    assert [got[q]["income"]["gross_profit"] for q in (1, 2, 3)] == [300.0, 330.0, 360.0]
    assert got[4]["income"]["gross_profit"] == pytest.approx(510.0)


def test_company_without_gross_profit_line_gets_no_value(monkeypatch):
    responses = {code: _rows(100, 100, None, None) for code in ("11013", "11012", "11014", "11011")}
    monkeypatch.setattr(qe, "_fetch_report_rows", lambda c, y, code, fs: responses.get(code))

    got = qe._collect_year("X", 2024, "CFS")

    assert all("gross_profit" not in q["income"] for q in got.values())


def test_yoy_growth_matches_same_quarter_a_year_earlier_and_skips_nonpositive_base():
    recs = [{"period_end": "2023-06-30", "announce_date": "2023-08-14", "gross_profit": 200.0},
            {"period_end": "2023-09-30", "announce_date": "2023-11-14", "gross_profit": -10.0},
            {"period_end": "2024-06-30", "announce_date": "2024-08-14", "gross_profit": 300.0},
            {"period_end": "2024-09-30", "announce_date": "2024-11-14", "gross_profit": 50.0}]

    events = qe.quarterly_growth_events(recs, "gross_profit", "yoy")

    assert events == [(pd.Timestamp("2024-08-14"), pytest.approx(50.0))]   # 전년 동기 적자 기준은 뺀다


# ── ② 재수집 대상 판별 ─────────────────────────────────────────────────────────

def test_saved_cache_records_collected_items(tmp_path, monkeypatch):
    monkeypatch.setattr(qe, "_CACHE_DIR", tmp_path)

    qe.save_quarterly_earnings("000001", [{"period_end": "2024-03-31", "eps": 1.0}])
    payload = qe.load_quarterly_payload("000001")

    assert qe.collected_with_item(payload, "gross_profit")
    assert not qe.collected_with_item({"quarters": []}, "gross_profit")   # 기록 없는 옛 수집분 = 재수집 대상
    assert not qe.collected_with_item(None, "gross_profit")


# ── ③ 엔진 해결 ────────────────────────────────────────────────────────────────

def test_resolver_computes_gross_profit_growth_from_cache(monkeypatch):
    recs = [{"period_end": "2023-06-30", "announce_date": "2023-08-14", "gross_profit": 200.0},
            {"period_end": "2024-06-30", "announce_date": "2024-08-14", "gross_profit": 300.0}]
    monkeypatch.setattr("engine.quarterly_earnings.load_quarterly_earnings", lambda s: recs)
    df = pl.DataFrame({"date": pd.bdate_range("2024-08-12", periods=5), "close": [100.0] * 5})

    out, _ = DataResolver().resolve("TEST", df, {"conditions": [
        {"type": "fundamental", "id": "gross_profit_growth_yoy", "params": {"operator": ">=", "value": 10}}]}, None)

    values = out["gross_profit_growth_yoy"].to_numpy()
    assert pd.isna(values[0]) and values[-1] == pytest.approx(50.0)   # 발표일(8/14)부터


# ── ④ 해석 레인 관통 ───────────────────────────────────────────────────────────

def test_gross_profit_growth_is_a_higher_is_better_growth_factor():
    for mode in ("qoq", "yoy"):
        spec = REGISTRY.get(f"fundamental.gross_profit_growth_{mode}")
        assert spec is not None and spec.engine_binding == ("fundamental_filter", f"gross_profit_growth_{mode}")
        assert natural_ranking_direction(spec.id) == "top"


def test_gross_profit_growth_reaches_engine_filter():
    intent, report = run_validation(StrategyIntent(intent="CREATE_STRATEGY", strategy={
        "universe": {"markets": ["KOSPI", "KOSDAQ"]},
        "entry_conditions": [{"factor": "fundamental.gross_profit_growth_yoy", "operator": ">=", "value": 20,
                              "source_text": "분기 매출총이익 전년 동기 대비 20% 이상"}],
        "portfolio": {"selection_count": 20, "rebalance_frequency": "quarterly"},
    }))
    parsed = compile_partial(intent, report, "분기 매출총이익 전년 동기 대비 20% 이상")[0]

    assert report.errors == []
    assert any(f.metric == "gross_profit_growth_yoy" and f.value == 20 for f in parsed.fundamental_filters)
    assert FundamentalFilter(metric="gross_profit_growth_qoq", operator=">=", value=5).metric == "gross_profit_growth_qoq"
