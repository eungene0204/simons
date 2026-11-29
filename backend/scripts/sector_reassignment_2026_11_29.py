"""증권 업종 재정의 (2026-11-29 사용자 결정) — 증권 = 증권사만, 스팩은 어느 업종에도 넣지 않는다.

결함(무인 실행 대기열 a08ec66b): "증권 업종 종목 중 ROE 상위 5종목"의 유니버스 304종목 중 증권사·우선주는
약 45곳이고 스팩 약 225·창투/사모 17·캐피탈/카드 6·신탁/인프라 4·결제/택스리펀드 3이 섞여 있었다
(거래 17종목 중 증권사 5곳). 분류 규칙(ksic_sectors·sector_mapper)을 고친 뒤, 현재 '증권'인 종목과
모든 스팩을 같은 규칙으로 다시 계산한다.

  korea-stocks.json(상장) → get_sector_from_industry(심볼, KSIC 업종명, 사명)
  stock-master.json(상폐 백필) → get_sector_from_krx_industry(심볼, KRX 단축 업종명, 사명)
  스팩 → 빈 값(섹터 소속 없음 — 시장 전체 유니버스에는 남는다)

    python backend/scripts/sector_reassignment_2026_11_29.py [--apply]
    python backend/scripts/build_sector_membership.py --apply   # 오버레이 재생성
"""

from __future__ import annotations

import argparse
import collections
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "backend"))

KOREA_STOCKS = REPO / "data" / "korea-stocks.json"
STOCK_MASTER = REPO / "data" / "stock-master.json"
# 코드도 단축 업종명도 아닌 답 — 상폐 지주회사가 KRX 단축명 '금융'으로 백필돼 증권에 있었다.
CUSTOM_BY_NAME: dict[str, str] = {"하림홀딩스": "지주회사"}


def _target(row: dict, listed: bool) -> str:
    from engine.sector_mapper import get_sector_from_industry, get_sector_from_krx_industry, is_spac

    symbol, name, industry = row.get("symbol"), row.get("name") or "", row.get("industry") or ""
    if is_spac(symbol, name):
        return ""
    if row.get("sector") != "증권":
        return row.get("sector") or ""
    if name in CUSTOM_BY_NAME:
        return CUSTOM_BY_NAME[name]
    # 우선주는 모주 섹터를 따른다(universe_pit.sector_map_from_files의 상속 규칙과 같은 뜻 — 섹터는 회사 단위).
    parent = _parent_sectors().get(symbol[:5] + "0") if len(symbol) == 6 and symbol[-1] != "0" else None
    if parent and parent != "증권":
        return parent
    mapper = get_sector_from_industry if listed else get_sector_from_krx_industry
    return mapper(symbol, industry, name) or ""


_CACHE: dict[str, str] = {}


def _parent_sectors() -> dict[str, str]:
    if not _CACHE:
        for row in json.loads(STOCK_MASTER.read_text(encoding="utf-8"))["stocks"]:
            if row.get("sector"):
                _CACHE[row["symbol"]] = row["sector"]
        for row in json.loads(KOREA_STOCKS.read_text(encoding="utf-8")):
            if row.get("sector"):
                _CACHE[row["symbol"]] = row["sector"]
    return _CACHE


def plan() -> list[tuple[str, str, str, str, str]]:
    """(파일, 심볼, 사명, 현행, 새 값) — 바뀌는 것만."""
    changes = []
    for row in json.loads(KOREA_STOCKS.read_text(encoding="utf-8")):
        new = _target(row, listed=True)
        if new != (row.get("sector") or ""):
            changes.append(("korea-stocks", row["symbol"], row.get("name", ""), row.get("sector") or "", new))
    for row in json.loads(STOCK_MASTER.read_text(encoding="utf-8"))["stocks"]:
        if not row.get("sector"):
            continue
        new = _target(row, listed=False)
        if new != row["sector"]:
            changes.append(("stock-master", row["symbol"], row.get("name", ""), row["sector"], new))
    return changes


def apply(changes) -> None:
    by_file = collections.defaultdict(dict)
    for file, symbol, _name, _old, new in changes:
        by_file[file][symbol] = new
    rows = json.loads(KOREA_STOCKS.read_text(encoding="utf-8"))
    for row in rows:
        if row["symbol"] in by_file["korea-stocks"]:
            row["sector"] = by_file["korea-stocks"][row["symbol"]]
    KOREA_STOCKS.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    master = json.loads(STOCK_MASTER.read_text(encoding="utf-8"))
    for row in master["stocks"]:
        if row["symbol"] in by_file["stock-master"]:
            row["sector"] = by_file["stock-master"][row["symbol"]]
    STOCK_MASTER.write_text(json.dumps(master, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    changes = plan()
    tally = collections.Counter((old, new or "(업종 없음)") for _f, _s, _n, old, new in changes)
    for (old, new), n in tally.most_common():
        print(f"{old} → {new}: {n}")
    for file, symbol, name, old, new in changes:
        if new and not (old == "증권" and new in ("증권", "기타 금융")):
            print(f"  [확인] {file} {symbol} {name}: {old} → {new}")
    if args.apply:
        apply(changes)
        print(f"적용 {len(changes)}건")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
