"""
DataResolver — 임기응변 데이터 해결 엔진.

백테스트 실행 시 전략 조건에 필요한 데이터가 DataFrame에 없으면,
API 조회 · 기존 컬럼 계산 등으로 즉시 보충하고 모든 과정을 로그로 남긴다.
"""

import logging
import time
from typing import Dict, List, Any, Optional, Tuple

import numpy as np
import pandas as pd
import polars as pl

from .indicator_columns import (
    GAP_COLUMN,
    TRADING_VALUE_SMA_RE as _TV_SMA_RE,
    bollinger_bandwidth_column,
    bollinger_squeeze_column,
    high_ratio_column,
    ma_slope_column,
    trading_value_sma_col,
)
from .signals import FUNDAMENTAL_CIDS, FUNDAMENTAL_LABELS

logger = logging.getLogger(__name__)


class ResolutionLog:
    """해결 과정 로그 항목."""
    def __init__(self, level: str, message: str):
        self.level = level  # INFO, WARN, ERROR, SUCCESS
        self.message = message

    def to_dict(self) -> Dict[str, str]:
        return {"level": self.level, "message": self.message}


# ── 조건 ID → 필요한 컬럼 매핑 ───────────────────────────────────────────
# 각 조건이 signal evaluation에서 참조하는 컬럼을 정의.
# 파라미터에 따라 동적으로 결정되는 컬럼은 _get_required_columns에서 처리.

FUNDAMENTAL_IDS = set(FUNDAMENTAL_CIDS)

# 기술적 지표: IndicatorEngine이 계산해야 할 것들
TECHNICAL_IDS = {
    'ma_crossover', 'rsi', 'ema', 'macd', 'stochastic',
    'cci', 'adx', 'bollinger_bands', 'volume_spike', 'volume_ratio', 'trading_value_ratio', 'breakout',
    'williams_r', 'mfi', 'roc', 'disparity', 'vwap', 'relative_return', 'market_index_return',
    'bollinger_bandwidth', 'bollinger_squeeze', 'ma_rising', 'ma_falling', 'high_52w_ratio', 'gap',
}

# 계산 가능한 파생 지표
COMPUTABLE_IDS = {'trading_value', 'per', 'pbr'}


def _collect_all_conditions(group: Optional[Dict]) -> List[Dict]:
    """조건 그룹에서 모든 리프 조건을 재귀적으로 수집."""
    if not group:
        return []
    result = []
    for c in group.get('conditions', []):
        if 'conditions' in c:
            result.extend(_collect_all_conditions(c))
        else:
            result.append(c)
    return result


def _get_required_columns(cond: Dict) -> List[str]:
    """조건 하나가 signal evaluation에서 참조하는 컬럼 이름 목록.

    다중 타임프레임(v16.29): 주봉·월봉 조건은 지표 엔진이 `<열>__weekly` 같은 이름으로 싣는다 —
    일봉 이름으로 찾으면 늘 '미해결'로 찍힌다(2026-09-23 스모크 실측). 캔들 패턴 열도 지표 엔진 산출이다.
    """
    from engine.indicators import timeframe_column, timeframe_of

    tf = timeframe_of(cond.get('params') or {})
    cols = _get_required_columns_base(cond)
    return [timeframe_column(c, tf) for c in cols] if tf else cols


