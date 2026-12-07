"""
ParsedStrategy → BacktestRequest 변환기

LLM이 파싱한 ParsedStrategy를 기존 Back테스트 엔진이 이해하는
BacktestRequest 형식으로 변환한다.
"""

from __future__ import annotations

import hashlib
import json
import time
import logging
import re
from pathlib import Path
from typing import Any, List, Optional

from engine.nl_parser import FundamentalFilter, MacroFilter, ParsedStrategy, TechnicalSignal
from engine.selection_scope import SelectionScope, selection_scope

logger = logging.getLogger(__name__)

# ─── 유니버스 심볼 로딩 ───────────────────────────────────────────────────────

_STOCKS_PATH = Path(__file__).parent.parent.parent / "data" / "korea-stocks.json"
_KOSPI200_CACHE_PATH = Path(__file__).parent.parent.parent / "data" / "kospi200-cache.json"
_KOSDAQ150_CACHE_PATH = Path(__file__).parent.parent.parent / "data" / "kosdaq150-cache.json"
_CACHE_TTL_SECONDS = 7 * 24 * 3600  # 1주일
_NAVER_SYMBOL_RE = re.compile(r"code=([0-9A-Z]{6})(?:&|$)")
# Naver KOSPI200 page may omit recently listed alphanumeric symbols even when they are
# already treated as K200 constituents by downstream market data vendors.
_KOSPI200_SUPPLEMENTAL_SYMBOLS = {"0126Z0"}


def _extract_naver_symbol(href: str) -> Optional[str]:
    """네이버 종목 링크에서 6자리 영숫자 코드를 추출한다."""
    match = _NAVER_SYMBOL_RE.search(href or "")
    return match.group(1) if match else None


def _unique_sorted(symbols: List[str]) -> List[str]:
    return sorted({symbol for symbol in symbols if symbol})


def _normalize_kospi200_symbols(symbols: List[str]) -> List[str]:
    """스크래핑 결과에 누락되기 쉬운 보정 종목을 포함해 정렬 반환한다."""
    normalized = {symbol for symbol in symbols if symbol}
    normalized.update(_KOSPI200_SUPPLEMENTAL_SYMBOLS)
    return sorted(normalized)


def _fetch_kospi200_from_naver() -> Optional[List[str]]:
    """네이버 금융에서 KOSPI200 구성종목 200개 조회"""
    try:
        import requests
        from bs4 import BeautifulSoup

        codes: set[str] = set()
        for page in range(1, 22):
            url = "https://finance.naver.com/sise/entryJongmok.nhn"
            params = {"code": "KPI200", "page": str(page)}
            headers = {
                "User-Agent": "Mozilla/5.0",
                "Referer": "https://finance.naver.com",
            }
            r = requests.get(url, params=params, headers=headers, timeout=10)
            r.encoding = "euc-kr"
            soup = BeautifulSoup(r.text, "html.parser")
            links = soup.find_all("a", href=True)
            page_codes = [
                code for a in links
                if "code=" in a.get("href", "") and "main.naver" in a["href"]
                for code in [_extract_naver_symbol(a["href"])]
                if code is not None
            ]
            if not page_codes:
                break
            codes.update(page_codes)

        return _normalize_kospi200_symbols(list(codes)) if len(codes) >= 150 else None
    except Exception as e:
        logger.warning(f"[KOSPI200] 네이버 조회 실패: {e}")
        return None


def _fetch_index_from_kis(index_id: str) -> Optional[List[str]]:
    """KIS 종목마스터에서 지수 구성종목 조회. 검증 실패·네트워크 실패 시 None."""
    try:
        from engine.kis_master import fetch_index_members

        return sorted(symbol for symbol, _ in fetch_index_members(index_id))
    except Exception as e:
        logger.warning(f"[{index_id}] KIS 마스터 조회 실패: {e}")
        return None


def _load_index_roster(index_id: str, cache_path: Path, min_size: int) -> Optional[List[str]]:
    """지수 명부 반환 (캐시 우선, 만료 시 KIS 마스터 재조회). 실패 시 None."""
    if cache_path.exists():
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
            age = time.time() - cache.get("fetched_at", 0)
            if age < _CACHE_TTL_SECONDS and len(cache.get("symbols", [])) >= min_size:
                symbols = _unique_sorted(cache["symbols"])
                logger.info(f"[{index_id}] 캐시 사용 ({len(symbols)}종목, {age/3600:.1f}h 전)")
                return symbols
        except Exception:
            pass

    logger.info(f"[{index_id}] KIS 종목마스터에서 구성종목 조회 중...")
    symbols = _fetch_index_from_kis(index_id)
    if not symbols:
        return None

    cache_path.write_text(
        json.dumps({"fetched_at": time.time(), "symbols": symbols}, ensure_ascii=False),
        encoding="utf-8",
    )
    logger.info(f"[{index_id}] {len(symbols)}종목 조회 완료, 캐시 저장")
    return symbols


def _last_known_roster(index_id: str, cache_path: Path, min_size: int) -> Optional[List[str]]:
    """새 명부를 못 받았을 때의 폴백 — **마지막으로 아는 명부**(만료된 캐시 → 시점별 명단 이력).

    일주일 지난 명부는 실제와 한두 종목 다를 뿐이지만, 시장 전체는 네 배 넓은 다른 유니버스다
    (2026-09-21 실측: 캐시 만료 + 조회 실패로 KOSPI200이 KOSPI 전체 836종목이 됐다).
    """
    try:
        symbols = json.loads(cache_path.read_text(encoding="utf-8")).get("symbols", [])
        if len(symbols) >= min_size:
            logger.warning(f"[{index_id}] 새 명부 조회 실패 — 만료된 캐시({len(symbols)}종목)를 계속 쓴다")
            return _unique_sorted(symbols)
    except Exception:
        pass
    from engine.index_membership import latest_members

    symbols = latest_members(index_id)
    if symbols and len(symbols) >= min_size:
        logger.warning(f"[{index_id}] 새 명부 조회 실패 — 시점별 명단 이력의 마지막 명부({len(symbols)}종목)를 쓴다")
        return symbols
    return None


