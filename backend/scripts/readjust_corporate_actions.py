"""미조정 기업 행위 소급 조정 일괄 실행 — data/ohlcv parquet (engine/corporate_action_adjust).

parquet 정본은 프로덕션이다(CLAUDE.md). `--apply`는 **프로덕션에서만** 실행하고 로컬은
mirror_data.py로 받는다. 기본은 보고만 하는 dry-run이다.

    cd backend && uv run python scripts/readjust_corporate_actions.py              # 보고만
    cd backend && uv run python scripts/readjust_corporate_actions.py --apply      # 쓰기(운영)
    ... --symbols 000500 327260   # 일부만
    ... --no-kis                  # KIS 없이(보고만 — KIS 확인 없이는 조정하지 않는다)
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import polars as pl

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from engine.corporate_action_adjust import kis_step_factory, readjust  # noqa: E402

OHLCV = Path(__file__).resolve().parents[2] / "data" / "ohlcv"


def adjust_file(path: Path, kis_step, apply: bool) -> list[dict]:
    raw = pl.read_parquet(path)
    if "change" not in raw.columns or raw.height < 3:
        return []
    out, report = readjust(raw.to_pandas(), path.stem, kis_step)
    if apply and any(r["applied"] for r in report):
        fixed = pl.from_pandas(out).cast(raw.schema, strict=False).select(raw.columns)
        tmp = path.with_suffix(".parquet.tmp")
        fixed.write_parquet(tmp)
        tmp.replace(path)
    return report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--no-kis", action="store_true")
    ap.add_argument("--symbols", nargs="*")
    ap.add_argument("--report", type=Path)
    args = ap.parse_args(argv)

    kis_step = None
    if not args.no_kis:
        from scripts.resync_kis_adjusted import _fetch_window
        kis_step = kis_step_factory(_fetch_window)
    files = ([OHLCV / f"{s}.parquet" for s in args.symbols] if args.symbols
             else sorted(OHLCV.glob("*.parquet")))
    rows: list[dict] = []
    for path in files:
        if not path.exists():
            continue
        try:
            rows += adjust_file(path, kis_step, args.apply)
        except Exception as e:  # noqa: BLE001 — 한 종목 실패가 나머지를 막지 않는다
            rows.append({"symbol": path.stem, "error": repr(e)[:120]})
    applied = [r for r in rows if r.get("applied")]
    by_status: dict = {}
    for r in rows:
        if "status" in r:
            by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    errors = [r for r in rows if "error" in r]
    for r in rows:
        print(json.dumps(r, ensure_ascii=False))
    print(f"[readjust] {'APPLY' if args.apply else 'DRY-RUN'} 사건 조정 {len(applied)}건"
          f"({len({r['symbol'] for r in applied})}종목) · 상태별 {by_status} · 오류 {len(errors)}")
    if args.report:
        args.report.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