def _get_required_columns_base(cond: Dict) -> List[str]:
    cid = cond.get('id', '')
    p = cond.get('params', {})

    if cid == 'candle_pattern':
        return [f"candle_{p.get('pattern')}"]
    if cid == 'ma_crossover':
        short = p.get('shortMA', p.get('short_period', p.get('short', 5)))
        long_ = p.get('longMA', p.get('long_period', p.get('long', 20)))
        return [f'close_{short}_sma', f'close_{long_}_sma']
    elif cid == 'rsi':
        period = p.get('period', p.get('rsi_period', 14))
        return [f'rsi_{period}']
    elif cid == 'ema':
        short_p = p.get('shortPeriod', p.get('short'))
        long_p = p.get('longPeriod', p.get('long'))
        if short_p is not None and long_p is not None:
            return [f'close_{int(short_p)}_ema', f'close_{int(long_p)}_ema']
        period = p.get('period', 20)
        return [f'close_{period}_ema', 'close']
    elif cid == 'macd':
        return ['macd', 'macds']
    elif cid == 'stochastic':
        return ['kdjk', 'kdjd']
    elif cid == 'cci':
        period = p.get('period', 14)
        return [f'cci_{period}']
    elif cid == 'adx':
        return ['adx']
    elif cid == 'williams_r':
        period = p.get('period', 14)
        return [f'wr_{period}']
    elif cid == 'mfi':
        period = p.get('period', 14)
        return [f'mfi_{period}']
    elif cid == 'roc':
        period = p.get('period', 12)
        return [f'close_{period}_roc']
    elif cid == 'disparity':
        period = p.get('period', 20)
        return [f'disparity_{period}']
    elif cid == 'bollinger_bandwidth':
        return [bollinger_bandwidth_column(p)]
    elif cid == 'bollinger_squeeze':
        return [bollinger_squeeze_column(p)]
    elif cid in ('ma_rising', 'ma_falling'):
        return [ma_slope_column(cid, p)]
    elif cid == 'high_52w_ratio':
        return [high_ratio_column(p)]
    elif cid == 'gap':
        return [GAP_COLUMN]
    elif cid == 'vwap':
        period = p.get('period', 20)
        return [f'vwap_{period}']
    elif cid == 'relative_return':
        period = p.get('period', 60)
        return [f'relative_return_{period}']
    elif cid == 'market_index_return':
        from engine.market_index import market_index_return_column
        return [market_index_return_column(str(p.get('index')), int(p.get('period') or 0))]
    elif cid == 'bollinger_bands':
        cols = ['boll_ub', 'boll_lb', 'close']
        if p.get('band') == 'middle':
            cols.append(f"close_{p.get('period', 20)}_sma")   # 밴드 지정 중심선(v16.39)
        return cols
    elif cid == 'volume_spike':
        period = p.get('period', 20)
        return ['obv', f'obv_{period}_sma']
    elif cid == 'volume_ratio':
        period = p.get('period', 20)
        return ['volume', f'volume_{period}_prev_sma']
    elif cid == 'trading_value_ratio':
        period = p.get('period', 20)
        return ['close', 'volume', f'trading_value_{period}_prev_sma']
    elif cid == 'breakout':
        period = p.get('lookbackPeriod', 20)
        if p.get('priceBasis') == 'close':   # 종가 기준 돌파(v16.44)
            return [f'close_{period}_max', f'close_{period}_min']
        return [f'high_{period}_max', f'low_{period}_min']
    elif cid == 'trading_value':
        # 평균 기간(v16.14) — 'N일 평균 거래대금'. 미지정은 종전 20일.
        return [trading_value_sma_col(p.get('period'))]  # fallback: close, volume
    elif cid in FUNDAMENTAL_IDS:
        return [cid]
    elif cid in ('ai_model', 'ai_drop_model'):
        return ['ai_score'] if cid == 'ai_model' else ['ai_drop_score']
    elif cid in ('price_level', 'price'):
        return ['close']
    elif cid == 'price_limit_exit':
        return ['close']
    return []