def _load_kospi200() -> List[str]:
    """KOSPI200 구성종목 반환 (KIS 마스터 → 네이버 → 마지막으로 아는 명부 순 폴백)"""
    symbols = _load_index_roster("kospi200", _KOSPI200_CACHE_PATH, 150)
    if symbols:
        return _normalize_kospi200_symbols(symbols)

    # KIS 마스터가 막히면 기존 네이버 경로로 폴백한다(영숫자 코드 누락분은 보정 목록이 메운다).
    logger.info("[KOSPI200] 네이버 금융에서 구성종목 조회 중...")
    naver_symbols = _fetch_kospi200_from_naver()
    if naver_symbols:
        naver_symbols = _normalize_kospi200_symbols(naver_symbols)
        _KOSPI200_CACHE_PATH.write_text(
            json.dumps({"fetched_at": time.time(), "symbols": naver_symbols}, ensure_ascii=False),
            encoding="utf-8",
        )
        logger.info(f"[KOSPI200] {len(naver_symbols)}종목 조회 완료, 캐시 저장")
        return naver_symbols

    # 새 명부를 못 받았다 — 마지막으로 아는 명부를 쓴다. **KOSPI 전체로 넓히지 않는다**
    # (KOSDAQ150과 같은 계약: 200종목 지수를 800종목 시장으로 넓히는 것은 조용한 유니버스 확대다).
    stale = _last_known_roster("kospi200", _KOSPI200_CACHE_PATH, 150)
    if stale:
        return _normalize_kospi200_symbols(stale)
    logger.warning("[KOSPI200] 명부를 얻지 못했다 — 빈 유니버스를 반환한다")
    return []


def _load_kosdaq150() -> List[str]:
    """KOSDAQ150 구성종목 반환. 명부를 못 얻으면 빈 목록.

    KOSPI200 과 달리 "KOSDAQ 전체"로 폴백하지 않는다 — 150종목 지수를 1,700종목
    시장으로 넓히는 것은 조용한 유니버스 확대이고, 그게 FR-VM-073 이 막는 사고다.
    """
    symbols = (_load_index_roster("kosdaq150", _KOSDAQ150_CACHE_PATH, 100)
               or _last_known_roster("kosdaq150", _KOSDAQ150_CACHE_PATH, 100))
    if not symbols:
        logger.warning("[KOSDAQ150] 명부를 얻지 못했다 — 빈 유니버스를 반환한다")
    return symbols or []


def _load_universe(markets: List[str]) -> List[str]:
    """universe 설정에 맞는 종목 코드 목록 반환"""
    symbols: set[str] = set()

    # ETF 유니버스는 주식 시장과 혼합하지 않는다 — ETF 마스터만 조회한다.
    if "ETF" in markets:
        from engine.universe_pit import _load_etf_master
        return sorted(e["symbol"] for e in _load_etf_master() if e.get("hasOhlcv"))

    if "KOSPI200" in markets:
        symbols.update(_load_kospi200())
    if "KOSDAQ150" in markets:
        symbols.update(_load_kosdaq150())

    remaining = [m for m in markets if m not in ("KOSPI200", "KOSDAQ150")]
    if remaining:
        with open(_STOCKS_PATH, encoding="utf-8") as f:
            all_stocks = json.load(f)
        target_markets = set(remaining)
        symbols.update(
            s["symbol"] for s in all_stocks
            if s.get("market") in target_markets and "스팩" not in (s.get("name") or "")
        )

    return sorted(symbols)


# ─── Canonical Strategy DSL / Strategy ID ────────────────────────────────────

def _drop_none(value: Any) -> Any:
    """Recursively remove null fields from canonical payloads."""
    if isinstance(value, list):
        return [_drop_none(item) for item in value]
    if isinstance(value, dict):
        return {
            key: _drop_none(item)
            for key, item in value.items()
            if item is not None
        }
    return value


