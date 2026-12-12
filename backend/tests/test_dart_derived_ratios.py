"""KIS 재무분석 API 종료(2026-11-11) 뒤 비율·주당 지표를 DART로 만들고, 가진 값은 잃지 않는다."""
import json

import pandas as pd
import pytest

import engine.fundamental_fetcher as ff


@pytest.fixture(autouse=True)
def _no_real_prices(tmp_path, monkeypatch):
    """로컬에 있는 실제 가격 파일이 결과를 우연히 맞추지 않게 한다(CI에는 없다)."""
    monkeypatch.setattr(ff, "_OHLCV_DIR", tmp_path / "no_prices")


def _row(section, account_id, name, current, prior=""):
    return {"sj_div": section, "account_id": account_id, "account_nm": name,
            "thstrm_amount": str(current), "frmtrm_amount": str(prior)}


def _statements(equity=600e8, owner=500e8, owner0=300e8):
    return [
        _row("BS", "ifrs-full_Assets", "자산총계", 1000e8, 600e8),
        _row("BS", "ifrs-full_CurrentAssets", "유동자산", 400e8),
        _row("BS", "ifrs-full_CurrentLiabilities", "유동부채", 200e8),
        _row("BS", "ifrs-full_Liabilities", "부채총계", 400e8),
        _row("BS", "ifrs-full_Equity", "자본총계", equity, 400e8),
        _row("BS", "ifrs-full_EquityAttributableToOwnersOfParent", "지배기업소유주지분", owner, owner0),
        _row("IS", "ifrs-full_Revenue", "매출액", 2000e8, 1600e8),
        _row("IS", "ifrs-full_GrossProfit", "매출총이익", 500e8),
        _row("IS", "dart_OperatingIncomeLoss", "영업이익", 200e8),
        _row("IS", "ifrs-full_ProfitLoss", "당기순이익", 80e8),
        _row("IS", "ifrs-full_ProfitLossAttributableToOwnersOfParent", "지배기업소유주", 60e8),
        _row("CF", "dart_DepreciationExpense", "감가상각비", 30e8),
        _row("CF", "x", "사채할인발행차금상각비", 99e8),
    ]


def test_ratio_definitions_match_kis():
    out = ff.derive_dart_ratios(_statements(), issued=1100.0e4, treasury=100.0e4, average_issued=1000.0e4)
    assert out == {
        "debt_ratio": 66.67, "roa": 10.0, "roe_or_gpa": 15.0, "current_ratio": 200.0,
        "net_margin": 4.0, "gross_margin": 25.0, "operating_margin": 10.0, "revenue_growth": 25.0,
        "ebit": 200.0, "ebitda": 230.0, "bps": 5000.0, "eps": 600.0, "sps": 20000.0,
    }


def test_impaired_equity_yields_no_debt_ratio_or_roe():
    """음수 부채비율·ROE가 '≤ N' 조건을 거짓 통과하지 않게 한다."""
    out = ff.derive_dart_ratios(_statements(equity=-50e8, owner=-50e8), issued=1e7)
    assert "debt_ratio" not in out and "roe_or_gpa" not in out
    assert out["bps"] == -500.0


def test_statement_in_wrong_unit_is_rejected():
    rows = [_row("BS", "ifrs-full_Assets", "자산총계", 180_000), _row("BS", "ifrs-full_Equity", "자본총계", 134_000)]
    assert ff.derive_dart_ratios(rows, issued=1e7) == {}


def test_received_kis_values_win_and_dart_fills_gaps():
    out = ff.merge_dart_records("005930", [{"year_end": "2025-12-31", "eps": 100.0, "bps": 1000.0, "sps": None}],
                                [{"year_end": "2025-12-31", "operating_cash_flow": 1.0,
                                  "_ratios": {"eps": 104.0, "bps": 1010.0, "sps": 9.0, "roa": 3.0}}])
    assert out == [{"year_end": "2025-12-31", "eps": 100.0, "bps": 1000.0, "operating_cash_flow": 1.0,
                    "sps": 9.0, "roa": 3.0}]


