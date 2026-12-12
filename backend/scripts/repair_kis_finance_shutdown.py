"""KIS 재무분석 API 종료(2026-11-11)로 비어 버린 최근 재무 칸을 되살린다.

만료된 캐시를 새로 쓰면서 KIS 값이 사라진 종목(폐지 종목 포함)과, KIS가 최근 사업연도를 주지 않아
값이 끊긴 종목을 고친다. 종목마다
  ① 종료 전 캐시 백업의 레코드로 현재 캐시의 **빈 칸만** 채우고(현재 값이 이긴다),
  ② 최근 사업연도를 DART로 다시 받아 빈 지표를 만들고 주당 지표의 주가 기준을 맞춘 뒤,
  ③ 가격 파일의 빈 칸만 채운다(merge_fundamentals — 기존 값은 바꾸지 않는다).

프로덕션에서 실행한다(parquet 정본=프로덕션):
    python backend/scripts/repair_kis_finance_shutdown.py --backup-dir /tmp/fundbk/data/fundamentals --out-dir /tmp/repair --limit 20
    python backend/scripts/repair_kis_finance_shutdown.py --backup-dir ... --apply
다시 실행하면 아직 비어 있는 종목만 이어서 처리한다. 동기화(sync_data.py)가 도는 동안에는 돌리지 않는다 —
처리 중 가격 파일이 바뀐 종목은 쓰지 않고 changed_during으로 남긴다.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import fundamental_fetcher as ff  # noqa: E402
from engine.fundamental_backfill import refresh_symbol  # noqa: E402

_DATA = Path(__file__).resolve().parent.parent.parent / "data"
_EXPIRED = "2000-01-01T00:00:00"


def restore_records(current: list[dict], backup: list[dict]) -> list[dict]:
    """백업 레코드 위에 현재 레코드를 얹는다 — 현재에 있는 값은 그대로, 빈 칸만 백업이 채운다."""
    filled = [{k: v for k, v in r.items() if v is not None} for r in current]
    return ff._merge_fundamental_records(backup, filled) or []


def latest_eps_missing(pdf: pd.DataFrame) -> bool:
    return not pdf.empty and ("eps" not in pdf.columns or pd.isna(pdf["eps"].iloc[-1]))


def cache_lost_eps(current: list[dict], backup: list[dict]) -> bool:
    """백업에 있던 EPS가 현재 캐시에서 사라졌는가 — 가격 파일이 아직 멀쩡해도 다음 보강부터 빈다."""
    have = {r["year_end"] for r in current if r.get("eps") is not None}
    return any(r.get("eps") is not None and r["year_end"] not in have for r in backup
               if not ff.is_kis_placeholder_record(r))


def read_backup(symbol: str, backup_dir: Path) -> list[dict]:
    try:
        return json.loads((backup_dir / f"{symbol}.json").read_text(encoding="utf-8")).get("fundamentals") or []
    except OSError:
        return []


def needs_repair(symbol: str, delisted: bool, backup_dir: Path) -> bool:
    if not delisted and latest_eps_missing(pd.read_parquet(_DATA / "ohlcv" / f"{symbol}.parquet")):
        return True
    return cache_lost_eps(ff.read_cached_records(symbol), read_backup(symbol, backup_dir))


def repair_symbol(symbol: str, backup_dir: Path, out_dir: Path) -> str:
    source = _DATA / "ohlcv" / f"{symbol}.parquet"
    read_at = source.stat().st_mtime_ns
    pdf = pd.read_parquet(source)
    current = ff.read_cached_records(symbol)
    backup = read_backup(symbol, backup_dir)
    records = restore_records(current, backup)
    if records:
        # 만료로 표시해 두면 fetch_fundamentals가 이 레코드를 이어받아 최근 해만 다시 받는다.
        ff._cache_path(symbol).write_text(json.dumps(
            {"symbol": symbol, "fetched_at": _EXPIRED, "fundamentals": records}, ensure_ascii=False, indent=2),
            encoding="utf-8")
    ff._negative_cache_path(symbol).unlink(missing_ok=True)
    out = refresh_symbol(pdf, symbol)
    if ff.is_dart_pending(symbol):
        return "dart_quota"  # 가격 파일은 건드리지 않는다 — 다음 실행이 이어서 한다
    kept = pdf.notna() & ~(out[pdf.columns].eq(pdf) | pdf.isna())
    if kept.drop(columns=["roe_or_gpa"], errors="ignore").any().any():
        return "changed_existing"
    tmp = out_dir / f"{symbol}.parquet.tmp"
    out.to_parquet(tmp)
    if source.stat().st_mtime_ns != read_at:
        tmp.unlink()
        return "changed_during"
    os.replace(tmp, out_dir / f"{symbol}.parquet")
    return "still_missing" if latest_eps_missing(out) else "repaired"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--backup-dir", type=Path, required=True)
    ap.add_argument("--out-dir", type=Path, help="시험 실행: 캐시와 가격 파일을 여기에 쓴다")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()
    if bool(args.out_dir) == args.apply:
        raise SystemExit("--out-dir(시험) 또는 --apply 중 하나만")

    out_dir = _DATA / "ohlcv"
    if args.out_dir:
        import shutil
        out_dir = args.out_dir / "ohlcv"
        out_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(ff._CACHE_DIR, args.out_dir / "fundamentals", dirs_exist_ok=True)
        ff._CACHE_DIR = args.out_dir / "fundamentals"

    master = json.loads((_DATA / "stock-master.json").read_text(encoding="utf-8"))["stocks"]
    targets = [s["symbol"] for s in master if s.get("hasOhlcv")
               and needs_repair(s["symbol"], bool(s.get("delistingDate")), args.backup_dir)]
    if args.limit:
        targets = targets[:: max(1, len(targets) // args.limit)][: args.limit]
    print(f"[repair] 대상 {len(targets)}종목", flush=True)

    counts: Counter = Counter()
    others: dict[str, list[str]] = {}

    def work(symbol: str) -> tuple[str, str]:
        try:
            return symbol, repair_symbol(symbol, args.backup_dir, out_dir)
        except Exception as error:  # 한 종목의 실패는 그 종목만
            return symbol, f"error:{type(error).__name__}"

    with ThreadPoolExecutor(args.workers) as pool:
        for i, (symbol, status) in enumerate(pool.map(work, targets), 1):
            counts[status] += 1
            if status != "repaired":
                others.setdefault(status, []).append(symbol)
            if i % 50 == 0:
                print(f"[repair] {i}/{len(targets)} {dict(counts)}", flush=True)
    print(f"[repair] {'APPLIED' if args.apply else 'DRY'} {dict(counts)}", flush=True)
    print(json.dumps(others, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
