import contextlib
import threading
import os
import polars as pl
import pandas as pd
import numpy as np
from typing import Dict, List, Any, Optional

# Import refactored modules
from engine.loader import DataLoader
from engine.indicators import IndicatorEngine
from engine.signals import SignalEngine, FUNDAMENTAL_LABELS
from engine.simulator import (
    Simulator, applied_trading_costs, regime_condition_args, resolve_cost_rates, resolve_slippage_rate,
)
from engine.contributions import contribution_settings, withdrawal_settings
from engine.result_handler import ResultHandler
from engine.data_resolver import DataResolver
from engine.prep_cache import SymbolPrepCache
from engine.phase1 import date_key
from engine import phase1 as _phase1
from engine import phase1_pool as _phase1_pool
from engine import trade_reason as tr
from engine import universe_prefilters as _prefilters
from engine import result_warnings as rw
from engine import universe_pit
from engine import macro_data as _macro
from engine import data_coverage


def _composite_ranking_components(risk_params: Dict[str, Any]) -> List[Dict[str, Any]]:
    """복합 순위 합산(FR-BT-063)의 구성 지표 목록. ranking_metric='composite'가 아니거나
    구성 지표가 2개 미만이면 빈 리스트(합산이 성립하지 않는다 — 단일 지표는 기존 분기)."""
    if risk_params.get('ranking_metric') != 'composite':
        return []
    comps = [
        c for c in (risk_params.get('ranking_components') or [])
        if isinstance(c, dict) and c.get('metric')
    ]
    return comps if len(comps) >= 2 else []


# 리밸런싱 주기의 한국어 정본 템플릿 — 매수 사유에 인자로 꽂힌다.
_REBAL_PERIOD_TEMPLATES = {
    'daily': tr.REBAL_PERIOD_DAILY, 'weekly': tr.REBAL_PERIOD_WEEKLY,
    'monthly': tr.REBAL_PERIOD_MONTHLY, 'bimonthly': tr.REBAL_PERIOD_BIMONTHLY,
    'quarterly': tr.REBAL_PERIOD_QUARTERLY, 'yearly': tr.REBAL_PERIOD_YEARLY,
}
_CONTRIBUTION_PERIOD_TEMPLATES = {**_REBAL_PERIOD_TEMPLATES, 'semiannual': tr.REBAL_PERIOD_SEMIANNUAL}


def _composite_ranking_label_segment(components: List[Dict[str, Any]], default_lookback=None) -> Dict[str, Any]:
    """복합 순위 라벨의 구조화 표현 — '복합 순위(ROE 높은·PER 낮은)'."""
    parts = []
    for c in components:
        m = str(c.get('metric'))
        lookback = int(c.get('lookback_days') or default_lookback or 60)
        if m == 'return':
            skip = int(c.get('skip_days') or 0)
            name = (tr.part(tr.COMPOSITE_RETURN_SKIP_METRIC, lookback, skip) if skip
                    else tr.part(tr.COMPOSITE_RETURN_METRIC, lookback))
        elif m == 'relative_return':
            name = tr.part(tr.COMPOSITE_RELATIVE_RETURN_METRIC, lookback)
        elif m == 'volatility':
            name = tr.part(tr.COMPOSITE_VOLATILITY_METRIC, lookback)
        else:
            name = tr.part(FUNDAMENTAL_LABELS.get(m, m))
        bottom = c.get('direction') == 'bottom'
        parts.append([tr.part(tr.COMPOSITE_COMPONENT_LOW if bottom else tr.COMPOSITE_COMPONENT_HIGH, name)])
    return tr.part(tr.COMPOSITE_RANK, tr.join(parts, [tr.SEP_MID_DOT]))


def _composite_ranking_label(components: List[Dict[str, Any]], default_lookback=None) -> str:
    """매수 사유·그룹 라벨용 한글 표기 — '복합 순위(ROE 높은·PER 낮은)'."""
    return tr.render_kr([_composite_ranking_label_segment(components, default_lookback)])

def _ai_signals_enabled() -> bool:
    """AI 예측 신호(ai_model/ai_drop_model) 실행 허용 여부. 운영 스위치(기본 ON).

    기능을 꺼둔 배포에서 파싱·캐시 등 다른 경로로 AI 신호가 흘러 들어와도
    엔진이 최종 관문에서 즉시 거절하게 한다(AI_SIGNALS_ENABLED=0).
    """
    return os.environ.get("AI_SIGNALS_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")


def _ai_model_meta() -> dict:
    """라이브 AI 모델 메타(model/v3 → v2). 없거나 깨졌으면 빈 dict."""
    import json
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # project root
    for ver in ('v3', 'v2'):
        meta_path = os.path.join(base, 'model', ver, 'model_meta.json')
        if os.path.exists(meta_path):
            try:
                with open(meta_path) as f:
                    return json.load(f) or {}
            except (ValueError, OSError):
                return {}
    return {}


def _ai_model_train_end() -> str | None:
    """라이브 AI 모델 메타의 학습 종료일(train_end). 없으면 None. (감사 H7)"""
    val = _ai_model_meta().get('train_end')
    return str(val) if val else None


def _ai_model_val_end(meta: dict | None = None) -> str | None:
    """검증 구간 종료일 — 'val_range': "2023-01-21 ~ 2024-07-01" 형식의 뒤쪽 날짜.
    임계값 보정·조기종료가 이 구간으로 정해지므로 학습 구간과 같은 인샘플이다."""
    val = (meta if meta is not None else _ai_model_meta()).get('val_range')
    if not val or '~' not in str(val):
        return None
    end = str(val).split('~')[-1].strip()
    return end or None


def _max_indicator_period(*groups) -> int:
    """전략 조건들이 참조하는 최대 지표 기간(거래일). warm-up 산정용(H6).

    고정 400일 warm-up은 200일 초과 지표(예: 300일 MA)의 초기 구간을 NaN으로
    만들어 요청 기간에 따라 신호가 조용히 달라지게 했다. 조건에서 실제 최대
    기간을 뽑아 warm-up을 동적으로 늘린다.
    """
    max_p = 0

    def _visit(group):
        nonlocal max_p
        if not group:
            return
        for c in group.get('conditions', []):
            if 'conditions' in c:
                _visit(c)
                continue
            p = c.get('params') or {}
            cid = c.get('id')
            cands = []
            if cid == 'ma_crossover':
                cands = [p.get('shortMA', p.get('short_period', p.get('short', 5))),
                         p.get('longMA', p.get('long_period', p.get('long', 20)))]
            elif cid == 'ema':
                cands = [p.get('shortPeriod', p.get('short')),
                         p.get('longPeriod', p.get('long')), p.get('period', 20)]
            elif cid == 'rsi':
                cands = [p.get('period', p.get('rsi_period', 14))]
            elif cid == 'cci':
                cands = [p.get('period', 14)]
            elif cid == 'williams_r':
                cands = [p.get('period', 14)]
            elif cid == 'mfi':
                cands = [p.get('period', 14)]
            elif cid == 'roc':
                cands = [p.get('period', 12)]
            elif cid == 'disparity':
                cands = [p.get('period', 20)]
            elif cid == 'bollinger_bandwidth':
                cands = [p.get('period', 20)]
            elif cid == 'bollinger_squeeze':
                cands = [int(p.get('period', 20)) + int(p.get('lookbackPeriod') or 0) + int(p.get('withinDays') or 0)]
            elif cid in ('ma_rising', 'ma_falling'):
                cands = [int(p.get('period') or 0) + int(p.get('days') or 0)]
            elif cid == 'high_52w_ratio':
                cands = [p.get('period', 252)]
            elif cid == 'vwap':
                cands = [p.get('period', 20)]
            elif cid == 'bollinger_bands':
                # 밴드 지정(v16.39)의 하단 터치 이력 N거래일만큼 앞 봉이 더 필요하다.
                cands = [int(p.get('period', 20)) + int(p.get('touchLookback') or 0)]
            elif cid == 'volume_spike':
                cands = [p.get('period', 20)]
            elif cid == 'breakout':
                cands = [p.get('lookbackPeriod', 20)]
            elif cid == 'macd':
                # slow + signal (파라미터화 지원, 기본 26+9)
                try:
                    cands = [int(p.get('slowPeriod', 26)) + int(p.get('signalPeriod', 9))]
                except (TypeError, ValueError):
                    cands = [35]
            elif cid == 'stochastic':
                # KDJ 재귀 평활 수렴 여유분 +21
                try:
                    cands = [int(p.get('period', 9)) + 21]
                except (TypeError, ValueError):
                    cands = [30]
            elif cid == 'adx':
                cands = [30]
            for v in cands:
                try:
                    if v is not None:
                        max_p = max(max_p, int(v))
                except (TypeError, ValueError):
                    pass

    for g in groups:
        _visit(g)
    return max_p


# 날짜 키(YYYY-MM-DD 문자열 비교)는 Phase1 모듈이 정본 — 종목별 파이프라인과 같은 규칙을 쓴다.
_date_key = date_key


# 랭킹을 말하지 않은 전략의 후보 우선순위 산정 기간(거래일, v16.3) — 매수 조건 충족 종목이
# 빈 자리보다 많은 날에만 쓰이며, 쓰였으면 경고로 고지한다.
_TIEBREAK_LOOKBACK_DAYS = 60


INVERSE_VOLATILITY_ALLOCATION = 'inverse_volatility'
from engine import portfolio_weights as _pw


def _inverse_volatility_allocation(risk_params: Dict[str, Any]) -> bool:
    """변동성 역비중(v16.14) — 리밸런싱일 목표 종목의 비중을 1/σ(N일)에 비례시킨다."""
    return risk_params.get('allocation_type') == INVERSE_VOLATILITY_ALLOCATION


def _ranking_lookback_max(risk_params: Dict[str, Any]) -> int:
    """가격 기반 랭킹 패널이 읽는 최대 lookback(거래일) — 워밍업 산정용(v16.12).

    랭킹 패널은 워밍업 포함 종가로 계산되므로(phase1.window_boundary_prep), lookback이
    워밍업보다 길면 창 첫날 순위가 여전히 비어 있다. 후보 우선순위(tie-break)도 포함한다.
    """
    cands = [_TIEBREAK_LOOKBACK_DAYS]
    default = risk_params.get('ranking_lookback_days')
    if risk_params.get('ranking_metric') in ('return', 'relative_return', 'volatility'):
        cands.append(default or 60)
    for c in _composite_ranking_components(risk_params) or []:
        if c.get('metric') in ('return', 'relative_return', 'volatility'):
            cands.append(c.get('lookback_days') or default or 60)
    if _inverse_volatility_allocation(risk_params):
        # 변동성 역비중(v16.14)의 변동성 패널도 같은 워밍업 종가로 계산한다.
        cands.append(risk_params.get('allocation_lookback_days'))
    if risk_params.get('allocation_type') in _pw.OPTIMIZER_METHODS:
        cands.append(risk_params.get('allocation_lookback_days') or 60)
    if risk_params.get('ranking_metric') == 'taa':
        from engine.taa import LOOKBACK_DAYS as _taa_lb
        cands.append(_taa_lb)
    out = 0
    for v in cands:
        try:
            out = max(out, int(v))
        except (TypeError, ValueError):
            pass
    return out


def _period_start_for(period_req: str, ref_date: pd.Timestamp) -> Optional[pd.Timestamp]:
    """기간 라벨의 시작일 — 기준일에서 정확히 그 기간 전이다(v16.49, 종전 5Y·10Y·20Y는 달력 연초라 5Y가 4.85년)."""
    if period_req == '6M':
        return ref_date - pd.DateOffset(months=6)
    if period_req in ('1Y', '3Y', '5Y', '10Y', '20Y'):
        return ref_date - pd.DateOffset(years=int(period_req[:-1]))
    return None