def test_share_consolidation_rescales_every_year_and_loses_nothing(monkeypatch):
    """한 해만 새 기준으로 바꾸면 EPS 증가율이 1000%로 찍힌다. 대체값이 없는 칸도 지우지 않는다."""
    monkeypatch.setattr(ff, "_price_adjustment_factor", lambda symbol, year_end: 10.0)
    out = ff._compute_derived_annual_metrics(ff.merge_dart_records("005930", 
        [{"year_end": "2023-12-31", "eps": 100.0, "bps": 900.0},
         {"year_end": "2024-12-31", "eps": 110.0, "bps": 1000.0, "sps": 5.0}],
        [{"year_end": "2024-12-31", "_ratios": {"bps": 10000.0}}]))
    by_year = {r["year_end"][:4]: r for r in out}
    assert (by_year["2023"]["eps"], by_year["2023"]["bps"]) == (1000.0, 9000.0)
    assert (by_year["2024"]["eps"], by_year["2024"]["bps"], by_year["2024"]["sps"]) == (1100.0, 10000.0, 50.0)
    assert by_year["2024"]["eps_growth"] == pytest.approx(10.0)


def test_mismatch_without_share_event_keeps_received_values(monkeypatch):
    """회귀(003060): DART 쪽 기준이 틀렸을 때 다시 받을 수 없는 KIS 값을 1/16로 줄였다."""
    monkeypatch.setattr(ff, "_price_adjustment_factor", lambda symbol, year_end: 1.0)
    out = ff.merge_dart_records("003060", [{"year_end": "2024-12-31", "eps": -800.0, "bps": 16000.0}],
                                [{"year_end": "2024-12-31", "_ratios": {"eps": -50.0, "bps": 1000.0}},
                                 {"year_end": "2025-12-31", "_ratios": {"eps": -60.0, "bps": 950.0}}])
    by_year = {r["year_end"][:4]: r for r in out}
    assert (by_year["2024"]["eps"], by_year["2024"]["bps"]) == (-800.0, 16000.0)
    assert "eps" not in by_year["2025"] and "bps" not in by_year["2025"]  # 기준을 모르는 값은 싣지 않는다


@pytest.mark.parametrize("closes, raws, caps, expected", [
    ([251.0, 3480.0], [251.0, 3480.0], [498.0, 460.3], 15.0),    # 조정 안 된 15:1 병합 — 점프 13.86이 아니라 주식 수
    ([5000.0, 5100.0], [1000.0, 5100.0], [100.0, 102.0], 5.0),   # 출처가 이미 조정
    ([3200.0, 3350.0], [1623.0, 3350.0], [3730.0, 7699.0], 1.0),  # 재개 기준가격 — 출처가 조정했지만 주식 수 불변
    ([1000.0, 2170.0], [1000.0, 2170.0], [100.0, 217.0], 1.0),   # 주식 수 불변 = 실제 급등
    ([1000.0, 1790.0], [1000.0, 1790.0], [100.0, 291.5], 1.0),   # 주식 수가 늘며 급등 = 병합 아님
])
def test_adjustment_factor_reads_share_count_change(tmp_path, monkeypatch, closes, raws, caps, expected):
    monkeypatch.setattr(ff, "_OHLCV_DIR", tmp_path)
    pd.DataFrame({"date": pd.to_datetime(["2025-12-30", "2026-05-08"]), "close": closes, "raw_close": raws,
                  "market_cap": caps}).to_parquet(tmp_path / "003060.parquet")
    assert ff._price_adjustment_factor("003060", "2025-12-31") == pytest.approx(expected, rel=0.01)