class DataResolver:
    """
    전략 조건에 필요한 데이터 컬럼이 DataFrame에 없으면 즉시 해결한다.

    해결 전략:
    1. 기술적 지표 → IndicatorEngine이 이미 계산했어야 함. 없으면 에러 로그.
    2. 펀더멘털 (per/pbr/roe_or_gpa/debt_ratio) → fundamental_fetcher로 즉시 보충.
    3. market_cap → KRX/Naver API로 시가총액 조회.
    4. trading_value_20_sma → close * volume 20일 이동평균으로 직접 계산.
    5. per/pbr → eps/bps가 있으면 close에서 직접 계산.
    """

    def __init__(self):
        self._logs: List[ResolutionLog] = []

    def _log(self, level: str, message: str):
        self._logs.append(ResolutionLog(level, message))
        # WARN → warning, SUCCESS → info for Python logging
        py_level = {"WARN": "warning", "SUCCESS": "info"}.get(level, level.lower())
        log_fn = getattr(logger, py_level, logger.info)
        log_fn(f"[DataResolver] {message}")

    def resolve(
        self,
        symbol: str,
        df_pl: pl.DataFrame,
        entry_group: Optional[Dict],
        exit_group: Optional[Dict],
    ) -> Tuple[pl.DataFrame, List[Dict[str, str]]]:
        """
        전략 조건에 필요한 모든 데이터를 확인하고 누락분을 해결한다.

        Returns:
            (enriched_df, resolution_logs)
        """
        self._logs = []

        # 1. 모든 조건에서 필요한 컬럼 수집
        all_conditions = _collect_all_conditions(entry_group) + _collect_all_conditions(exit_group)
        if not all_conditions:
            return df_pl, []

        existing_cols = set(df_pl.columns)
        needed_map: Dict[str, List[Dict]] = {}  # column → [conditions that need it]

        for cond in all_conditions:
            for col in _get_required_columns(cond):
                needed_map.setdefault(col, []).append(cond)

        # 2. 누락 컬럼 식별
        missing_cols = {col for col in needed_map if col not in existing_cols}

        # 컬럼이 존재하지만 전부 null인 경우도 "누락"으로 처리
        for col in needed_map:
            if col in existing_cols and col not in missing_cols:
                try:
                    if df_pl[col].is_null().all():
                        missing_cols.add(col)
                except Exception:
                    pass

        if not missing_cols:
            self._log("INFO", f"[{symbol}] 모든 데이터 컬럼 확인 완료 — 추가 조회 불필요")
            return df_pl, [l.to_dict() for l in self._logs]

        self._log("INFO", f"[{symbol}] 누락 데이터 감지: {', '.join(sorted(missing_cols))}")

        # 3. 해결 시도
        df_pl = self._resolve_trading_value(symbol, df_pl, missing_cols)
        df_pl = self._resolve_fundamentals(symbol, df_pl, missing_cols)
        df_pl = self._resolve_market_cap(symbol, df_pl, missing_cols)
        df_pl = self._resolve_computable_ratios(symbol, df_pl, missing_cols)
        df_pl = self._resolve_dividend_metrics(symbol, df_pl, missing_cols)

        # 4. 최종 미해결 항목 보고
        still_missing = {col for col in missing_cols if col not in df_pl.columns or self._is_all_null(df_pl, col)}
        if still_missing:
            # 조건 ID로 변환하여 사용자 친화적 메시지 생성
            cond_labels = {**FUNDAMENTAL_LABELS, 'trading_value_20_sma': '거래대금(20일평균)'}
            readable = [cond_labels.get(c, c) for c in sorted(still_missing)]
            self._log("WARN", f"[{symbol}] 미해결 데이터: {', '.join(readable)} — 검증 불가로 해당 종목은 이 필터에서 제외됩니다")

        return df_pl, [l.to_dict() for l in self._logs]

    # ── 해결 전략 구현 ──────────────────────────────────────────────────

    def _resolve_trading_value(self, symbol: str, df_pl: pl.DataFrame, missing: set) -> pl.DataFrame:
        """trading_value_{N}_sma: close * volume의 N일 이동평균으로 계산(종전 N=20 고정)."""
        cols = sorted(c for c in missing if _TV_SMA_RE.fullmatch(c))
        for col in cols:
            df_pl = self._resolve_trading_value_col(symbol, df_pl, missing, col)
        return df_pl

    def _resolve_trading_value_col(self, symbol: str, df_pl: pl.DataFrame, missing: set,
                                   col: str) -> pl.DataFrame:
        window = int(_TV_SMA_RE.fullmatch(col).group(1))

        if 'close' not in df_pl.columns or 'volume' not in df_pl.columns:
            self._log("ERROR", f"[{symbol}] 거래대금 계산 불가 — close/volume 컬럼 없음")
            return df_pl

        self._log("INFO", f"[{symbol}] 거래대금({window}일평균) 계산 중 — close × volume → {window}일 SMA")
        try:
            pdf = df_pl.to_pandas()
            tv = pdf['close'].astype(float) * pdf['volume'].astype(float)
            tv_sma = tv.rolling(window=window, min_periods=1).mean()
            df_pl = df_pl.with_columns(
                pl.Series(col, tv_sma.values)
            )
            missing.discard(col)
            self._log("SUCCESS", f"[{symbol}] 거래대금({window}일평균) 계산 완료 ✓")
        except Exception as e:
            self._log("ERROR", f"[{symbol}] 거래대금 계산 실패: {e}")

        return df_pl

    def _resolve_fundamentals(self, symbol: str, df_pl: pl.DataFrame, missing: set) -> pl.DataFrame:
        """연간 펀더멘털(roe/부채비율/roa/유동비율/성장률…)과 per/pbr/psr를 즉시 보충."""
        from .fundamental_fetcher import (
            fetch_fundamentals, enrich_ohlcv_with_fundamentals, ANNUAL_FUNDAMENTAL_KEYS,
        )
        resolvable = set(ANNUAL_FUNDAMENTAL_KEYS) | {'per', 'pbr', 'psr', 'eps', 'bps'}
        needed_fund = missing & resolvable
        if not needed_fund:
            return df_pl

        readable = [FUNDAMENTAL_LABELS.get(c, c) for c in sorted(needed_fund)]
        self._log("INFO", f"[{symbol}] 펀더멘털 데이터({', '.join(readable)}) 조회 시작...")

        try:
            t0 = time.time()
            fundamentals = fetch_fundamentals(symbol)
            elapsed = time.time() - t0

            if not fundamentals:
                self._log("WARN", f"[{symbol}] 펀더멘털 데이터 조회 실패")
                return df_pl

            self._log("INFO", f"[{symbol}] 펀더멘털 원시 데이터 수신 ({len(fundamentals)}개 연도, {elapsed:.1f}s)")

            pdf_enriched = enrich_ohlcv_with_fundamentals(df_pl.to_pandas(), fundamentals)

            enriched_cols = []
            for col in sorted(needed_fund):
                if col in pdf_enriched.columns and pdf_enriched[col].notna().any():
                    df_pl = df_pl.with_columns(pl.Series(col, pdf_enriched[col].values))
                    enriched_cols.append(FUNDAMENTAL_LABELS.get(col, col))
                    missing.discard(col)

            if enriched_cols:
                self._log("SUCCESS", f"[{symbol}] 펀더멘털 보충 완료: {', '.join(enriched_cols)} ✓")
            else:
                self._log("WARN", f"[{symbol}] 펀더멘털 데이터 수신했으나 유효값 없음 (기간 밖이거나 NaN)")

        except Exception as e:
            self._log("ERROR", f"[{symbol}] 펀더멘털 보충 실패: {e}")

        return df_pl

    def _resolve_market_cap(self, symbol: str, df_pl: pl.DataFrame, missing: set) -> pl.DataFrame:
        """market_cap: 상장주식수 × close로 계산 (주식수는 Naver에서 조회)."""
        if 'market_cap' not in missing:
            return df_pl

        self._log("INFO", f"[{symbol}] 시가총액 데이터 조회 시작...")

        shares = self._fetch_shares_outstanding(symbol)
        if shares is None or shares <= 0:
            self._log("WARN", f"[{symbol}] 상장주식수 조회 실패 — 시가총액 계산 불가")
            return df_pl

        try:
            close_arr = df_pl['close'].to_numpy().astype(float)
            # 시가총액 = 종가 × 상장주식수 (억 원 단위)
            market_cap_arr = (close_arr * shares) / 1e8
            df_pl = df_pl.with_columns(
                pl.Series("market_cap", market_cap_arr)
            )
            missing.discard('market_cap')
            self._log("SUCCESS", f"[{symbol}] 시가총액 계산 완료 (상장주식수: {shares:,.0f}주) ✓")
        except Exception as e:
            self._log("ERROR", f"[{symbol}] 시가총액 계산 실패: {e}")

        return df_pl

    def _resolve_computable_ratios(self, symbol: str, df_pl: pl.DataFrame, missing: set) -> pl.DataFrame:
        """per/pbr를 eps/bps + close에서 직접 계산 (fundamental_fetcher 이후 fallback).

        분모가 양수일 때만 계산한다 — 적자(EPS≤0)·자본잠식(BPS≤0)이면 비율이 금융적으로 무의미해
        fundamental_fetcher가 null로 두는 규칙과 같다. parquet은 적자 기업 PER을 null로 저장하므로
        칸이 전부 null인 종목이 여기로 오는데, 음수 분모를 나누면 음수 PER이 'PER ≤ X'·저PER 랭킹을
        통과한다(2026-10-10 적자 318종목 유입, v16.40.0).
        """
        cols = set(df_pl.columns)

        if 'per' in missing and 'eps' in cols:
            try:
                close = df_pl['close'].to_numpy().astype(float)
                eps = df_pl['eps'].to_numpy().astype(float)
                with np.errstate(divide='ignore', invalid='ignore'):
                    per = np.where((eps > 0) & np.isfinite(eps), close / eps, np.nan)
                per[~np.isfinite(per)] = np.nan
                df_pl = df_pl.with_columns(pl.Series("per", per))
                missing.discard('per')
                self._log("SUCCESS", f"[{symbol}] PER 직접 계산 완료 (close ÷ EPS) ✓")
            except Exception as e:
                self._log("ERROR", f"[{symbol}] PER 직접 계산 실패: {e}")

        if 'pbr' in missing and 'bps' in cols:
            try:
                close = df_pl['close'].to_numpy().astype(float)
                bps = df_pl['bps'].to_numpy().astype(float)
                with np.errstate(divide='ignore', invalid='ignore'):
                    pbr = np.where((bps > 0) & np.isfinite(bps), close / bps, np.nan)
                pbr[~np.isfinite(pbr)] = np.nan
                df_pl = df_pl.with_columns(pl.Series("pbr", pbr))
                missing.discard('pbr')
                self._log("SUCCESS", f"[{symbol}] PBR 직접 계산 완료 (close ÷ BPS) ✓")
            except Exception as e:
                self._log("ERROR", f"[{symbol}] PBR 직접 계산 실패: {e}")

        # FCF 수익률(v16.15) — parquet에 컬럼이 없어도 fcf(raw 원)·market_cap(억원)이 있으면
        # 정의 함수(recompute_fcf_yield, PCR과 같은 자리)로 그 자리에서 계산한다.
        if 'fcf_yield' in missing and {'market_cap', 'fcf'} <= cols:
            try:
                from .fundamental_fetcher import recompute_fcf_yield
                pdf = recompute_fcf_yield(df_pl.select(['market_cap', 'fcf']).to_pandas())
                df_pl = df_pl.with_columns(pl.Series("fcf_yield", pdf["fcf_yield"].to_numpy()))
                missing.discard('fcf_yield')
                self._log("SUCCESS", f"[{symbol}] FCF 수익률 직접 계산 완료 (FCF ÷ 시가총액) ✓")
            except Exception as e:
                self._log("ERROR", f"[{symbol}] FCF 수익률 직접 계산 실패: {e}")

        # POR(v16.57) — 시가총액(억원)·연간 영업이익(ebit, 억원)으로 그 자리에서 계산한다(parquet 컬럼 없음).
        if 'por' in missing and {'market_cap', 'ebit'} <= cols:
            try:
                from .fundamental_fetcher import recompute_por
                pdf = recompute_por(df_pl.select(['market_cap', 'ebit']).to_pandas())
                df_pl = df_pl.with_columns(pl.Series("por", pdf["por"].to_numpy()))
                missing.discard('por')
                self._log("SUCCESS", f"[{symbol}] POR 직접 계산 완료 (시가총액 ÷ 연간 영업이익) ✓")
            except Exception as e:
                self._log("ERROR", f"[{symbol}] POR 직접 계산 실패: {e}")

        # PGPR(v16.58) — PSR ÷ 연간 매출총이익률로 그 자리에서 계산한다(parquet 컬럼 없음).
        if 'pgpr' in missing and {'psr', 'gross_margin'} <= cols:
            try:
                from .fundamental_fetcher import recompute_pgpr
                pdf = recompute_pgpr(df_pl.select(['psr', 'gross_margin']).to_pandas())
                df_pl = df_pl.with_columns(pl.Series("pgpr", pdf["pgpr"].to_numpy()))
                missing.discard('pgpr')
                self._log("SUCCESS", f"[{symbol}] PGPR 직접 계산 완료 (PSR ÷ 매출총이익률) ✓")
            except Exception as e:
                self._log("ERROR", f"[{symbol}] PGPR 직접 계산 실패: {e}")

        # 자산성장률·발생액 비율(v16.25) — 총자산(자본총계×(1+부채비율/100))·순이익·영업현금흐름이 있으면
        # 그 자리에서 계산한다(정의 함수는 fundamental_fetcher — FCF 수익률과 같은 자리).
        if 'asset_growth' in missing and {'total_equity', 'debt_ratio', 'date'} <= cols:
            try:
                from .fundamental_fetcher import recompute_asset_growth
                pdf = recompute_asset_growth(df_pl.select(['date', 'total_equity', 'debt_ratio']).to_pandas())
                df_pl = df_pl.with_columns(pl.Series("asset_growth", pdf["asset_growth"].to_numpy()))
                missing.discard('asset_growth')
                self._log("SUCCESS", f"[{symbol}] 자산성장률 직접 계산 완료 (총자산 1년 전 대비) ✓")
            except Exception as e:
                self._log("ERROR", f"[{symbol}] 자산성장률 직접 계산 실패: {e}")

        if 'accruals_ratio' in missing and {'total_equity', 'debt_ratio', 'net_income',
                                           'operating_cf_amount'} <= cols:
            try:
                from .fundamental_fetcher import recompute_accruals_ratio
                pdf = recompute_accruals_ratio(df_pl.select(
                    ['total_equity', 'debt_ratio', 'net_income', 'operating_cf_amount']).to_pandas())
                df_pl = df_pl.with_columns(pl.Series("accruals_ratio", pdf["accruals_ratio"].to_numpy()))
                missing.discard('accruals_ratio')
                self._log("SUCCESS", f"[{symbol}] 발생액 비율 직접 계산 완료 ((순이익−영업현금흐름)÷총자산) ✓")
            except Exception as e:
                self._log("ERROR", f"[{symbol}] 발생액 비율 직접 계산 실패: {e}")

        # 시가총액/NCAV 비율(v16.27) — parquet의 ncav(원, DART 백필)와 일별 시가총액으로 계산.
        if 'ncav_ratio' in missing and {'market_cap', 'ncav'} <= cols:
            try:
                from .fundamental_fetcher import recompute_ncav_ratio
                pdf = recompute_ncav_ratio(df_pl.select(['market_cap', 'ncav']).to_pandas())
                df_pl = df_pl.with_columns(pl.Series("ncav_ratio", pdf["ncav_ratio"].to_numpy()))
                missing.discard('ncav_ratio')
                self._log("SUCCESS", f"[{symbol}] 시가총액/NCAV 비율 직접 계산 완료 ✓")
            except Exception as e:
                self._log("ERROR", f"[{symbol}] 시가총액/NCAV 비율 직접 계산 실패: {e}")

        # 분기 성장률 6종(v16.27) — 분기 손익 수집분(data/quarterly-earnings)에서 발표일 as-of로 계산.
        from .quarterly_earnings import (
            QUARTERLY_COMPARISON_METRICS, QUARTERLY_GROWTH_METRICS,
            load_quarterly_earnings, quarterly_comparison_series, quarterly_growth_series,
        )
        wanted = [m for m in QUARTERLY_GROWTH_METRICS if m in missing]
        comparisons = [m for m in QUARTERLY_COMPARISON_METRICS if m in missing]
        if (wanted or comparisons) and 'date' in cols:
            quarters = load_quarterly_earnings(symbol)
            if quarters:
                dates = df_pl['date'].to_pandas()
                for metric in wanted:
                    item, mode = QUARTERLY_GROWTH_METRICS[metric]
                    ser = quarterly_growth_series(quarters, item, mode, dates)
                    if ser.notna().any():
                        df_pl = df_pl.with_columns(pl.Series(metric, ser.to_numpy()))
                        missing.discard(metric)
                        self._log("SUCCESS", f"[{symbol}] {metric} 직접 계산 완료 (분기 손익 {mode.upper()}) ✓")
                for metric in comparisons:
                    item, mode = QUARTERLY_COMPARISON_METRICS[metric]
                    ser = quarterly_comparison_series(quarters, item, mode, dates)
                    if ser.notna().any():
                        df_pl = df_pl.with_columns(pl.Series(metric, ser.to_numpy()))
                        missing.discard(metric)
                        self._log("SUCCESS", f"[{symbol}] {metric} 직접 비교 완료 (분기 손익 {mode.upper()}) ✓")

        # F-score(v16.26) — 9항목 재료가 전부 있을 때만 계산(부분 점수 금지).
        if 'f_score' in missing:
            from .fundamental_fetcher import F_SCORE_COLUMNS, recompute_f_score
            if set(F_SCORE_COLUMNS) <= cols:
                try:
                    pdf = recompute_f_score(df_pl.select(list(F_SCORE_COLUMNS)).to_pandas())
                    df_pl = df_pl.with_columns(pl.Series("f_score", pdf["f_score"].to_numpy()))
                    missing.discard('f_score')
                    self._log("SUCCESS", f"[{symbol}] F-score 직접 계산 완료 (9항목, 전년 대비) ✓")
                except Exception as e:
                    self._log("ERROR", f"[{symbol}] F-score 직접 계산 실패: {e}")

        return df_pl

    def _resolve_dividend_metrics(self, symbol: str, df_pl: pl.DataFrame, missing: set) -> pl.DataFrame:
        """배당수익률/배당성향을 기존 dividends 컬럼(ex-date별 주당 현금배당)에서 계산.

        parquet에 dividends는 백필됐으나 메트릭 컬럼이 없는 경우(메트릭 도입 전 백필)의
        폴백. dividends 자체가 없으면 계산 불가 — fail-closed로 남겨 커버리지 로그가 고지한다.
        """
        needed = missing & {"dividend_yield", "payout_rate", "dividend_growth", "dividend_streak_years"}
        if not needed or "dividends" not in df_pl.columns:
            return df_pl

        from .dividends import (
            trailing_dividend_yield, dividend_payout_ratio, dividend_growth_yoy,
            dividend_streak_years,
        )

        try:
            pdf = df_pl.to_pandas()
            div = pdf["dividends"].astype(float)
            if "dividend_yield" in needed:
                y = trailing_dividend_yield(pdf["close"].astype(float), div)
                df_pl = df_pl.with_columns(pl.Series("dividend_yield", y.to_numpy()))
                missing.discard("dividend_yield")
                self._log("SUCCESS", f"[{symbol}] 배당수익률 계산 완료 (TTM 배당 ÷ 종가) ✓")
            if "dividend_growth" in needed:
                g = dividend_growth_yoy(div)
                df_pl = df_pl.with_columns(pl.Series("dividend_growth", g.to_numpy()))
                missing.discard("dividend_growth")
                self._log("SUCCESS", f"[{symbol}] 배당성장률 계산 완료 (TTM 배당 전년 대비) ✓")
            if "payout_rate" in needed and "eps" in pdf.columns:
                p = dividend_payout_ratio(div, pdf["eps"].astype(float))
                df_pl = df_pl.with_columns(pl.Series("payout_rate", p.to_numpy()))
                missing.discard("payout_rate")
                self._log("SUCCESS", f"[{symbol}] 배당성향 계산 완료 (TTM 배당 ÷ EPS) ✓")
            if "dividend_streak_years" in needed and "date" in pdf.columns:
                s = dividend_streak_years(div, pdf["date"])
                df_pl = df_pl.with_columns(pl.Series("dividend_streak_years", s.to_numpy()))
                missing.discard("dividend_streak_years")
                self._log("SUCCESS", f"[{symbol}] 연속 배당 연수 계산 완료 (달력 연도 연속) ✓")
        except Exception as e:
            self._log("ERROR", f"[{symbol}] 배당 메트릭 계산 실패: {e}")

        return df_pl

    # ── 유틸리티 ────────────────────────────────────────────────────────

    @staticmethod
    def _is_all_null(df_pl: pl.DataFrame, col: str) -> bool:
        try:
            return col not in df_pl.columns or df_pl[col].is_null().all()
        except Exception:
            return True

    @staticmethod
    def _fetch_shares_outstanding(symbol: str) -> Optional[int]:
        """상장주식수를 Naver에서 조회(못 구하면 None)."""
        # 1순위: Naver Finance 메인페이지에서 상장주식수 파싱
        try:
            import requests
            from bs4 import BeautifulSoup
            url = f"https://finance.naver.com/item/main.naver?code={symbol}"
            headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}
            resp = requests.get(url, headers=headers, timeout=10)
            if resp.status_code == 200:
                soup = BeautifulSoup(resp.text, "html.parser")
                # "상장주식수" 텍스트를 포함하는 td 옆의 값
                for td in soup.find_all("td"):
                    text = td.get_text(strip=True)
                    if "상장주식수" in text:
                        # 같은 행의 다음 td에서 숫자 추출
                        next_td = td.find_next_sibling("td")
                        if next_td:
                            num_text = next_td.get_text(strip=True).replace(",", "").replace("주", "")
                            return int(num_text)
                # 대안: "aside" 영역의 시가총액/주식수 정보
                # em.stock_market_total → 상장주식수
                for em in soup.find_all("em"):
                    eid = em.get("id", "")
                    if "stock_info" in eid or "listed" in eid:
                        num_text = em.get_text(strip=True).replace(",", "")
                        if num_text.isdigit():
                            return int(num_text)
        except Exception as e:
            logger.debug("[%s] Naver shares fetch failed: %s", symbol, e)

        # pykrx 대체 조회는 두지 않는다(2026-12-04). pykrx는 import 순간 KRX 세션 접속·로그인(요청당 최대 15초)을
        # 하며 그동안 import 잠금을 쥐어 Phase1 스레드가 줄 선다(스택으로 확인). 조회 값도 '오늘'의 상장주식수라
        # 과거 시총의 근사일 뿐이다. 못 구하면 시가총액 미상으로 둔다(호출부가 경고·제외).
        return None