class BacktestEngine:
    # 경고는 요청마다 따로 쌓는다 — 공유 엔진을 두 요청이 동시에 쓰면 인스턴스 칸의 경고가 섞였다
    # (2026-11-09 실측: 신호·자산곡선은 같은데 다른 전략의 경고가 결과에 붙음).
    @property
    def warnings(self) -> set:
        local = self.__dict__.setdefault('_warnings_local', threading.local())
        if not hasattr(local, 'value'):
            local.value = set()
        return local.value

    @warnings.setter
    def warnings(self, value: set) -> None:
        local = self.__dict__.setdefault('_warnings_local', threading.local())
        local.value = value

    def __getstate__(self):
        state = self.__dict__.copy()
        state.pop('_warnings_local', None)
        return state

    def __init__(self, data_dir: str = None):
        self.warnings = set()
        
        # Robust path resolution
        if not data_dir:
            base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            project_data_dir = os.path.join(base_dir, "data", "ohlcv")
            local_data_dir = "data/ohlcv"
            data_dir = project_data_dir if os.path.exists(project_data_dir) else local_data_dir
            
        self.loader = DataLoader(data_dir)
        self.indicator_engine = IndicatorEngine()
        self.signal_engine = SignalEngine()
        self.data_resolver = DataResolver()
        self.handler = ResultHandler()
        self.simulator = Simulator()

        # Load AI Engine lazily
        self._ai_engine = None

        # 최적화·워크포워드 세션 동안만 켜지는 Phase1 산출물 캐시(engine/prep_cache.py).
        # None이면 세션 밖(단일 백테스트의 기본 경로).
        self._prep_cache: Optional[SymbolPrepCache] = None

    @contextlib.contextmanager
    def optimization_session(self):
        """최적화·워크포워드처럼 지표(metrics)만 쓰는 백테스트를 반복하는 동안 켜는 세션.

        - 종목별 Phase1 산출물을 재사용한다(같은 날짜 범위 + 같은 구조 파라미터면 적중).
          결과 지표·거래·자산곡선은 세션 유무와 무관하게 동일하다.
        - 결과 화면 전용 부가 산출물(리밸런싱 6주기 비교, FR-BT-064)은 만들지 않는다 —
          시도(trial)마다 버려지는 재시뮬레이션이라 적중 시 남는 시간의 절반이었다.
        중첩 호출은 바깥 세션을 그대로 쓴다. 세션이 끝나면 캐시를 버린다.
        """
        if self._prep_cache is not None:
            yield self._prep_cache
            return
        cache = SymbolPrepCache()
        self._prep_cache = cache
        # Phase1 프로세스 풀이 켜져 있으면 워커들도 같은 세션을 연다(워커별 캐시).
        pool = self._phase1_pool() if self.phase1_pool_active else None
        if pool is not None:
            pool.session("open")
        try:
            yield cache
        finally:
            self._prep_cache = None
            worker_stats = None
            if pool is not None:
                try:
                    worker_stats = pool.session("close")
                except Exception as exc:
                    print(f"[BT-ENGINE] Phase1 풀 세션 종료 실패: {exc}", flush=True)
            print(f"[BT-ENGINE] optimization-session 종료: {cache.stats()}"
                  + (f", workers={worker_stats}" if worker_stats else ""), flush=True)

    @property
    def in_optimization_session(self) -> bool:
        return self._prep_cache is not None

    def _phase1_pool(self):
        """설정상 켜져 있으면 상주 Phase1 프로세스 풀(engine/phase1_pool.py), 아니면 None."""
        try:
            return _phase1_pool.get_pool(self.worker_spec())
        except Exception as exc:  # 풀 기동 실패는 스레드 경로로 조용히 폴백하지 않고 로그로 드러낸다
            print(f"[BT-ENGINE] Phase1 풀 기동 실패 — 스레드 경로로 실행: {exc}", flush=True)
            return None

    @property
    def phase1_pool_active(self) -> bool:
        return _phase1_pool.resolve_worker_count() > 1

    def worker_spec(self) -> Dict[str, Any]:
        """워커 프로세스에서 이 엔진과 같은 엔진을 다시 만들 생성자 kwargs
        (워크포워드 창 병렬, engine/wfa_workers.py). 이 메서드가 있는 엔진만 병렬 대상이다."""
        return {"data_dir": self.loader.data_dir}

    @property
    def ai_engine(self):
        if self._ai_engine is None:
            from ai.ai_engine import AIEngine
            try:
                self._ai_engine = AIEngine()
            except Exception as e:
                print(f"[ERROR] Failed to initialize AIEngine: {e}", flush=True)
                self._ai_engine = "FAILED"
        return None if self._ai_engine == "FAILED" else self._ai_engine

    def calculate_indicators(self, df_pl: pl.DataFrame, conditions: List[Dict[str, Any]]) -> pl.DataFrame:
        """Compatibility method for tests."""
        return self.indicator_engine.calculate(df_pl, conditions)

    @staticmethod
    def _build_rebal_note(rebal_period: str, max_pos, qg_n: int, sel_pct, group_cap=None) -> Dict[str, Any]:
        """랭킹 매수 사유에 붙는 편입 대상 설명 — 선정 방식(분위/비율/상위 K)별 표기.

        rebal_period는 리밸런싱 주기의 한국어 정본 템플릿(tr.REBAL_PERIOD_*)이고, 반환은
        사유 템플릿에 인자로 꽂히는 세그먼트다(주기 미지정이면 빈 리터럴).
        """
        if not rebal_period:
            return tr.literal("")
        period = tr.part(rebal_period)
        if qg_n and qg_n >= 2:
            cap_note = tr.part(tr.REBAL_NOTE_GROUP_CAP, int(group_cap)) if group_cap else tr.literal("")
            return tr.part(tr.REBAL_NOTE_QUANTILE, period, int(qg_n), cap_note)
        if sel_pct:
            return tr.part(tr.REBAL_NOTE_PCT, period, f"{float(sel_pct):g}")
        if max_pos:
            return tr.part(tr.REBAL_NOTE_TOP_N, period, int(max_pos))
        return tr.literal("")

    @staticmethod
    def _resolve_signal_delay(options, risk_params, exec_type) -> int:
        """신호 봉 → 체결 봉 간격(거래일). next_open 분기의 shift 폭이며 기본 1(다음 거래일 시가).

        options.execution_delay_days(프론트 BacktestService가 risk.execution_delay_days를 옵션에
        싣는다) → risk.execution_delay_days 순으로 읽는다. 1 미만·정수 아님은 거절하고, 지연은
        next_open에서만 의미가 있으므로 same_close에 1 초과 값을 주면 조용히 무시하지 않고 거절한다.
        """
        raw = options.get('execution_delay_days')
        if raw is None:
            raw = (risk_params or {}).get('execution_delay_days')
        if raw is None:
            return 1
        try:
            delay = int(raw)
            if delay != float(raw):
                raise ValueError
        except (TypeError, ValueError):
            raise ValueError(f"체결 지연(execution_delay_days)은 정수여야 합니다: {raw!r}")
        if delay < 1:
            raise ValueError(f"체결 지연(execution_delay_days)은 1 이상이어야 합니다: {delay}")
        if exec_type != 'next_open' and delay != 1:
            raise ValueError(
                "체결 지연(execution_delay_days)은 '다음 날 시가 체결'(next_open)에서만 지원합니다"
                f" — execution_type={exec_type}, delay={delay}")
        return delay

    def _market_regime_exposure(self, regime, ext_index, n_pre, delay):
        """시장 국면 필터(v16.14)의 거래일별 목표 노출 비율(0~1) 배열 — 창 구간 길이.

        지수 종가가 ma_period일 단순이동평균 **아래**인 날은 exposure_pct/100, 그 밖(위·같음·
        이동평균이 아직 정의되지 않은 초기 구간)은 1.0이다. 변동성 급등 판정(v16.16,
        triggers에 volatility_spike)은 지수 일간 수익률의 N일 표준편차가 그 값의 직전 1년
        (252거래일) 평균의 volatility_multiple배 **이상**인 날이며, 이동평균 판정과 함께 있으면
        둘 중 하나만 충족해도(OR) 약세일이다. 지수 휴장일과 종목 거래일이
        어긋나는 날은 직전 지수 값을 쓴다(ffill). next_open이면 delay만큼 밀어 체결일에
        전일 판정을 쓴다 — 창 직전 N거래일(ext_index 앞부분)을 붙여 밀므로 창 첫날도 창 직전
        판정을 본다(랭킹 패널과 같은 규칙). 지수 파일이 없으면 None.
        """
        import numpy as np
        from engine.market_index import (
            load_index_frame, INDEX_CLOSE_COL, REGIME_VOL_BASELINE_DAYS, REGIME_VOL_DEFAULT_PERIOD,
        )

        market = str(regime.get('index') or 'KOSPI')
        frame = load_index_frame(market, self.loader.data_dir)
        if frame is None:
            return None
        close = frame.to_pandas().set_index("date")[INDEX_CLOSE_COL].astype(float)
        close.index = pd.DatetimeIndex(close.index)
        triggers = regime.get('triggers') or ['below_ma']
        weak = pd.Series(False, index=close.index)
        if 'below_ma' in triggers:
            ma = close.rolling(int(regime.get('ma_period') or 200)).mean()
            weak |= close < ma                         # NaN 이동평균 → False → 전액 투자
        if 'volatility_spike' in triggers:
            multiple = regime.get('volatility_multiple')
            if not multiple:
                raise ValueError("시장 국면 필터의 변동성 급등 배수(volatility_multiple)가 없습니다")
            vol = close.pct_change().rolling(
                int(regime.get('volatility_period') or REGIME_VOL_DEFAULT_PERIOD)).std()
            baseline = vol.rolling(REGIME_VOL_BASELINE_DAYS).mean()
            weak |= vol >= float(multiple) * baseline  # NaN 기준선 → False → 전액 투자
        ratio = float(regime.get('exposure_pct') or 0.0) / 100.0
        exp_ser = pd.Series(np.where(weak, ratio, 1.0), index=close.index)
        exp_ser = exp_ser.reindex(pd.DatetimeIndex(ext_index), method='ffill')
        if delay:
            exp_ser = exp_ser.shift(delay)
        out = exp_ser.iloc[n_pre:].fillna(1.0).to_numpy(dtype=float)
        return out

    @staticmethod
    def _factor_ic_stats(rank_df, price_df, rebalance_dates, quantiles: int = 5):
        """랭킹 점수의 예측력 통계(엔진 v16.26, Alphalens식) — 리밸런싱일마다 점수 순위와
        다음 리밸런싱일까지의 종가 수익률 순위의 스피어만 상관(IC)을 구한다.

        반환 {meanIc, icStd, icir, positiveRate, periods, quantiles, topBottomSpread}|None.
        topBottomSpread = 점수 상위 1/quantiles 그룹 평균 수익률 − 하위 그룹(%p, 기간 평균).
        후보가 quantiles×2 미만인 기간·마지막 리밸런싱 기간(다음 리밸런싱일 없음)은 제외하고,
        유효 기간이 2개 미만이면 None(통계를 지어내지 않는다). 과거 데이터의 통계이지 예측이 아니다."""
        if rank_df is None or price_df is None:
            return None
        rows = np.where(np.asarray(rebalance_dates, dtype=bool))[0]
        if len(rows) < 2:
            return None
        scores = rank_df.reindex(columns=price_df.columns).to_numpy(dtype=float)
        closes = price_df.to_numpy(dtype=float)
        ics: list = []
        spreads: list = []
        for start, end in zip(rows[:-1], rows[1:]):
            s = scores[start]
            p0, p1 = closes[start], closes[end]
            ok = np.isfinite(s) & np.isfinite(p0) & np.isfinite(p1) & (p0 > 0)
            if int(ok.sum()) < quantiles * 2:
                continue
            fwd = p1[ok] / p0[ok] - 1.0
            sc = s[ok]
            rs = pd.Series(sc).rank().to_numpy()
            rf = pd.Series(fwd).rank().to_numpy()
            if rs.std() == 0 or rf.std() == 0:
                continue
            ics.append(float(np.corrcoef(rs, rf)[0, 1]))
            order = np.argsort(-sc)
            k = max(1, len(order) // quantiles)
            spreads.append(float(fwd[order[:k]].mean() - fwd[order[-k:]].mean()) * 100.0)
        if len(ics) < 2:
            return None
        arr = np.asarray(ics)
        std = float(arr.std(ddof=1))
        return {
            "meanIc": float(arr.mean()),
            "icStd": std,
            "icir": (float(arr.mean()) / std) if std > 0 else None,
            "positiveRate": float((arr > 0).mean()),
            "periods": int(len(arr)),
            "quantiles": int(quantiles),
            "topBottomSpread": float(np.mean(spreads)),
        }

    @staticmethod
    def _allocation_context(method, risk_params, processed_symbols, rank_price_df, common_index,
                            exec_type, signal_delay, all_market_caps, price_df, _pre_panel, _extend,
                            _delay_to_window, _to_window, schedule_basis=None):
        """비중 방식(v16.28)의 재료 묶음 — 시총 기준 패널·수익률 패널·고정 비중. 신호와 같은 지연."""
        ctx = _pw.AllocationContext(method=method,
                                    lookback=int(risk_params.get('allocation_lookback_days') or 60))
        if method == 'schedule':
            # 전술 자산배분(v16.29) — 랭킹 분기가 만든 비중 패널(이미 창 정렬·지연 적용)에 비례.
            if schedule_basis is None:
                return None
            ctx.basis = np.asarray(schedule_basis.values, dtype=float)
            return ctx
        if method == 'market_cap':
            if all_market_caps:
                mcap = pd.DataFrame(all_market_caps, index=common_index,
                                    columns=processed_symbols).astype(float)
                mcap = mcap.where(mcap > 0)
            else:
                shares_map = universe_pit.get_shares(processed_symbols)
                shares_vec = pd.Series({s: shares_map.get(s, np.nan) for s in processed_symbols}, dtype=float)
                mcap = price_df.mul(shares_vec, axis=1) / 1e8
            if exec_type == 'next_open':
                mcap = _delay_to_window(_extend(mcap, _pre_panel("market_cap").astype(float)))
            ctx.basis = _to_window(mcap).values.astype(float)
            return ctx
        if method == 'fixed':
            weights = risk_params.get('target_weights') or {}
            vec = np.array([float(weights.get(s, 0.0) or 0.0) for s in processed_symbols], dtype=float)
            if not (vec > 0).any():
                return None
            ctx.fixed = vec / 100.0 if vec.sum() > 1.5 else vec
            return ctx
        ret = rank_price_df.reindex(columns=processed_symbols).ffill().pct_change()
        if exec_type == 'next_open':
            ret = ret.shift(signal_delay)
        try:
            offset = int(ret.index.get_loc(common_index[0]))
        except KeyError:
            offset = 0
        ctx.returns = ret.values.astype(float)
        ctx.offset = offset
        return ctx

    def _add_v1628_warnings(self, risk_params, options, alloc_ctx, cash_asset, cash_idx) -> None:
        """경쟁 격차 1차(v16.28) 설정의 적용 고지 — 시뮬레이터 통계로 무엇을 어떻게 적용했는지 남긴다."""
        sim = self.simulator
        if options.get('execution_type', 'next_open') == 'next_open' and (
                risk_params.get('stop_loss_pct') or risk_params.get('trailing_stop_pct')):
            self.warnings.add(rw.warning(rw.STOP_FILLED_NEXT_OPEN))
        if alloc_ctx is not None:
            label = tr.part(rw.ALLOCATION_LABELS.get(alloc_ctx.method, alloc_ctx.method))
            if alloc_ctx.method == 'schedule':
                pass    # 전술 자산배분 고지는 랭킹 분기(TAA_APPLIED)가 맡는다
            elif alloc_ctx.method == 'market_cap':
                self.warnings.add(rw.warning(rw.ALLOCATION_MARKET_CAP_APPLIED, alloc_ctx.applied_days))
            elif alloc_ctx.method == 'fixed':
                self.warnings.add(rw.warning(rw.ALLOCATION_FIXED_APPLIED, alloc_ctx.applied_days))
            else:
                self.warnings.add(rw.warning(rw.ALLOCATION_OPTIMIZER_APPLIED, label,
                                             alloc_ctx.applied_days, alloc_ctx.lookback))
            if alloc_ctx.fallback_days:
                self.warnings.add(rw.warning(rw.ALLOCATION_FALLBACK_DAYS, label, alloc_ctx.fallback_days))
        band = risk_params.get('rebalance_threshold_pct')
        if band:
            self.warnings.add(rw.warning(rw.REBALANCE_BAND_APPLIED, f"{float(band):g}",
                                         int(getattr(sim, 'band_events', 0) or 0)))
        if risk_params.get('min_holding_days'):
            self.warnings.add(rw.warning(rw.MIN_HOLD_APPLIED, int(risk_params['min_holding_days'])))
        if risk_params.get('stop_cooldown_days'):
            self.warnings.add(rw.warning(rw.STOP_COOLDOWN_APPLIED, int(risk_params['stop_cooldown_days'])))
        if risk_params.get('trailing_stop_activation_pct') and risk_params.get('trailing_stop_pct'):
            self.warnings.add(rw.warning(rw.TRAILING_ACTIVATION_APPLIED,
                                         f"{float(risk_params['trailing_stop_activation_pct']):g}"))
        if risk_params.get('volatility_breakout_k'):
            self.warnings.add(rw.warning(rw.VOLATILITY_BREAKOUT_APPLIED,
                                         f"{float(risk_params['volatility_breakout_k']):g}"))
        if risk_params.get('entry_limit_pct'):
            self.warnings.add(rw.warning(rw.LIMIT_ENTRY_APPLIED, f"{float(risk_params['entry_limit_pct']):g}"))
        if risk_params.get('exit_limit_pct'):
            self.warnings.add(rw.warning(rw.LIMIT_EXIT_APPLIED, f"{float(risk_params['exit_limit_pct']):g}"))
        tranches = risk_params.get('entry_tranches') or {}
        if tranches.get('levels'):
            ladder = ", ".join(f"-{float(lv['drop_pct']):g}% {float(lv['size_pct']):g}%"
                               for lv in sorted(tranches['levels'], key=lambda lv: float(lv['drop_pct'])))
            self.warnings.add(rw.warning(rw.TRANCHE_LADDER_APPLIED,
                                         f"{float(tranches.get('first_pct') or 0):g}", ladder,
                                         int(getattr(sim, 'tranche_fills', 0) or 0)))
        elif tranches.get('count'):
            self.warnings.add(rw.warning(rw.TRANCHE_APPLIED, int(tranches['count']),
                                         f"{float(tranches.get('step_pct') or 0):g}",
                                         int(getattr(sim, 'tranche_fills', 0) or 0)))
        ptp = risk_params.get('partial_take_profits') or []
        if ptp:
            self.warnings.add(rw.warning(rw.PARTIAL_TP_APPLIED, len(ptp),
                                         int(getattr(sim, 'partial_tp_events', 0) or 0)))
        sizing = risk_params.get('position_sizing') or {}
        if sizing.get('method') == 'atr_risk':
            self.warnings.add(rw.warning(
                rw.ATR_SIZING_APPLIED, f"{float(sizing.get('risk_per_trade_pct') or 1.0):g}",
                f"{float(sizing.get('atr_multiple') or 2.0):g}", int(sizing.get('atr_period') or 14),
                int(getattr(sim, 'sizing_fallbacks', 0) or 0)))
        elif sizing.get('method') == 'kelly':
            self.warnings.add(rw.warning(rw.KELLY_SIZING_APPLIED,
                                         f"{float(sizing.get('kelly_fraction') or 0.5):g}"))
        if cash_asset and cash_idx is not None:
            self.warnings.add(rw.warning(rw.CASH_ASSET_APPLIED, cash_asset))
        impact = getattr(sim, 'impact_slippage', None)
        if impact:
            self.warnings.add(rw.warning(
                rw.VOLUME_IMPACT_SLIPPAGE_APPLIED, f"{impact['base'] * 100:g}", f"{impact['coeff']:g}",
                f"{impact['max'] * 100:.3g}", f"{impact['mean'] * 100:.3g}"))

    def _macro_exposure(self, filters, ext_index, n_pre, delay):
        """매크로 조건 필터(v16.31)의 거래일별 목표 노출 배열과 사유 배열 — 창 구간 길이.

        각 필터는 level(수준 비교)·change(period 거래일 변화율 %)·ma(period 거래일 이동평균 대비 이격 %)로
        판정한다. 기간이 붙는 두 모드는 시리즈를 **영업일 축에 ffill한 뒤** 계산한다 — 그래야 period가
        시리즈 빈도와 무관하게 늘 '거래일'을 뜻하고(월간 시계열의 20이 20개월이 되지 않는다), 창 시작
        구간도 창 이전 이력으로 채워진다. 값은 종목 거래일에 직전 관측값을 쓰고(ffill), next_open이면
        delay만큼 밀어 체결일에 전일 판정을 쓴다(국면 필터와 같은 규칙). 여러 필터는 OR이며 충족한
        필터들 중 가장 낮은 노출을 쓴다. 자료가 없는 시리즈는 경고하고 건너뛴다.
        Entry/exit roles form one persistent regime: all entries activate it, any exit ends it.
        Missing regime data keeps cash; legacy reduction filters still skip missing series.
        반환 (노출 배열|None, 사유 배열|None, 적용 통계 목록)."""
        from engine.macro_data import load_macro_series, series_label, MACRO_SERIES

        self.macro_entry_context = {}
        idx = pd.DatetimeIndex(ext_index)
        exposure = None
        reasons = np.full(len(idx), None, dtype=object)
        stats = []
        regime = []
        roles = {f.get('role') for f in filters or [] if f.get('role') in ('entry', 'exit')}
        regime_missing = roles != {'entry', 'exit'}
        for f in filters or []:
            role = f.get('role')
            sid = str(f.get('series') or '')
            series = load_macro_series(sid, self.loader.data_dir) if sid in MACRO_SERIES else None
            if series is None:
                if role in ('entry', 'exit'):
                    regime_missing = True
                self.warnings.add(rw.warning(
                    rw.MACRO_REGIME_SERIES_MISSING if role in ('entry', 'exit') else rw.MACRO_SERIES_MISSING,
                    tr.part(series_label(sid)) if sid in MACRO_SERIES else (sid or '?')))
                continue
            op = str(f.get('operator') or '>')
            mode = str(f.get('mode') or 'level')
            period = int(f.get('period') or 0)
            value = f.get('value')
            unit = MACRO_SERIES[sid]['unit']
            comparison_op = {'crosses_above': '>', 'crosses_below': '<'}.get(op, op)
            op_seg = {"<": tr.part(tr.OP_LT), ">": tr.part(tr.OP_GT), "<=": tr.part(tr.OP_LTE),
                      ">=": tr.part(tr.OP_GTE)}[comparison_op]
            if (mode in ('change', 'ma') and period > 0) or role in ('entry', 'exit'):
                # 기간 해석의 정본 축 — 시리즈 첫 관측일부터 창 끝까지의 영업일에 ffill.
                bdays = pd.bdate_range(min(series.index[0], idx[0]), max(series.index[-1], idx[-1]))
                aligned = series.reindex(bdays.union(series.index)).ffill().reindex(bdays)
            if mode == 'change' and period > 0 and value is not None:
                measured = aligned.pct_change(period) * 100.0
                threshold = float(value)
                cond_seg = tr.part(tr.MACRO_COND_CHANGE, period, op_seg, f"{threshold:g}")
            elif mode == 'ma' and period > 0:
                # 이동평균 대비 이격도(%) — 사용자가 이격 폭을 말했으면 그 값이 임계다("200일선보다 10% 위").
                # 종전에는 값을 버리고 단순 위/아래로만 봐 말한 폭이 조용히 사라졌다(2026-09-23 수리).
                ma = aligned.rolling(period).mean()
                measured = (aligned / ma.where(ma != 0) - 1.0) * 100.0
                threshold = float(value) if value is not None else 0.0
                cond_seg = (tr.part(tr.MACRO_COND_MA_GAP, period, op_seg, f"{threshold:g}")
                            if threshold else
                            tr.part(tr.MACRO_COND_MA_ABOVE if comparison_op in ('>', '>=') else tr.MACRO_COND_MA_BELOW,
                                    period))
            elif value is not None:
                # Regime predicates share a daily clock, including sparse level series.
                measured = aligned if role in ('entry', 'exit') else series
                threshold = float(value)
                cond_seg = tr.part(tr.MACRO_COND_LEVEL, op_seg, f"{threshold:g}{unit}")
            else:
                if role in ('entry', 'exit'):
                    regime_missing = True
                continue
            with np.errstate(invalid='ignore'):
                hit = {"<": measured < threshold, "<=": measured <= threshold,
                       ">": measured > threshold, ">=": measured >= threshold}[comparison_op]
            known = measured.notna()
            if op in ('crosses_above', 'crosses_below'):
                previous = measured.shift(1)
                hit &= previous <= threshold if op == 'crosses_above' else previous >= threshold
                known &= previous.notna()
            hit = hit.fillna(False).astype(bool)
            if role in ('entry', 'exit'):
                if op in ('crosses_above', 'crosses_below'):
                    direction = tr.part(tr.MACRO_CROSS_UP if op == 'crosses_above' else tr.MACRO_CROSS_DOWN)
                    if mode == 'ma' and threshold == 0:
                        cond_seg = tr.part(tr.MACRO_MA_CROSS, period, direction)
                    elif mode == 'change':
                        cond_seg = tr.part(tr.MACRO_CHANGE_CROSS, period, f"{threshold:g}", direction)
                    else:
                        cond_seg = tr.part(tr.MACRO_CROSS, cond_seg, direction)
                predicate = tr.part(tr.MACRO_PREDICATE, tr.part(series_label(sid)), cond_seg)
                regime.append((role, hit, known, predicate))
                continue
            ratio = float(f.get('exposure_pct') or 0.0) / 100.0
            # 판정 축은 모드가 정한다 — level은 시리즈 원본 날짜, change·ma는 영업일 축(aligned).
            exp_ser = pd.Series(np.where(hit, ratio, 1.0), index=measured.index)
            # 종목 거래일로 옮길 때는 **판정에 쓴 축**과 합친다 — 원본 시리즈 축으로 합치면
            # 영업일 축에서 판정한 change·ma 값이 어긋난다.
            exp_ser = exp_ser.reindex(idx.union(exp_ser.index)).ffill().reindex(idx)
            if delay:
                exp_ser = exp_ser.shift(delay)
            arr = exp_ser.fillna(1.0).to_numpy(dtype=float)
            label_seg = tr.part(series_label(sid))
            reason = tr.encode([tr.part(tr.MACRO_REDUCE, label_seg, cond_seg, f"{ratio * 100:g}")])
            triggered = arr < 1.0
            if exposure is None:
                exposure = arr.copy()
                reasons[triggered] = reason
            else:
                better = triggered & (arr < exposure)
                reasons[better] = reason
                exposure = np.minimum(exposure, arr)
            stats.append((label_seg, cond_seg, int(triggered[n_pre:].sum()), f"{ratio * 100:g}"))
        if roles:
            # Evaluate the full available history before slicing the backtest window.
            # Entry predicates are AND; exits are OR and win on simultaneous signals.
            # Missing predicates/history never allow investment by accident.
            calendar = idx
            for _, hit, _, _ in regime:
                calendar = calendar.union(hit.index[hit.index <= idx[-1]])
            enter = np.ones(len(calendar), dtype=bool)
            leave = np.zeros(len(calendar), dtype=bool)
            known = np.full(len(calendar), not regime_missing, dtype=bool)
            for role, hit, valid, _ in regime:
                # Events must not be forward-filled into a later entry opportunity.
                values = hit.reindex(calendar, fill_value=False).to_numpy(dtype=bool)
                known &= valid.reindex(calendar, fill_value=False).to_numpy(dtype=bool)
                if role == 'entry':
                    enter &= values
                else:
                    leave |= values
            active = False
            states = np.zeros(len(calendar), dtype=float)
            entry_context = np.full(len(calendar), None, dtype=object)
            exit_context = np.full(len(calendar), None, dtype=object)
            entry_parts = [predicate for role, _, _, predicate in regime if role == 'entry']
            entry_description = tr.join([[part] for part in entry_parts], [tr.SEP_AND])
            activation = None
            for i, day in enumerate(calendar):
                if not known[i] or leave[i]:
                    active = False
                    activation = None
                    triggered = [predicate for role, hit, _, predicate in regime
                                 if role == 'exit' and bool(hit.get(day, False))]
                    if triggered:
                        exit_context[i] = tr.encode([tr.part(tr.MACRO_EXIT, tr.join([[part] for part in triggered], [tr.SEP_AND]))])
                elif enter[i] and not active:
                    active = True
                    activation = tr.encode(entry_description)
                states[i] = float(active)
                if active:
                    entry_context[i] = activation
            regime_series = pd.Series(states, index=calendar).reindex(idx)
            entry_series = pd.Series(entry_context, index=calendar).reindex(idx)
            exit_series = pd.Series(exit_context, index=calendar).reindex(idx)
            if delay:
                regime_series = regime_series.shift(delay)
                entry_series = entry_series.shift(delay)
                exit_series = exit_series.shift(delay)
            arr = regime_series.fillna(0.0).to_numpy(dtype=float)
            self.macro_entry_context = {
                day.strftime('%Y-%m-%d'): context
                for day, context in entry_series.iloc[n_pre:].items()
                if isinstance(context, str) and context
            }
            label_seg = tr.part(' · '.join(dict.fromkeys(
                series_label(str(f.get('series'))) for f in filters if f.get('role') in ('entry', 'exit'))))
            cond_seg = tr.part('진입 대기 또는 청산 조건 충족')
            reason = tr.encode([tr.part(tr.MACRO_REDUCE, label_seg, cond_seg, '0')])
            reasons[arr == 0] = reason
            for i, context in enumerate(exit_series):
                if arr[i] == 0 and isinstance(context, str):
                    reasons[i] = context
            exposure = arr if exposure is None else np.minimum(exposure, arr)
            stats.append((label_seg, cond_seg, int((arr[n_pre:] == 0).sum()), '0'))
        if exposure is None:
            return None, None, stats
        return exposure[n_pre:], reasons[n_pre:], stats

    @staticmethod
    def _seasonal_exposure(months, index) -> np.ndarray:
        """계절 필터(v16.25)의 거래일별 노출 — 행 날짜의 달이 months에 있으면 1.0, 아니면 0.0."""
        allowed = {int(m) for m in months}
        month_of = pd.DatetimeIndex(index).month
        return np.array([1.0 if int(m) in allowed else 0.0 for m in month_of], dtype=float)

    @staticmethod
    def _ranking_selection_pool(available_df, valid, large_cap_mask, liq_pool):
        """랭킹 단독 전략(선정=진입)의 후보 풀 — 값이 정의된 종목에 대형주 마스크·유동성
        게이트를 다시 결합한다(모멘텀 분기 C4 계약과 동일). 마스크는 호출부가 next_open
        지연(창 직전 원천 포함, v16.12)까지 맞춰 넘긴다."""
        pool = available_df & valid
        if large_cap_mask is not None:
            pool &= large_cap_mask
        if liq_pool is not None:
            pool &= liq_pool
        return pool

    @staticmethod
    def _composite_rank_panel(components, raw_price_df, all_fund_rank_values,
                              common_index, processed_symbols, exec_type,
                              default_lookback=None, signal_delay=1, data_dir=None,
                              ext_index=None, pre_fund_values=None):
        """복합 순위 합산(FR-BT-063) 점수 패널.

        반환 (rank_df, valid, missing_labels). rank_df는 [0,1] 백분위 평균(높을수록 상위),
        valid는 전 구성 지표가 정의된 종목·일자 마스크. 데이터가 전무한 구성 지표가 있으면
        (rank_df=None, valid=None, 그 지표 라벨들)을 돌려 호출부가 경고로 드러낸다.

        구성 지표 값 패널: 재무 컬럼은 as-of ffill, 'return'/'volatility'는 raw_price_df
        (bfill 오염 없는 원시 가격 — 호출부는 워밍업 포함 종가 패널을 넘긴다, v16.12)에서
        산출하고 common_index로 되돌린다 — 단일 랭킹 분기들과 같은 계약(v13.2/13.3).
        가격 산출 지표의 산정 기간은 구성 지표 자체 값 → 전략 공통값(ranking_lookback_days,
        되묻기 칩 답이 여기로 결속된다) → 60 순으로 정한다.
        백분위는 전 지표가 정의된 풀 안에서만 매긴다 — 그래야 백분위 평균이 순위 합산과
        같은 정렬이 된다(지표마다 유효 종목 수가 달라 생기는 가중 왜곡 방지).
        """
        from engine.indicators import lookback_return_panel, annualized_volatility_panel

        # ext_index(v16.12): next_open 창 직전 N거래일 + 창. 값·순위를 여기서 계산해 민 뒤 창만
        # 남긴다 — 창 첫날이 창 직전 거래일 값을 본다. 없으면 창 인덱스 그대로(종전).
        idx = common_index if ext_index is None else ext_index
        n_pre = len(idx) - len(common_index)
        panels: list = []
        missing: list = []
        for c in components:
            m = str(c.get('metric'))
            lookback = int(c.get('lookback_days') or default_lookback or 60)
            if m == 'return':
                panel = lookback_return_panel(raw_price_df, lookback, int(c.get('skip_days') or 0))
            elif m == 'relative_return':
                # 시장 대비 초과수익률(v16.10) — 종목마다 제 시장 지수 수익률을 뺀다.
                from engine.market_index import relative_return_panel
                panel = relative_return_panel(raw_price_df, lookback, data_dir)
            elif m == 'volatility':
                panel = annualized_volatility_panel(raw_price_df, lookback)
            else:
                values = all_fund_rank_values.get(m) or {}
                if not values:
                    missing.append(FUNDAMENTAL_LABELS.get(m, m))
                    continue
                panel = pd.DataFrame(values, index=common_index, columns=processed_symbols)
                pre = (pre_fund_values or {}).get(m)
                if n_pre and pre is not None:
                    panel = pd.concat([pre.astype(float), panel])
                panel = panel.ffill()
            panel = panel.reindex(index=idx, columns=processed_symbols)
            # 가중치(v16.24) — 없으면 1(동일 가중). 백분위 가중 평균은 가중 순위 합산과 같은 정렬이다.
            panels.append((panel, c.get('direction') == 'bottom', c.get('group'),
                           float(c.get('weight') or 1.0)))
        if missing:
            return None, None, missing
        valid = None
        for panel, _, _, _ in panels:
            valid = panel.notna() if valid is None else (valid & panel.notna())
        scores = []
        for panel, lower_better, _, _ in panels:
            pct = panel.where(valid).rank(axis=1, pct=True)
            scores.append((1.0 - pct) if lower_better else pct)
        weights = [w for _, _, _, w in panels]

        def _wmean(parts, ws):
            return sum(sc * w for sc, w in zip(parts, ws)) / float(sum(ws))

        if any(g for _, _, g, _ in panels):
            # 묶음 점수(v16.14): 같은 group 이름의 구성 지표는 먼저 백분위를 평균해 한 점수
            # (예: 품질 점수 = ROE·영업이익률·부채비율 평균)로 만들고, 그 묶음 점수들과 묶음
            # 없는 지표를 다시 동일 가중 평균한다 — '품질 점수 + 모멘텀'에서 품질 지표 수가
            # 많다고 품질이 더 큰 가중을 받지 않게 한다. group이 하나도 없으면 아래 종전 식.
            # 가중치(v16.24)는 묶음 **안**의 평균에만 적용한다(묶음끼리는 동일 가중 — 묶음
            # 가중치는 미지원).
            buckets: Dict[str, list] = {}
            for (_, _, g, w), sc in zip(panels, scores):
                buckets.setdefault(str(g) if g else f"__solo_{len(buckets)}", []).append((sc, w))
            group_scores = [_wmean([sc for sc, _ in b], [w for _, w in b]) for b in buckets.values()]
            rank_df = sum(group_scores) / float(len(group_scores))
        else:
            rank_df = _wmean(scores, weights)
        if exec_type == 'next_open':
            # 진입 신호는 이미 1일 shift됨 — 랭킹도 전일 값 기준(look-ahead 방지).
            rank_df = rank_df.shift(signal_delay)
            valid = valid.shift(signal_delay, fill_value=False)
        rank_df, valid = rank_df.iloc[n_pre:], valid.iloc[n_pre:]
        rank_df.index = common_index
        valid.index = common_index
        return rank_df.fillna(0.0), valid, []

    @staticmethod
    def _quantile_group_summary(pf, init_cash: float, max_points: int = 300) -> Dict[str, Any]:
        """분위 그룹 1개의 요약 지표 + 다운샘플 자산곡선 (FR-BT-060).

        전체 결과(format_results)는 신호·거래 목록까지 만들어 그룹 수만큼 곱하면
        응답·저장 페이로드가 과도해진다 — 그룹 비교에 필요한 지표만 추린다.
        자산곡선은 그래프용으로 최대 max_points 포인트로 다운샘플한다(마지막 봉 보존).
        """
        import numpy as np
        val = pf.value()
        if isinstance(val, pd.DataFrame):
            val = val.sum(axis=1)
        n = len(val)
        final_eq = float(val.iloc[-1]) if n else init_cash
        total_return = (final_eq / init_cash - 1.0) * 100.0 if init_cash > 0 else 0.0
        # 메인 결과(format_results)와 같은 연환산 기준을 쓴다 — 그러지 않으면
        # "메인 = 1그룹"인데 두 CAGR이 다르게 나온다.
        years, ppy = ResultHandler.time_base(val.index)
        cagr = ResultHandler.annualize_return(total_return / 100.0, years)
        # 낙폭·수익률은 초기자본을 기준점으로 포함한다(메인 결과와 같은 규약, v16.12).
        mdd = ResultHandler.max_drawdown_pct(val.values, init_cash) if n else 0.0
        rets = ResultHandler.anchored_returns(val.values, init_cash) if n else None
        sharpe = (
            float(rets.mean() / rets.std(ddof=1) * np.sqrt(ppy))
            if rets is not None and len(rets) > 1 and float(rets.std(ddof=1)) > 0 else 0.0
        )
        trades = int(pf.trades.count())
        try:
            win_rate = float(pf.trades.win_rate() * 100.0) if trades else 0.0
        except Exception:
            win_rate = 0.0
        stride = max(1, n // max_points)
        idx = list(range(0, n, stride))
        if n and idx[-1] != n - 1:
            idx.append(n - 1)
        return {
            "totalReturn": round(total_return, 2),
            "cagr": round(cagr, 2),
            "maxDrawdown": round(mdd, 2),
            "sharpe": round(sharpe, 2),
            "winRate": round(win_rate, 2),
            "trades": trades,
            "finalEquity": round(final_eq, 2),
            "equity": [round(float(val.iloc[j]), 2) for j in idx],
            "dates": [pd.Timestamp(val.index[j]).strftime('%Y-%m-%d') for j in idx],
        }

    # ── 비교 지수(벤치마크) 정본 목록 (v16.33) ────────────────────────────────
    # 사용자가 비교 대상을 직접 고른 경우에 쓰는 id → (심볼, 표시명) 표다. 입력은 인터프리터가
    # 고른 **정본 id**이거나 종목코드/티커이며 사용자 원문이 아니다(표기 정규화일 뿐 해석이 아니다).
    BENCHMARK_CHOICES: Dict[str, tuple] = {
        "kospi": ("226490", "KODEX 코스피 (226490)"),
        "kospi200": ("069500", "KODEX 200 (069500)"),
        "kosdaq": ("229200", "KODEX KOSDAQ 150 (229200)"),
        "kosdaq150": ("229200", "KODEX KOSDAQ 150 (229200)"),
        "sp500": ("SPY", "SPY"),
        "nasdaq100": ("QQQ", "QQQ"),
        "dow": ("DIA", "DIA"),
        "russell2000": ("IWM", "IWM"),
    }

    @classmethod
    def resolve_benchmark_choice(cls, value) -> "Optional[tuple]":
        """명시된 비교 지수 → (심볼, 표시명). 알 수 없으면 None(유니버스 기본값으로 둔다)."""
        if value is None:
            return None
        key = str(value).strip()
        if not key:
            return None
        folded = key.lower().replace(" ", "").replace("_", "").replace("-", "")
        if folded in cls.BENCHMARK_CHOICES:
            return cls.BENCHMARK_CHOICES[folded]
        # 종목코드(6자리)·미국 티커를 직접 지정한 경우 — 표시명은 코드 그대로 둔다.
        if key.isdigit() and len(key) == 6:
            return key, key
        if key.replace(".", "").isalpha() and len(key) <= 6:
            return key.upper(), key.upper()
        return None

    @staticmethod
    def benchmark_for_universe(universe_id: str, symbols: "list[str] | None" = None) -> tuple[str, str]:
        """비교 대상 지수 ETF (심볼, 표시명).

        벤치마크는 "이 전략을 쓰지 않았다면 대신 들고 있었을 것"의 대체재여야 한다.
        universe_id의 시장 토큰으로 고르되, 지정 종목·테마 유니버스처럼 universe_id가
        비어 있으면 보유 심볼의 실제 시장으로 판정한다(그러지 않으면 코스닥 종목만
        담긴 백테스트도 KODEX 200과 비교됐다).

        시장을 끝내 알 수 없으면(ETF 유니버스 등) KODEX 200으로 둔다.
        """
        # 미국 유니버스·미국 지정 종목 — 지수별 대응 ETF(SPY/QQQ/DIA)로 비교한다.
        _us_kind = universe_pit.us_universe_kind(universe_id)
        if _us_kind:
            return universe_pit.us_benchmark(_us_kind)
        if symbols and universe_pit.is_us_symbol_set(symbols):
            return universe_pit.us_benchmark(None)

        universe_parts = {part for part in (universe_id or "").lower().split("_") if part}
        # 대형주 지수(kospi200)는 그 지수 ETF가 따로 있어 별도 분기지만, kosdaq150은
        # 벤치마크가 코스닥 전체와 같은 KODEX KOSDAQ 150이라 코스닥 계열로 묶는다.
        has_kospi200 = "kospi200" in universe_parts
        has_kospi = "kospi" in universe_parts
        has_kosdaq = bool(universe_parts & {"kosdaq", "kosdaq150"})

        if not (has_kospi200 or has_kospi or has_kosdaq) and symbols:
            inferred = universe_pit.dominant_market(symbols)
            has_kospi = inferred == "KOSPI"
            has_kosdaq = inferred == "KOSDAQ"

        if has_kosdaq and not (has_kospi or has_kospi200):
            return "229200", "KODEX KOSDAQ 150 (229200)"
        # 코스피 단독, 그리고 코스피+코스닥 혼합(시총 비중이 큰 쪽의 전 종목 지수가
        # 대형주 200종목 지수보다 가깝다) — 과거에는 혼합 유니버스가 코스닥을 먼저
        # 검사하는 순서 때문에 KODEX KOSDAQ 150과 비교됐다.
        if has_kospi:
            return "226490", "KODEX 코스피 (226490)"
        return "069500", "KODEX 200 (069500)"

    # 배당소득 원천징수세율 기본값 — 세전 배당을 전액 재투자하면 장기 결과가 실제보다 유리해진다.
    # 한국 15.4%(소득세 14% + 지방소득세 1.4%), 미국 15%(적격배당 표준 세율). 요청이 값을 주면
    # 그것이 이긴다(0을 주면 종전처럼 세전 재투자).
    DEFAULT_DIVIDEND_TAX_RATE = {"kr": 0.154, "us": 0.15}

    @classmethod
    def resolve_dividend_tax_rate(cls, options: Dict[str, Any], region: str, apply_dividends: bool) -> float:
        if not apply_dividends:
            return 0.0
        raw = (options or {}).get('dividend_tax_rate')
        if raw is not None:
            try:
                return float(min(max(float(raw), 0.0), 1.0))
            except (TypeError, ValueError):
                pass
        return cls.DEFAULT_DIVIDEND_TAX_RATE.get(str(region or 'kr').lower(), 0.0)

    def region_of(self, req, processed_symbols) -> str:
        """결과 기준값(무위험수익률·물가·벤치마크 묶음)이 볼 시장 — 'kr' | 'us'."""
        if universe_pit.us_universe_kind(req.get('universe_id') or ''):
            return 'us'
        if processed_symbols and universe_pit.is_us_symbol(processed_symbols[0]):
            return 'us'
        return 'kr'

    def reference_rates(self, region: str, options: Dict[str, Any], common_index):
        """(무위험수익률 소수, 공시 dict, 물가 dict|None).

        샤프·소르티노의 무위험수익률을 0으로 두면 금리가 높던 구간의 위험조정 성과가 실제보다
        좋게 나온다 — 창 기간 단기금리(한국 CD 3개월·미국 3개월물) 평균을 기본값으로 쓰고,
        요청이 값을 명시하면 그것이 이긴다. 자료가 없으면 0으로 두되 그 사실을 결과에 남긴다.
        """
        explicit = (options or {}).get('risk_free_rate')
        auto = None
        if explicit is None:
            try:
                auto = _macro.average_short_rate(region, common_index, self.loader.data_dir)
            except Exception as exc:  # noqa: BLE001 — 기준값 산정 실패가 백테스트를 막지 않는다
                print(f"[BT-ENGINE] 무위험수익률 산정 실패: {exc}", flush=True)
        if explicit is not None:
            rate = float(explicit)
            disclosure = {"annualPct": rate * 100.0, "source": "explicit",
                          "series": None, "label": None, "labelEn": None}
        elif auto is None:
            disclosure = {"annualPct": 0.0, "source": "unavailable",
                          "series": None, "label": None, "labelEn": None}
            rate = 0.0
        else:
            rate = float(auto["rate"])
            disclosure = {"annualPct": rate * 100.0, "source": "market",
                          "series": auto["series"], "label": auto["label"],
                          "labelEn": auto["label_en"], "coverage": auto["coverage"]}
        inflation = None
        try:
            inflation = _macro.inflation_over_window(region, common_index, self.loader.data_dir)
        except Exception as exc:  # noqa: BLE001 — 위와 같은 이유
            print(f"[BT-ENGINE] 물가 산정 실패: {exc}", flush=True)
        return rate, disclosure, inflation

    @staticmethod
    def real_returns(final: Dict[str, Any], inflation: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """명목 수익률을 물가로 나눈 실질 수익률 — 물가 자료가 없으면 None.

        총수익은 물가 자료가 닿은 구간(inflation['from']~['to'])의 누적 물가로 환산한다.
        창 끝까지 닿지 못한 경우(covered=False)는 그 사실을 그대로 실어 보낸다.
        """
        if not inflation:
            return None
        out = dict(inflation)
        annual = inflation.get("annual")
        cagr = final.get("cagr")
        if annual is not None and cagr is not None:
            out["realCagrPct"] = ((1.0 + float(cagr) / 100.0) / (1.0 + float(annual)) - 1.0) * 100.0
        total = final.get("totalReturn")
        if inflation.get("total") is not None and total is not None:
            out["realTotalReturnPct"] = (
                (1.0 + float(total) / 100.0) / (1.0 + float(inflation["total"])) - 1.0) * 100.0
        out["totalPct"] = None if inflation.get("total") is None else float(inflation["total"]) * 100.0
        out["annualPct"] = None if annual is None else float(annual) * 100.0
        return out

    def _load_benchmark_prices(self, req, processed_symbols, common_index, apply_dividends,
                               dividend_tax_rate: float = 0.0):
        """벤치마크 ETF 종가와 이름 — 사용자가 고른 비교 지수가 있으면 그것을, 없으면 유니버스 기본값을 쓴다.

        기간·분배금 비대칭은 경고로 공시한다. 지정한 비교 지수를 못 읽으면 조용히 기본값으로
        떨어지지 않고(무엇과 비교했는지가 결과의 의미를 바꾼다) 경고로 알린 뒤 기본값을 쓴다.
        """
        _chosen = self.resolve_benchmark_choice((req.get('options') or {}).get('benchmark'))
        if _chosen is not None and self.loader.load_symbol_data(_chosen[0]) is None:
            self.warnings.add(rw.warning(rw.BENCHMARK_CHOICE_UNAVAILABLE, _chosen[1]))
            _chosen = None
        if _chosen is not None:
            _benchmark_sym, _benchmark_name = _chosen
        else:
            _benchmark_sym, _benchmark_name = self.benchmark_for_universe(
                req.get('universe_id') or '', processed_symbols
            )
        benchmark_prices = None
        try:
            _bench_df = self.loader.load_symbol_data(_benchmark_sym)
            if _bench_df is not None:
                _bench_pd = self.loader.preprocess_data(
                    _bench_df, apply_dividends=apply_dividends,
                    sanitize_corporate_actions=not universe_pit.is_us_symbol(_benchmark_sym),
                    dividend_tax_rate=dividend_tax_rate,
                )
                benchmark_prices = _bench_pd['close'].sort_index()
                # H1: 벤치마크가 자기 존재 구간만, 전략은 전체 구간을 복리로 쌓으므로
                # 두 수익률의 기간이 다르다 — 전략에 유리한 쪽으로 기우는 비교이고,
                # 데이터로 메울 수 없어 값 보정 대신 공시한다.
                if len(common_index) > 0 and benchmark_prices.index[0] > pd.Timestamp(common_index[0]):
                    self.warnings.add(rw.warning(
                        rw.BENCHMARK_PARTIAL_PERIOD,
                        _benchmark_name, benchmark_prices.index[0].strftime('%Y-%m-%d'),
                    ))
                # M3: 전략은 토탈리턴인데 벤치마크에 분배금 데이터가 없으면 비대칭 비교
                if apply_dividends and 'dividends' not in _bench_df.columns:
                    self.warnings.add(rw.warning(rw.BENCHMARK_NO_DIVIDENDS))
        except Exception as _be:
            print(f"[BT-ENGINE] 벤치마크 로드 실패 ({_benchmark_sym}): {_be}", flush=True)
        return benchmark_prices, _benchmark_name

    def _contribution_rule_hits(self, rules, price_df, exec_type, signal_delay):
        """조건부 납입액 규칙별 성립 여부(거래일 × 종목) — 체결 시점 규약까지 반영한 값.

        지정 종목 몇 개만 다루므로 Phase1(캐시·풀)을 거치지 않고 여기서 직접 계산한다: 전체 이력에
        지표를 계산해(창 첫 봉도 200일선이 있다) 일반 매수 신호와 같은 평가기로 조건을 본다.
        시가 체결이면 신호를 signal_delay봉 뒤로 민다 — 납입일 시가에 사는 금액을 그날 종가로
        정하면 미래 참조다. 데이터가 없는 봉은 성립하지 않은 것으로 둔다(기본액 납입).
        """
        import numpy as np

        hits = []
        for rule in rules:
            cond = dict(rule["condition"])
            cols = {}
            for sym in price_df.columns:
                df_pl = self.loader.load_symbol_data(sym)
                if df_pl is None or len(df_pl) == 0:
                    cols[sym] = pd.Series(False, index=price_df.index)
                    continue
                df_pl = self.indicator_engine.calculate(df_pl, [cond])
                signal, _reasons = self.signal_engine.generate_signals(
                    df_pl, {"logic": "AND", "conditions": [cond]})
                series = pd.Series(
                    np.asarray(signal, dtype=bool),
                    index=pd.DatetimeIndex(pd.to_datetime(df_pl["date"].to_pandas())))
                series = series[~series.index.duplicated(keep="last")]
                if exec_type == 'next_open':
                    series = series.shift(int(signal_delay), fill_value=False)
                cols[sym] = series.reindex(pd.DatetimeIndex(price_df.index), fill_value=False)
            hits.append(pd.DataFrame(cols, index=pd.DatetimeIndex(price_df.index))
                        .to_numpy(dtype=bool))
        return hits

    def _run_contribution_backtest(self, req, risk_params, options, contribution, init_cash,
                                   price_df, exec_px_df, available_df, common_index,
                                   processed_symbols, apply_dividends,
                                   exec_type='next_open', signal_delay=1, withdrawal=None):
        """정액 적립식 레인(v16.20) — 대상 종목을 납입 일정대로 조건 없이 사 모은다.

        일반 체결 경로(시뮬레이터·vectorbt)를 거치지 않는 별도 장부다(engine/contributions.py).
        조건·랭킹·손절과 섞인 요청은 조용히 무시하지 않고 거절한다.
        대상은 지정 종목(single_asset)뿐 아니라 **유니버스**도 된다(2026-09-22 사용자 결정 —
        "S&P500 ETF"는 국내 S&P500 ETF 전체가 유니버스다): 유니버스 해석이 끝난 종목 전체에
        회차 납입액을 균등 분할한다(지정 종목 여럿과 같은 장부, 상장 전 종목의 몫은 상장 뒤 매수).
        """
        from engine.contributions import (
            cash_pool_settings,
            contribution_flows,
            contribution_rules,
            rule_symbol_flows,
            simulate_cash_pool,
            simulate_contributions,
            withdrawal_flows,
        )

        _mixed = (
            (req.get('entry') or {}).get('conditions') or (req.get('exit') or {}).get('conditions')
            or risk_params.get('ranking_metric')
            or any(float(risk_params.get(k) or 0) > 0 for k in (
                'stop_loss_pct', 'take_profit_pct', 'trailing_stop_pct', 'max_holding_days'))
        )
        if _mixed:
            _lane = "정액 적립식" if contribution is not None else "정기 인출"
            raise ValueError(
                f"{_lane}은 대상 종목을 조건 없이 매수·보유하는 방식만 지원합니다 — "
                "매수·매도 조건, 랭킹, 손절·익절과는 함께 쓸 수 없습니다.")

        import numpy as _np

        # 납입 없이 인출만 하는 요청(은퇴 인출 시뮬레이션)은 첫 봉의 초기 자본이 유일한 유입이다.
        if contribution is None:
            amount, period = 0.0, None
            flows = _np.zeros(len(common_index))
            if len(flows):
                flows[0] = float(init_cash)
        else:
            amount, period = contribution
            flows = contribution_flows(common_index, init_cash, amount, period)
        w_amount, w_period = (withdrawal if withdrawal is not None else (0.0, None))
        withdrawals = (withdrawal_flows(common_index, w_amount, w_period)
                       if withdrawal is not None else None)
        buy_fee, _sell_fee, _sell_tax = resolve_cost_rates(options, common_index)
        # 조건부 납입액(v16.21) — 규칙이 없으면 종전 경로 그대로다(symbol_flows=None).
        rules = contribution_rules(risk_params)
        symbol_flows, rule_counts = None, []
        if rules:
            symbol_flows, rule_counts = rule_symbol_flows(
                flows, amount, rules,
                self._contribution_rule_hits(rules, price_df, exec_type, signal_delay))
        # 현금 풀(v16.22) — 밖에서 돈이 들어오지 않고 초기 자본(보유 현금)에서 꺼내 산다. 회차 일정·
        # 회차 매수액(기본액·조건부 규칙)은 위와 같은 산식이고, 첫 봉도 한 회차다.
        pool = cash_pool_settings(risk_params, init_cash)
        if pool is not None and withdrawal is not None:
            raise ValueError(
                "정기 인출은 '보유 현금에서 매수하는 방식'(현금 풀)과 함께 쓸 수 없습니다 — "
                "인출은 납입·초기 자본으로 모은 자산에서 꺼냅니다.")
        limited_rounds = 0
        if pool is not None:
            import numpy as np

            round_mask = np.asarray(flows) > 0
            n_sym = price_df.shape[1]
            targets = (np.array(symbol_flows, dtype=float) if symbol_flows is not None
                       else np.repeat((np.asarray(flows, dtype=float) / n_sym)[:, None], n_sym, axis=1))
            # 첫 봉의 납입 흐름은 초기 자본이다 — 풀 방식에서는 첫 봉도 보통 회차(기본액)로 산다.
            targets[0] = float(amount) / n_sym
            ledger, limited_rounds = simulate_cash_pool(
                price_df, exec_px_df, available_df, round_mask, targets, init_cash,
                pool[0], pool[1], buy_fee, resolve_slippage_rate(options))
        else:
            ledger = simulate_contributions(
                price_df, exec_px_df, available_df, flows, buy_fee, resolve_slippage_rate(options),
                symbol_flows=symbol_flows, withdrawals=withdrawals,
                sell_fee_rate=_sell_fee, sell_tax=_sell_tax)

        _div_tax = self.resolve_dividend_tax_rate(
            options, self.region_of(req, processed_symbols), apply_dividends)
        benchmark_prices, _benchmark_name = self._load_benchmark_prices(
            req, processed_symbols, common_index, apply_dividends, _div_tax)
        _region = self.region_of(req, processed_symbols)
        _rf_rate, _rf_disclosure, _inflation = self.reference_rates(_region, options, common_index)
        final = self.handler.format_contribution_results(
            ledger, common_index, init_cash, amount, period,
            benchmark_prices=benchmark_prices, benchmark_label=_benchmark_name,
            risk_free_rate=_rf_rate,
            withdrawal_amount=w_amount, withdrawal_period=w_period,
        )
        final["universe_id"] = req.get('universe_id') or ''
        final["riskFreeRate"] = _rf_disclosure
        final["inflation"] = self.real_returns(final, _inflation)
        final["tradingCosts"] = applied_trading_costs(options, common_index)
        final["tradingCosts"]["dividendTaxRate"] = _div_tax if apply_dividends else None
        final["rebalanceComparison"] = None
        if rules:
            final["contributions"]["rules"] = [
                {"amount": float(r["amount"]), "mode": r["mode"], "applied": int(c),
                 "condition": self.signal_engine.get_condition_description(r["condition"])}
                for r, c in zip(rules, rule_counts)
            ]
            self.warnings.add(rw.warning(
                rw.CONTRIBUTION_RULES_APPLIED, len(rules), int(sum(rule_counts))))

        if pool is not None:
            _invested = float(sum(o["price"] * o["quantity"] + o["fee"] for o in ledger.orders))
            final["contributions"].update({
                "funding": "cash_pool",
                "count": int(len({o["round"] for o in ledger.orders})),
                "investedTotal": _invested,
                "finalCash": float(ledger.cash[-1]) if len(ledger.cash) else 0.0,
                "cashReserve": float(pool[0]),
                "maxBuyCashPct": None if pool[1] is None else float(pool[1] * 100.0),
                "limitedRounds": int(limited_rounds),
            })
            self.warnings.add(rw.warning(
                rw.CASH_POOL_APPLIED,
                tr.part(_CONTRIBUTION_PERIOD_TEMPLATES[period]), final["contributions"]["count"]))
            if limited_rounds:
                self.warnings.add(rw.warning(rw.CASH_POOL_LIMITED_ROUNDS, int(limited_rounds)))
        elif contribution is not None:
            self.warnings.add(rw.warning(
                rw.CONTRIBUTION_APPLIED,
                tr.part(_CONTRIBUTION_PERIOD_TEMPLATES[period]), final["contributions"]["count"]))
        if withdrawal is not None:
            _w = final["withdrawals"]
            self.warnings.add(rw.warning(
                rw.WITHDRAWAL_APPLIED,
                tr.part(_CONTRIBUTION_PERIOD_TEMPLATES[w_period]), _w["count"],
                int(round(_w["totalWithdrawn"]))))
            if _w["shortfallRounds"]:
                self.warnings.add(rw.warning(rw.WITHDRAWAL_SHORTFALL, _w["shortfallRounds"]))
        else:
            self.warnings.add(rw.warning(rw.CONTRIBUTION_NO_SELLS))
        if ledger.missed_rounds:
            # 현금 풀은 미집행분을 다음 회차에 합치지 않는다(돈은 풀에 남는다) — 문구가 다르다.
            self.warnings.add(rw.warning(
                rw.CASH_POOL_MISSED_ROUNDS if pool is not None else rw.CONTRIBUTION_MISSED_ROUNDS,
                ledger.missed_rounds))
        if not ledger.orders:
            self.warnings.add(rw.warning(rw.NO_TRADES))
        _bt_years, _ = ResultHandler.time_base(common_index)
        if 0 < _bt_years < 1.0:
            self.warnings.add(rw.warning(rw.SHORT_PERIOD_ANNUALIZED, f"{_bt_years * 12:.0f}"))
        final["warnings"], final["warningParts"] = rw.finalize(self.warnings)
        return final

    def run_backtest(self, req: Dict[str, Any]) -> Dict[str, Any]:
        try:
            import time as _time
            _t0 = _time.time()

            # 1. Parameter Extraction
            self.warnings = set()
            symbols = req.get('symbols') or [req.get('symbol')]
            if not symbols or symbols == [None]:
                symbols = []
                
            # Risk & Options
            risk_params = req.get('risk_params') or req.get('risk') or {}
            # 현금 대체 자산(v16.28) — 유니버스 밖 종목이면 데이터를 같이 싣는다(후보에서는 뺀다).
            _cash_asset = str(risk_params.get('cash_asset') or '').strip() or None
            
            # Fix 9: or 연산자는 0.0을 falsy로 취급하므로 명시적 None 체크로 교체
            init_cash_raw = risk_params.get('init_cash')
            if init_cash_raw is None:
                init_cash_raw = risk_params.get('initial_cash')
            init_cash = float(init_cash_raw) if init_cash_raw is not None else 10000000.0

            pos_size_raw = risk_params.get('position_size_pct')
            pos_size_pct = float(pos_size_raw) if pos_size_raw is not None else 100.0

            liquid_limit_raw = risk_params.get('liquidity_limit_pct')
            if liquid_limit_raw is None:
                liquid_limit_raw = risk_params.get('liquidity_multiplier')
            liquid_limit = float(liquid_limit_raw) if liquid_limit_raw is not None else 10.0
            
            options = req.get('options', {})
            exec_type = options.get('execution_type', 'next_open')
            # 대화 레인(인터프리터·nl_parser)의 '당일 종가 체결' 어휘는 'current_close'다.
            # 엔진은 'same_close'/'next_open'만 알아, 정규화 없이는 어느 분기에도 걸리지 않아
            # 신호 shift 없이 **당일 시가**에 체결되고(종가보다 앞선 룩어헤드) 경고도 빠졌다
            # (2026-09-13 실측). 여기 한 곳에서 정규화해 phase1·시뮬레이터·경고가 같은 값을 본다.
            if exec_type == 'current_close':
                exec_type = 'same_close'
                options['execution_type'] = exec_type
            # 익일 평균가 체결(v16.28): 지연·shift 규칙은 next_open과 같고 체결가 열만 다르다.
            _exec_price_basis = 'open'
            if exec_type in ('next_avg', 'next_average'):
                exec_type = 'next_open'
                options['execution_type'] = exec_type
                _exec_price_basis = 'avg'
                options['exec_price_basis'] = 'avg'
                self.warnings.add(rw.warning(rw.EXEC_AVG_PRICE))
            if exec_type == 'next_open':
                _leaves: List[Dict[str, Any]] = []
                _phase1._collect_leaf_conditions(req.get('entry'), _leaves)
                _phase1._collect_leaf_conditions(req.get('exit'), _leaves)
                if any(c.get('id') == 'gap' for c in _leaves):
                    self.warnings.add(rw.warning(rw.GAP_FILLED_NEXT_OPEN))
            # 변동성 돌파 체결(v16.46)은 시가 체결에서만 계산된다(돌파가 = 시가 + 전일 고저폭 × k).
            if risk_params.get('volatility_breakout_k') and (exec_type != 'next_open' or _exec_price_basis != 'open'):
                self.warnings.add(rw.warning(rw.VOLATILITY_BREAKOUT_NEEDS_OPEN))
                risk_params = {k: v for k, v in risk_params.items() if k != 'volatility_breakout_k'}
            # 신호 후 N거래일 지연 체결 — next_open 분기들이 신호·랭킹·마스크를 미는 shift 폭.
            # 1(기본)=다음 거래일 시가, N=N번째 거래일 시가. same_close는 지연 개념이 없다.
            signal_delay = self._resolve_signal_delay(options, risk_params, exec_type)
            # 거래 비용 옵션 검증 — 음수는 리베이트가 되어 결과를 부풀린다(Fail Fast).
            # 0은 허용하되(연구용) 조용히 지나가지 않는다.
            for _ck in ('fee_rate', 'buy_fee_rate', 'sell_fee_rate', 'sell_tax_rate', 'slippage_rate'):
                _cv = options.get(_ck)
                if _cv is not None and float(_cv) < 0:
                    raise ValueError(f"거래 비용({_ck})은 음수일 수 없습니다: {_cv}")
            _fee_keys = [k for k in ('fee_rate', 'buy_fee_rate', 'sell_fee_rate') if options.get(k) is not None]
            _fee_zero = bool(_fee_keys) and all(float(options[k]) == 0 for k in _fee_keys)
            _slip_zero = options.get('slippage_rate') is not None and float(options['slippage_rate']) == 0
            if _fee_zero and _slip_zero:
                self.warnings.add(rw.warning(rw.ZERO_COST))
            # 배당 재투자(토탈리턴)를 기본값으로 한다 — 가격리턴은 배당을 누락해
            # 수익을 과소평가하고 배당락을 가짜 손실로 오인한다(검증 #8). 전략과
            # 벤치마크 양쪽에 동일 적용해 비교 일관성을 유지한다. total_return=False로
            # 명시하면 과거 호환(가격리턴)으로 되돌릴 수 있다.
            apply_dividends = bool(options.get('total_return', True))
            # 배당 재투자에 붙는 원천징수세(v16.33) — 가격 패널을 바꾸므로 Phase1 캐시 키 재료다.
            _div_tax = self.resolve_dividend_tax_rate(
                options, self.region_of(req, req.get('symbols')), apply_dividends)

            # same_close fills a signal derived from bar i's close at that same
            # close — not realistically tradable (the close is only known once the
            # market has closed). next_open is the realistic default; warn loudly
            # when results are produced under the optimistic same_close model.
            if exec_type == 'same_close':
                self.warnings.add(rw.warning(rw.SAME_CLOSE_EXECUTION))
            
            period_req = (req.get('period') or '5Y').upper()
            start_date_req = req.get('startDate')
            end_date_req = req.get('endDate')

            # Detect if AI is needed
            def check_ai_needed(group):
                if not group: return False
                for c in group.get('conditions', []):
                    if c.get('id') in ['ai_model', 'ai_drop_model']: return True
                    if 'conditions' in c:
                        if check_ai_needed(c): return True
                return False
            
            ai_needed = check_ai_needed(req.get('entry')) or check_ai_needed(req.get('exit'))

            # AI 신호 fail-fast: 기능이 꺼져 있거나(운영 스위치) 모델을 로드할 수 없으면
            # 조용히 0점 처리(0거래)하거나 추론에서 멈추지 않고 즉시 명확한 에러로 거절한다.
            if ai_needed and not _ai_signals_enabled():
                raise Exception(
                    "AI 예측 신호 기능이 현재 비활성화되어 있습니다. "
                    "AI 신호(ai_model/ai_drop_model)를 제거하고 다시 실행해 주세요."
                )
            # 미국 유니버스 × AI 신호는 모델 선로드(아래 fail-fast) 전에 거절한다 —
            # 한국 데이터로 학습된 모델이라 미국에서 쓸 수 없고, 로드할 이유도 없다.
            if ai_needed and universe_pit.us_universe_kind(req.get('universe_id')):
                raise Exception(
                    "AI 예측 신호(ai_model/ai_drop_model)는 한국 시장 데이터로 학습된 "
                    "모델이라 미국 유니버스에서는 사용할 수 없습니다. AI 신호를 제거하고 "
                    "다시 실행해 주세요."
                )

            # 횡단면 AI 하락 랭킹 청산: exit에 ai_drop_model(exitMode='rank')이 있으면 매일
            # 유니버스 상위 X% 하락위험 종목을 청산. 상위 비율(0~1, %는 자동 환산)을 추출.
            def _detect_rank_drop_exit(group):
                if not group:
                    return None
                for c in group.get('conditions', []):
                    if c.get('id') == 'ai_drop_model' and (c.get('params') or {}).get('exitMode') == 'rank':
                        pp = c.get('params') or {}
                        pct = float(pp.get('rankPercentile', pp.get('percentile', 0.1)) or 0.1)
                        return pct / 100.0 if pct > 1.0 else pct
                    if 'conditions' in c:
                        found = _detect_rank_drop_exit(c)
                        if found is not None:
                            return found
                return None
            drop_rank_pct = _detect_rank_drop_exit(req.get('exit'))

            # Reference date for relative periods
            ref_date = pd.to_datetime(end_date_req) if end_date_req else pd.to_datetime('today').normalize()

            # 2. Data Structures for Vectorbt
            all_prices, all_exec_prices, all_entries, all_exits = {}, {}, {}, {}
            all_entry_reasons, all_exit_reasons = {}, {}
            all_highs, all_lows = {}, {}          # 장중 스탑 감지용 (C5)
            all_liquidity = {}                     # 유동성 마스크 패널 (C4/H5)
            all_trading_values = {}                # 전일 거래대금 — 체결 규모 사후 검증 (H5)
            all_market_caps = {}                   # 일별 실측 시가총액(억원) — 지수 상위 N 판정
            all_pbr = {}                           # 일별 PBR — 결과 심화 분석의 가치 팩터(v16.30)
            all_net_income = {}                    # 일별 당기순이익(억원) — 적자기업 제외 필터(v16.32)
            all_ebit = {}                          # 일별 영업이익(억원) — 적자기업 제외 필터(v16.32)
            all_drop_scores: dict = {}  # sym → ai_drop_score 시계열 (횡단면 랭킹 청산용)
            # 재무 팩터 랭킹(예: 영업이익률 상위 20종목) — 랭킹 지표의 as-of 컬럼을
            # 심볼별로 수집한다(pbr/roe 블렌드와 같은 경로, 지표만 요청값).
            # 복합 순위 합산(FR-BT-063, ranking_metric='composite')은 구성 지표 여러 개를
            # 한 번에 수집한다 — 컬럼명 → {심볼 → 시계열}의 2단 dict.
            _rank_components = _composite_ranking_components(risk_params)
            _rank_metric_cols = [
                m for m in (
                    [risk_params.get('ranking_metric')] if not _rank_components
                    else [c['metric'] for c in _rank_components]
                )
                # 모멘텀·변동성·잔차 반전은 가격에서 직접 계산 — 컬럼 수집 불필요
                if m and m not in ('return', 'relative_return', 'volatility', 'composite',
                                   'residual_reversal')
            ]
            all_fund_rank_values: dict = {col: {} for col in _rank_metric_cols}
            # 랭킹 lookback 패널 전용 워밍업 포함 종가(phase1.window_boundary_prep) — 창 시작 절단이
            # 있는 요청에서만 채워진다. 창 종가 패널(raw_price_df)의 의미는 바꾸지 않는다.
            all_warm_closes: dict = {}
            # next_open 창 직전 N봉의 shift 원천(phase1.symbol_signals "pre") — 창 첫날 신호·순위·
            # 유동성·시총 마스크가 창 직전 거래일 정보를 보게 한다(v16.12).
            all_pre: dict = {}
            all_resolution_logs: List[Dict[str, str]] = []
            processed_symbols = []
            common_index = None

            # 데이터 커버리지 추적 — 전략이 참조하는 펀더멘털 지표가 창(window)에서 실제로
            # 얼마나 존재했는지 종목·기간 축으로 집계해 결과 로그에 투명하게 드러낸다.
            _tracked_metrics = data_coverage.tracked_metrics(req.get('entry'), req.get('exit'))
            _coverage_acc = (
                data_coverage.CoverageAccumulator(_tracked_metrics) if _tracked_metrics else None
            )

            # Pre-load AI engine to avoid race conditions during lazy loading
            if ai_needed and self.ai_engine is None:
                raise Exception(
                    "AI 모델을 로드할 수 없어 AI 신호가 포함된 백테스트를 실행할 수 없습니다. "
                    "AI 신호를 제거하고 다시 실행해 주세요."
                )

            # AI 백테스트: Phase1(데이터/지표 준비) → Phase2(일괄 AI 추론) → Phase3(신호 생성)
            # 비AI 백테스트: 기존 단일 패스 유지
            _phase1_data: dict = {}  # sym → {df_pl, pdf_for_ai}

            # ── Pre-compute period filter strings (once, shared across all symbol threads) ──
            # KOSPI200 stocks avg 3000+ rows/file vs KOSPI avg 428 rows.
            # Without pre-filtering, indicator calculation wastes ~67% of work on history
            # that gets discarded by the period filter afterwards.
            def _ts_str(ts) -> str:
                if isinstance(ts, str):
                    return pd.to_datetime(ts).strftime("%Y-%m-%d")
                return ts.strftime("%Y-%m-%d")

            # ≈280 trading days baseline (covers MA-200); 장주기 지표는 동적 확장(H6).
            # 거래일→캘린더일 환산 ≈ ×1.45에 여유분을 더해 ×1.6 + 40일.
            # 랭킹 lookback(N거래일 수익률·변동성)도 창 첫날부터 값이 있으려면 워밍업이 그만큼
            # 길어야 한다 — 기본 400일(≈275거래일)을 넘는 긴 lookback에서만 늘어난다.
            _max_period = max(_max_indicator_period(req.get('entry'), req.get('exit')),
                              _ranking_lookback_max(risk_params))
            _WARMUP_CALENDAR_DAYS = max(400, int(_max_period * 1.6) + 40)
            _has_period_filter = (period_req != 'FULL') or bool(start_date_req) or bool(end_date_req)
            _end_str = _ts_str(ref_date)
            _period_start_str: str | None = None
            _warmup_start_str: str | None = None

            if _has_period_filter:
                _period_start_dt = (pd.to_datetime(start_date_req) if start_date_req
                                    else _period_start_for(period_req, ref_date))

                if _period_start_dt is not None:
                    _period_start_str = _period_start_dt.strftime("%Y-%m-%d")
                    _warmup_start_str = (_period_start_dt - pd.DateOffset(days=_WARMUP_CALENDAR_DAYS)).strftime("%Y-%m-%d")

            # ── Survivorship-bias-free universe (point-in-time membership) ──
            # When the request targets a market universe (kospi/kosdaq/kospi200), re-resolve
            # the symbol list from the point-in-time stock master so that names which delisted
            # *during* the window are included for the period they were alive. The legacy caller
            # passes only currently-listed symbols, which silently drops every delisted name and
            # inflates returns. universe_id=None (custom symbol set) leaves the list untouched.
            # ── 미국 유니버스 (US 레인 Phase 1) ──
            # 미국 데이터셋은 현재 상장 종목만 담고 있어(상장폐지 부재) PIT 시총 근사도
            # 같은 생존편향을 가진다 — 지수는 현행 구성종목 명부를 쓰고 정직하게 고지한다.
            # 미국 시장에는 증권거래세(매도세)가 없다 — 명시 옵션이 없으면 0으로 둔다.
            _us_kind = universe_pit.us_universe_kind(req.get('universe_id'))
            _markets, _index_top_n = ([], None) if _us_kind else \
                universe_pit.parse_universe_markets(req.get('universe_id'))
            _is_etf_universe = (not _us_kind) and universe_pit.is_etf_universe(req.get('universe_id'))
            if _us_kind:
                # AI 신호 거절은 모델 선로드 전(위 fail-fast 구역)에서 이미 처리됐다.
                if req.get('sector'):
                    # 한국 섹터 정본이 미국 유니버스로 들어온 경우 — 분류 체계가 달라
                    # 적용할 수 없다(미국 업종은 us_industry 필드가 담당).
                    raise ValueError("한국 업종 분류는 미국 유니버스에 적용할 수 없습니다.")
                if req.get('listing_from') or req.get('listing_to'):
                    raise ValueError("미국 유니버스의 신규 상장 필터는 아직 지원되지 않습니다.")
                _us_symbols = universe_pit.resolve_us_symbols(_us_kind)
                if not _us_symbols:
                    raise ValueError(
                        f"미국 유니버스({_us_kind}) 종목을 찾지 못했습니다 — "
                        "미국 데이터(us-index-membership.json 등) 수집 상태를 확인해 주세요."
                    )
                symbols = _us_symbols
                if options.get('sell_tax_rate') is None:
                    options['sell_tax_rate'] = 0.0
                self.warnings.add(rw.warning(rw.US_UNIVERSE_SURVIVORSHIP))
                if _us_kind in ("sp500", "nasdaq100", "dow30"):
                    self.warnings.add(rw.warning(rw.INDEX_UNIVERSE_CURRENT_LIST))
                # ── 미국 업종 필터(FR-STR-074 ⑩) ──
                # 분류 정본은 us-stocks.json의 GICS 섹터·산업이다. 미국 ETF 유니버스엔
                # 기업 분류가 없으므로 적용하지 않는다(한국 ETF와 같은 계약).
                _us_industry = req.get('us_industry')
                if _us_industry and _us_kind != "us_etf":
                    _before = len(symbols)
                    symbols = universe_pit.filter_by_us_industry(symbols, _us_industry)
                    if not symbols:
                        raise ValueError(
                            f"'{_us_industry}' 업종에 해당하는 종목을 찾지 못했습니다."
                        )
                    # 분류는 **현행 기준**이다 — 과거의 업종 재분류·편입은 반영되지 않는다
                    # (테마와 갈리는 지점: 테마는 소속 최초 관측일을 갖는다, FR-STR-074 ⑦).
                    self.warnings.add(rw.warning(rw.US_INDUSTRY_CURRENT_CLASSIFICATION, _us_industry))
                    print(f"[BT-ENGINE] US 업종 필터({_us_industry}): "
                          f"{_before}→{len(symbols)}종목", flush=True)
                print(f"[BT-ENGINE] US universe({_us_kind}): {len(symbols)}종목", flush=True)
            elif _markets:
                _aof_symbols = universe_pit.resolve_symbols(req.get('universe_id'), _period_start_str, _end_str)
                if _aof_symbols:
                    symbols = _aof_symbols
                    print(f"[BT-ENGINE] PIT universe: {len(symbols)}종목 "
                          f"(markets={_markets}, index_top_n={_index_top_n})", flush=True)
                else:
                    # as-of 해석이 비면 프론트가 보낸 **현재 상장** 목록이 그대로 남는다 —
                    # 생존 편향 제거가 조용히 꺼지는 것이라 반드시 고지한다(2026-09-16 실측:
                    # 마스터 생성일 이후로 시작하는 창은 전부 0종목이었고 경고도 없었다).
                    _gen = universe_pit.master_generated_at()
                    self.warnings.add(rw.warning(rw.PIT_UNIVERSE_MASTER_STALE,
                                                 _gen or tr.part(rw.MASTER_GENERATED_UNKNOWN)))
                    print(f"[BT-ENGINE] PIT universe 비어 있음(마스터 {_gen}) — "
                          f"현재 상장 목록 {len(symbols)}종목으로 진행(생존 편향 고지)", flush=True)
                # 상폐 이력은 마스터의 delistingFloor(2005-01-01)부터만 있다 — 그 이전 구간은
                # 생존 종목만으로 돌아가므로 조용히 지나가지 않는다.
                _floor = universe_pit.delisting_floor()
                if _floor and (_period_start_str is None or _period_start_str < _floor):
                    self.warnings.add(rw.warning(rw.DELISTING_HISTORY_FLOOR, _floor))
                # 그 뒤 폐지 종목도 2015년 이전 폐지분은 가격만 있고 재무가 없다(DART 재무 API 하한).
                if ((_period_start_str is None or _period_start_str < data_coverage.DELISTED_FUNDAMENTALS_FROM)
                        and data_coverage.uses_statement_metrics(_tracked_metrics + _rank_metric_cols)):
                    self.warnings.add(rw.warning(rw.DELISTED_FUNDAMENTALS_FLOOR,
                                                 data_coverage.DELISTED_FUNDAMENTALS_FROM))
            elif _is_etf_universe:
                # ETF 유니버스 — 주식과 혼합하지 않고 ETF 마스터만 조회한다. 마스터는 현재
                # 상장 ETF만 담으므로(상폐 ETF 미포함) 생존 편향 가능성을 정직하게 알린다.
                # ETF 매도에는 증권거래세가 부과되지 않는다 — 명시 옵션이 없으면 0으로 둔다.
                if options.get('sell_tax_rate') is None:
                    options['sell_tax_rate'] = 0.0
                _etf_symbols = universe_pit.resolve_etf_symbols(_period_start_str, _end_str)
                if _etf_symbols:
                    symbols = _etf_symbols
                # 상폐 ETF가 백필된 마스터(scripts/backfill_delisted_etf.py)면 경고하지
                # 않는다 — 미백필 상태에서만 생존 편향 가능성을 정직하게 알린다.
                if not universe_pit.etf_master_includes_delisted():
                    self.warnings.add(rw.warning(rw.ETF_UNIVERSE_SURVIVORSHIP))
                _etf_theme = req.get('etf_theme')
                if _etf_theme:
                    _themed = universe_pit.filter_etf_by_theme(symbols, _etf_theme)
                    if _themed:
                        symbols = _themed
                    else:
                        self.warnings.add(rw.warning(rw.ETF_THEME_NOT_FOUND, _etf_theme))
                print(f"[BT-ENGINE] ETF universe: {len(symbols)}종목 "
                      f"(theme={req.get('etf_theme')})", flush=True)

            # 지정 종목 모드(universe_id=None): 한·미 혼합은 거절한다 — 세금·벤치마크·
            # 통화가 시장 단위 계약이라 혼합하면 어느 쪽 기준도 성립하지 않는다.
            # 전부 미국 티커면 증권거래세 0(미국 유니버스 분기와 같은 규칙).
            if not _us_kind and symbols:
                _us_cnt = sum(1 for s in symbols if universe_pit.is_us_symbol(s))
                if 0 < _us_cnt < len(symbols):
                    raise ValueError(
                        "한국 종목과 미국 종목을 한 백테스트에 함께 지정할 수 없습니다 — "
                        "시장별로 나눠 실행해 주세요."
                    )
                if _us_cnt == len(symbols):
                    if options.get('sell_tax_rate') is None:
                        options['sell_tax_rate'] = 0.0
                    # 미국 데이터셋에는 상폐 종목 가격 이력이 없다 — 테마·지정 종목 경로도
                    # 유니버스 경로와 같은 생존 편향을 지니므로 같은 고지를 붙인다.
                    self.warnings.add(rw.warning(rw.US_SYMBOLS_SURVIVORSHIP))

            # ── 섹터/업종 제한 ──
            # 섹터 분류는 현재 상장(korea-stocks.json) + 상폐 백필(stock-master.json sector,
            # scripts/backfill_delisted_sectors.py)로 상폐 종목까지 커버한다. 그래도 업종
            # 미상으로 남아 필터에서 빠지는 종목이 실제로 있을 때만 생존 편향을 경고한다.
            # ETF엔 종목 섹터 분류가 적용되지 않는다(테마는 위 etf_theme가 담당) — 저장
            # DSL 등으로 sector가 남아 들어와도 전체가 빈 유니버스로 오폭하지 않게 무시한다.
            _sector = None if _is_etf_universe else req.get('sector')
            if _sector:
                # 복수 섹터는 합집합 필터(FR-STR-066 ⑦ — "반도체 + 기계/장비 업종").
                _sector_label = "·".join(universe_pit.sector_value_as_list(_sector))
                _sector_unknown = universe_pit.sector_unknown_delisted(symbols)
                # 섹터 소속의 정본은 지식그래프다(FR-STR-070 ⑦-2). 정본을 못 읽어 파일
                # 캐시로 폴백했다면 조용히 넘기지 않고 사용자에게 고지한다 — 정본이 아닌
                # 데이터로 유니버스가 확정되면 결과가 달라질 수 있다.
                _sector_src = universe_pit.sector_map_source()
                if _sector_src.get("source") == "files":
                    self.warnings.add(rw.warning(
                        rw.SECTOR_MAP_FROM_FILE_CACHE, _sector_label,
                        _sector_src.get('reason') or tr.part(rw.SECTOR_MAP_REASON_UNKNOWN),
                    ))
                symbols = universe_pit.filter_by_sector(symbols, _sector)
                if not symbols:
                    raise ValueError(f"'{_sector_label}' 섹터에 해당하는 종목을 찾지 못했습니다.")
                if _sector_unknown:
                    self.warnings.add(rw.warning(
                        rw.SECTOR_UNKNOWN_DELISTED_EXCLUDED, _sector_label, len(_sector_unknown),
                    ))
                print(f"[BT-ENGINE] 섹터 필터({_sector_label}): {len(symbols)}종목 "
                      f"(업종 미상 상폐 {len(_sector_unknown)})", flush=True)

            # ── 업종 제외 필터(v16.24) — '금융주 제외'·'지주사 제외'. 섹터 제한과 같은 자리·
            # 같은 분류 정본(지식그래프)이며 ETF 유니버스엔 적용하지 않는다(위 sector와 동일).
            _exclude = None if _is_etf_universe else req.get('exclude_sectors')
            if _exclude:
                symbols, _excluded_n = universe_pit.exclude_by_sector(symbols, list(_exclude))
                _exclude_label = "·".join(universe_pit.sector_value_as_list(list(_exclude)))
                if not symbols:
                    raise ValueError(f"'{_exclude_label}' 업종을 제외하면 남는 종목이 없습니다.")
                self.warnings.add(rw.warning(rw.SECTORS_EXCLUDED, _exclude_label, _excluded_n))
                print(f"[BT-ENGINE] 업종 제외({_exclude_label}): {_excluded_n}종목 제외 → {len(symbols)}종목",
                      flush=True)

            # ── 해외기업 제외(v16.57) — '중국기업 제외'·'해외기업 제외'. 명단 정본은
            # data/kr-foreign-listings.json(국내 상장 해외기업과 주요 사업 국가). 업종 제외와 같은 자리.
            _foreign_mode = None if _is_etf_universe else risk_params.get('universe_exclude_foreign_companies')
            if _foreign_mode:
                symbols, _foreign_n = universe_pit.exclude_foreign_companies(symbols, _foreign_mode)
                if not symbols:
                    raise ValueError("해외기업을 제외하면 남는 종목이 없습니다.")
                self.warnings.add(rw.warning(
                    rw.FOREIGN_COMPANIES_EXCLUDED, rw.foreign_exclusion_label(_foreign_mode), _foreign_n))
                print(f"[BT-ENGINE] 해외기업 제외({_foreign_mode}): {_foreign_n}종목 제외 → {len(symbols)}종목",
                      flush=True)

            # ── 신규 상장 유니버스 (FR-STR-073) ──
            # "2026년 신규 상장 종목"은 상장일이 그 구간에 속하는 종목 집합이다 — 종목의
            # 상장일 하나로 결정되므로 섹터 필터와 같은 자리에서 같은 방식으로 거른다.
            # 상장 전 구간은 가격 데이터가 없어(available_df) 매매가 생기지 않는다.
            _listing_from = req.get('listing_from')
            _listing_to = req.get('listing_to')
            if _listing_from or _listing_to:
                _listing_label = f"{_listing_from or '제한 없음'}~{_listing_to or '제한 없음'}"
                _new_symbols, _listing_unknown = universe_pit.filter_by_listing_window(
                    symbols, _listing_from, _listing_to
                )
                if not _new_symbols:
                    raise ValueError(
                        f"{_listing_label} 사이에 상장한 종목을 찾지 못했습니다."
                    )
                symbols = _new_symbols
                if _listing_unknown:
                    self.warnings.add(rw.warning(rw.LISTING_DATE_UNKNOWN_EXCLUDED, len(_listing_unknown)))
                print(f"[BT-ENGINE] 신규 상장 필터(상장일 {_listing_label}): "
                      f"{len(symbols)}종목 (상장일 미상 {len(_listing_unknown)})", flush=True)

            if _cash_asset and _cash_asset not in symbols:
                symbols = list(symbols) + [_cash_asset]

            def _filter_to_backtest_window(df_pl: pl.DataFrame) -> pl.DataFrame:
                if not _has_period_filter:
                    return df_pl

                date_col = _date_key()
                if _period_start_str is not None:
                    df_pl = df_pl.filter(date_col >= _period_start_str)
                return df_pl.filter(date_col <= _end_str)

            # Delisted names (per point-in-time master): their OHLCV ends at the delisting
            # day, so the forced exit there is a real liquidation, labelled accordingly.
            _delisted_dates = universe_pit.get_delisting_dates(symbols)

            # ── 종목별 Phase1 파이프라인은 engine/phase1.py(순수 함수)가 정본 ──
            # 요청-수준 상수는 피클 가능한 ctx로 묶는다 — 엔진 안 스레드 경로와
            # 프로세스 풀 경로(engine/phase1_pool.py)가 같은 코드·같은 입력으로 돈다.
            _p1_ctx = _phase1.build_context(
                entry=req.get('entry'), exit_=req.get('exit'),
                warmup_start_str=_warmup_start_str, has_period_filter=_has_period_filter,
                period_start_str=_period_start_str, end_str=_end_str,
                apply_dividends=apply_dividends, dividend_tax_rate=_div_tax,
                seasonal_months=risk_params.get("seasonal_months"),
                skip_risk=bool(risk_params.get('skip_risk_management', False)),
                skip_pos=bool(risk_params.get('skip_position_setting', False)),
                init_cash=init_cash, pos_size_pct=pos_size_pct, liquid_limit=liquid_limit,
                exec_type=exec_type, signal_delay=signal_delay,
                delisted_symbols=set(_delisted_dates or {}),
                rank_metric_cols=_rank_metric_cols, tracked_metrics=_tracked_metrics,
                ai_needed=ai_needed, exec_price_basis=_exec_price_basis,
            )
            # 최적화 세션 캐시 — AI 백테스트(Phase2 일괄 추론 경로)는 대상 밖.
            _prep = self._prep_cache if not ai_needed else None

            def _apply_side(side: Dict[str, Any]) -> None:
                for w in side.get("warnings") or ():
                    self.warnings.add(w)
                if side.get("res_logs"):
                    all_resolution_logs.extend(side["res_logs"])

            def _process_symbol(sym):
                """스레드 경로: 순수 파이프라인 호출 + 부수효과 반영. 반환은 기존 규약(None | (status, data))."""
                status, data, side = _phase1.process_symbol(
                    sym, _p1_ctx, self.loader, self.indicator_engine, self.signal_engine, prep_cache=_prep,
                )
                _apply_side(side)
                if status == "skip":
                    return None
                if status == "phase1_done":
                    _phase1_data[sym] = data
                    return ("phase1_done", sym)
                return (status, data)

            import concurrent.futures
            import os

            # Maximize threads for I/O and pre-processing. The global lock in AIEngine will protect the GPU/CPU Inference.
            # BACKTEST_PHASE1_THREADS: 워크포워드 창 병렬 워커처럼 프로세스가 여럿일 때 코어를 나눠 쓰기 위한 상한.
            max_threads = min(32, (os.cpu_count() or 1) + 4)
            _thr_env = os.environ.get("BACKTEST_PHASE1_THREADS")
            if _thr_env:
                try:
                    max_threads = max(1, min(max_threads, int(_thr_env)))
                except ValueError:
                    pass

            def _collect_result(result):
                """결과 dict를 공유 컬렉션에 병합"""
                if result is None:
                    return
                status, data = result
                if status == "warning":
                    self.warnings.add(data)
                elif status == "success":
                    sym = data["symbol"]
                    all_prices[sym] = data["price"]
                    all_exec_prices[sym] = data["exec_price"]
                    all_highs[sym] = data["high"]
                    all_lows[sym] = data["low"]
                    all_entries[sym] = data["entries"]
                    all_exits[sym] = data["exits"]
                    all_entry_reasons[sym] = data["entry_reasons"]
                    all_exit_reasons[sym] = data["exit_reasons"]
                    if "liquidity" in data: all_liquidity[sym] = data["liquidity"]
                    if "trading_value" in data: all_trading_values[sym] = data["trading_value"]
                    if "market_cap" in data: all_market_caps[sym] = data["market_cap"]
                    if "pbr" in data: all_pbr[sym] = data["pbr"]
                    if "net_income" in data: all_net_income[sym] = data["net_income"]
                    if "ebit" in data: all_ebit[sym] = data["ebit"]
                    if data.get("warm_close") is not None: all_warm_closes[sym] = data["warm_close"]
                    if data.get("pre") is not None: all_pre[sym] = data["pre"]
                    for _col, _ser in (data.get("fund_rank_values") or {}).items():
                        all_fund_rank_values[_col][sym] = _ser
                    if "ai_drop_score" in data: all_drop_scores[sym] = data["ai_drop_score"]
                    if _coverage_acc is not None and "coverage" in data:
                        _coverage_acc.fold(data["coverage"])
                    processed_symbols.append(sym)

            # Phase 1: 종목별 데이터 로드 + 지표 계산.
            # 프로세스 풀(engine/phase1_pool.py)이 켜져 있고 AI 경로가 아니면 워커에 샤딩해 돌린다 —
            # Phase1은 GIL에 묶여 스레드로는 코어를 못 쓴다(2026-08-19 실측). 아니면 기존 스레드 경로.
            _t1 = _time.time()
            _pool = self._phase1_pool() if (not ai_needed and len(symbols) >= _phase1_pool.min_symbols()) else None
            print(f"[BT-ENGINE] Phase1 시작: {len(symbols)}종목, period={period_req}"
                  + (f", workers={_pool.n_workers}" if _pool is not None else ""), flush=True)
            if _pool is not None:
                _job_timeout = float(os.environ.get("BACKTEST_TIMEOUT_S", "600")) + 30.0
                for status, data, side in _pool.run(_p1_ctx, symbols, timeout_s=_job_timeout):
                    _apply_side(side)
                    if status in ("warning", "success"):
                        _collect_result((status, data))
            else:
                with concurrent.futures.ThreadPoolExecutor(max_workers=max_threads) as executor:
                    future_to_sym = {executor.submit(_process_symbol, sym): sym for sym in symbols}
                    for future in concurrent.futures.as_completed(future_to_sym):
                        result = future.result()
                        if result is None:
                            continue
                        status, data = result
                        if status == "phase1_done":
                            pass  # AI 종목: Phase2에서 일괄 처리
                        else:
                            _collect_result(result)

            # Phase 2: AI 일괄 추론 (단일 lock, 단일 XGBoost 호출)
            if ai_needed and _phase1_data:
                engine = self.ai_engine
                t_ai_start = pd.Timestamp.now()
                if engine:
                    print(f"[AI-Batch] {len(_phase1_data)}종목 일괄 추론 시작...", flush=True)
                    batch_scores = engine.predict_signals_batch(
                        {sym: d["pdf_for_ai"] for sym, d in _phase1_data.items()}
                    )
                    elapsed = (pd.Timestamp.now() - t_ai_start).total_seconds()
                    print(f"[AI-Batch] 완료: {elapsed:.1f}s ({len(_phase1_data)}종목)", flush=True)
                else:
                    batch_scores = {}

                # Phase 3: AI 점수 주입 후 신호 생성 (병렬)
                def _finalize_symbol(sym):
                    try:
                        d = _phase1_data[sym]
                        df_pl = d["df_pl"]
                        zeros = [0.0] * len(df_pl)
                        ai_probs, ai_drop_probs = batch_scores.get(sym, (zeros, zeros))
                        df_pl = df_pl.with_columns([
                            pl.Series("ai_score", list(ai_probs) if not isinstance(ai_probs, list) else ai_probs),
                            pl.Series("ai_drop_score", list(ai_drop_probs) if not isinstance(ai_drop_probs, list) else ai_drop_probs),
                        ])

                        # 3.2.5 DataResolver: 누락 데이터 즉시 해결 (AI 경로)
                        resolver = DataResolver()
                        df_pl, res_logs = resolver.resolve(sym, df_pl, req.get('entry'), req.get('exit'))
                        if res_logs:
                            all_resolution_logs.extend(res_logs)

                        # Use pre-computed period strings (data already warmup-pre-filtered in Phase1)
                        _bprep = _phase1.window_boundary_prep(df_pl, sym, _p1_ctx, self.loader)
                        df_pl = _filter_to_backtest_window(df_pl)

                        if len(df_pl) < 1:
                            return None

                        pdf = self.loader.preprocess_data(df_pl, apply_dividends=apply_dividends)
                        skip_risk = risk_params.get('skip_risk_management', False)
                        skip_pos = risk_params.get('skip_position_setting', False)

                        # 신호·유동성(+next_open 창 직전 shift 원천)은 phase1 정본과 같은 함수.
                        _sig = _phase1.symbol_signals(df_pl, pdf, _bprep, sym, _p1_ctx,
                                                      self.loader, self.signal_engine)
                        if _sig is None:
                            return None
                        # Warn only when the strategy wanted to enter but liquidity blocked every entry.
                        if _sig["liquidity_blocked"]:
                            return ("warning", rw.warning(rw.SYMBOL_LIQUIDITY_BELOW, sym))
                        entry_signals, entry_reasons = _sig["entries"], _sig["entry_reasons"]
                        exit_signals, exit_reasons = _sig["exits"], _sig["exit_reasons"]
                        liquidity_ok = _sig["liquidity"]

                        res = {
                            "symbol": sym,
                            "price": pdf['close'],
                            "exec_price": _phase1.exec_price_series(pdf, exec_type, _exec_price_basis),
                            "high": pdf['high'] if 'high' in pdf.columns else pdf['close'],
                            "low": pdf['low'] if 'low' in pdf.columns else pdf['close'],
                            "entries": pd.Series(entry_signals, index=pdf.index),
                            "exits": pd.Series(exit_signals, index=pdf.index),
                            "entry_reasons": pd.Series(entry_reasons, index=pdf.index),
                            "exit_reasons": pd.Series(exit_reasons, index=pdf.index),
                            "index": pdf.index,
                        }
                        if _bprep["warm_close"] is not None:
                            res["warm_close"] = _bprep["warm_close"]
                        if _sig["pre"] is not None:
                            res["pre"] = _sig["pre"]
                        if not (skip_risk or skip_pos):
                            res["liquidity"] = pd.Series(liquidity_ok, index=pdf.index)
                        if 'volume' in pdf.columns:
                            res["trading_value"] = pdf['close'] * pdf['volume']
                        if 'market_cap' in pdf.columns:
                            res["market_cap"] = pdf['market_cap']
                        if 'pbr' in pdf.columns: res["pbr"] = pdf['pbr']
                        if 'roe_or_gpa' in pdf.columns: res["roe"] = pdf['roe_or_gpa']
                        if _rank_metric_cols:
                            res["fund_rank_values"] = {
                                col: pdf[col] for col in _rank_metric_cols if col in pdf.columns
                            }
                        if drop_rank_pct is not None and 'ai_drop_score' in pdf.columns:
                            res["ai_drop_score"] = pdf['ai_drop_score']
                        if _tracked_metrics:
                            res["coverage"] = data_coverage.symbol_stats(pdf, _tracked_metrics)
                        return ("success", res)
                    except Exception as e:
                        return ("warning", rw.warning(rw.SYMBOL_PROCESSING_ERROR, sym, e))

                with concurrent.futures.ThreadPoolExecutor(max_workers=max_threads) as executor:
                    for result in executor.map(_finalize_symbol, _phase1_data.keys()):
                        _collect_result(result)

            # 4. Simulation
            if not processed_symbols:
                raise Exception("분석 가능한 유효한 데이터가 없습니다.")

            # Determinism: Sort symbols so column order is always the same
            processed_symbols.sort()
            
            # Create DataFrames with explicit sorted column list
            raw_price_df = pd.DataFrame(all_prices, columns=processed_symbols).sort_index()
            # available_df is captured from the RAW (pre-fill) frame, so it is True
            # only where a real price existed. ffill/bfill below make the price grid
            # NaN-free for VectorBT, but bfill pulls a symbol's first listing price
            # *backward* into its pre-listing slots — a potential look-ahead leak.
            # That leak is neutralised by masking every entry/exit signal AND the
            # ranking candidate pool with available_df (see &= available_df below and
            # the ranking blocks): no trade can occur in a back-filled region.
            # test_lookahead_no_prelisting_trades.py locks this invariant.
            available_df = raw_price_df.notna()
            # 거래정지 추정: 봉은 존재하나 당일 거래량이 0(가격 동결)인 날은 실제로
            # 체결이 불가능하므로 available_df에서 제외한다. 거래대금(=종가×거래량)은
            # 종가>0(정제 후)이므로 거래대금 0 ⇔ 거래량 0과 동치다. 이렇게 하면
            # 시뮬레이터가 정지 봉의 진입·청산을 다음 거래 가능일로 이월(pending_exit)하고,
            # 대형주·랭킹 후보 풀에서도 자동 제외된다. NaN(거래대금 미수집·미상장 구간)은
            # 정지로 간주하지 않아 기존 동작을 유지한다.
            if all_trading_values:
                halted_df = pd.DataFrame(
                    all_trading_values, index=raw_price_df.index, columns=processed_symbols
                ).eq(0.0)  # NaN == 0.0 → False
                available_df &= ~halted_df
            price_df = raw_price_df
            common_index = price_df.index
            # 랭킹 lookback 패널(N거래일 수익률·변동성·초과수익률)의 입력 — 워밍업 구간을 포함한
            # 원시 종가. 창으로 잘린 raw_price_df로 계산하면 창의 첫 lookback 거래일 동안 순위가
            # 없어 현금으로 앉아 있었다(2026-09-17 실측, v16.12). 상장 전 NaN은 그대로라 관측
            # 미달 신규 상장 종목은 여전히 lookback 봉이 쌓일 때까지 NaN이다(v13.3 계약).
            # 패널은 계산 뒤 반드시 common_index로 되돌린다(_to_window).
            rank_price_df = (
                pd.DataFrame(all_warm_closes, columns=processed_symbols).sort_index()
                if all_warm_closes else raw_price_df
            )

            # ── 창 경계 shift(v16.12) ──
            # next_open은 신호·순위·유동성·시총 마스크를 N거래일 민다. 창 안에서만 밀면 창 첫
            # N일(첫날 = 첫 리밸런싱일)이 늘 비어 첫 주기가 현금이었다. 창 직전 N거래일(_pre_dates,
            # 전 종목 창 직전 봉의 합집합 중 마지막 N일)을 앞에 붙여 민 뒤 창 구간만 남긴다 — 창 첫날의
            # 결정은 창 직전 거래일 정보만 쓴다(룩어헤드 없음, 창 중간 리밸런싱일과 같은 규칙).
            # 창 이전 봉이 없는 종목(창 안 신규 상장)은 원천이 NaN → 후보가 아니다. same_close·
            # 창 시작 절단 없는 요청은 _pre_dates가 비어 종전과 같다.
            if exec_type == 'next_open' and all_pre:
                _pre_dates = pd.DatetimeIndex(sorted(set().union(
                    *[set(p["index"]) for p in all_pre.values()])))[-signal_delay:]
            else:
                _pre_dates = pd.DatetimeIndex([])
            _n_pre = len(_pre_dates)
            ext_index = (pd.DatetimeIndex(_pre_dates).append(pd.DatetimeIndex(common_index))
                         if _n_pre else pd.DatetimeIndex(common_index))

            def _to_window(panel):
                return panel.reindex(index=common_index, columns=processed_symbols)

            def _to_ext(panel):
                return panel.reindex(index=ext_index, columns=processed_symbols)

            def _pre_panel(key, col=None):
                """창 직전 N거래일 × 종목 원천 패널(없는 칸 NaN)."""
                data = {}
                for _s, _p in all_pre.items():
                    _v = _p.get(key) if col is None else (_p.get(key) or {}).get(col)
                    if _v is not None:
                        data[_s] = _v
                return pd.DataFrame(data, index=_pre_dates, columns=processed_symbols)

            def _extend(window_df, pre_df):
                if not _n_pre:
                    return window_df
                return pd.concat([pre_df, window_df])

            def _delay_to_window(ext_df, fill_value=None):
                """ext(창 직전 N일 + 창) 패널을 signal_delay만큼 밀고 창 구간만 남긴다."""
                shifted = (ext_df.shift(signal_delay) if fill_value is None
                           else ext_df.shift(signal_delay, fill_value=fill_value))
                out = shifted.iloc[_n_pre:]
                out.index = common_index   # 이어 붙인 인덱스의 dtype·이름 차이를 지운다(vbt strict 정렬)
                return out

            price_df = price_df.ffill().bfill()
            exec_px_df = pd.DataFrame(all_exec_prices, index=common_index, columns=processed_symbols).ffill().bfill()
            # 장중 스탑 감지용 고가/저가 패널 (C5). ffill 구간(거래정지 등)은
            # available_df가 False라 시뮬레이터가 체결을 이월한다.
            high_df = pd.DataFrame(all_highs, index=common_index, columns=processed_symbols).ffill().bfill()
            low_df = pd.DataFrame(all_lows, index=common_index, columns=processed_symbols).ffill().bfill()
            _raw_ents = pd.DataFrame(all_entries, index=common_index, columns=processed_symbols)
            _raw_exts = pd.DataFrame(all_exits, index=common_index, columns=processed_symbols)
            import numpy as np
            ents_df = pd.DataFrame(np.where(_raw_ents.isna(), False, _raw_ents).astype(bool), index=common_index, columns=processed_symbols)
            exts_df = pd.DataFrame(np.where(_raw_exts.isna(), False, _raw_exts).astype(bool), index=common_index, columns=processed_symbols)

            if exec_type == 'next_open':
                ents_df = _delay_to_window(_extend(ents_df, _pre_panel("entries").eq(True)), fill_value=False)
                exts_df = _delay_to_window(_extend(exts_df, _pre_panel("exits").eq(True)), fill_value=False)
                # 창 첫날 체결의 사유는 창 직전 신호 봉의 사유다 — 결과 처리기가 체결일 직전 사유를 찾는다.
                for _s, _p in all_pre.items():
                    if _s in all_entry_reasons:
                        all_entry_reasons[_s] = pd.concat([_p["entry_reasons"], all_entry_reasons[_s]])
                    if _s in all_exit_reasons:
                        all_exit_reasons[_s] = pd.concat([_p["exit_reasons"], all_exit_reasons[_s]])
            ents_df &= available_df
            exts_df &= available_df
            # 변동성 돌파 체결(v16.46): 매수 조건이 없으면 거래 가능한 모든 종목이 후보다 — 실제 매수는
            # 시뮬레이터가 그날 고가가 돌파가에 닿았는지로 정한다. 아래 유니버스·유동성 마스크는 그대로 걸린다.
            if risk_params.get('volatility_breakout_k') and not (req.get('entry') or {}).get('conditions'):
                ents_df = available_df.astype(bool).copy()

            # 횡단면 AI 하락 랭킹 청산 주입: 매일 유니버스 상위 X% 하락위험 종목을 청산 신호로.
            # 시뮬레이터는 보유 종목에만 청산을 적용하므로 유니버스 전체에 신호를 켜도 안전.
            if drop_rank_pct is not None and all_drop_scores:
                from engine.rank_exit import compute_topk_drop_exits
                drop_df = pd.DataFrame(all_drop_scores, index=common_index, columns=processed_symbols)
                rank_exits = compute_topk_drop_exits(drop_df, drop_rank_pct, available_df)
                if rank_exits is not None:
                    if exec_type == 'next_open':
                        rank_exits = rank_exits.shift(signal_delay, fill_value=False)
                    exts_df = (exts_df | rank_exits.astype(bool)) & available_df

            # 상폐·데이터 종료 강제청산(phase1.close_at_last_available_row)은 거래정지 마스크를
            # 넘어 집행한다. 정지 상태로 끝나는 상폐 종목(합병·해산·SPAC 등 — 2026-09-02 실측
            # 474개 중 168개)은 마지막 봉 거래량이 0이라 available_df가 강제청산 신호까지 지워
            # 포지션이 백테스트 끝까지 동결가로 남고 슬롯을 점유했다. 마지막 실봉의 (동결)
            # 시가로 정산한다 — 합병·만료는 실제로도 그 가격 부근에서 현금·승계주식을 받는다.
            _forced_exit = pd.DataFrame(False, index=common_index, columns=processed_symbols)
            for _s in processed_symbols:
                _last = raw_price_df[_s].last_valid_index()
                if _last is not None:
                    _forced_exit.at[_last, _s] = True
            exts_df |= _forced_exit

            # 현금 대체 자산(v16.28)은 후보·매도 신호에서 뺀다 — 시뮬레이터가 미투자 몫으로만 사고판다.
            _cash_idx = None
            if _cash_asset and _cash_asset in processed_symbols:
                _cash_idx = processed_symbols.index(_cash_asset)
                ents_df[_cash_asset] = False
                exts_df[_cash_asset] = False
            elif _cash_asset:
                self.warnings.add(rw.warning(rw.SYMBOL_NO_DATA, _cash_asset))

            # ── 지수 유니버스(KOSPI200·KOSDAQ150) = point-in-time top-N by market cap ──
            # Static current index membership is itself survivorship-biased, so we define the
            # index universe as the daily top-N alive names of that market by market cap.
            # 시총은 파케이의 일별 실측 시가총액(억원, KRX 스냅샷 — scripts/rebuild_market_cap.py)을
            # 정본으로 쓰고, 실측이 없는 셀만 현재 상장주식수 × 주가로 근사한다(정적 주식수는
            # 증자·분할 이력을 모른다). Market cap is evaluated only where price data is actually
            # available that day, so delisted names drop out of the ranking once they stop trading.
            large_cap_mask = None
            # 사용자가 말한 시총 상위 N(v16.19)도 같은 마스크를 쓴다 — 지수 유니버스는
            # universe_id에서 N이 나오고(KOSPI200=200), 이쪽은 요청이 직접 N을 준다.
            _user_top_n = risk_params.get('universe_market_cap_top_n')
            _cap_top_n = _index_top_n or (int(_user_top_n) if _user_top_n else None)
            # 시가총액 하위 분위 제외(v16.32, '소형주 제외')는 상위 N과 같은 시총 패널로 판정하므로
            # 한 블록에서 만든다 — 하위 % 필터만 켜져도 패널이 필요하다.
            _cap_bottom_pct = risk_params.get('universe_market_cap_exclude_bottom_pct')
            # 시가총액 하위 분위만 남기기(v16.57, '소형주만')도 같은 시총 패널을 쓴다 — 판정은 아래
            # 다른 사전 필터 뒤에서 한다(그 필터를 통과한 종목 안에서 백분위를 매긴다).
            _cap_keep_pct = risk_params.get('universe_market_cap_keep_bottom_pct')
            # 사전 필터들의 지연 전(ext 인덱스) 통과 마스크 — 하위 분위만 남기기의 모집단이다.
            _prefilter_ok_ext: list = []
            mcap = None
            if _cap_top_n or _cap_bottom_pct or _cap_keep_pct:
                shares_map = universe_pit.get_shares(processed_symbols)
                shares_vec = pd.Series(
                    {s: shares_map.get(s, np.nan) for s in processed_symbols},
                    dtype=float,
                )
                mcap_static = price_df.mul(shares_vec, axis=1) / 1e8   # 억원 — 실측 컬럼과 단위 통일
                # 창 직전 N거래일(next_open shift 원천)을 앞에 붙여 같은 규칙으로 판정한다.
                _pre_close = _pre_panel("close").astype(float)
                mcap_static = _extend(mcap_static, _pre_close.mul(shares_vec, axis=1) / 1e8)
                _pre_avail = _pre_close.notna()
                if all_trading_values:
                    _pre_avail &= ~_pre_panel("trading_value").astype(float).eq(0.0)
                _avail_ext = _extend(available_df, _pre_avail)
                _pit_ratio = 0.0
                if all_market_caps:
                    mcap_pit = pd.DataFrame(
                        all_market_caps, index=common_index, columns=processed_symbols
                    ).astype(float)
                    mcap_pit = mcap_pit.where(mcap_pit > 0)
                    _avail_cells = int(available_df.values.sum())
                    _pit_cells = int((mcap_pit.notna() & available_df).values.sum())
                    _pit_ratio = _pit_cells / _avail_cells if _avail_cells else 0.0
                    mcap_pit = _extend(mcap_pit, _pre_panel("market_cap").astype(float))
                    mcap_pit = mcap_pit.where(mcap_pit > 0)
                    mcap = mcap_pit.where(mcap_pit.notna(), mcap_static)
                else:
                    mcap = mcap_static
                mcap = mcap.where(_avail_ext)
                if _cap_top_n:
                    mcap_rank = mcap.rank(axis=1, ascending=False, method="first")
                    large_cap_mask = (mcap_rank <= _cap_top_n).fillna(False)
                    if exec_type == 'next_open':
                        # 진입 신호는 이미 1일 shift됨 — 시총 순위도 전일 종가 기준으로
                        # 맞춰야 당일 종가를 미리 아는 look-ahead가 없다.
                        large_cap_mask = _delay_to_window(large_cap_mask, fill_value=False)
                    ents_df &= large_cap_mask
                    if not _index_top_n:
                        # 사용자가 말한 시총 상위 N — 지수 편입 규칙이 아님을 밝힌다.
                        self.warnings.add(rw.warning(rw.MARKET_CAP_TOP_N, _cap_top_n))
                    elif _pit_ratio >= 0.99:
                        _index_label = "KOSDAQ150" if _index_top_n == 150 else "KOSPI200"
                        self.warnings.add(rw.warning(rw.INDEX_TOP_N_MEASURED, _index_top_n, _index_label))
                    else:
                        _index_label = "KOSDAQ150" if _index_top_n == 150 else "KOSPI200"
                        self.warnings.add(rw.warning(
                            rw.INDEX_TOP_N_APPROXIMATED,
                            _index_top_n, f"{(1 - _pit_ratio) * 100:.0f}", _index_label,
                        ))
                if _cap_bottom_pct:
                    # 그날 횡단면 시총 백분위 하위 X% 제외 — 거래대금 하위 분위 제외와 같은 방식이다.
                    # 시총을 모르는 종목(NaN)은 판정에서 빠져 후보에서 제외된다(fail-closed) — 시총은
                    # 실측·근사 두 경로가 있어 사실상 모든 상장 종목에 값이 있다.
                    _cap_mask = _prefilters.bottom_percentile_mask(mcap, _cap_bottom_pct)
                    _prefilter_ok_ext.append(_cap_mask)
                    if exec_type == 'next_open':
                        _cap_mask = _delay_to_window(_cap_mask, fill_value=False)
                    ents_df &= _cap_mask
                    large_cap_mask = _cap_mask if large_cap_mask is None else (large_cap_mask & _cap_mask)
                    self.warnings.add(rw.warning(
                        rw.MARKET_CAP_PERCENTILE_EXCLUDED, f"{float(_cap_bottom_pct):g}"))

            # 거래대금 하위 분위 제외(v16.19) — 최근 N거래일 평균 거래대금의 **그날 횡단면**
            # 백분위로 하위 X%를 뺀다. 거래대금을 모르는 종목·관측 미달 구간은 NaN이라
            # 제외 판정에서 빠진다(조용히 통과시키지 않고 후보에서 뺀다 — fail-closed).
            _liq_cut = risk_params.get('universe_liquidity_exclude_bottom_pct')
            if _liq_cut and all_trading_values:
                _liq_lookback = int(risk_params.get('universe_liquidity_lookback_days') or 20)
                _tv = pd.DataFrame(
                    all_trading_values, index=common_index, columns=processed_symbols
                ).astype(float)
                _tv = _extend(_tv, _pre_panel("trading_value").astype(float))
                _tv_avg = _tv.rolling(_liq_lookback, min_periods=_liq_lookback).mean()
                _tv_avg = _tv_avg.where(_avail_ext if mcap is not None else _tv.notna())
                _tv_pct = _tv_avg.rank(axis=1, pct=True)
                _liq_mask = (_tv_pct > float(_liq_cut) / 100.0).fillna(False)
                _prefilter_ok_ext.append(_liq_mask)
                if exec_type == 'next_open':
                    _liq_mask = _delay_to_window(_liq_mask, fill_value=False)
                ents_df &= _liq_mask
                large_cap_mask = _liq_mask if large_cap_mask is None else (large_cap_mask & _liq_mask)
                self.warnings.add(rw.warning(
                    rw.LIQUIDITY_PERCENTILE_EXCLUDED, _liq_lookback, f"{float(_liq_cut):g}"))

            # ── 적자기업 제외(v16.32) — 그 시점에 알려진 최신 재무가 적자인 종목을 뺀다.
            # 재무를 모르는 종목은 빼지 않는다(fail-open): 상장폐지 종목은 재무 커버리지가 1% 수준이라
            # 모르면 제외로 처리하면 상폐 종목이 통째로 사라져 생존 편향이 들어온다. 대신 판정하지
            # 못한 종목 수를 결과 경고로 알린다(조용한 드롭 금지).
            _loss_mode = risk_params.get('universe_exclude_loss_making')
            if _loss_mode:
                _profit_panels = []
                if _loss_mode in ('net', 'both') and all_net_income:
                    _profit_panels.append(('net_income', all_net_income))
                if _loss_mode in ('operating', 'both') and all_ebit:
                    _profit_panels.append(('ebit', all_ebit))
                _loss_label = rw.loss_making_label(_loss_mode)
                _loss_text = rw.LOSS_MAKING_LABELS.get(_loss_mode, _loss_mode)   # 콘솔 로그용 평문
                if not _profit_panels:
                    self.warnings.add(rw.warning(rw.LOSS_MAKING_DATA_MISSING, _loss_label))
                else:
                    _profit_frames = [
                        _extend(
                            pd.DataFrame(_panel, index=common_index,
                                         columns=processed_symbols).astype(float),
                            _pre_panel(_col).astype(float),
                        )
                        for _col, _panel in _profit_panels
                    ]
                    _profit_mask, _known_any = _prefilters.profitability_mask(_profit_frames)
                    _prefilter_ok_ext.append(_profit_mask)
                    if exec_type == 'next_open':
                        _profit_mask = _delay_to_window(_profit_mask, fill_value=True)
                        _known_any = _delay_to_window(_known_any, fill_value=False)
                    else:
                        _profit_mask = _profit_mask.iloc[_n_pre:] if _n_pre else _profit_mask
                        _known_any = _known_any.iloc[_n_pre:] if _n_pre else _known_any
                        _profit_mask.index = common_index
                        _known_any.index = common_index
                    _blocked_n = int(sum(1 for _s in processed_symbols if not _profit_mask[_s].all()))
                    _unknown_n = int(sum(1 for _s in processed_symbols if not _known_any[_s].any()))
                    ents_df &= _profit_mask
                    large_cap_mask = (_profit_mask if large_cap_mask is None
                                      else (large_cap_mask & _profit_mask))
                    self.warnings.add(rw.warning(rw.LOSS_MAKING_EXCLUDED, _loss_label, _blocked_n))
                    if _unknown_n:
                        self.warnings.add(rw.warning(rw.LOSS_MAKING_UNKNOWN, _unknown_n))
                    print(f"[BT-ENGINE] 적자기업 제외({_loss_text}): {_blocked_n}종목 제외 구간 발생, "
                          f"재무 미상 {_unknown_n}종목은 유지", flush=True)

            # ── 분기 적자기업 제외(v16.57) — 그 시점에 발표된 최근 분기(단일 분기) 손익이 적자인 종목을
            # 뺀다. 재료는 분기 손익 수집분(data/quarterly-earnings, 발표일 as-of)이고 연간 필터와 같은
            # fail-open 규칙이다(모르면 남긴다 — 수집 전 구간·상폐 종목이 통째로 사라지지 않게).
            _qloss_mode = risk_params.get('universe_exclude_quarterly_loss_making')
            if _qloss_mode:
                from engine.quarterly_earnings import QUARTERLY_YEAR_FLOOR, quarterly_loss_panels
                _q_frames = quarterly_loss_panels(processed_symbols, _qloss_mode, ext_index)
                _q_mask, _q_known = _prefilters.profitability_mask(_q_frames)
                _prefilter_ok_ext.append(_q_mask)
                if exec_type == 'next_open':
                    _q_mask = _delay_to_window(_q_mask, fill_value=True)
                    _q_known = _delay_to_window(_q_known, fill_value=False)
                else:
                    _q_mask = _q_mask.iloc[_n_pre:] if _n_pre else _q_mask
                    _q_known = _q_known.iloc[_n_pre:] if _n_pre else _q_known
                    _q_mask.index = common_index
                    _q_known.index = common_index
                _q_blocked = int(sum(1 for _s in processed_symbols if not _q_mask[_s].all()))
                _q_unknown = int(sum(1 for _s in processed_symbols if not _q_known[_s].any()))
                ents_df &= _q_mask
                large_cap_mask = _q_mask if large_cap_mask is None else (large_cap_mask & _q_mask)
                self.warnings.add(rw.warning(
                    rw.QUARTERLY_LOSS_MAKING_EXCLUDED, rw.loss_making_label(_qloss_mode), _q_blocked))
                if _q_unknown:
                    self.warnings.add(rw.warning(
                        rw.QUARTERLY_LOSS_MAKING_UNKNOWN, _q_unknown, QUARTERLY_YEAR_FLOOR))
                print(f"[BT-ENGINE] 분기 적자기업 제외({_qloss_mode}): {_q_blocked}종목 제외 구간 발생, "
                      f"분기 손익 미상 {_q_unknown}종목은 유지", flush=True)

            # ── 관리종목 제외(v16.59) — 그날 관리종목으로 지정돼 있던 종목을 뺀다. 재료는 KIND 지정·해제
            # 공시로 만든 종목별 구간(data/kr-administrative-issues.json, 적용 시작일 기준)이다.
            if risk_params.get('universe_exclude_administrative_issues'):
                from engine import administrative_issues as _admin
                _adm_mask = _admin.allowed_panel(processed_symbols, ext_index)
                _prefilter_ok_ext.append(_adm_mask)
                if exec_type == 'next_open':
                    _adm_mask = _delay_to_window(_adm_mask, fill_value=True)
                else:
                    _adm_mask = _adm_mask.iloc[_n_pre:] if _n_pre else _adm_mask
                    _adm_mask.index = common_index
                _adm_blocked = int(sum(1 for _s in processed_symbols if not _adm_mask[_s].all()))
                ents_df &= _adm_mask
                large_cap_mask = _adm_mask if large_cap_mask is None else (large_cap_mask & _adm_mask)
                self.warnings.add(rw.warning(
                    rw.ADMINISTRATIVE_ISSUES_EXCLUDED, _admin.history_start(), _adm_blocked))
                print(f"[BT-ENGINE] 관리종목 제외: {_adm_blocked}종목 지정 구간 발생", flush=True)

            # ── 시가총액 하위 분위만 남기기(v16.57, '소형주만') — 위 사전 필터(거래대금·적자)를 통과한
            # 종목 안에서 그날 시가총액 백분위 하위 X%만 남긴다. 시총을 모르는 종목은 빠진다(fail-closed,
            # 하위 분위 제외와 같은 규칙). 업종·해외기업 제외는 이미 심볼 목록에서 빠져 있다.
            if _cap_keep_pct and mcap is not None:
                _keep_mask = _prefilters.keep_bottom_percentile_mask(mcap, _cap_keep_pct, _prefilter_ok_ext)
                if exec_type == 'next_open':
                    _keep_mask = _delay_to_window(_keep_mask, fill_value=False)
                else:
                    _keep_mask = _keep_mask.iloc[_n_pre:] if _n_pre else _keep_mask
                    _keep_mask.index = common_index
                ents_df &= _keep_mask
                large_cap_mask = _keep_mask if large_cap_mask is None else (large_cap_mask & _keep_mask)
                self.warnings.add(rw.warning(rw.MARKET_CAP_PERCENTILE_KEPT, f"{float(_cap_keep_pct):g}"))

            # 랭킹 단독 전략 후보 풀의 유동성 게이트(C4) — next_open이면 창 직전 원천과 함께 민다.
            _liq_pool = None
            if all_liquidity:
                _liq_pool = pd.DataFrame(
                    all_liquidity, index=common_index, columns=processed_symbols
                ).eq(True)  # NaN(데이터 없는 날) → False, bool dtype 보장
                if exec_type == 'next_open':
                    _liq_pool = _delay_to_window(
                        _extend(_liq_pool, _pre_panel("liquidity").eq(True)), fill_value=False)

            rank_df = None
            _tiebreak_rank_used = False
            skip_pos = risk_params.get('skip_position_setting', False)
            ranking_metric = risk_params.get('ranking_metric')
            _taa_basis = None      # 전술 자산배분(v16.29) 비중 패널 — 'schedule' 비중 방식의 기준값
            # 분위(퀀타일) 그룹 비교(FR-BT-060): 랭킹 후보를 종목 수 동일한 G개 그룹으로
            # 나눠 그룹별로 각각 백테스트한다. 메인 결과는 1그룹(랭킹 최상위 구간)이다.
            _qg_n = int(risk_params.get('ranking_quantile_groups') or 0)
            _sel_pct = risk_params.get('max_positions_pct')
            if ranking_metric in ('return', 'relative_return', 'residual_reversal', 'pead'):
                # 상대강도(모멘텀) 랭킹: N일 수익률 순위로 상위 종목 선정. 'relative_return'
                # (v16.10)은 같은 계약으로 종목 수익률에서 **자기 시장 지수** 수익률을 뺀
                # 초과수익률 순위다 — 코스피·코스닥 혼합 유니버스에서도 종목마다 제 지수를 빼므로
                # 정확하고, 지수가 없는 종목(미국)은 NaN → 후보 배제.
                # 'residual_reversal'(v16.17)은 시장·섹터 회귀 잔차의 반전 시그널이다 — 점수가
                # 가격 패널이 아니라 지표 전용 전체 이력에서 나오고(engine/residual_factor.py),
                # 시장·섹터를 모르는 종목은 NaN → 후보 배제. 순위·지연·후보 풀 계약은 같다.
                # 종목 간 횡단면 순위라 진입 신호 없이 순위 자체가 진입이 된다. 회전(월간 등)은
                # 달력 리밸런싱(engine/rebalance.py + simulator의 목표비중/재구성 경로)이 구동한다.
                try:
                    from engine.indicators import lookback_return_panel

                    lookback = int(risk_params.get('ranking_lookback_days') or 60)
                    # price_df(ffill+bfill)가 아니라 raw_price_df를 쓴다(v13.3) — 상장 전
                    # bfill 구간이 'N일 수익률'을 상장 이후 수익률로 위장해 관측 미달
                    # 신규 상장 종목이 상위권으로 매수됐다(2023-12-01 실측: 상장 10거래일째
                    # 에코프로머티 '상위 1%'). 변동성 랭킹 v13.2와 같은 계약 — 관측 미달은
                    # NaN → 아래 valid 마스크가 후보에서 배제한다.
                    if ranking_metric == 'relative_return':
                        from engine.market_index import relative_return_panel
                        momentum = relative_return_panel(rank_price_df, lookback, self.loader.data_dir)
                    elif ranking_metric == 'residual_reversal':
                        from engine import residual_factor
                        _accum = int(risk_params.get('ranking_accumulation_days')
                                     or residual_factor.DEFAULT_ACCUMULATION)
                        momentum = residual_factor.residual_reversal_panel(
                            rank_price_df, lookback, _accum, self.loader.data_dir)
                        if momentum is None or not momentum.notna().any().any():
                            # 지수 시계열이 없거나 시장·섹터를 아는 종목이 없다 — 조용한 0거래 금지.
                            self.warnings.add(rw.warning(
                                rw.RANK_METRIC_DATA_MISSING, tr.part(tr.RESIDUAL_REVERSAL_METRIC)))
                            raise RuntimeError("잔차 반전 시그널을 계산할 수 없습니다")
                    elif ranking_metric == 'pead':
                        # 실적 서프라이즈(v16.19): SUE와 발표일 초과수익률의 횡단면 z-score
                        # 평균. 발표 자격 창(편입 지연·제외) 밖은 NaN이라 '발표 후 N일이
                        # 지난 종목만, M일이 지나면 제외'가 시그널 자체로 표현된다.
                        from engine import earnings_factor
                        _pead_delay = int(risk_params.get('ranking_entry_delay_days')
                                          or earnings_factor.DEFAULT_ENTRY_DELAY_DAYS)
                        _pead_expiry = int(risk_params.get('ranking_expiry_days')
                                           or earnings_factor.DEFAULT_EXPIRY_DAYS)
                        momentum = earnings_factor.pead_panel(
                            rank_price_df, self.loader.data_dir,
                            entry_delay_days=_pead_delay, expiry_days=_pead_expiry)
                        if momentum is None or not momentum.notna().any().any():
                            # 분기 실적을 아는 종목이 없다 — 조용한 0거래 금지.
                            self.warnings.add(rw.warning(
                                rw.RANK_METRIC_DATA_MISSING, tr.part(tr.PEAD_METRIC)))
                            raise RuntimeError("실적 서프라이즈 시그널을 계산할 수 없습니다")
                    else:
                        momentum = lookback_return_panel(
                            rank_price_df, lookback, int(risk_params.get('ranking_skip_days') or 0))
                    momentum = _to_ext(momentum)
                    pct = momentum.rank(axis=1, pct=True)
                    # 방향(v16.2): top(기본)=수익률 높은 순, bottom=낮은 순(역발상 — '최근
                    # 3개월 수익률 오름차순'). 변동성·재무·복합 분기는 모두 direction을 읽는데
                    # 이 분기만 읽지 않아 bottom 요청이 조용히 모멘텀으로 실행됐다(정반대 전략).
                    _direction = str(risk_params.get('ranking_direction') or 'top')
                    rank_df = (1.0 - pct) if _direction == 'bottom' else pct
                    # 수익률이 정의되지 않은 초기 lookback 구간(NaN)에는 종목을 후보에서 제외한다.
                    # 그러지 않으면 순위가 0으로 동률이 되어 임의 종목을 사서 들고 있게 된다.
                    valid = momentum.notna()
                    _abs_thr = risk_params.get('absolute_momentum_threshold_pct')
                    if _abs_thr is not None and ranking_metric == 'return':
                        # 절대 모멘텀(v16.28, 듀얼 모멘텀의 절반): 최근 수익률이 임계 이하면 순위와 무관하게 후보 밖.
                        _abs_mask = momentum > (float(_abs_thr) / 100.0)
                        _abs_excluded_days = int(((~_abs_mask) & valid).any(axis=1).sum())
                        valid = valid & _abs_mask
                        self.warnings.add(rw.warning(
                            rw.ABS_MOMENTUM_APPLIED, f"{float(_abs_thr):g}", _abs_excluded_days))
                    if exec_type == 'next_open':
                        rank_df = _delay_to_window(rank_df)
                        valid = _delay_to_window(valid, fill_value=False)
                    rank_df = _to_window(rank_df).fillna(0.0)
                    valid = _to_window(valid).fillna(False).astype(bool)
                    # 진입 신호가 없으면(선정=진입) 수익률이 정의된 전 종목을 후보로 만들어 상위 K를 채운다.
                    # C4: 이 오버라이드가 대형주(KOSPI200) 마스크와 유동성 게이트를
                    # 덮어쓰지 않도록 두 마스크를 후보 풀에 다시 결합한다.
                    _entry_conditions = (req.get('entry') or {}).get('conditions') or []
                    if not _entry_conditions:
                        pool = self._ranking_selection_pool(available_df, valid, large_cap_mask, _liq_pool)
                        ents_df = pool

                        # 랭킹 매수는 개별 조건식이 없어 SignalEngine이 사유를 만들지 못하고
                        # (entry.conditions 비어 있음 → generate_signals가 전부 None 반환)
                        # result_handler의 하드코딩 폴백("매수 조건 충족 (전략 시그널)")으로
                        # 뭉개진다. 후보일(pool=True)마다 그날의 수익률 백분위를 사유로
                        # 남겨 실제 매수 근거(몇 % 상위였는지)가 드러나게 한다.
                        _rebal_kr = _REBAL_PERIOD_TEMPLATES.get(
                            str(risk_params.get('rebalancing_period') or ''), '')
                        _max_pos = risk_params.get('max_positions')
                        _rebal_note = self._build_rebal_note(
                            _rebal_kr, _max_pos, _qg_n, _sel_pct,
                            group_cap=risk_params.get('ranking_group_cap'),
                        )
                        _dir_seg = tr.part(tr.RANK_BOTTOM if _direction == 'bottom' else tr.RANK_TOP)
                        _rank_tpl = (tr.RANKING_RELATIVE_RETURN if ranking_metric == 'relative_return'
                                     else tr.RANKING_RETURN)
                        _residual = ranking_metric == 'residual_reversal'
                        _pead = ranking_metric == 'pead'
                        _skip = int(risk_params.get('ranking_skip_days') or 0)
                        _top_pct_df = (1.0 - rank_df) * 100.0
                        for _sym in processed_symbols:
                            _mask = pool[_sym]
                            if not _mask.any():
                                continue
                            _pct_vals = _top_pct_df.loc[_mask, _sym]
                            _reason_ser = pd.Series(np.nan, index=common_index, dtype=object)
                            if _skip and ranking_metric == 'return':
                                _reason_ser.loc[_mask] = _pct_vals.apply(
                                    lambda p: tr.encode([tr.part(
                                        tr.RANKING_RETURN_SKIP, lookback, _skip, _dir_seg,
                                        max(1, round(p)), _rebal_note,
                                    )])
                                )
                            elif _residual:
                                _reason_ser.loc[_mask] = _pct_vals.apply(
                                    lambda p: tr.encode([tr.part(
                                        tr.RANKING_RESIDUAL_REVERSAL, lookback, _accum, _dir_seg,
                                        max(1, round(p)), _rebal_note,
                                    )])
                                )
                            elif _pead:
                                _reason_ser.loc[_mask] = _pct_vals.apply(
                                    lambda p: tr.encode([tr.part(
                                        tr.RANKING_PEAD, _pead_delay, _pead_expiry, _dir_seg,
                                        max(1, round(p)), _rebal_note,
                                    )])
                                )
                            else:
                                _reason_ser.loc[_mask] = _pct_vals.apply(
                                    lambda p: tr.encode([tr.part(
                                        _rank_tpl, lookback, _dir_seg, max(1, round(p)), _rebal_note
                                    )])
                                )
                            all_entry_reasons[_sym] = _reason_ser
                except Exception as e:
                    import logging
                    logging.getLogger(__name__).warning(f"[BacktestEngine] 수익률 랭킹 계산 실패: {e}")
                    rank_df = None
            elif ranking_metric == 'taa':
                # 전술 자산배분 템플릿(v16.29): 모델이 정한 목표 비중 패널을 랭킹 점수·후보·비중 기준으로 쓴다.
                try:
                    from engine import taa as _taa_mod
                    _taa = risk_params.get('taa') or {}
                    _panel = _taa_mod.taa_weight_panel(
                        rank_price_df.reindex(columns=processed_symbols), str(_taa.get('model')),
                        list(_taa.get('offensive') or []), list(_taa.get('defensive') or []),
                        list(_taa.get('canary') or []), _taa.get('top_n'), _taa.get('breadth'),
                        int(_taa.get('protection') or 1))
                    _panel = _to_ext(_panel)
                    valid = _panel.notna() & (_panel > 0)
                    rank_df = _panel
                    if exec_type == 'next_open':
                        rank_df = _delay_to_window(rank_df)
                        valid = _delay_to_window(valid, fill_value=False)
                    rank_df = _to_window(rank_df).fillna(0.0)
                    valid = _to_window(valid).fillna(False).astype(bool)
                    _taa_basis = rank_df
                    ents_df = self._ranking_selection_pool(available_df, valid, large_cap_mask, _liq_pool)
                    _model_label = str(_taa.get('model') or '').upper()
                    for _sym in processed_symbols:
                        _mask = ents_df[_sym]
                        if not _mask.any():
                            continue
                        _w = rank_df.loc[_mask, _sym] * 100.0
                        _reason_ser = pd.Series(np.nan, index=common_index, dtype=object)
                        _reason_ser.loc[_mask] = _w.apply(
                            lambda w: tr.encode([tr.part(tr.TAA_ENTRY, _model_label, f"{w:.0f}")]))
                        all_entry_reasons[_sym] = _reason_ser
                    self.warnings.add(rw.warning(
                        rw.TAA_APPLIED, _model_label, len(_taa.get('offensive') or []),
                        len(_taa.get('defensive') or []), len(_taa.get('canary') or []),
                        int(_taa.get('top_n') or _taa_mod.DEFAULT_TOP_N.get(str(_taa.get('model')), 1))))
                except Exception as e:
                    import logging
                    logging.getLogger(__name__).warning(f"[BacktestEngine] 전술 자산배분 계산 실패: {e}")
                    self.warnings.add(rw.warning(rw.RANK_METRIC_DATA_MISSING, "전술 자산배분"))
                    rank_df = None
            elif ranking_metric == 'volatility':
                # 변동성 랭킹: N일 일수익률 롤링 표준편차(연환산 %) 순위로 종목 선정.
                # 모멘텀('return')과 같은 계약 — 순위 자체가 진입, 회전은 달력 리밸런싱.
                # 방향 미지정 기본은 bottom(저변동성 선호)이다 — 무언의 top은 '가장 출렁이는
                # 종목 선정'으로 전략이 뒤집힌다(컴파일러도 온톨로지 lower_better로 bottom을 채움).
                try:
                    from engine.indicators import annualized_volatility_panel
                    lookback = int(risk_params.get('ranking_lookback_days') or 60)
                    # price_df(ffill+bfill)가 아니라 raw_price_df를 쓴다 — 상장 전 bfill
                    # 구간의 가짜 0% 수익률이 변동성을 0으로 위장해 신규 상장 종목이
                    # 최상위로 선정되는 오염 방지(v13.2, 함수 docstring 참조).
                    vol_df = _to_ext(annualized_volatility_panel(rank_price_df, lookback))
                    pct = vol_df.rank(axis=1, pct=True)
                    _direction = str(risk_params.get('ranking_direction') or 'bottom')
                    rank_df = (1.0 - pct) if _direction == 'bottom' else pct
                    # 변동성이 정의되지 않은 초기 lookback 구간(NaN)은 후보에서 제외한다
                    # (momentum 분기와 같은 이유 — 0 동률로 임의 종목이 선정되는 것 방지).
                    valid = vol_df.notna()
                    if exec_type == 'next_open':
                        rank_df = _delay_to_window(rank_df)
                        valid = _delay_to_window(valid, fill_value=False)
                    rank_df = _to_window(rank_df).fillna(0.0)
                    valid = _to_window(valid).fillna(False).astype(bool)
                    _entry_conditions = (req.get('entry') or {}).get('conditions') or []
                    if not _entry_conditions:
                        # 랭킹 단독 전략(선정=진입): 대형주 마스크·유동성 게이트 재결합(C4와 동일).
                        pool = self._ranking_selection_pool(available_df, valid, large_cap_mask, _liq_pool)
                        ents_df = pool

                        # 매수 사유: 그날의 변동성 백분위(momentum 분기와 같은 계약).
                        _rebal_kr = _REBAL_PERIOD_TEMPLATES.get(
                            str(risk_params.get('rebalancing_period') or ''), '')
                        _max_pos = risk_params.get('max_positions')
                        _rebal_note = self._build_rebal_note(
                            _rebal_kr, _max_pos, _qg_n, _sel_pct,
                            group_cap=risk_params.get('ranking_group_cap'),
                        )
                        _dir_seg = tr.part(tr.RANK_BOTTOM if _direction == 'bottom' else tr.RANK_TOP)
                        _top_pct_df = (1.0 - rank_df) * 100.0
                        for _sym in processed_symbols:
                            _mask = pool[_sym]
                            if not _mask.any():
                                continue
                            _pct_vals = _top_pct_df.loc[_mask, _sym]
                            _reason_ser = pd.Series(np.nan, index=common_index, dtype=object)
                            _reason_ser.loc[_mask] = _pct_vals.apply(
                                lambda p: tr.encode([tr.part(
                                    tr.RANKING_VOLATILITY, lookback, _dir_seg, max(1, round(p)), _rebal_note
                                )])
                            )
                            all_entry_reasons[_sym] = _reason_ser
                except Exception as e:
                    import logging
                    logging.getLogger(__name__).warning(f"[BacktestEngine] 변동성 랭킹 계산 실패: {e}")
                    rank_df = None
            elif ranking_metric == 'composite':
                # 복합 순위 합산(FR-BT-063): 구성 지표마다 횡단면 백분위 순위(방향 기준 '좋은
                # 쪽'이 높게)를 매겨 동일 가중 평균한다 — 순위 합산이 가장 낮은 종목이 최상위가
                # 되는 것과 같은 정렬. 어느 한 지표라도 없는 종목은 후보에서 배제한다(순위 합산이
                # 정의되지 않으므로 — 중립값 위장 금지, 재무 랭킹 NaN 계약과 동일). 구성 지표의
                # 순위는 전 지표가 정의된 종목 풀 안에서만 매긴다(그래야 백분위 평균 = 순위 합산).
                rank_df, valid, _missing_labels = self._composite_rank_panel(
                    _rank_components, rank_price_df, all_fund_rank_values,
                    common_index, processed_symbols, exec_type,
                    default_lookback=risk_params.get('ranking_lookback_days'),
                    signal_delay=signal_delay, data_dir=self.loader.data_dir,
                    ext_index=ext_index,
                    pre_fund_values={m: _pre_panel("fund_rank_values", m) for m in _rank_metric_cols},
                )
                if _missing_labels:
                    self.warnings.add(rw.warning(
                        rw.COMPOSITE_RANK_DATA_MISSING, rw.label_list(_missing_labels),
                    ))
                elif rank_df is not None:
                    _entry_conditions = (req.get('entry') or {}).get('conditions') or []
                    if not _entry_conditions:
                        # 랭킹 단독 전략(선정=진입): 다른 랭킹 분기와 같은 후보 풀 계약
                        # (대형주 마스크·유동성 게이트 재결합)과 매수 사유 계약.
                        pool = self._ranking_selection_pool(available_df, valid, large_cap_mask, _liq_pool)
                        ents_df = pool
                        _rebal_kr = _REBAL_PERIOD_TEMPLATES.get(
                            str(risk_params.get('rebalancing_period') or ''), '')
                        _rebal_note = self._build_rebal_note(
                            _rebal_kr, risk_params.get('max_positions'), _qg_n, _sel_pct,
                            group_cap=risk_params.get('ranking_group_cap'),
                        )
                        _metric_seg = _composite_ranking_label_segment(
                            _rank_components, risk_params.get('ranking_lookback_days'))
                        _top_pct_df = (1.0 - rank_df) * 100.0
                        for _sym in processed_symbols:
                            _mask = pool[_sym]
                            if not _mask.any():
                                continue
                            _pct_vals = _top_pct_df.loc[_mask, _sym]
                            _reason_ser = pd.Series(np.nan, index=common_index, dtype=object)
                            _reason_ser.loc[_mask] = _pct_vals.apply(
                                lambda p: tr.encode([tr.part(
                                    tr.RANKING_COMPOSITE, _metric_seg, max(1, round(p)), _rebal_note
                                )])
                            )
                            all_entry_reasons[_sym] = _reason_ser
            elif ranking_metric and not all_fund_rank_values.get(ranking_metric):
                # 재무 랭킹을 요청했는데 유니버스 전체에 그 컬럼이 없다 — 조용한 0거래로
                # 두지 않고 경고로 드러낸다(커버리지 로그 FR-BT-016과 같은 정직성 계약).
                self.warnings.add(rw.warning(
                    rw.RANK_METRIC_DATA_MISSING,
                    tr.part(FUNDAMENTAL_LABELS.get(ranking_metric, ranking_metric)),
                ))
            elif ranking_metric:
                # 재무 팩터 랭킹: as-of 재무 컬럼(연간 결산 전진충전) 값 순위로 상위 종목 선정.
                # 모멘텀('return') 랭킹과 같은 계약 — 순위 자체가 진입, 회전은 달력 리밸런싱.
                # NaN(재무 없음·자본잠식 등)은 중립값으로 위장시키지 않고 후보에서 자연 배제한다
                # (pbr/roe 블렌드와 같은 이유 — 아래 legacy 분기 주석 참고).
                try:
                    metric_df = pd.DataFrame(
                        all_fund_rank_values[ranking_metric], index=common_index,
                        columns=processed_symbols,
                    )
                    metric_df = _extend(metric_df, _pre_panel("fund_rank_values", ranking_metric).astype(float)).ffill()
                    if exec_type == 'next_open':
                        # 진입 신호는 이미 1일 shift됨 — 랭킹도 전일 값 기준으로 맞춘다(look-ahead 방지).
                        # 창 첫날은 창 직전 거래일 값(v16.12).
                        metric_df = _delay_to_window(metric_df).ffill()
                    pct = metric_df.rank(axis=1, pct=True)
                    # top=값 높은 순(기본), bottom=값 낮은 순(예: 'PER 낮은 상위 N종목').
                    _direction = str(risk_params.get('ranking_direction') or 'top')
                    rank_df = pct if _direction != 'bottom' else (1.0 - pct)
                    valid = metric_df.notna()
                    rank_df = rank_df.fillna(0.0)
                    _entry_conditions = (req.get('entry') or {}).get('conditions') or []
                    if not _entry_conditions:
                        # 랭킹 단독 전략(선정=진입): 값이 정의된 전 종목을 후보로 만들되
                        # 대형주 마스크·유동성 게이트를 다시 결합한다(momentum 분기 C4와 동일).
                        pool = self._ranking_selection_pool(available_df, valid, large_cap_mask, _liq_pool)
                        ents_df = pool

                        # 매수 사유: 그날의 지표 백분위(momentum 분기와 같은 계약 —
                        # 사유가 없으면 result_handler 폴백 문구로 뭉개진다).
                        _metric_seg = tr.part(FUNDAMENTAL_LABELS.get(ranking_metric, ranking_metric))
                        _dir_seg = tr.part(tr.RANK_LOWEST_FIRST) if _direction == 'bottom' else tr.literal("")
                        _rebal_kr = _REBAL_PERIOD_TEMPLATES.get(
                            str(risk_params.get('rebalancing_period') or ''), '')
                        _max_pos = risk_params.get('max_positions')
                        _rebal_note = self._build_rebal_note(
                            _rebal_kr, _max_pos, _qg_n, _sel_pct,
                            group_cap=risk_params.get('ranking_group_cap'),
                        )
                        _top_pct_df = (1.0 - rank_df) * 100.0
                        for _sym in processed_symbols:
                            _mask = pool[_sym]
                            if not _mask.any():
                                continue
                            _pct_vals = _top_pct_df.loc[_mask, _sym]
                            _reason_ser = pd.Series(np.nan, index=common_index, dtype=object)
                            _reason_ser.loc[_mask] = _pct_vals.apply(
                                lambda p: tr.encode([tr.part(
                                    tr.RANKING_FUNDAMENTAL, _metric_seg, _dir_seg, max(1, round(p)), _rebal_note
                                )])
                            )
                            all_entry_reasons[_sym] = _reason_ser
                except Exception as e:
                    import logging
                    logging.getLogger(__name__).warning(f"[BacktestEngine] 재무 팩터 랭킹 계산 실패: {e}")
                    rank_df = None
            elif (not skip_pos) and risk_params.get('ranking_enabled', True):
                # 후보 우선순위(v16.3, 2026-08-18 사용자 결정): 사용자가 랭킹을 말하지 않은
                # 전략에서 매수 조건 충족 종목이 빈 자리(최대 보유)보다 많은 날 — 리밸런싱일
                # 포함 — 은 **최근 N거래일 수익률이 높은 순**으로 우선 담는다. 종전에는 저PBR·
                # 고ROE 블렌드가 이 자리를 조용히 채웠다(사용자가 말한 적 없는 선정 기준).
                # 랭킹 전략(ranking_metric)이 아니므로 후보 자체는 매수 조건이 정하고, 이 순위는
                # 넘치는 날의 우선순위일 뿐이다 — 실제로 넘친 날이 있었으면 경고로 고지한다.
                try:
                    from engine.indicators import lookback_return_panel

                    _tiebreak = _to_ext(lookback_return_panel(rank_price_df, _TIEBREAK_LOOKBACK_DAYS))
                    rank_df = _tiebreak.rank(axis=1, pct=True)
                    if exec_type == 'next_open':
                        rank_df = _delay_to_window(rank_df)
                    rank_df = _to_window(rank_df)
                    # 수익률이 정의되지 않은 종목(신규 상장 등)은 후보에서 빼지 않고 최하위로
                    # 둔다 — 후보 자격은 매수 조건이 정하므로 우선순위만 뒤로 보낸다.
                    rank_df = rank_df.fillna(0.0)
                    _tiebreak_rank_used = True
                except Exception as e:
                    import logging
                    logging.getLogger(__name__).warning(f"[BacktestEngine] 후보 우선순위 계산 실패: {e}")
                    rank_df = None

            _t2 = _time.time()
            print(f"[BT-ENGINE] Phase1 완료: {_t2-_t1:.2f}s ({len(processed_symbols)}종목 처리)", flush=True)

            # ── 정액 적립식(v16.20)·정기 인출(v16.33) ── 현금흐름이 있는 요청은 별도 장부로 계산한다.
            _contribution = contribution_settings(risk_params)
            _withdrawal = withdrawal_settings(risk_params)
            if _contribution is not None or _withdrawal is not None:
                final = self._run_contribution_backtest(
                    req, risk_params, options, _contribution, init_cash,
                    price_df, exec_px_df, available_df, common_index,
                    processed_symbols, apply_dividends,
                    exec_type=exec_type, signal_delay=signal_delay,
                    withdrawal=_withdrawal)
                final["resolution_logs"] = all_resolution_logs
                return final

            simulator_options = dict(options)
            simulator_options.setdefault('execution_type', exec_type)

            # ── 분위 그룹 모드 게이트 ──
            # 성립 조건: 랭킹(rank_df)과 정기 리밸런싱이 있어야 한다. 성립하면 메인
            # 실행을 1그룹(랭킹 최상위 분위 구간) 포트폴리오로 잡는다.
            _quantile_active = False
            if _qg_n >= 2:
                _rebal_ok = str(risk_params.get('rebalancing_period') or 'none') != 'none'
                if rank_df is None:
                    self.warnings.add(rw.warning(rw.QUANTILE_NEEDS_RANKING))
                elif not _rebal_ok:
                    self.warnings.add(rw.warning(rw.QUANTILE_NEEDS_REBALANCE))
                else:
                    _quantile_active = True
                    risk_params = dict(risk_params)
                    risk_params['ranking_band'] = [1, _qg_n]

            # 매수 조건이 있는 전략(신호·재무 필터)은 리밸런싱을 켜도 매수 조건이 후보를 정한다
            # (v16.3): 리밸런싱일이 아닌 날의 매수 신호도 빈 자리만큼 담고, 매도 신호도 그대로
            # 청산한다. 순수 랭킹 전략(선정=진입, entry.conditions 비어 있음)만 달력 회전이다.
            _entry_signal_driven = bool((req.get('entry') or {}).get('conditions'))
            if _entry_signal_driven:
                risk_params = dict(risk_params)
                risk_params['entry_signal_driven'] = True

            # ── 종목당 비중 상한(v16.18) ── 상한 × 최대 종목 수가 100%에 못 미치면 남는 몫은 현금이다.
            # 수익률이 '일부만 투자한 결과'임을 조용히 두지 않고 결과 경고로 알린다.
            _cap_pct = risk_params.get('max_position_weight_pct')
            _cap_max_pos = risk_params.get('max_positions')
            if _cap_pct is not None and _cap_max_pos and not skip_pos:
                _cap_total = float(_cap_pct) * int(_cap_max_pos)
                if _cap_total < 100.0 - 1e-9:
                    self.warnings.add(rw.warning(
                        rw.POSITION_WEIGHT_CAP_LEAVES_CASH,
                        f"{float(_cap_pct):g}", int(_cap_max_pos), f"{_cap_total:g}"))

            # ── 변동성 역비중·시장 국면 필터(v16.14) ──
            # 둘 다 신호·순위와 같은 지연 규칙으로 맞춘다(next_open이면 전일 정보, 창 첫날은 창
            # 직전 거래일 정보). 역비중은 σ가 정의된 종목만 담을 수 있으므로(1/σ) 후보를 σ 유효
            # 종목으로 좁힌다 — 신규 상장 종목이 σ 없이 들어와 비중을 정할 수 없는 일을 막는다.
            vol_df = None
            if _inverse_volatility_allocation(risk_params):
                if str(risk_params.get('rebalancing_period') or 'none') == 'none':
                    self.warnings.add(rw.warning(rw.INVERSE_VOL_NEEDS_REBALANCE))
                else:
                    from engine.indicators import annualized_volatility_panel
                    _alloc_lb = int(risk_params.get('allocation_lookback_days') or 60)
                    _vol_ext = _to_ext(annualized_volatility_panel(rank_price_df, _alloc_lb))
                    vol_df = (_delay_to_window(_vol_ext) if exec_type == 'next_open'
                              else _to_window(_vol_ext))
                    ents_df = ents_df & vol_df.notna()
            # ── 비중 방식 확장(v16.28): 시총·최적화(최소분산·리스크 패리티·최대 샤프·최소 CVaR)·고정 배분 ──
            alloc_ctx = None
            _alloc_method = str(risk_params.get('allocation_type') or 'equal')
            if _alloc_method in _pw.BASIS_METHODS + _pw.OPTIMIZER_METHODS + ('fixed',):
                _alloc_label = tr.part(rw.ALLOCATION_LABELS.get(_alloc_method, _alloc_method))
                _needs_rebal = str(risk_params.get('rebalancing_period') or 'none') == 'none'                     and _alloc_method != 'fixed'
                if _needs_rebal:
                    self.warnings.add(rw.warning(rw.ALLOCATION_NEEDS_REBALANCE, _alloc_label))
                else:
                    alloc_ctx = self._allocation_context(
                        _alloc_method, risk_params, processed_symbols, rank_price_df, common_index,
                        exec_type, signal_delay, all_market_caps, price_df, _pre_panel, _extend,
                        _delay_to_window, _to_window, schedule_basis=_taa_basis)
                    if alloc_ctx is None:
                        self.warnings.add(rw.warning(rw.ALLOCATION_FALLBACK_DAYS, _alloc_label, 0))
            # ATR 포지션 사이징(v16.28)의 ATR÷주가 패널 — 신호와 같은 지연.
            size_df = None
            _sizing = risk_params.get('position_sizing') or {}
            if _sizing.get('method') == 'atr_risk':
                from engine.indicators import atr_pct_panel
                _atr_p = int(_sizing.get('atr_period') or 14)
                _atr = atr_pct_panel(high_df, low_df, price_df, _atr_p)
                size_df = _atr.shift(signal_delay) if exec_type == 'next_open' else _atr
            # 거래량 비례 슬리피지(v16.28)의 평균 거래대금 패널 — 신호와 같은 지연.
            adv_df = None
            if options.get('slippage_model') == 'volume_impact' and all_trading_values:
                from engine.simulator import ADV_LOOKBACK_DAYS
                _tv = pd.DataFrame(all_trading_values, index=common_index, columns=processed_symbols).astype(float)
                _adv = _tv.rolling(ADV_LOOKBACK_DAYS, min_periods=1).mean()
                adv_df = _adv.shift(signal_delay) if exec_type == 'next_open' else _adv
            exposure = None
            _regime = risk_params.get('market_regime')
            if _regime:
                exposure = self._market_regime_exposure(
                    _regime, ext_index, _n_pre, signal_delay if exec_type == 'next_open' else 0)
                if exposure is None:
                    self.warnings.add(rw.warning(
                        rw.MARKET_REGIME_INDEX_MISSING, str(_regime.get('index') or 'KOSPI')))
                else:
                    _off_days = int((exposure < 1.0).sum())
                    _pct = float(_regime.get('exposure_pct') or 0.0)
                    _kind, _cond_args = regime_condition_args(_regime)
                    self.warnings.add(rw.warning(
                        {'ma': rw.MARKET_REGIME_APPLIED, 'vol': rw.MARKET_REGIME_VOL_APPLIED,
                         'any': rw.MARKET_REGIME_ANY_APPLIED}[_kind],
                        *_cond_args, _off_days,
                        str(int(_pct)) if _pct == int(_pct) else f"{_pct:g}",
                    ))

            # 매크로 조건 필터(v16.31) — 금리·환율·VIX 조건 충족일의 목표 노출. 시장 국면 노출과는
            # 더 낮은 쪽(min)으로 겹치고, 사유는 조건별로 남긴다.
            exposure_reasons = None
            _macro = risk_params.get('macro_filters')
            if _macro:
                _m_exp, _m_reasons, _m_stats = self._macro_exposure(
                    _macro, ext_index, _n_pre, signal_delay if exec_type == 'next_open' else 0)
                if _m_exp is not None:
                    exposure = _m_exp if exposure is None else np.minimum(exposure, _m_exp)
                    exposure_reasons = _m_reasons
                    for _label, _cond, _days, _pct in _m_stats:
                        self.warnings.add(rw.warning(rw.MACRO_FILTER_APPLIED, _label, _cond, _days, _pct))

            # 계절 필터(v16.25) — 투자하는 달만 노출 1, 그 밖은 0. 체결일(행 날짜)의 달로 판정하므로
            # 지연을 따로 밀지 않는다(첫 거래일 시가에 정리·편입). 시장 국면 노출과 곱으로 중첩.
            _season = risk_params.get('seasonal_months')
            if _season:
                _season_exp = self._seasonal_exposure(_season, common_index)
                exposure = _season_exp if exposure is None else exposure * _season_exp
                _months_label = "·".join(str(int(m)) for m in _season)
                _season_reason = tr.encode([tr.part(tr.SEASONAL_EXIT, _months_label)])
                _season_reasons = np.array(
                    [_season_reason if e <= 0.0 else None for e in _season_exp], dtype=object)
                if exposure_reasons is None:
                    exposure_reasons = _season_reasons
                else:
                    exposure_reasons = np.where(_season_exp <= 0.0, _season_reasons, exposure_reasons)
                self.warnings.add(rw.warning(
                    rw.SEASONAL_FILTER_APPLIED, _months_label, int((_season_exp <= 0.0).sum())))

            def _fresh_alloc_ctx():
                """부가 실행(분위 그룹·리밸런싱 비교)용 비중 방식 사본 — 패널은 공유(읽기 전용)하고
                적용/폴백 횟수만 0에서 다시 센다. 같은 객체를 넘기면 본 결과 고지 숫자가 부풀어 오른다."""
                import dataclasses as _dc
                return None if alloc_ctx is None else _dc.replace(alloc_ctx, applied_days=0, fallback_days=0)

            pf = self.simulator.run(
                price_df, exec_px_df, ents_df, exts_df, risk_params, simulator_options,
                rank_df=rank_df, high_df=high_df, low_df=low_df, available_df=available_df,
                vol_df=vol_df, exposure=exposure, exposure_reasons=exposure_reasons,
                alloc_ctx=alloc_ctx, cash_asset_idx=_cash_idx, size_df=size_df, adv_df=adv_df,
            )
            _t3 = _time.time()
            print(f"[BT-ENGINE] Simulator 완료: {_t3-_t2:.2f}s", flush=True)
            self._add_v1628_warnings(risk_params, options, alloc_ctx, _cash_asset, _cash_idx)
            # 포트폴리오 최대 낙폭 한도(v16.24) — 한도가 있으면 닿았든 아니든 결과에 고지한다
            # (한도가 죽은 코드로 표시만 되던 2026-09-23 이전 상태와 구분).
            _mdd_events = getattr(self.simulator, 'mdd_events', None)
            if _mdd_events is not None:
                _mdd_limit = float(risk_params.get('max_mdd_limit_pct') or 0.0)
                _mdd_limit_s = str(int(_mdd_limit)) if _mdd_limit == int(_mdd_limit) else f"{_mdd_limit:g}"
                if _mdd_events:
                    self.warnings.add(rw.warning(rw.MDD_LIMIT_APPLIED, _mdd_limit_s, len(_mdd_events)))
                else:
                    self.warnings.add(rw.warning(rw.MDD_LIMIT_NOT_TRIGGERED, _mdd_limit_s))
            # 목표 변동성(v16.25) — 노출을 낮춘 날 수를 고지한다.
            _vt_days = getattr(self.simulator, 'vol_target_days', None)
            if _vt_days is not None:
                from engine.simulator import VOL_TARGET_WINDOW
                _vt = float(risk_params.get('target_volatility_pct') or 0.0)
                self.warnings.add(rw.warning(
                    rw.VOL_TARGET_APPLIED, str(int(_vt)) if _vt == int(_vt) else f"{_vt:g}",
                    VOL_TARGET_WINDOW, int(_vt_days)))
                self.warnings.add(rw.warning(rw.VOL_TARGET_REALIZED_MAY_DIFFER, VOL_TARGET_WINDOW))

            # ── 리밸런싱 기간별 비교(FR-BT-064)를 Phase1 풀 워커에 미리 제출 ──
            # 결과 화면 전용 재시뮬레이션(6주기)이라 메인 결과 정리(Format)와 겹쳐 돌린다 —
            # 시뮬레이터 입력 프레임을 넘기고 아래 조립 지점에서 행을 받는다. 풀이 없거나
            # 최적화 세션이면 제출하지 않는다(세션은 아예 만들지 않음, 풀 없음은 동기 경로).
            _rc_job = None
            _rc_periods_todo = None
            if not self.in_optimization_session:
                from engine.rebalance_comparison import periods_to_simulate
                _rc_periods_todo = periods_to_simulate(risk_params)
                _rc_pool = self._phase1_pool() if len(_rc_periods_todo) > 1 else None
                if _rc_pool is not None:
                    try:
                        _rc_job = _rc_pool.submit_rebalance_rows(
                            {
                                "frames": {
                                    "price_df": price_df, "exec_px_df": exec_px_df, "ents_df": ents_df,
                                    "exts_df": exts_df, "rank_df": rank_df, "high_df": high_df,
                                    "low_df": low_df, "available_df": available_df,
                                    "vol_df": vol_df, "exposure": exposure,
                                    "exposure_reasons": exposure_reasons,
                                    "alloc_ctx": alloc_ctx, "cash_asset_idx": _cash_idx,
                                    "size_df": size_df, "adv_df": adv_df,
                                },
                                "simulator_options": simulator_options,
                                "risk_params": risk_params,
                                "init_cash": float(risk_params.get('init_cash') or 10000000.0),
                            },
                            list(_rc_periods_todo),
                        )
                    except Exception as _rc_exc:
                        print(f"[BT-ENGINE] 리밸런싱 비교 워커 제출 실패 — 동기 경로: {_rc_exc}", flush=True)
                        _rc_job = None

            # 넘친 날 고지(v16.3): 랭킹을 말하지 않은 전략에서 매수 조건 충족 종목이 빈 자리보다
            # 많았던 날이 있으면, 무엇이 골랐는지 결과에 남긴다(조용한 기본값 금지).
            _overflow_days = int(getattr(self.simulator, 'overflow_days', 0) or 0)
            if _tiebreak_rank_used and _overflow_days > 0:
                _cap_note = risk_params.get('max_positions')
                self.warnings.add(rw.warning(
                    rw.OVERFLOW_TIEBREAK, _cap_note, _overflow_days, _TIEBREAK_LOOKBACK_DAYS,
                ))

            # 5. Benchmark ETF 로드
            benchmark_prices, _benchmark_name = self._load_benchmark_prices(
                req, processed_symbols, common_index, apply_dividends, _div_tax)

            # 5. Format
            _region = self.region_of(req, processed_symbols)
            _rf_rate, _rf_disclosure, _inflation = self.reference_rates(_region, options, common_index)
            final = self.handler.format_results(
                pf, processed_symbols, all_entries, all_exits,
                all_entry_reasons, all_exit_reasons, common_index,
                risk_params, exec_type, init_cash,
                benchmark_prices=benchmark_prices,
                benchmark_label=_benchmark_name,
                risk_free_rate=_rf_rate,
                exit_reason_overrides=getattr(self.simulator, 'exit_reason_overrides', None),
                entry_reason_overrides=getattr(self.simulator, 'entry_reason_overrides', None),
                entry_context=getattr(self, 'macro_entry_context', None) if _macro else None,
            )
            final["universe_id"] = req.get('universe_id') or ''
            # 위험조정 지표의 기준 금리와 실질(물가 조정) 수익률 — 무엇을 기준으로 계산했는지 공시한다.
            final["riskFreeRate"] = _rf_disclosure
            final["inflation"] = self.real_returns(final, _inflation)
            # 이 결과가 실제로 적용한 거래 비용 — 설정 화면 값이 아니라 엔진이 해석한 값을 결과
            # 로그에 남긴다(기록에서 다시 연 결과도 어떤 비용으로 계산됐는지 알 수 있게).
            final["tradingCosts"] = applied_trading_costs(options, common_index)
            final["tradingCosts"]["dividendTaxRate"] = _div_tax if apply_dividends else None
            if apply_dividends and _div_tax > 0:
                self.warnings.add(rw.warning(rw.DIVIDEND_TAX_APPLIED, round(_div_tax * 100, 2)))
            _t4 = _time.time()
            print(f"[BT-ENGINE] Format 완료: {_t4-_t3:.2f}s", flush=True)
            print(f"[BT-ENGINE] 총 소요: {_t4-_t0:.2f}s", flush=True)

            # 단계별 소요 시간 — 워크포워드 진행 모달에서 시도(trial)마다 표시한다.
            # (BacktestResponse 스키마엔 없어 /backtest HTTP 응답에선 자동으로 무시됨)
            final["timing"] = {
                "phase1": round(_t2 - _t1, 2),
                "simulator": round(_t3 - _t2, 2),
                "format": round(_t4 - _t3, 2),
                "total": round(_t4 - _t0, 2),
                "symbols": len(processed_symbols),
            }

            # 팩터 예측력 통계(v16.26) — 랭킹 점수가 있고 정기 리밸런싱이 있는 전략만(과거 통계).
            # 결과 심화 분석(v16.30) — 귀인·팩터 노출·거래 분포·VaR·롤링·턴오버·유동성·다중 벤치마크.
            # 부가 통계라 실패해도 결과를 막지 않고, 최적화 세션(시도마다 버려지는 결과)에서는 만들지 않는다.
            final["analytics"] = None
            final["turnover"] = None
            if not self.in_optimization_session:
                try:
                    from engine import result_analytics as _ra
                    from engine.indicators import lookback_return_panel as _lrp
                    _mom = _to_window(_lrp(rank_price_df, 252, 21)) if len(rank_price_df) > 252 else None
                    _tv_panel = (pd.DataFrame(all_trading_values, index=common_index, columns=processed_symbols)
                                 if all_trading_values else None)
                    _mcap_panel = (pd.DataFrame(all_market_caps, index=common_index, columns=processed_symbols)
                                   if all_market_caps else None)
                    _pbr_panel = (pd.DataFrame(all_pbr, index=common_index, columns=processed_symbols)
                                  if all_pbr else None)
                    final["analytics"] = _ra.build_analytics(
                        pf=pf, symbols=processed_symbols, common_index=common_index, init_cash=init_cash,
                        high_values=high_df.values, low_values=low_df.values,
                        trading_values=_tv_panel, market_caps=_mcap_panel, pbr=_pbr_panel,
                        prices=_to_window(rank_price_df.reindex(columns=processed_symbols)),
                        momentum=_mom, benchmark_prices=benchmark_prices, loader=self.loader,
                        region=_region, apply_dividends=apply_dividends,
                        dividend_tax_rate=_div_tax,
                        risk_free_rate=_rf_rate, extra_benchmark=(
                            self.resolve_benchmark_choice((req.get('options') or {}).get('benchmark'))))
                    final["turnover"] = (final["analytics"].get("turnover") or {}).get("annual")
                except Exception as _ae:  # noqa: BLE001 — 부가 통계가 결과를 막으면 안 된다
                    import logging
                    logging.getLogger(__name__).warning(f"[BacktestEngine] 심화 분석 계산 실패: {_ae}")
            final["factorIc"] = None
            if rank_df is not None and str(risk_params.get('rebalancing_period') or 'none') != 'none':
                try:
                    from engine.rebalance import compute_rebalance_dates as _crd
                    final["factorIc"] = self._factor_ic_stats(
                        rank_df, price_df, _crd(common_index, str(risk_params.get('rebalancing_period'))))
                except Exception as _ice:  # noqa: BLE001 — 부가 통계가 결과를 막으면 안 된다
                    import logging
                    logging.getLogger(__name__).warning(f"[BacktestEngine] 팩터 IC 계산 실패: {_ice}")
            # ── 분위 그룹 비교 실행 (FR-BT-060) ──
            # rank_df·신호는 이미 계산돼 있으므로 그룹별로는 시뮬레이션만 반복한다.
            # 그룹 비교는 순수 리밸런싱 기준(개별 손절/익절/트레일링/보유기간 미적용) —
            # 동일 규칙으로 G개 그룹을 나란히 비교하기 위해서다.
            if _quantile_active:
                _init_cash_val = float(risk_params.get('init_cash') or 10000000.0)
                _group_rp_base = dict(risk_params)
                for _k in ('stop_loss_pct', 'take_profit_pct', 'trailing_stop_pct',
                           'max_holding_days', 'max_mdd_limit_pct'):
                    _group_rp_base[_k] = None
                # 변동성 랭킹의 방향 미지정 기본은 bottom(저변동성 선호) — 랭킹 분기와 동일.
                _dir_default = 'bottom' if ranking_metric == 'volatility' else 'top'
                _dir_bottom = str(risk_params.get('ranking_direction') or _dir_default) == 'bottom'
                if ranking_metric == 'return':
                    _metric_kr = f"최근 {int(risk_params.get('ranking_lookback_days') or 60)}거래일 수익률"
                elif ranking_metric == 'relative_return':
                    _metric_kr = f"최근 {int(risk_params.get('ranking_lookback_days') or 60)}거래일 시장 대비 초과수익률"
                elif ranking_metric == 'volatility':
                    _metric_kr = f"최근 {int(risk_params.get('ranking_lookback_days') or 60)}거래일 변동성"
                elif ranking_metric == 'composite':
                    _metric_kr = _composite_ranking_label(_rank_components, risk_params.get('ranking_lookback_days'))
                else:
                    _metric_kr = FUNDAMENTAL_LABELS.get(ranking_metric, ranking_metric)
                # 복합 순위는 구성 지표마다 방향이 다르다(라벨 안에 병기) — 합산 점수의 상위 순.
                _order_kr = "상위" if ranking_metric == 'composite' else ("낮은" if _dir_bottom else "높은")
                _groups_out = []
                _group_sim = Simulator()
                for _g in range(1, _qg_n + 1):
                    _rp = dict(_group_rp_base)
                    _rp['ranking_band'] = [_g, _qg_n]
                    try:
                        _pf_g = _group_sim.run(
                            price_df, exec_px_df, ents_df, exts_df, _rp, simulator_options,
                            rank_df=rank_df, high_df=high_df, low_df=low_df,
                            available_df=available_df, vol_df=vol_df, exposure=exposure,
                            exposure_reasons=exposure_reasons,
                            # 비중 방식·현금 대체 자산·사이징도 본 결과와 같은 기준이어야 그룹 비교가 성립한다
                            # (v16.28 배선 누락 수리). 적용 횟수 카운터는 그룹마다 새로 센다(본 결과 고지 오염 방지).
                            alloc_ctx=_fresh_alloc_ctx(), cash_asset_idx=_cash_idx,
                            size_df=size_df, adv_df=adv_df,
                        )
                        _summary = self._quantile_group_summary(_pf_g, _init_cash_val)
                    except Exception as _ge:
                        import logging
                        logging.getLogger(__name__).warning(
                            f"[BacktestEngine] 분위 그룹 {_g}/{_qg_n} 시뮬레이션 실패: {_ge}"
                        )
                        continue
                    _lo = round((_g - 1) * 100 / _qg_n)
                    _hi = round(_g * 100 / _qg_n)
                    _summary.update({
                        "group": _g,
                        "pctRange": [_lo, _hi],
                        "label": f"{_g}그룹 ({_metric_kr} {_order_kr} 순 {_lo}~{_hi}%)",
                    })
                    _groups_out.append(_summary)
                if _groups_out:
                    final["quantileGroups"] = {
                        "groups": _groups_out,
                        "metricLabel": _metric_kr,
                        "orderLabel": f"{_metric_kr} {_order_kr} 순",
                        "groupCount": _qg_n,
                        "mainGroup": 1,
                        # 그룹당 보유 상한(FR-BT-060b) — 없으면 그룹 구간 전체 보유.
                        "groupCap": risk_params.get('ranking_group_cap'),
                    }
                    self.warnings.add(rw.warning(rw.QUANTILE_GROUPS_PURE_REBALANCE, _qg_n))
                _t5 = _time.time()
                final["timing"]["quantileGroups"] = round(_t5 - _t4, 2)
                print(f"[BT-ENGINE] 분위 {_qg_n}그룹 완료: {_t5-_t4:.2f}s", flush=True)

            # ── 리밸런싱 기간별 결과 비교 (FR-BT-064) ──
            # 1단계 입력(가격·신호·랭킹)은 그대로 두고 rebalancing_period만 6주기로 바꿔
            # 시뮬레이션만 반복한다 — 결과 화면 탭이 별도 실행 없이 바로 보여준다.
            # 비교 실패는 메인 결과에 영향을 주지 않는다(로그만).
            # 최적화 세션(시도별 지표만 쓰는 반복) 안에서는 만들지 않는다 — 결과 화면 전용.
            if self.in_optimization_session:
                final["rebalanceComparison"] = None
            else:
                try:
                    from engine.rebalance_comparison import (
                        assemble_comparison, run_rebalance_period_comparison,
                    )
                    _t_rc0 = _time.time()
                    _rc_rows = None
                    if _rc_job is not None:
                        # 워커가 Format 동안 돌려 둔 행을 받는다 — 실패하면 동기 경로로 다시 계산한다.
                        try:
                            _rc_rows = _rc_job.result(timeout_s=float(os.environ.get("BACKTEST_TIMEOUT_S", "600")))
                        except Exception as _rc_exc:
                            print(f"[BT-ENGINE] 리밸런싱 비교 워커 결과 실패 — 동기 재계산: {_rc_exc}", flush=True)
                            _rc_rows = None
                    if _rc_rows is not None:
                        final["rebalanceComparison"] = assemble_comparison(_rc_rows, risk_params)
                        _rc_where = f"워커 {len(_rc_rows)}행 대기"
                    else:
                        final["rebalanceComparison"] = run_rebalance_period_comparison(
                            lambda _rp: Simulator().run(
                                price_df, exec_px_df, ents_df, exts_df, _rp, simulator_options,
                                rank_df=rank_df, high_df=high_df, low_df=low_df, available_df=available_df,
                                vol_df=vol_df, exposure=exposure, exposure_reasons=exposure_reasons,
                                alloc_ctx=_fresh_alloc_ctx(), cash_asset_idx=_cash_idx,
                                size_df=size_df, adv_df=adv_df,
                            ),
                            risk_params,
                            float(risk_params.get('init_cash') or 10000000.0),
                        )
                        _rc_where = f"동기 {len(_rc_periods_todo or ())}주기"
                    final["timing"]["rebalanceComparison"] = round(_time.time() - _t_rc0, 2)
                    print(f"[BT-ENGINE] 리밸런싱 6주기 비교 완료: {_time.time()-_t_rc0:.2f}s ({_rc_where})", flush=True)
                except Exception as _rce:
                    import logging
                    logging.getLogger(__name__).warning(f"[BacktestEngine] 리밸런싱 기간별 비교 실패: {_rce}")

            # Add no-trades warning
            if pf.trades.count() == 0:
                liquidity_excluded = [
                    rw.symbol_of(w)
                    for w in self.warnings
                    if tr.first_template(w) == rw.SYMBOL_LIQUIDITY_BELOW
                ]
                if liquidity_excluded:
                    excluded_list = [tr.literal(", ".join(liquidity_excluded[:3]))]
                    if len(liquidity_excluded) > 3:
                        excluded_list.append(tr.part(rw.MORE_SYMBOLS, len(liquidity_excluded) - 3))
                    self.warnings.add(rw.compose(
                        tr.part(rw.NO_TRADES),
                        tr.part(rw.NO_TRADES_LIQUIDITY_DETAIL, len(liquidity_excluded), excluded_list),
                    ))
                else:
                    self.warnings.add(rw.warning(rw.NO_TRADES))

            # ── 신뢰성 공시 경고 (감사 H5/H7/H8 등) ──────────────────────────
            _rebal_period = str(risk_params.get('rebalancing_period') or 'none')
            _has_pos_risk = (not risk_params.get('skip_risk_management', False)) and any(
                float(risk_params.get(k) or 0) > 0
                for k in ('stop_loss_pct', 'take_profit_pct', 'trailing_stop_pct', 'max_holding_days')
            )
            _weights_only = str(
                risk_params.get('rebalance_method') or 'reconstitute'
            ) == 'weights_only'
            if _rebal_period != 'none' and risk_params.get('max_positions') and (
                _has_pos_risk or _entry_signal_driven
            ):
                # H8: 리스크 관리와 혼합된 리밸런싱, 그리고 매수 조건이 있는 전략의 리밸런싱은
                # 커스텀 루프로 돈다. 방식에 따라 하는 일이 반대다 — 종목 교체(reconstitution)는
                # 목표 밖 보유를 편출하고 비중은 리셋하지 않으며, 비중 유지(weights_only)는
                # 편출 없이 비중만 균등으로 되돌린다(FR-BT-067).
                if _weights_only:
                    self.warnings.add(rw.warning(rw.REBALANCE_WEIGHTS_ONLY))
                elif _entry_signal_driven:
                    self.warnings.add(rw.warning(rw.REBALANCE_RECONSTITUTE))
                else:
                    self.warnings.add(rw.warning(rw.REBALANCE_WITH_RISK_EXITS))

            _tax_raw = options.get('sell_tax_rate')
            if _tax_raw is not None:
                if float(_tax_raw) > 0:
                    self.warnings.add(rw.warning(rw.SELL_TAX_APPLIED, f"{float(_tax_raw) * 100:.2f}"))
            else:
                from engine.transaction_tax import kr_sell_tax_rates
                _rates = kr_sell_tax_rates(common_index)
                _lo, _hi = float(_rates.min()) * 100, float(_rates.max()) * 100
                if _lo == _hi:
                    self.warnings.add(rw.warning(rw.SELL_TAX_APPLIED_WITH_RURAL, f"{_hi:.2f}"))
                else:
                    self.warnings.add(rw.warning(rw.SELL_TAX_SCHEDULE_APPLIED, f"{_hi:.2f}", f"{_lo:.2f}"))

            # 1년 미만 구간의 CAGR은 정의대로 연환산하지만, 짧은 표본을 1년으로
            # 늘리는 과정에서 잡음이 함께 증폭된다 — 값을 왜곡하는 대신 고지한다.
            _bt_years, _ = ResultHandler.time_base(common_index)
            if 0 < _bt_years < 1.0:
                self.warnings.add(rw.warning(rw.SHORT_PERIOD_ANNUALIZED, f"{_bt_years * 12:.0f}"))

            _n_trades = int(pf.trades.count())
            if 0 < _n_trades < 30:
                self.warnings.add(rw.warning(rw.FEW_TRADES, _n_trades))

            if ai_needed:
                # H7: 백테스트 구간이 AI 모델 학습 데이터와 겹치면 인샘플 낙관 편향
                _meta = _ai_model_meta()
                _train_end = _ai_model_train_end()
                _val_end = _ai_model_val_end(_meta)
                if _train_end and (_period_start_str is None or _period_start_str < _train_end):
                    self.warnings.add(rw.warning(rw.AI_TRAIN_OVERLAP, _train_end))
                # 검증 구간도 인샘플이다 — 신호 임계값·조기종료가 이 구간으로 정해졌다.
                if _val_end and (_period_start_str is None or _period_start_str < _val_end):
                    self.warnings.add(rw.warning(rw.AI_VALIDATION_OVERLAP, _val_end))

            # H5: 체결 규모 사후 검증 — 매수 금액이 전일 거래대금 한도를 초과한 거래 수
            try:
                _liq_viol = 0
                if all_trading_values and liquid_limit > 0:
                    for sig in final.get("signals", []):
                        if sig.get("type") != "buy":
                            continue
                        tv_ser = all_trading_values.get(sig.get("symbol"))
                        if tv_ser is None or len(tv_ser) < 2:
                            continue
                        pos = tv_ser.index.searchsorted(pd.Timestamp(sig["date"]))
                        if pos >= 1:
                            prev_tv = float(tv_ser.iloc[pos - 1])
                            if prev_tv > 0 and sig.get("amount", 0) > prev_tv * (liquid_limit / 100.0):
                                _liq_viol += 1
                if _liq_viol > 0:
                    self.warnings.add(rw.warning(rw.LIQUIDITY_LIMIT_EXCEEDED, _liq_viol, f"{liquid_limit:.0f}"))
            except Exception:
                pass

            # 데이터 커버리지 리포트 — 각 펀더멘털 지표가 실제로 어떤 데이터로/얼마나
            # 계산됐는지 결과 로그에 투명하게 남기고, 부족 시 경고를 warnings에 합류시킨다.
            if _coverage_acc is not None:
                _coverage_report = _coverage_acc.build()
                final["dataCoverage"] = _coverage_report
                for _parts in _coverage_report.get("warningParts", []):
                    self.warnings.add(tr.encode(_parts))

            # 경고는 한국어 문장(warnings, 종전과 동일)과 세그먼트(warningParts)를 같은 순서로
            # 싣는다 — 프론트가 세그먼트를 t()로 옮긴다(/us 영어). engine/result_warnings.py 참조.
            _warning_texts, _warning_parts = rw.finalize(self.warnings)
            _pf_warnings = [str(w) for w in getattr(pf, 'warnings', [])]
            final["warnings"] = _warning_texts + _pf_warnings
            final["warningParts"] = _warning_parts + [[tr.literal(w)] for w in _pf_warnings]
            final["resolution_logs"] = all_resolution_logs
            return final

        except Exception as e:
            import traceback; traceback.print_exc()
            raise e
