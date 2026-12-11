"""잘린 가격 이력을 백업에서 되살려 앞에 붙인다(2026-12-11, 프로덕션 실행 전용).

일일 동기화가 증분 실패 시 파일을 지우고 KRX에서 다시 받으면서(KRX 종목별 시세는 2014-09-23
이전을 주지 않는다) 현존 종목의 1996~2014년 이력이 사라졌다(수리 6177b3d4). 이 스크립트는
잘리기 전 백업(2026-09-21)에서 현재 파일 첫날 **이전** 행만 가져와 앞에 붙인다.

- 현재 파일의 행은 한 칸도 바꾸지 않는다(검사: 결과의 현재 구간 == 현재 파일).
- 백업 뒤 기업 행위(병합·분할·무상증자)로 수정 기준이 바뀐 종목은 경계 20일의 가격 비율
  (현재/백업)이 일정할 때만 그 비율로 옛 행의 시가·고가·저가·종가를 곱하고 거래량을 나눈다
  (corporate_action_adjust.readjust와 같은 규칙). 비율이 흔들리거나 이음매 수익률이 백업과
  어긋나면 붙이지 않고 보고한다.
- 재다운로드 때 통째로 사라진 칸(dividends·market_cap 등)은 되살린다: 옛 행은 백업 값, 현재 구간은
  총액·비율 칸만 백업의 같은 날 값. 현재 구간 주당 배당은 비워 두고 scripts/backfill_dividends.py로
  다시 만든다. 현재 파일에서 형식이 빈(Null) 칸은 백업 형식으로 넓힌다.
- 백업 뒤에 생긴 칸은 비워 두고, 실제 종가(raw_close)만 KRX 날짜별 캐시
  (data/.raw_close_krx_days/YYYY.parquet)에서 채운다.

실행(프로덕션 컨테이너):
    python backend/scripts/restore_truncated_ohlcv.py --backup-dir /restore/ohlcv --out-dir /restore/out
    python backend/scripts/restore_truncated_ohlcv.py --backup-dir /restore/ohlcv --apply
"""

import argparse
import json
import os
from pathlib import Path

import polars as pl

_ROOT = Path(__file__).resolve().parent.parent.parent
PRICE_COLS = ("open", "high", "low", "close")
BOUNDARY_ROWS = 20
MAX_BOUNDARY_SPREAD = 0.005   # 경계 20일 비율의 (최대-최소)/중앙값
UNIT_RATIO_TOL = 0.002        # 이 안이면 같은 수정 기준(KIS·KRX 반올림 차이)으로 보고 그대로 둔다
MAX_SEAM_GAP = 0.005          # 이음매 하루 수익률이 백업 자신의 수익률과 다른 정도


def restore_symbol(cur: pl.DataFrame, bak: pl.DataFrame, raw: pl.DataFrame | None = None):
    """(결과 DataFrame 또는 None, 보고 dict). raw는 date(Datetime)·raw_close 두 칸(이 종목분)."""
    cur_min = cur["date"].min()
    bak = bak.with_columns(pl.col("date").cast(cur.schema["date"]))
    pre = bak.filter(pl.col("date") < cur_min).sort("date")
    rep = {"cur_min": str(cur_min)[:10], "prepend": len(pre)}
    if pre.is_empty():
        return None, {**rep, "status": "nothing_to_prepend"}

    head = (cur.select("date", "close").sort("date").head(BOUNDARY_ROWS)
            .join(bak.select("date", pl.col("close").alias("bak_close")), on="date")
            .filter((pl.col("close") > 0) & (pl.col("bak_close") > 0)))
    if len(head) < 5:
        return None, {**rep, "status": "no_overlap"}
    ratios = head["close"] / head["bak_close"]
    r = float(ratios.median())
    spread = float((ratios.max() - ratios.min()) / r)
    rep.update(ratio=r, spread=spread)
    if spread > MAX_BOUNDARY_SPREAD:
        return None, {**rep, "status": "unstable_boundary"}
    scale = 1.0 if abs(r - 1.0) < UNIT_RATIO_TOL else r
    rep["scale"] = scale

    # 이음매: 백업의 (마지막 옛 날 → 현재 첫날) 수익률과 붙인 뒤의 같은 수익률이 같아야 한다.
    last_pre_close = float(pre["close"][-1])
    bak_first = bak.filter(pl.col("date") == cur_min)["close"]
    cur_first = float(cur.filter(pl.col("date") == cur_min)["close"][0])
    if len(bak_first) and last_pre_close > 0 and float(bak_first[0]) > 0:
        bak_ret = float(bak_first[0]) / last_pre_close
        new_ret = cur_first / (last_pre_close * scale)
        rep["seam_gap"] = abs(new_ret / bak_ret - 1.0)
        if rep["seam_gap"] > MAX_SEAM_GAP:
            return None, {**rep, "status": "seam_mismatch"}

    if scale != 1.0:
        pre = pre.with_columns(
            *[(pl.col(c) * scale).alias(c) for c in PRICE_COLS if c in pre.columns],
            *([(pl.col("volume") / scale).alias("volume")] if "volume" in pre.columns else []),
        )

    # 결과 칸: 현재 칸 + 재다운로드 때 함께 사라진 백업 전용 칸(dividends·market_cap 등).
    # 현재 파일에서 형식이 비어 있는(Null) 칸은 백업 형식으로 넓힌다(값 손실 방지).
    bak_only = [c for c in pre.columns if c not in cur.columns]
    schema = {c: (pre.schema[c] if cur.schema[c] == pl.Null and c in pre.columns else cur.schema[c])
              for c in cur.columns}
    schema.update({c: pre.schema[c] for c in bak_only})
    cols = list(schema)
    rep["restored_cols"] = bak_only
    added = sorted(set(cur.columns) - set(pre.columns))
    rep["added_null_cols"] = added
    if scale != 1.0 and "dividends" in bak_only:   # 주당 배당도 가격과 같은 수정 기준으로
        pre = pre.with_columns((pl.col("dividends") * scale).alias("dividends"))
    pre = pre.with_columns([pl.lit(None).cast(schema[c]).alias(c) for c in added])
    before_nulls = {c: pre[c].null_count() for c in cols}
    pre = pre.select([pl.col(c).cast(schema[c], strict=False) for c in cols])
    lost = [c for c in cols if pre[c].null_count() != before_nulls[c]]
    if lost:
        return None, {**rep, "status": "cast_lost_values", "cols": lost}

    # 현재 구간: 기존 값은 그대로, 사라진 칸 중 총액·비율 칸만 백업의 같은 날 값으로 되살린다.
    # 주당 값(dividends)은 그 사이 수정 기준이 바뀌었을 수 있어 비워 두고 배당 백필로 다시 만든다.
    cur_x = cur.select([pl.col(c).cast(schema[c]) for c in cur.columns])
    fill = [c for c in bak_only if c != "dividends"]
    if fill:
        cur_x = cur_x.join(bak.select("date", *[pl.col(c).cast(schema[c]) for c in fill]),
                           on="date", how="left")
    cur_x = cur_x.with_columns([pl.lit(None).cast(schema[c]).alias(c) for c in bak_only if c not in fill])
    cur_x = cur_x.select(cols)
    rep["current_filled"] = {c: len(cur_x) - cur_x[c].null_count() for c in fill}

    if raw is not None and "raw_close" in cur.columns and not raw.is_empty():
        pre = (pre.drop("raw_close")
               .join(raw.select(pl.col("date").cast(schema["date"]),
                                pl.col("raw_close").cast(schema["raw_close"])), on="date", how="left")
               .select(cols))
        rep["raw_close_filled"] = len(pre) - pre["raw_close"].null_count()

    out = pl.concat([pre, cur_x]).sort("date")
    if out["date"].n_unique() != len(out):
        return None, {**rep, "status": "duplicate_dates"}
    kept = out.filter(pl.col("date") >= cur_min).select(cur.columns)
    if not kept.equals(cur.sort("date").select([pl.col(c).cast(schema[c]) for c in cur.columns])):
        return None, {**rep, "status": "current_rows_changed"}
    rep["status"] = "ok"
    rep["new_min"] = str(out["date"].min())[:10]
    return out, rep


