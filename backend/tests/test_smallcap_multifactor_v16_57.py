"""소형주 멀티팩터 사전 필터 3종 + POR(엔진 v16.57).

배경(2026-12-04): '기본 필터를 통과한 종목 중 시가총액 하위 20%만', '최근 분기 적자기업 제외',
'중국기업 제외', 'POR(주가영업이익비율) 낮을수록'으로 구성된 소형주 멀티팩터 요청을 엔진이
표현하지 못했다. 사용자 결정: POR 분모=연간 영업이익, 영업적자=값 없음, 중국기업=사업 국가 명단.

고정하는 것: ① 판정(하위 분위만 남기기의 모집단·분기 손익 as-of·해외기업 명단·POR 정의)
② 해석 레인 관통(검증·컴파일·디컴파일·정본 DSL·엔진 요청) ③ 엉뚱한 값은 조용히 확정하지 않는다.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

from engine import universe_pit
from engine import universe_prefilters as pf
from engine.fundamental_fetcher import recompute_por
from engine.quarterly_earnings import quarterly_latest_level_series, quarterly_loss_panels
from engine.strategy_converter import to_backtest_request, to_canonical_strategy_dsl
from strategy_conversation.compiler.strategy_compiler import compile_partial
from strategy_conversation.compiler.strategy_decompiler import decompile_strategy
from strategy_conversation.interpreter.models import StrategyIntent
from strategy_conversation.registry.indicator_registry import REGISTRY
from strategy_conversation.validation.pipeline import run_validation

_IDX = pd.bdate_range("2024-01-01", periods=3)


def _panel(values_by_sym):
    return pd.DataFrame(values_by_sym, index=_IDX, dtype=float)


def _compile(*, universe=None):
    intent, report = run_validation(StrategyIntent(intent="CREATE_STRATEGY", strategy={
        "universe": {"markets": ["KOSPI", "KOSDAQ"], **(universe or {})},
        "entry_conditions": [{"factor": "fundamental.per", "operator": "<=", "value": 10,
                              "source_text": "PER 10 이하"}],
        "portfolio": {"selection_count": 20, "rebalance_frequency": "quarterly"},
    }))
    return compile_partial(intent, report, "PER 10 이하")[0], report


# ── ① 판정 ─────────────────────────────────────────────────────────────────────

def test_keep_bottom_ranks_only_inside_the_filtered_pool():
    """하위 X%는 다른 사전 필터를 통과한 종목 안에서 매긴다 — 걸러진 종목이 백분위를 차지하지 않는다."""
    mcap = _panel({"A": [10] * 3, "B": [20] * 3, "C": [30] * 3, "D": [40] * 3})
    loss_ok = _panel({"A": [0] * 3, "B": [1] * 3, "C": [1] * 3, "D": [1] * 3}).astype(bool)

    mask = pf.keep_bottom_percentile_mask(mcap, 34, [loss_ok])

    assert not mask["A"].any()   # 가장 작지만 적자 필터에서 빠진 종목
    assert mask["B"].all()       # 남은 3종목 중 하위 1/3
    assert not mask["C"].any() and not mask["D"].any()


def test_keep_bottom_drops_unknown_market_cap():
    mask = pf.keep_bottom_percentile_mask(
        _panel({"A": [10] * 3, "B": [20] * 3, "C": [np.nan] * 3}), 50)

    assert mask["A"].all()           # 값이 있는 2종목 중 하위 절반
    assert not mask["B"].any()
    assert not mask["C"].any()       # 시총 미상 → 제외(fail-closed)


def test_quarterly_level_uses_latest_period_not_latest_filing():
    """늦게 정정 공시된 옛 분기가 더 최근 분기 값을 덮지 않는다."""
    records = [
        {"period_end": "2024-03-31", "announce_date": "2024-05-10", "net_income": -5.0},
        {"period_end": "2024-06-30", "announce_date": "2024-08-10", "net_income": 7.0},
        {"period_end": "2024-03-31", "announce_date": "2024-09-01", "net_income": -6.0},
    ]
    dates = pd.to_datetime(["2024-05-01", "2024-05-15", "2024-08-20", "2024-09-02"])

    ser = quarterly_latest_level_series(records, "net_income", dates)

    assert np.isnan(ser.iloc[0])          # 첫 발표 전
    assert ser.iloc[1] == -5.0            # 1분기 적자 발표 후
    assert ser.iloc[2] == 7.0             # 2분기 흑자 발표 후
    assert ser.iloc[3] == 7.0             # 1분기 정정 공시가 2분기 값을 덮지 않는다


def test_quarterly_loss_panels_leave_uncollected_symbols_unknown(monkeypatch):
    from engine import quarterly_earnings as qe

    data = {"AAA": [{"period_end": "2024-03-31", "announce_date": "2024-05-10",
                     "net_income": -1.0, "operating_income": 2.0}]}
    monkeypatch.setattr(qe, "load_quarterly_earnings", lambda s: data.get(s))
    dates = pd.to_datetime(["2024-05-20"])

    frames = quarterly_loss_panels(["AAA", "BBB"], "both", dates)
    ok, known = pf.profitability_mask(frames)

    assert len(frames) == 2
    assert not ok["AAA"].iloc[0]     # 순이익 적자 → 제외
    assert ok["BBB"].iloc[0]         # 수집분 없음 → 남긴다(fail-open)
    assert not known["BBB"].iloc[0]


def test_foreign_listing_file_and_exclusion_modes():
    payload = json.loads(Path(universe_pit._FOREIGN_LISTINGS_PATH).read_text(encoding="utf-8"))
    listings = {row["symbol"]: row["business_country"] for row in payload["listings"]}
    chinese = {s for s, c in listings.items() if c == "CN"}
    symbols = ["005930", "900250", "950130", "900140"]

    kept_cn, n_cn = universe_pit.exclude_foreign_companies(symbols, "china")
    kept_all, n_all = universe_pit.exclude_foreign_companies(symbols, "all")

    assert len(chinese) == 10 and "900140" not in chinese   # 라오스 사업(코라오 계열)은 중국 아님
    assert kept_cn == ["005930", "950130", "900140"] and n_cn == 1
    assert kept_all == ["005930"] and n_all == 3


def test_por_is_market_cap_over_positive_annual_operating_income():
    df = recompute_por(pd.DataFrame({"market_cap": [1000.0, 1000.0, 0.0, 1000.0],
                                     "ebit": [100.0, -50.0, 100.0, 0.0]}))

    assert df["por"].iloc[0] == 10.0
    assert df["por"].isna().iloc[1:].all()   # 영업적자·시총 0·영업이익 0은 값 없음


def test_por_is_a_lower_is_better_valuation_factor():
    spec = REGISTRY.get("fundamental.por")

    assert spec is not None and spec.engine_binding is not None
    from strategy_conversation.registry.concept_ontology import natural_ranking_direction
    assert natural_ranking_direction("fundamental.por") == "bottom"


# ── ② 해석 레인 관통 ───────────────────────────────────────────────────────────

def test_filters_reach_engine_request_and_round_trip():
    parsed, report = _compile(universe={
        "only_smallest_market_cap_percent": 20,
        "exclude_quarterly_loss_making": "net",
        "exclude_loss_making": "net",
        "exclude_foreign_companies": "china",
    })

    assert report.errors == []
    assert parsed.universe_market_cap_keep_bottom_pct == 20
    assert parsed.universe_exclude_quarterly_loss_making == "net"
    assert parsed.universe_exclude_foreign_companies == "china"
    dsl = to_canonical_strategy_dsl(parsed)
    risk = to_backtest_request(parsed, resolve_symbols=False)["risk"]
    for key, value in (("universe_market_cap_keep_bottom_pct", 20),
                       ("universe_exclude_quarterly_loss_making", "net"),
                       ("universe_exclude_foreign_companies", "china")):
        assert dsl[key] == value
        assert risk[key] == value
    universe = decompile_strategy(parsed).universe
    assert universe.only_smallest_market_cap_percent == 20
    assert universe.exclude_quarterly_loss_making == "net"
    assert universe.exclude_foreign_companies == "china"


def test_absent_filters_leave_keys_out_of_canonical_dsl():
    """말하지 않으면 정본 DSL에 키가 남지 않는다(기존 전략 해시 불변)."""
    dsl = to_canonical_strategy_dsl(_compile()[0])

    for key in ("universe_market_cap_keep_bottom_pct", "universe_exclude_quarterly_loss_making",
                "universe_exclude_foreign_companies"):
        assert key not in dsl


def test_por_reaches_composite_ranking():
    intent, report = run_validation(StrategyIntent(intent="CREATE_STRATEGY", strategy={
        "universe": {"markets": ["KOSPI", "KOSDAQ"]},
        "ranking": [{"metric": "fundamental.por", "direction": "bottom"},
                    {"metric": "fundamental.per", "direction": "bottom"}],
        "portfolio": {"selection_count": 20, "rebalance_frequency": "quarterly"},
    }))
    parsed = compile_partial(intent, report, "POR·PER 낮은 순")[0]

    assert parsed.ranking_metric == "composite"
    assert {c.metric for c in parsed.ranking_components} == {"por", "per"}


# ── ③ 조용한 확정 금지 ─────────────────────────────────────────────────────────

def test_unknown_values_are_reported_not_guessed():
    parsed, report = _compile(universe={
        "only_smallest_market_cap_percent": 120,
        "exclude_quarterly_loss_making": "yes",
        "exclude_foreign_companies": "japan",
    })

    assert parsed.universe_market_cap_keep_bottom_pct is None
    assert parsed.universe_exclude_quarterly_loss_making is None
    assert parsed.universe_exclude_foreign_companies is None
    joined = " ".join(report.unsupported_features)
    assert "시가총액 하위" in joined and "분기 적자기업" in joined and "해외기업" in joined


def test_etf_universe_cannot_exclude_foreign_companies():
    parsed, report = _compile(universe={"markets": ["ETF"], "exclude_foreign_companies": "all"})

    assert parsed.universe_exclude_foreign_companies is None
    assert any("해외기업" in item for item in report.unsupported_features)


def test_keep_bottom_key_sits_beside_top_n_not_beside_exclude_bottom():
    """'시가총액 하위 20% 종목 중'이 하위 20% '제외' 칸으로 들어가던 오배정(2026-12-06 실측 3/3,
    정반대 전략)의 수리를 고정한다 — 칸 이름이 제외 칸과 닮지 않고, 형태에서 '상위 N종목 중' 칸 바로 뒤에 둔다."""
    from strategy_conversation.interpreter.prompts import _OUTPUT_SHAPE

    keys = list(_OUTPUT_SHAPE["strategy"]["universe"])
    key = "only_smallest_market_cap_percent"

    assert keys[keys.index("market_cap_top_n") + 1] == key
    assert "exclude" not in key and "bottom" not in key
