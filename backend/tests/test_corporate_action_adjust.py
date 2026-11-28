"""미조정 기업 행위 소급 조정(2026-11-28, 결함 160b0102 — 가온전선 1.8배 무상증자가 하루 -42%로 남음)."""
import pandas as pd
import pytest

from engine.corporate_action_adjust import detect_unadjusted_events, kis_step_factory, readjust


def _df(closes, changes):
    idx = pd.date_range("2026-06-22", periods=len(closes), freq="B")
    return pd.DataFrame({"date": idx, "open": closes, "high": closes, "low": closes,
                         "close": [float(c) for c in closes], "volume": [1000.0] * len(closes),
                         "change": changes, "market_cap": [500.0] * len(closes)})


# 가온전선 실측: 06-26 329,000 → 06-29 190,600, 거래소 등락률 +4.2555%(퍼센트 단위)
GAON = _df([338500, 331500, 311500, 298500, 329000, 190600, 233500],
           [0.30, -2.07, -6.03, -4.17, 10.22, 4.2555, 22.51])


def test_detects_bonus_issue_from_change_mismatch():
    events = detect_unadjusted_events(GAON)
    assert [i for i, _ in events] == [5]
    assert events[0][1] == pytest.approx(1 / 1.8, abs=1e-3)


def test_fraction_unit_change_is_not_flagged():
    df = _df([100, 110, 99], [0.0, 0.10, -0.10])          # 비율 단위 등락률
    assert detect_unadjusted_events(df) == []


def test_readjust_scales_prior_prices_only():
    out, report = readjust(GAON, "000500", kis_step=lambda *a: 0.555687)
    assert report[0]["applied"] and report[0]["status"] == "applied"
    assert out.at[4, "close"] == pytest.approx(329000 * 0.555687)
    assert out.at[4, "volume"] == pytest.approx(1000 / 0.555687)
    assert out.at[5, "close"] == 190600                     # 사건일 이후 불변
    assert (out["market_cap"] == 500.0).all()               # 다른 칸 불변
    assert detect_unadjusted_events(out) == []              # 다시 돌려도 그대로(멱등)


def test_kis_ratio_one_means_data_error_left_untouched():
    out, report = readjust(GAON, "000500", kis_step=lambda *a: 1.0)
    assert report[0]["applied"] is False
    assert out["close"].tolist() == GAON["close"].tolist()


def test_without_kis_nothing_is_adjusted():
    out, report = readjust(GAON, "000500", kis_step=None)
    assert report[0]["status"] == "kis_unavailable" and not report[0]["applied"]
    assert out["close"].tolist() == GAON["close"].tolist()


def test_kis_disagreeing_with_exchange_ratio_is_not_applied():
    # 실측 033340: 거래소 비율 0.53인데 KIS 5.2 — 방향이 반대면 손대지 않는다
    out, report = readjust(GAON, "000500", kis_step=lambda *a: 5.2)
    assert report[0]["status"] == "kis_disagree"
    assert out["close"].tolist() == GAON["close"].tolist()


def test_start_row_limits_detection_to_new_bars():
    assert detect_unadjusted_events(GAON, start_row=6) == []


def test_kis_step_factory_computes_ratio_from_prev_and_day():
    def fetch(sym, d0, d1):
        return [{"stck_bsop_date": "20260626", "stck_clpr": "182820"},
                {"stck_bsop_date": "20260629", "stck_clpr": "190600"}]
    step = kis_step_factory(fetch)
    got = step("000500", pd.Timestamp("2026-06-26"), pd.Timestamp("2026-06-29"), 329000.0, 190600.0)
    assert got == pytest.approx(182820 / 329000)