def test_one_day_basis_glitch_does_not_change_the_factor(tmp_path, monkeypatch):
    """하루 어긋났다 돌아온 날에서 돌아오는 쪽만 빼면 배율 1이 0.79가 된다(006980 등 20종목 실측)."""
    monkeypatch.setattr(ff, "_OHLCV_DIR", tmp_path)
    closes = [1000.0] * 60
    closes[40] = 790.0
    pd.DataFrame({"date": pd.bdate_range("2025-12-01", periods=60), "close": closes, "raw_close": [1000.0] * 60,
                  "market_cap": [100.0] * 60}).to_parquet(tmp_path / "006980.parquet")
    assert ff._price_adjustment_factor("006980", "2025-12-31") == pytest.approx(1.0)


def test_kis_zero_placeholder_is_replaced_by_dart():
    """부채비율 0이 승계되면 '부채비율 ≤ N' 필터를 거짓 통과한다(FR-BT-052k)."""
    out = ff.merge_dart_records("005930", 
        [{"year_end": "2025-12-31", "eps": 0.0, "bps": 0.0, "sps": 0.0, "debt_ratio": 0.0, "operating_cash_flow": 7.0}],
        [{"year_end": "2025-12-31", "_ratios": {"eps": 50.0, "debt_ratio": 62.0}}])
    assert out == [{"year_end": "2025-12-31", "operating_cash_flow": 7.0, "eps": 50.0, "debt_ratio": 62.0}]


def _fetch_env(tmp_path, monkeypatch, dart, naver):
    monkeypatch.setattr(ff, "_CACHE_DIR", tmp_path)
    monkeypatch.setattr(ff, "_fetch_cash_flow_from_dart", lambda symbol, **window: dart)
    monkeypatch.setattr(ff, "_fetch_fundamentals_from_naver", naver)


def test_naver_fills_only_when_dart_has_no_recent_eps(tmp_path, monkeypatch):
    year = f"{pd.Timestamp.now().year - 1}-12-31"
    _fetch_env(tmp_path, monkeypatch, [{"year_end": year, "debt_ratio": 40.0}],
               lambda symbol, retry: [{"year_end": year, "eps": 7.0, "debt_ratio": 41.0}])
    assert ff.fetch_fundamentals("005930", use_cache=False)[0] == {"year_end": year, "eps": 7.0, "debt_ratio": 40.0}

    def _unexpected(symbol, retry):
        raise AssertionError("최근 EPS가 있으면 Naver를 부르지 않는다")

    _fetch_env(tmp_path, monkeypatch, [{"year_end": year, "_ratios": {"eps": 9.0}}], _unexpected)
    monkeypatch.setattr(ff, "read_cached_records", lambda symbol: [])
    assert ff.fetch_fundamentals("005930", use_cache=False)[0]["eps"] == 9.0


def test_dart_fetch_attaches_ratios_with_average_shares(monkeypatch):
    monkeypatch.setenv("DART_API_KEY", "k")
    monkeypatch.setattr(ff, "_get_dart_corp_code", lambda symbol: "x")
    monkeypatch.setattr(ff, "_fetch_dart_annual_report_periods",
                        lambda corp: {2024: ("12", "2025-03-10"), 2025: ("12", "2026-03-10")})
    monkeypatch.setattr(ff, "_price_adjustment_factor", lambda symbol, year_end: 1.0)
    shares = {"2024": "9,000,000", "2025": "11,000,000"}

    def _json(path, params):
        if path == "stockTotqySttus.json":
            return {"status": "000", "list": [
                {"se": "합계", "istc_totqy": shares[params["bsns_year"]], "tesstk_co": "1,000,000"}]}
        cash = _row("CF", "ifrs-full_CashFlowsFromUsedInOperatingActivities", "영업활동현금흐름", 10e8)
        return {"status": "000", "list": [{**r, "rcept_no": "20260310000001"} for r in [cash, *_statements()]]}

    monkeypatch.setattr(ff, "_fetch_dart_json", _json)
    ratios = ff._fetch_cash_flow_from_dart("005930", 2025, 2025)[0]["_ratios"]
    assert (ratios["eps"], ratios["bps"], ratios["sps"]) == (600.0, 5000.0, 20000.0)

    monkeypatch.setattr(ff, "_fetch_dart_json",
                        lambda path, params: {} if path == "stockTotqySttus.json" else _json(path, params))
    with pytest.raises(ff.DartQuotaExhausted):  # 통신 실패를 '주식 수 없음'으로 저장하지 않는다
        ff._fetch_cash_flow_from_dart("005930", 2025, 2025)