def _load_raw_cache(cache_dir: Path, symbols: set[str]) -> dict[str, pl.DataFrame]:
    frames = []
    for f in sorted(cache_dir.glob("*.parquet")):
        frames.append(pl.read_parquet(f).filter(pl.col("symbol").is_in(list(symbols))))
    if not frames:
        return {}
    allr = pl.concat(frames).with_columns(pl.col("date").str.strptime(pl.Datetime("us"), "%Y%m%d"))
    return {k[0]: g.select("date", "raw_close") for k, g in allr.group_by(["symbol"])}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--backup-dir", required=True)
    ap.add_argument("--data-dir", default=str(_ROOT / "data" / "ohlcv"))
    ap.add_argument("--raw-cache-dir", default=str(_ROOT / "data" / ".raw_close_krx_days"))
    ap.add_argument("--out-dir", help="시험 실행: 결과를 여기에 쓴다(운영 파일은 건드리지 않음)")
    ap.add_argument("--apply", action="store_true", help="운영 파일을 원자적으로 교체한다")
    ap.add_argument("--report", default="restore_report.jsonl")
    args = ap.parse_args()
    if bool(args.out_dir) == bool(args.apply):
        raise SystemExit("--out-dir(시험) 또는 --apply 중 하나만")

    data_dir, bak_dir = Path(args.data_dir), Path(args.backup_dir)
    cands = []
    for f in sorted(data_dir.glob("*.parquet")):
        b = bak_dir / f.name
        if b.exists() and pl.read_parquet(b, columns=["date"])["date"].min() < pl.read_parquet(f, columns=["date"])["date"].min():
            cands.append(f.stem)
    print(f"[restore] candidates={len(cands)}", flush=True)
    raw = _load_raw_cache(Path(args.raw_cache_dir), set(cands))
    if args.out_dir:
        os.makedirs(args.out_dir, exist_ok=True)
    counts: dict[str, int] = {}
    with open(args.report, "w", encoding="utf-8") as rf:
        for sym in cands:
            path = data_dir / f"{sym}.parquet"
            cur = pl.read_parquet(path)
            out, rep = restore_symbol(cur, pl.read_parquet(bak_dir / f"{sym}.parquet"), raw.get(sym))
            rep["sym"] = sym
            if out is not None:
                rep["rows_before"], rep["rows_after"] = len(cur), len(out)
                if args.apply:
                    tmp = path.with_suffix(".parquet.restore_tmp")
                    out.write_parquet(tmp)
                    os.replace(tmp, path)
                else:
                    out.write_parquet(Path(args.out_dir) / f"{sym}.parquet")
            counts[rep["status"]] = counts.get(rep["status"], 0) + 1
            rf.write(json.dumps(rep, ensure_ascii=False, default=str) + "\n")
    print(f"[restore] {'APPLIED' if args.apply else 'DRY'} {counts}", flush=True)


if __name__ == "__main__":
    main()
