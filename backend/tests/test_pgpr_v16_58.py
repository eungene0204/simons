"""재무 지표 PGPR(주가매출총이익비율, 엔진 v16.58).

배경(2026-12-06): 소형주 가치·성장 멀티팩터 요청의 가치 팩터 'PGPR 낮을수록'을 엔진이 표현하지
못했다. 매출총이익 = 매출액 × 연간 매출총이익률이므로 PGPR = PSR ÷ (매출총이익률/100)으로
새 수집 없이 계산한다(POR과 같은 런타임 계산 자리).

고정하는 것: ① 정의(매출총이익≤0·PSR 비양수=값 없음) ② 엔진 해결 경로(조건·랭킹 전용 지표 모두
parquet 컬럼 없이 계산) ③ 해석 레인 관통(레지스트리·랭킹 방향·복합 순위·엔진 스키마).
"""

from __future__ import annotations

import pandas as pd
import polars as pl

from engine.data_resolver import DataResolver
from engine.fundamental_fetcher import recompute_pgpr
from engine.nl_parser import FundamentalFilter
from strategy_conversation.compiler.strategy_compiler import compile_partial
from strategy_conversation.interpreter.models import StrategyIntent
from strategy_conversation.registry.concept_ontology import natural_ranking_direction
from strategy_conversation.registry.indicator_registry import REGISTRY
from strategy_conversation.validation.pipeline import run_validation


# ── ① 정의 ─────────────────────────────────────────────────────────────────────

def test_pgpr_is_psr_over_gross_margin_and_blank_without_positive_gross_profit():
    df = recompute_pgpr(pd.DataFrame({
        "psr": [2.0, 2.0, 2.0, 0.0, None],
        "gross_margin": [40.0, 0.0, -5.0, 40.0, 40.0],
    }))

    assert df["pgpr"].iloc[0] == 5.0            # 시총/매출 2배 ÷ 매출총이익률 40% = 5배
    assert df["pgpr"].isna().iloc[1:].all()     # 매출총이익 0·음수, PSR 0·결측은 값 없음


def test_pgpr_is_noop_without_inputs():
    df = pd.DataFrame({"psr": [1.0]})

    assert "pgpr" not in recompute_pgpr(df).columns


# ── ② 엔진 해결 경로 ───────────────────────────────────────────────────────────

def test_resolver_computes_pgpr_without_a_parquet_column():
    df_pl = pl.DataFrame({
        "date": pd.bdate_range("2024-01-01", periods=2),
        "close": [100.0, 110.0],
        "psr": [1.0, 1.1],
        "gross_margin": [25.0, 25.0],
    })
    entry = {"conditions": [{"type": "fundamental", "id": "pgpr", "params": {}}]}

    out, _logs = DataResolver().resolve("000000", df_pl, entry, None)

    assert out["pgpr"].to_list() == [4.0, 4.4]


# ── ③ 해석 레인 관통 ───────────────────────────────────────────────────────────

def test_pgpr_is_a_lower_is_better_valuation_factor():
    spec = REGISTRY.get("fundamental.pgpr")

    assert spec is not None and spec.engine_binding is not None
    assert natural_ranking_direction("fundamental.pgpr") == "bottom"


def test_pgpr_reaches_composite_ranking():
    intent, report = run_validation(StrategyIntent(intent="CREATE_STRATEGY", strategy={
        "universe": {"markets": ["KOSPI", "KOSDAQ"]},
        "ranking": [{"metric": "fundamental.pgpr", "direction": "bottom"},
                    {"metric": "fundamental.por", "direction": "bottom"}],
        "portfolio": {"selection_count": 20, "rebalance_frequency": "quarterly"},
    }))
    parsed = compile_partial(intent, report, "PGPR·POR 낮은 순")[0]

    assert report.errors == []
    assert parsed.ranking_metric == "composite"
    assert {c.metric for c in parsed.ranking_components} == {"pgpr", "por"}


def test_engine_schema_accepts_pgpr_filter():
    f = FundamentalFilter(metric="pgpr", operator="<=", value=5)

    assert f.metric == "pgpr"