def test_shares_are_converted_to_adjusted_price_basis(tmp_path, monkeypatch):
    monkeypatch.setattr(ff, "_OHLCV_DIR", tmp_path)
    pd.DataFrame({"date": pd.to_datetime(["2025-12-30", "2026-03-02"]),
                  "close": [5000.0, 5100.0], "raw_close": [1000.0, 5100.0],
                  "market_cap": [0.01, 0.0102]}).to_parquet(tmp_path / "095910.parquet")
    monkeypatch.setattr(ff, "_fetch_dart_json", lambda path, params: {"status": "000", "list": [
        {"se": "보통주", "istc_totqy": "900", "tesstk_co": "50"},
        {"se": "우선주", "istc_totqy": "100", "tesstk_co": "-"},
        {"se": "합계", "istc_totqy": "1,000", "tesstk_co": "50"}]})
    assert ff.dart_adjusted_shares("095910", "x", 2025, "2025-12-31") == (200.0, 10.0)


@pytest.mark.parametrize("reported", ["1,000", "500"])
def test_report_already_on_consolidated_basis_is_not_divided_twice(tmp_path, monkeypatch, reported):
    """000300: 1월 병합 → 3월 제출 사업보고서가 병합 뒤 주식 수를 적었다."""
    monkeypatch.setattr(ff, "_OHLCV_DIR", tmp_path)
    pd.DataFrame({"date": pd.to_datetime(["2025-12-30", "2026-01-14"]), "close": [1e5, 2.1e5],
                  "raw_close": [1e5, 2.1e5], "market_cap": [1.0, 1.05]}).to_parquet(tmp_path / "000300.parquet")
    monkeypatch.setattr(ff, "_fetch_dart_json", lambda path, params: {"status": "000", "list": [
        {"se": "합계", "istc_totqy": reported, "tesstk_co": "-"}]})
    assert ff.dart_adjusted_shares("000300", "x", 2025, "2025-12-31")[0] == pytest.approx(500.0)


def test_unlisted_new_shares_are_not_mistaken_for_consolidated_report(tmp_path, monkeypatch):
    """340930: 유상증자 신주가 결산 뒤 상장돼 보고서 주식 수가 상장주식 수보다 많다."""
    monkeypatch.setattr(ff, "_OHLCV_DIR", tmp_path)
    pd.DataFrame({"date": pd.to_datetime(["2025-12-30", "2026-01-12"]), "close": [769.0, 800.0],
                  "raw_close": [1000.0, 800.0], "market_cap": [342.0, 424.0]}).to_parquet(tmp_path / "340930.parquet")
    monkeypatch.setattr(ff, "_fetch_dart_json", lambda path, params: {"status": "000", "list": [
        {"se": "합계", "istc_totqy": "53,000,000", "tesstk_co": "-"}]})
    assert ff.dart_adjusted_shares("340930", "x", 2025, "2025-12-31")[0] == pytest.approx(53e6 / 0.769)