def _canonical_sort_key(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _canonicalize_fundamental_filter(item: FundamentalFilter) -> dict:
    return {
        "metric": item.metric,
        "operator": item.operator,
        "value": item.value,
        "period": item.period,
    }


def _canonicalize_technical_signal(sig: TechnicalSignal) -> dict:
    return _drop_none({
        "indicator": sig.indicator,
        "signal_type": sig.signal_type,
        "short_period": sig.short_period,
        "long_period": sig.long_period,
        "period": sig.period,
        "operator": sig.operator,
        "value": sig.value,
        "mode": sig.mode,
        "lookback_period": sig.lookback_period,
        "threshold": sig.threshold,
        "days": sig.days,
        "within_days": sig.within_days,
        # 신호 모양을 바꾸는 칸 — 저장 기록(BacktestHistory·BacktestResult)이 이 해시로 업서트되므로 빠지면
        # 이 칸만 다른 전략(밴드 지정 볼린저·신저가·종가 기준 돌파·주봉·VWAP 교차 방향)이 서로의 기록을 덮어쓴다.
        # 값이 없으면 _drop_none이 지우므로 이 칸을 쓰지 않는 전략의 해시는 그대로다.
        "side": sig.side,
        "price_basis": sig.price_basis,
        "band": sig.band,
        "cross": sig.cross,
        "touch_lookback": sig.touch_lookback,
        "timeframe": sig.timeframe,
        "index": sig.index,           # 시장 지수 등락률(v16.52) — 코스피·코스닥만 다른 전략이 기록을 덮어쓰지 않게
    })


def to_canonical_strategy_dsl(strategy: ParsedStrategy) -> dict:
    """
    Build a content-addressed strategy payload.

    The original prompt text is excluded so semantically identical strategies
    hash to the same strategy_id.
    """
    canonical = _drop_none({
        "universe": sorted(strategy.universe),
        # 지정 종목(단일 종목 백테스트) — 빈 배열이면 None→_drop_none 제거로 기존
        # 유니버스 전략의 해시가 변하지 않는다. 종목이 다르면 다른 전략(다른 해시)이다.
        "target_symbols": sorted(strategy.target_symbols) if strategy.target_symbols else None,
        # None이면 _drop_none이 제거하므로 섹터 없는 기존 전략의 해시는 변하지 않는다.
        # 단일 섹터는 정규형이 str이라 기존 해시와 동일하고, 복수(list)만 정렬해
        # 순서 무관 동일 해시를 보장한다(FR-STR-066 ⑦).
        "sector": sorted(strategy.sector) if isinstance(strategy.sector, list) else strategy.sector,
        # ETF 테마 필터 — None이면 _drop_none이 제거하므로 기존 전략 해시는 변하지 않는다.
        "etf_theme": strategy.etf_theme,
        # 미국 업종 필터(FR-STR-074 ⑩) — 결과(종목 집합)를 바꾸는 값이라 해시에 포함한다.
        # None이면 _drop_none이 제거 → 기존 전략 해시 불변.
        "us_industry": strategy.us_industry,
        # 업종 제외 필터(v16.24) — 종목 집합을 바꾸는 값이라 해시에 포함. None이면 기존 해시 불변.
        "exclude_sectors": sorted(strategy.exclude_sectors) if strategy.exclude_sectors else None,
        # 신규 상장 유니버스(FR-STR-073). None이면 _drop_none이 제거 → 기존 해시 불변.
        "listing_from": strategy.listing_from,
        "listing_to": strategy.listing_to,
        "fundamental_filters": sorted(
            [_canonicalize_fundamental_filter(item) for item in strategy.fundamental_filters],
            key=_canonical_sort_key,
        ),
        "entry_signals": sorted(
            [_canonicalize_technical_signal(sig) for sig in strategy.entry_signals],
            key=_canonical_sort_key,
        ),
        "exit_signals": sorted(
            [_canonicalize_technical_signal(sig) for sig in strategy.exit_signals],
            key=_canonical_sort_key,
        ),
        "entry_filters": sorted(
            [_canonicalize_technical_signal(sig) for sig in strategy.entry_filters],
            key=_canonical_sort_key,
        ),
        # 재무 지표 청산(v16.51) — 비어 있으면 None이라 _drop_none이 제거 → 기존 전략 해시 불변.
        "exit_fundamental_filters": sorted(
            [_canonicalize_fundamental_filter(item) for item in strategy.exit_fundamental_filters],
            key=_canonical_sort_key,
        ) or None,
        # 신호가 2개 이상일 때만 결합 방식이 실행 결과를 바꾸므로, 그 경우에만 해시에
        # 반영한다 — 신호 0~1개인 기존 전략의 strategy_id를 불필요하게 바꾸지 않는다.
        "entry_logic": strategy.entry_logic if len(strategy.entry_signals) > 1 else None,
        "ranking_metric": strategy.ranking_metric,
        "ranking_lookback_days": strategy.ranking_lookback_days,
        # None이면 _drop_none이 제거 → 방향 미지정 기존 전략의 해시 불변.
        "ranking_direction": strategy.ranking_direction,
        # 분위 그룹·비율 선정(FR-BT-060) — None이면 _drop_none이 제거 → 기존 해시 불변.
        "ranking_quantile_groups": strategy.ranking_quantile_groups,
        "ranking_group_cap": strategy.ranking_group_cap,
        # 복합 순위 합산(FR-BT-063) 구성 지표 — 순서가 곧 의미는 아니지만(동일 가중 평균)
        # 해시는 표기에 민감하므로 지표명으로 정렬해 같은 구성이 같은 strategy_id를 갖게 한다.
        # None이면 _drop_none이 제거 → 단일 랭킹 기존 전략의 해시 불변.
        "ranking_components": (
            sorted(
                [c.model_dump() for c in strategy.ranking_components],
                key=lambda c: (c["metric"], c["direction"], c.get("lookback_days") or 0,
                               c.get("skip_days") or 0, c.get("group") or ""),
            )
            if strategy.ranking_components else None
        ),
        # v16.14 — 전부 None/기본값이면 _drop_none이 제거해 기존 전략 해시가 변하지 않는다.
        "ranking_skip_days": strategy.ranking_skip_days,
        # 잔차 반전 시그널(v16.17)의 개방 파라미터 — 회귀 룩백은 위 ranking_lookback_days.
        # 컴파일러가 기본값(60/5)까지 확정해 싣으므로 조합마다 strategy_id가 다르다. 다른
        # 랭킹에서는 None → _drop_none이 제거(기존 전략 해시 불변).
        "ranking_accumulation_days": strategy.ranking_accumulation_days,
        # 실적 서프라이즈 시그널(v16.19)의 발표 자격 창 — 다른 랭킹에서는 None → _drop_none이
        # 제거(기존 전략 해시 불변).
        "ranking_entry_delay_days": strategy.ranking_entry_delay_days,
        "ranking_expiry_days": strategy.ranking_expiry_days,
        # 종목당 비중 상한(v16.18) — None이면 _drop_none이 제거(기존 전략 해시 불변).
        "max_position_weight_pct": strategy.max_position_weight_pct,
        # 섹터별 비중 상한(v16.19) — 같은 계약.
        "max_sector_weight_pct": strategy.max_sector_weight_pct,
        # 유니버스 사전 필터(v16.19).
        "universe_market_cap_top_n": strategy.universe_market_cap_top_n,
        "universe_liquidity_exclude_bottom_pct": strategy.universe_liquidity_exclude_bottom_pct,
        "universe_liquidity_lookback_days": strategy.universe_liquidity_lookback_days,
        # 사전 필터 확장(v16.32) — None이면 _drop_none이 제거해 기존 전략 해시가 변하지 않는다.
        "universe_market_cap_exclude_bottom_pct": strategy.universe_market_cap_exclude_bottom_pct,
        "universe_exclude_loss_making": strategy.universe_exclude_loss_making,
        # 소형주 멀티팩터 사전 필터(v16.57) — None이면 _drop_none이 제거(기존 전략 해시 불변).
        "universe_market_cap_keep_bottom_pct": strategy.universe_market_cap_keep_bottom_pct,
        "universe_exclude_quarterly_loss_making": strategy.universe_exclude_quarterly_loss_making,
        "universe_exclude_foreign_companies": strategy.universe_exclude_foreign_companies,
        "universe_exclude_administrative_issues": strategy.universe_exclude_administrative_issues,
        "allocation_type": None if strategy.allocation_type == "equal" else strategy.allocation_type,
        "allocation_lookback_days": strategy.allocation_lookback_days,
        # 경쟁 격차 1차(v16.28) — 전부 None/빈 값이면 _drop_none이 제거해 기존 전략 해시가 변하지 않는다.
        "target_weights": (dict(sorted(strategy.target_weights.items()))
                           if strategy.target_weights else None),
        "rebalance_threshold_pct": strategy.rebalance_threshold_pct,
        "min_holding_days": strategy.min_holding_days,
        "stop_cooldown_days": strategy.stop_cooldown_days,
        "trailing_stop_activation_pct": strategy.trailing_stop_activation_pct,
        "entry_limit_pct": strategy.entry_limit_pct,
        "exit_limit_pct": strategy.exit_limit_pct,
        "volatility_breakout_k": strategy.volatility_breakout_k,
        # 사다리(v16.36)가 없으면 빈 levels를 빼 기존 균등 분할 전략의 해시가 변하지 않는다.
        "entry_tranches": (strategy.entry_tranches.model_dump(
                               exclude_none=True, exclude=None if strategy.entry_tranches.levels else {"levels"})
                           if strategy.entry_tranches else None),
        "partial_take_profits": ([p.model_dump(exclude_none=True) for p in strategy.partial_take_profits]
                                 if strategy.partial_take_profits else None),
        "position_sizing": (strategy.position_sizing.model_dump(exclude_none=True)
                            if strategy.position_sizing else None),
        "cash_asset": strategy.cash_asset,
        "absolute_momentum_threshold_pct": strategy.absolute_momentum_threshold_pct,
        "slippage_model": strategy.slippage_model,
        "slippage_impact_coeff": strategy.slippage_impact_coeff,
        "taa": strategy.taa.to_request() if strategy.taa else None,
        "macro_filters": ([m.model_dump(exclude_none=True) for m in strategy.macro_filters]
                          if strategy.macro_filters else None),
        "market_regime": strategy.market_regime.to_request() if strategy.market_regime else None,
        # 계절 필터·목표 변동성(v16.25) — None이면 _drop_none이 제거(기존 전략 해시 불변).
        "seasonal_months": sorted(strategy.seasonal_months) if strategy.seasonal_months else None,
        "volatility_target": (strategy.volatility_target.model_dump(exclude_none=True)
                              if strategy.volatility_target else None),
        "max_positions_pct": strategy.max_positions_pct,
        "max_positions": strategy.max_positions,
        # A materialized default count is ignored by percentage selection, but
        # an explicitly requested count caps it. Distinct execution needs a
        # distinct strategy id even when both counts happen to be equal.
        "max_positions_explicit": (
            True if strategy.max_positions_pct is not None
            and strategy.max_positions_explicit else None
        ),
        "hold_period_days": strategy.hold_period_days,
        "rebalancing_period": strategy.rebalancing_period,
        # 리밸런싱 방식(FR-BT-067) — 기본값(reconstitute)은 None으로 내려 _drop_none이
        # 제거하게 한다: 방식이 생기기 전에 저장된 전략의 strategy_id 해시가 불변이어야
        # 캐시·기록이 같은 전략을 같은 것으로 본다(ranking_direction과 같은 계약).
        "rebalance_method": (
            None if strategy.rebalance_method == "reconstitute" else strategy.rebalance_method
        ),
        "stop_loss_pct": strategy.stop_loss_pct,
        "take_profit_pct": strategy.take_profit_pct,
        "trailing_stop_pct": strategy.trailing_stop_pct,
        "max_mdd_limit_pct": strategy.max_mdd_limit_pct,
        "backtest_period": strategy.backtest_period,
        "backtest_start_date": strategy.backtest_start_date,
        "backtest_end_date": strategy.backtest_end_date,
        "initial_capital": strategy.initial_capital,
        "execution_timing": strategy.execution_timing,
        "fee_rate": strategy.fee_rate,
        "slippage_rate": strategy.slippage_rate,
        "sell_tax_rate": strategy.sell_tax_rate,
    })
    return canonical


def canonical_strategy_json(strategy: ParsedStrategy) -> str:
    return json.dumps(
        to_canonical_strategy_dsl(strategy),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def compute_strategy_id(strategy: ParsedStrategy) -> str:
    canonical_json = canonical_strategy_json(strategy)
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()


def _percent_to_rate(value: float | None) -> float | None:
    if value is None:
        return None
    return float(value) / 100.0


# ─── 기술 신호 → Condition dict 변환 ─────────────────────────────────────────

def _fundamental_to_condition(f: FundamentalFilter, cond_type: str) -> dict:
    """FundamentalFilter → SignalEngine Condition dict. 엔진은 id(=parquet 컬럼명)로 평가한다.

    signalType을 싣지 않는 것이 재무 조건의 표식이다(프론트 배지가 이것으로 기술 신호와 가른다).
    """
    params = {"operator": f.operator, "value": f.value}
    if f.period is not None:
        params["period"] = f.period
    return {"type": cond_type, "id": f.metric, "params": params, "weight": 1.0}


def _tech_signal_to_condition(sig: TechnicalSignal) -> dict:
    """TechnicalSignal → SignalEngine이 이해하는 Condition dict"""
    params: dict = {"signalType": sig.signal_type}

    if sig.indicator == "ma_crossover":
        params["shortMA"] = sig.short_period or 5
        params["longMA"] = sig.long_period or 20
        if sig.mode:  # 'above'/'below'=추세 필터(지속 상태). 없으면 크로스오버(기존).
            params["mode"] = sig.mode

    elif sig.indicator == "rsi":
        params["period"] = sig.period or 14
        params["operator"] = sig.operator or ("<" if sig.signal_type == "buy" else ">")
        params["value"] = sig.value if sig.value is not None else (30 if sig.signal_type == "buy" else 70)
        if sig.mode:  # rebound=임계선 재돌파(crossover). 없으면 단순 임계값 비교(기존 동작).
            params["mode"] = sig.mode

    elif sig.indicator == "ema":
        if sig.short_period and sig.long_period:
            params["shortPeriod"] = sig.short_period
            params["longPeriod"] = sig.long_period
        else:
            # 선이 하나뿐인 EMA 조건(가격 vs EMA)의 기간은 long_period에 담겨 온다 —
            # 컴파일러가 그 칸에 넣고(`_compile_technical`) 여기서는 `period`만 읽어서,
            # "가격이 60일 EMA 위"가 조용히 20일 EMA로 백테스트되고 있었다(2026-08-18).
            params["period"] = sig.period or sig.long_period or sig.short_period or 20
        if sig.mode:  # 'above'/'below'=추세 필터(지속 상태). 없으면 크로스오버(기존).
            params["mode"] = sig.mode

    elif sig.indicator == "vwap":
        params["period"] = sig.period or 20
        if sig.mode in ("above", "below"):  # 머무는 상태
            params["mode"] = sig.mode
        else:  # 교차 — 방향은 역할과 독립(없으면 매수=상향·매도=하향)
            params["cross"] = sig.cross or ("above" if sig.signal_type == "buy" else "below")

    elif sig.indicator == "macd":
        params["mode"] = sig.mode or "crossover"

    elif sig.indicator == "bollinger_bands":
        # 밴드 미지정 레거시는 signalType 만으로 충분(매수=하단 이하, 매도=상단 이상) — 요청을
        # 바꾸지 않아 기존 전략의 결과·해시가 그대로다. 밴드 지정(v16.39)만 아래 키를 싣는다.
        if sig.band is not None:
            params["band"] = sig.band
            params["cross"] = sig.cross or "above"
            if sig.period:
                params["period"] = sig.period
            if sig.touch_lookback:
                params["touchLookback"] = sig.touch_lookback

    elif sig.indicator == "breakout":
        params["lookbackPeriod"] = sig.lookback_period or 20
        if sig.side:  # 신저가 돌파(v16.41). 없으면 요청이 그대로라 기존 전략의 결과·해시 불변.
            params["side"] = sig.side
        if sig.price_basis:  # 종가 기준 돌파(v16.44). 없으면 요청이 그대로라 기존 전략의 결과·해시 불변.
            params["priceBasis"] = sig.price_basis

    elif sig.indicator == "volume_spike":
        params["period"] = sig.period or 20

    elif sig.indicator in ("consecutive_up", "consecutive_down"):
        params["period"] = sig.period

    elif sig.indicator in ("volume_ratio", "trading_value_ratio"):
        params["period"] = sig.period or 20
        if sig.operator:
            params["operator"] = sig.operator
        if sig.value is not None:
            params["value"] = sig.value

    elif sig.indicator == "stochastic":
        # 임계값이 있으면 %K 수준 비교다 — 엔진(signals.py)은 mode='level'일 때만 값을 읽는다.
        # 종전엔 항상 crossover로 보내 "%K 20 아래"가 K/D 교차로 백테스트됐다(2026-11-09 실측).
        params["mode"] = sig.mode or ("level" if sig.operator and sig.value is not None else "crossover")
        if sig.period:
            params["period"] = sig.period
        if sig.operator:
            params["operator"] = sig.operator
        if sig.value is not None:
            params["value"] = sig.value

    elif sig.indicator == "bollinger_squeeze":
        params.update(lookbackPeriod=sig.lookback_period, withinDays=sig.within_days)
        if sig.period:
            params["period"] = sig.period

    elif sig.indicator in ("ma_rising", "ma_falling"):
        params.update(period=sig.period, days=sig.days)

    elif sig.indicator in ("cci", "adx", "williams_r", "mfi", "roc", "disparity", "volatility", "relative_return",
                           "bollinger_bandwidth", "high_52w_ratio", "gap"):
        if sig.period:
            params["period"] = sig.period
        if sig.operator:
            params["operator"] = sig.operator
        if sig.value is not None:
            params["value"] = sig.value

    elif sig.indicator == "market_index_return":
        # 시장 지수 등락률(v16.52) — 지수·기간·연산자·값 모두 사용자가 말한 것만(기본값 없음, 되묻기 계약).
        params.update(index=sig.index, period=sig.period, operator=sig.operator, value=sig.value)

    elif sig.indicator == "trading_value":
        params["value"] = sig.value if sig.value is not None else 100  # 억 단위 거래대금 하한
        params["operator"] = sig.operator or ">="

    elif sig.indicator in ("ai_model", "ai_drop_model"):
        params["threshold"] = sig.threshold if sig.threshold is not None else 70
        if sig.indicator == "ai_drop_model":
            params["targetType"] = "down"

    cond_id = sig.indicator
    if sig.indicator.startswith("candle_"):
        # 캔들 패턴(v16.29): 엔진 조건 id는 하나(candle_pattern), 패턴은 파라미터.
        cond_id = "candle_pattern"
        params["pattern"] = sig.indicator[len("candle_"):]
    if sig.timeframe in ("weekly", "monthly"):
        params["timeframe"] = sig.timeframe     # 다중 타임프레임(v16.29)

    return {
        "type": "indicator",
        "id": cond_id,
        "params": params,
        "weight": 1.0,
    }


# ─── 변환 함수 ────────────────────────────────────────────────────────────────

def _estimate_universe_symbol_count(markets: List[str]) -> Optional[int]:
    """Return cheap counts when available without resolving full symbol lists."""
    if markets == ["KOSPI200"] or set(markets) == {"KOSPI200"}:
        return 200
    # 미국 지수 — 현행 구성 명부 기준의 대략치(표시용)
    _us_counts = {"SP500": 500, "NASDAQ100": 100, "DOW30": 30}
    if len(markets) == 1 and markets[0] in _us_counts:
        return _us_counts[markets[0]]
    return None


def to_backtest_request(strategy: ParsedStrategy, resolve_symbols: bool = True) -> dict:
    """
    ParsedStrategy → BacktestRequest dict 변환.
    반환값은 BacktestRequest(**result) 또는 engine.run_backtest(result)에 바로 사용 가능.

    resolve_symbols=False is the lightweight parse-mode path. It avoids full
    universe IO and symbol payload serialization until the backtest actually runs.
    """

    strategy_id = compute_strategy_id(strategy)
    canonical_strategy_dsl = to_canonical_strategy_dsl(strategy)

    # 1. 심볼 목록 — 지정 종목(단일 종목 백테스트)이면 유니버스를 해석하지 않고 그 종목만
    # 쓴다. universe_id=None이라 엔진의 PIT 재해석(생존편향 보정)도 목록을 건드리지 않는다.
    target_symbols = list(strategy.target_symbols or [])
    if target_symbols:
        symbols = target_symbols
    else:
        symbols = _load_universe(strategy.universe) if resolve_symbols else []

    # 2. 진입 조건 구성
    entry_conditions = []

    # 재무 필터 → type="filter" 조건
    for f in strategy.fundamental_filters:
        entry_conditions.append(_fundamental_to_condition(f, "filter"))

    # 기술적 진입 신호 → type="indicator" 조건
    for sig in strategy.entry_signals:
        entry_conditions.append(_tech_signal_to_condition(sig))

    # 진입 게이트 필터(추세·RSI 결합·거래대금) → type="filter"로 진입 신호와 AND 결합.
    for sig in strategy.entry_filters:
        cond = _tech_signal_to_condition(sig)
        cond["type"] = "filter"
        entry_conditions.append(cond)

    # 3. 청산 조건 구성
    exit_conditions = [_tech_signal_to_condition(sig) for sig in strategy.exit_signals]
    # 재무 청산(v16.51)은 type="indicator"로 싣는다 — 청산 그룹에서 type="filter"는 다른 청산
    # 신호 전체에 AND로 걸리는 게이트가 되므로, 기술적 청산과 같은 OR 신호 자리에 둔다.
    exit_conditions += [
        _fundamental_to_condition(f, "indicator") for f in strategy.exit_fundamental_filters
    ]

    # 4. 리스크 관리 설정
    position_size_pct = round(100.0 / strategy.max_positions, 2)

    # 리밸런싱 주기가 있으면 회전은 엔진의 달력 기준 리밸런싱이 구동한다(reconstitution).
    # 이때 max_holding_days(보유기간 만료)는 중복 회전을 막기 위해 끈다. SL/TP/트레일링은 그대로.
    max_holding_days = strategy.hold_period_days
    if strategy.rebalancing_period and strategy.rebalancing_period != "none":
        max_holding_days = None

    # 지정 종목 모드: 종목 선정(횡단면 랭킹)이 없고, 자금은 지정 종목 수만큼 균등 배분한다
    # (단일 종목이면 100%). max_positions 기본값(10)을 그대로 두면 1종목에 10%만 투자된다.
    #
    # **후보군 모드는 여기서 갈린다**(설계 스펙 § 6 selection_scope): 테마 조회가 채운
    # 종목에 사용자가 선정 기준(랭킹)을 얹었으면 그 목록은 지정이 아니라 고를 대상이다.
    # 구분하지 않으면 사용자가 말한 랭킹과 보유 수가 **동시에 조용히 사라진다** —
    # 실측: "이차전지 관련주 중 최근 60일 수익률 상위 10종목"이 랭킹 없이 36종목
    # 전부 매수로 나갔다(ranking_enabled=False, max_positions=36).
    scope = selection_scope(strategy)
    explicit_symbols = scope is SelectionScope.EXPLICIT
    if explicit_symbols:
        position_size_pct = round(100.0 / len(target_symbols), 2)
    # 종목당 비중 상한(v16.18) — 백테스트 엔진은 max_position_weight_pct를 직접 읽고, 1회 매수
    # 비중으로 position_size_pct를 쓰는 소비자(가상계좌 자동매매)도 같은 상한을 넘지 않게 한다.
    if strategy.max_position_weight_pct is not None:
        position_size_pct = min(position_size_pct, float(strategy.max_position_weight_pct))

    risk = {
        "position_size_pct": position_size_pct,
        "max_positions": len(target_symbols) if explicit_symbols else strategy.max_positions,
        **({"max_positions_explicit": True}
           if strategy.max_positions_pct is not None and strategy.max_positions_explicit
           else {}),
        "stop_loss_pct": strategy.stop_loss_pct,
        "take_profit_pct": strategy.take_profit_pct,
        "trailing_stop_pct": strategy.trailing_stop_pct,
        "max_mdd_limit_pct": strategy.max_mdd_limit_pct,
        "max_holding_days": max_holding_days,
        "rebalancing_period": strategy.rebalancing_period,
        # 리밸런싱일에 목표 종목을 다시 고를지(reconstitute), 보유는 그대로 두고 비중만
        # 균등으로 되돌릴지(weights_only) — FR-BT-067. 시뮬레이터가 두 경로에서 읽는다.
        "rebalance_method": strategy.rebalance_method,
        "init_cash": strategy.initial_capital,
        # 정액 적립식(v16.20) — 엔진이 지정 종목을 납입 일정대로 사 모으는 별도 장부로 계산한다.
        "contribution_amount": strategy.contribution_amount,
        "contribution_period": strategy.contribution_period,
        # 정기 인출(v16.33) — 엔진이 같은 현금흐름 장부에서 매도로 마련해 내보낸다.
        "withdrawal_amount": strategy.withdrawal_amount,
        "withdrawal_period": strategy.withdrawal_period,
        # 조건부 납입액 규칙(v16.21) — 적립 일정이 있을 때만 싣는다(일정 없는 규칙은 뜻이 없다).
        "contribution_rules": [
            {"condition": _tech_signal_to_condition(rule.signal),
             "amount": rule.amount, "mode": rule.mode}
            for rule in strategy.contribution_rules
        ] if strategy.contribution_amount and strategy.contribution_period else None,
        # 현금 풀(v16.22) — 적립 일정이 있고 하한 수준까지 정해졌을 때만 싣는다(되묻는 중이면 미전송).
        **(strategy.cash_pool.to_request()
           if (strategy.cash_pool is not None and strategy.cash_pool.is_complete()
               and strategy.contribution_amount and strategy.contribution_period) else {}),
        "ranking_enabled": not explicit_symbols,
        "ranking_weight_value": 0.5,
        "ranking_weight_quality": 0.5,
        "ranking_metric": strategy.ranking_metric,
        # lookback은 가격 산출 랭킹('return'·'volatility') 전용 — 재무 팩터 랭킹은 연간 결산값 순위라 기간이 없다.
        "ranking_lookback_days": strategy.ranking_lookback_days or (60 if strategy.ranking_metric in ("return", "volatility", "residual_reversal") else None),
        "ranking_direction": strategy.ranking_direction,
        # 분위 그룹 비교·비율 선정(FR-BT-060) — 엔진이 그룹 반복 실행/동적 종목 수로 처리.
        "ranking_quantile_groups": strategy.ranking_quantile_groups,
        "ranking_group_cap": strategy.ranking_group_cap,
        # 복합 순위 합산(FR-BT-063) — 엔진이 구성 지표별 백분위 순위를 동일 가중 평균한다.
        "ranking_components": (
            [c.model_dump() for c in strategy.ranking_components]
            if strategy.ranking_components else None
        ),
        "max_positions_pct": strategy.max_positions_pct,
        "execution_timing": strategy.execution_timing,
        # 12-1 모멘텀·변동성 역비중·시장 국면(v16.14).
        "ranking_skip_days": strategy.ranking_skip_days,
        "ranking_accumulation_days": strategy.ranking_accumulation_days,
        "ranking_entry_delay_days": strategy.ranking_entry_delay_days,
        "ranking_expiry_days": strategy.ranking_expiry_days,
        "max_position_weight_pct": strategy.max_position_weight_pct,
        "max_sector_weight_pct": strategy.max_sector_weight_pct,
        "universe_market_cap_top_n": strategy.universe_market_cap_top_n,
        "universe_liquidity_exclude_bottom_pct": strategy.universe_liquidity_exclude_bottom_pct,
        "universe_liquidity_lookback_days": strategy.universe_liquidity_lookback_days,
        "universe_market_cap_exclude_bottom_pct": strategy.universe_market_cap_exclude_bottom_pct,
        "universe_exclude_loss_making": strategy.universe_exclude_loss_making,
        "universe_market_cap_keep_bottom_pct": strategy.universe_market_cap_keep_bottom_pct,
        "universe_exclude_quarterly_loss_making": strategy.universe_exclude_quarterly_loss_making,
        "universe_exclude_foreign_companies": strategy.universe_exclude_foreign_companies,
        "universe_exclude_administrative_issues": strategy.universe_exclude_administrative_issues,
        "allocation_type": strategy.allocation_type,
        "allocation_lookback_days": strategy.allocation_lookback_days,
        # 경쟁 격차 1차(v16.28) — 값 대기(회차·비율 미정)인 설정은 싣지 않는다(되묻기가 채운 뒤에 실린다).
        "target_weights": strategy.target_weights if strategy.allocation_type == "fixed" else None,
        "rebalance_threshold_pct": strategy.rebalance_threshold_pct,
        "min_holding_days": strategy.min_holding_days,
        "stop_cooldown_days": strategy.stop_cooldown_days,
        "trailing_stop_activation_pct": strategy.trailing_stop_activation_pct,
        "entry_limit_pct": strategy.entry_limit_pct,
        "exit_limit_pct": strategy.exit_limit_pct,
        "volatility_breakout_k": strategy.volatility_breakout_k,
        "entry_tranches": (strategy.entry_tranches.to_request()
                           if strategy.entry_tranches and strategy.entry_tranches.is_complete() else None),
        "partial_take_profits": ([p.to_request() for p in strategy.partial_take_profits if p.is_complete()]
                                 or None),
        "position_sizing": (strategy.position_sizing.to_request()
                            if strategy.position_sizing and strategy.position_sizing.is_complete() else None),
        "cash_asset": strategy.cash_asset,
        "absolute_momentum_threshold_pct": strategy.absolute_momentum_threshold_pct,
        # 전술 자산배분(v16.29) — 자산 목록이 다 있을 때만 싣고, 보유 수는 자산 수 전체다.
        "taa": (strategy.taa.to_request() if strategy.taa and strategy.taa.is_complete() else None),
        # 매크로 조건 필터(v16.31) — 완결된 조건만 싣는다(값 대기는 되묻기가 채운 뒤에 실린다).
        "macro_filters": ([m.to_request() for m in MacroFilter.executable(strategy.macro_filters)] or None),
        # 값 대기(기간·비율 미정)인 국면 필터는 싣지 않는다 — 되묻기가 채운 뒤에 실린다.
        "market_regime": (
            strategy.market_regime.to_request()
            if strategy.market_regime and strategy.market_regime.is_complete() else None
        ),
        # 계절 필터·목표 변동성(v16.25) — 목표 값이 정해지기 전(값 대기)에는 싣지 않는다.
        "seasonal_months": strategy.seasonal_months,
        "target_volatility_pct": (
            strategy.volatility_target.target_pct
            if strategy.volatility_target and strategy.volatility_target.is_complete() else None
        ),
    }

    if strategy.taa is not None and strategy.taa.is_complete():
        risk["max_positions"] = len(strategy.taa.symbols())
        risk["ranking_enabled"] = True
    # universe 리스트 → universe_id 문자열 변환
    # ["KOSDAQ"] → "kosdaq", ["KOSPI", "KOSDAQ"] → "kospi_kosdaq", ["KOSPI200"] → "kospi200"
    universe_id = "_".join(m.lower() for m in sorted(strategy.universe)) if strategy.universe else "kospi200"

    # 지정 종목 표시용 이름 해석(코드→등록명). 표시 메타데이터일 뿐 엔진은 symbols만 쓴다.
    target_stocks = None
    if target_symbols:
        from stock_analysis.symbol_resolver import resolve_by_symbol

        target_stocks = []
        for code in target_symbols:
            ref = resolve_by_symbol(code)
            target_stocks.append({"symbol": code, "name": ref.name if ref else code})

    return {
        "strategy_id": strategy_id,
        "canonical_strategy_dsl": canonical_strategy_dsl,
        "symbols": symbols,
        "symbol_count": len(symbols) if (resolve_symbols or target_symbols) else _estimate_universe_symbol_count(strategy.universe),
        "symbols_resolved": bool(resolve_symbols or target_symbols),
        # 지정 종목 모드에서는 유니버스/섹터/ETF 테마가 적용되지 않는다 — universe_id=None이면
        # 엔진이 심볼 목록을 그대로 쓴다(PIT 재해석·섹터 필터 미적용).
        "universe_id": None if target_symbols else universe_id,
        "backtest_mode": "single_asset" if target_symbols else "universe",
        "target_stocks": target_stocks,
        # 섹터 제한 — 엔진이 PIT 유니버스 해석 후 심볼을 이 섹터로 필터링한다.
        "sector": None if target_symbols else strategy.sector,
        # ETF 테마/상품명 필터 — universe_id="etf"일 때 엔진이 이름 키워드로 좁힌다.
        "etf_theme": None if target_symbols else strategy.etf_theme,
        # 미국 업종 필터 — 지정 종목 모드에서는 유니버스 자체가 없으므로 싣지 않는다
        # (etf_theme와 동일 규칙).
        "us_industry": None if target_symbols else strategy.us_industry,
        # 업종 제외 필터(v16.24) — 지정 종목 모드에서는 유니버스가 없으므로 싣지 않는다.
        "exclude_sectors": None if target_symbols else strategy.exclude_sectors,
        # 신규 상장 제한 — 엔진이 상장일이 이 구간에 속하는 종목만 남긴다.
        # 지정 종목 모드는 사용자가 종목을 직접 고른 것이므로 적용하지 않는다.
        "listing_from": None if target_symbols else strategy.listing_from,
        "listing_to": None if target_symbols else strategy.listing_to,
        # logic 미지정 시 엔진(SignalEngine.generate_signals)의 기본값은 OR이라
        # entry_signals가 2개 이상이면 명시하지 않으면 "동시에"가 조용히 "또는"으로
        # 실행된다(실측 2026-08-03) — 항상 명시한다.
        "entry": {"conditions": entry_conditions, "logic": strategy.entry_logic},
        "exit": {"conditions": exit_conditions},
        "risk": risk,
        "period": strategy.backtest_period,
        # 명시적 연도 범위가 있으면 엔진이 상대 기간 대신 이 창으로 백테스트한다.
        **({"startDate": strategy.backtest_start_date} if strategy.backtest_start_date else {}),
        **({"endDate": strategy.backtest_end_date} if strategy.backtest_end_date else {}),
        "options": {
            "fee_rate": _percent_to_rate(strategy.fee_rate),
            "slippage_rate": _percent_to_rate(strategy.slippage_rate),
            # 거래세는 사용자가 말한 때만 싣는다 — 키가 없으면 시뮬레이터가 시행일 기준
            # 법정 세율 스케줄을 쓴다(engine/simulator.resolve_cost_rates).
            **(
                {"sell_tax_rate": _percent_to_rate(strategy.sell_tax_rate)}
                if strategy.sell_tax_rate is not None else {}
            ),
            # 거래량 비례 슬리피지(v16.28) — 말한 때만 싣는다(없으면 고정 슬리피지).
            **(
                {"slippage_model": strategy.slippage_model,
                 "slippage_impact_coeff": strategy.slippage_impact_coeff}
                if strategy.slippage_model else {}
            ),
            # 비교 지수(v16.33) — 말한 때만 싣는다(없으면 유니버스에 맞는 기본 지수).
            **({"benchmark": strategy.benchmark} if strategy.benchmark else {}),
        },
    }