def test_refetch_after_expiry_keeps_values_kis_no_longer_serves(tmp_path, monkeypatch):
    """회귀(2026-12-12): 만료 재조회가 캐시를 새로 써 1,146종목의 EPS 이력이 사라졌다."""
    monkeypatch.setattr(ff, "_CACHE_DIR", tmp_path)
    (tmp_path / "005930.json").write_text(json.dumps({
        "symbol": "005930", "fetched_at": "2026-01-01T00:00:00", "fundamentals": [
            {"year_end": "2010-12-31", "eps": 700.0, "bps": 5000.0},
            {"year_end": "2024-12-31", "eps": 900.0, "bps": 9000.0, "operating_cash_flow": 1e10}]}))
    assert ff._read_cache("005930") is None  # 만료됨
    asked = []

    def _dart(symbol, **window):
        asked.append(window)
        return [{"year_end": "2025-12-31", "available_from": "2026-03-10", "operating_cash_flow": 2e10,
                 "_ratios": {"eps": 1000.0, "bps": 9900.0}}]

    monkeypatch.setattr(ff, "_fetch_cash_flow_from_dart", _dart)
    monkeypatch.setattr(ff, "_fetch_fundamentals_from_naver", lambda symbol, retry: None)
    by_year = {r["year_end"][:4]: r for r in ff.fetch_fundamentals("005930")}
    assert asked == [{"start_year": 2024}]  # 이미 받은 해는 다시 받지 않는다
    assert (by_year["2010"]["eps"], by_year["2024"]["eps"], by_year["2025"]["eps"]) == (700.0, 900.0, 1000.0)
    assert "_ratios" not in by_year["2025"]
    assert by_year["2025"]["eps_growth"] == pytest.approx(11.11, abs=0.01)


def test_repair_restores_backup_without_touching_current_values():
    from scripts.repair_kis_finance_shutdown import restore_records

    out = restore_records(
        [{"year_end": "2025-12-31", "operating_cash_flow": 2.0, "eps": None}],
        [{"year_end": "2025-12-31", "operating_cash_flow": 1.0, "eps": 500.0},
         {"year_end": "2010-12-31", "eps": 100.0}])
    assert {r["year_end"]: r for r in out} == {
        "2025-12-31": {"year_end": "2025-12-31", "operating_cash_flow": 2.0, "eps": 500.0},
        "2010-12-31": {"year_end": "2010-12-31", "eps": 100.0}}


def test_refetch_window_reaches_back_to_the_last_year_with_bps(tmp_path, monkeypatch):
    """KIS가 최근 해를 안 준 종목도 주가 기준을 비교할 해가 겹쳐야 증가율이 맞다."""
    monkeypatch.setattr(ff, "_price_adjustment_factor", lambda symbol, year_end: 5.0)
    monkeypatch.setattr(ff, "_CACHE_DIR", tmp_path)
    (tmp_path / "018470.json").write_text(json.dumps({
        "symbol": "018470", "fetched_at": "2026-01-01T00:00:00", "fundamentals": [
            {"year_end": "2024-12-31", "eps": 87.0, "bps": 1576.0, "operating_cash_flow": 1.0},
            {"year_end": "2025-12-31", "operating_cash_flow": 2.0}]}))
    asked = []
    monkeypatch.setattr(ff, "_fetch_fundamentals_from_naver", lambda symbol, retry: None)

    def _dart(symbol, **window):
        asked.append(window)
        return [{"year_end": "2024-12-31", "_ratios": {"bps": 7880.0}},
                {"year_end": "2025-12-31", "_ratios": {"eps": 315.0, "bps": 8275.0}}]

    monkeypatch.setattr(ff, "_fetch_cash_flow_from_dart", _dart)
    latest = max(ff.fetch_fundamentals("018470"), key=lambda r: r["year_end"])
    assert asked == [{"start_year": 2024}]
    assert latest["eps_growth"] == pytest.approx(-27.6, abs=0.1)  # 87→315가 아니라 435→315


def test_naver_supplement_follows_the_received_price_basis(tmp_path, monkeypatch):
    """병합 전 기준 EPS 100 옆에 병합 뒤 기준 1,100이 붙으면 EPS 증가율이 1000%가 된다."""
    last = pd.Timestamp.now().year - 1
    _fetch_env(tmp_path, monkeypatch, None, lambda symbol, retry: [
        {"year_end": f"{last - 1}-12-31", "eps": 1000.0, "bps": 10000.0},
        {"year_end": f"{last}-12-31", "eps": 1100.0, "bps": 11000.0}])
    monkeypatch.setattr(ff, "_price_adjustment_factor", lambda symbol, year_end: 10.0)
    monkeypatch.setattr(ff, "read_cached_records", lambda symbol: [
        {"year_end": f"{last - 2}-12-31", "eps": 90.0, "bps": 900.0},
        {"year_end": f"{last - 1}-12-31", "eps": 100.0, "bps": 1000.0}])
    out = ff.fetch_fundamentals("005930", use_cache=False)
    assert [r["eps"] for r in out] == [900.0, 1000.0, 1100.0]
    assert out[-1]["eps_growth"] == pytest.approx(10.0)


def test_statement_network_failure_is_not_cached_as_complete(monkeypatch):
    monkeypatch.setenv("DART_API_KEY", "k")
    monkeypatch.setattr(ff, "_get_dart_corp_code", lambda symbol: "x")
    monkeypatch.setattr(ff, "_fetch_dart_annual_report_periods", lambda corp: {})
    monkeypatch.setattr(ff, "dart_fiscal_month", lambda symbol, corp: "12")
    monkeypatch.setattr(ff, "_fetch_dart_json", lambda path, params: {})
    with pytest.raises(ff.DartQuotaExhausted):
        ff._fetch_cash_flow_from_dart("005930", 2024, 2024)


def test_fiscal_year_filed_this_year_is_requested(monkeypatch):
    """3월 결산사의 올해 사업보고서는 6월에 이미 공시돼 있다(001720 실측)."""
    year = pd.Timestamp.now().year
    monkeypatch.setenv("DART_API_KEY", "k")
    monkeypatch.setattr(ff, "_get_dart_corp_code", lambda symbol: "x")
    asked = []
    monkeypatch.setattr(ff, "_fetch_dart_json",
                        lambda path, params: asked.append(params["bsns_year"]) or {"status": "013"})
    for periods, last in (({year: ("03", f"{year}-06-11")}, year), ({year - 1: ("12", f"{year}-03-11")}, year - 1)):
        asked.clear()
        monkeypatch.setattr(ff, "_fetch_dart_annual_report_periods", lambda corp, p=periods: p)
        ff._fetch_cash_flow_from_dart("001720", year - 1)
        assert max(asked) == str(last)


@pytest.mark.parametrize("bps_years, cash_years, start", [
    ((2023, 2024, 2025), (2023, 2024, 2025), 2025),
    ((2023, 2024), (2023, 2024, 2025), 2024),   # 마지막 해만 비면 비교할 해와 겹치게
    ((2020, 2021, 2023), (2020, 2021, 2023), 2022),  # 통신 실패로 빠진 중간 해
    ((), (2023, 2024, 2025), 2023),             # BPS를 통째로 잃은 캐시
])
def test_refetch_window_covers_gaps(bps_years, cash_years, start):
    records = [{"year_end": f"{y}-12-31", **({"bps": 1.0} if y in bps_years else {}),
                **({"operating_cash_flow": 1.0} if y in cash_years else {})} for y in range(2020, 2026)]
    assert ff._dart_refetch_window(records) == {"start_year": start}


def test_repair_targets_caches_that_lost_eps_even_if_prices_still_have_it():
    from scripts.repair_kis_finance_shutdown import cache_lost_eps

    backup = [{"year_end": "2024-12-31", "eps": 5.0}, {"year_end": "2005-12-31", "eps": 0.0, "bps": 0.0, "sps": 0.0}]
    assert cache_lost_eps([{"year_end": "2024-12-31", "operating_cash_flow": 1.0}], backup)
    assert not cache_lost_eps([{"year_end": "2024-12-31", "eps": 5.0}], backup)
