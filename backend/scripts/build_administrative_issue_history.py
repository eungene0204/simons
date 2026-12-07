"""관리종목 지정 이력 구축(엔진 v16.59) — KIND 공시 검색 → data/kr-administrative-issues.json.

출처: KIND 상세검색(kind.krx.co.kr/disclosure/details.do, 공시 제목 '관리종목')의 거래소
시장조치 공시. DART에는 2010년대 이후 지정·해제 공시가 넘어오지 않는다(2015·2023년 3~4월 실측 0건).

입력은 사용자 원문이 아니라 거래소가 붙인 공시 제목이다 — 제목 형식으로 사건 종류를 가른다.

  지정:      '관리종목지정' / '관리종목지정(사유)'
  해제:      '관리종목해제…' / '관리종목지정해제…'
  상태 유지: '관리종목지정사유변경·추가·일부해제·…및상장폐지기준일변경' — 지정 중이라는 뜻
  우선주:    제목에 '우선주'·'종류주식'이 있으면 보통주 구간에 넣지 않는다

구간 규칙:
  - 적용일 = 공시 시각이 15:30(장 마감) 전이면 그날, 이후면 다음 날 — 장 마감 뒤 공시를 그날
    판단에 미리 쓰지 않는다.
  - 지정 → 구간 열기, 해제 → 닫기. 해제 없이 끝나면 null(상장폐지까지 지정).
  - 닫힌 상태에서 상태 유지가 오면 지정 공시가 수집에 없는 것이다 — 확실히 아는 그 공시
    적용일부터 연다(수집 시작일까지 거슬러 올리면 2008년 첫 공시 종목에 8년을 지어낸다).
    닫힌 상태의 해제는 지을 구간이 없다.
  - 종목코드는 재사용된다: 지정된 채 상장폐지된 옛 회사의 열린 구간이 같은 코드로 나중에 상장한
    회사에 이어진다(2026-12-07 실측 9종목, 예: 000030 우리은행 ← 2002년 지정). 종목 정보
    (stock-master.json)의 상장일 전 공시는 옛 회사의 것이라 구간을 만들기 전에 뺀다.
  - 해제 공시가 수집에 없는 구간은 ``KNOWN_MISSING_RELEASES``로 닫는다(근거는 그 표에).
  - 종목코드 = KIND 5자리 회사코드 + '0'(보통주). 2026-12-07 대조: 우리 종목명과 다른 24건은 모두
    영문·옛 이름 표기 차이였다.

Usage:
  cd backend && uv run python scripts/build_administrative_issue_history.py               # 수집+구축
  cd backend && uv run python scripts/build_administrative_issue_history.py --raw raw.json # 저장된 수집본으로 구축
  cd backend && uv run python scripts/build_administrative_issue_history.py --save-raw raw.json
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, Optional

import requests

ROOT = Path(__file__).resolve().parents[2]
OUT_PATH = ROOT / "data" / "kr-administrative-issues.json"
MASTER_PATH = ROOT / "data" / "stock-master.json"
KIND_URL = "https://kind.krx.co.kr/disclosure/details.do"
FIRST_YEAR = 2000
MARKET_CLOSE = (15, 30)

DESIGNATE, RELEASE, HOLD = "designate", "release", "hold"

# 해제 공시가 KIND 검색에 없는 구간 — 지정 증거가 있는 마지막 공시 적용일에서 닫는다(실제 해제일은
# 모른다; 지정을 지어내기보다 덜 빼는 쪽을 택한다). 2026-12-07 실측: 열린 구간 중 마지막 공시
# 1년 뒤에도 20거래일 넘게 거래되고 KIND 현재 관리종목 목록에 없는 종목은 이 셋뿐이었다
# (나머지 80개는 거래정지 상태로 상장폐지까지 지정이 이어진 경우).
KNOWN_MISSING_RELEASES = {
    "003230": "2004-03-31",   # 삼양식품 — 2000~2004 사유변경만, 해제 없음
    "001290": "2005-06-30",   # 상상인증권 — 2003 지정, 2005 상장폐지기준일 변경 뒤 해제 없음
    "001740": "2004-03-31",   # SK네트웍스(보통주) — 2003 지정, 2004 이후 공시는 우선주뿐
}


# ── 공시 제목 분류 ─────────────────────────────────────────────────────────────

def classify_title(title: str) -> Optional[str]:
    """거래소 공시 제목 → 사건 종류. 보통주와 무관하거나 모르는 형식이면 None."""
    t = title.replace(" ", "")
    if "우선주" in t or "종류주식" in t:
        return None
    head = t.split("(", 1)[0]
    if head == "관리종목지정":
        return DESIGNATE
    if head in ("관리종목해제", "관리종목지정해제"):
        return RELEASE
    if head.startswith("관리종목지정사유"):
        return HOLD
    return None


def effective_date(stamp: str) -> date:
    """'YYYY-MM-DD HH:MM' 공시 시각 → 적용일(장 마감 뒤면 다음 날)."""
    at = datetime.strptime(stamp, "%Y-%m-%d %H:%M")
    if (at.hour, at.minute) >= MARKET_CLOSE:
        return at.date() + timedelta(days=1)
    return at.date()


def build_intervals(rows: Iterable[dict],
                    listing_dates: Optional[Dict[str, str]] = None) -> Dict[str, List[list]]:
    """수집 행 → {종목코드: [[시작, 끝|None], ...]} (ISO 날짜 문자열)."""
    listing_dates = listing_dates or {}
    events: Dict[str, list] = {}
    for row in rows:
        kind = classify_title(row["title"])
        if kind is None:
            continue
        symbol = row["code"] + "0"
        listed = listing_dates.get(symbol)
        if listed and effective_date(row["time"]).isoformat() < listed:
            continue                        # 같은 코드를 먼저 쓴 옛 회사의 공시
        events.setdefault(symbol, []).append((row["time"], row["rcept_no"], kind))

    out: Dict[str, List[list]] = {}
    for symbol, items in events.items():
        items.sort()
        spans: List[list] = []
        open_start: Optional[date] = None
        for stamp, _rno, kind in items:
            day = effective_date(stamp)
            if kind == DESIGNATE:
                if open_start is None:
                    open_start = day
                continue
            if kind == RELEASE:
                if open_start is not None and open_start < day:
                    spans.append([open_start.isoformat(), day.isoformat()])
                open_start = None
            elif open_start is None:        # 지정 공시가 수집에 없다 — 아는 시점부터
                open_start = day
        if open_start is not None:
            spans.append([open_start.isoformat(), KNOWN_MISSING_RELEASES.get(symbol)])
        if spans:
            out[symbol] = spans
    return dict(sorted(out.items()))


# ── KIND 수집 ──────────────────────────────────────────────────────────────────

_ROW_TIME = re.compile(r'<td class="txc">(\d{4}-\d{2}-\d{2} \d{2}:\d{2})</td>')
_ROW_CODE = re.compile(r"companysummary_open\('(\w+)'\)[^>]*title='([^']*)'")
_ROW_REPORT = re.compile(r"openDisclsViewer\('(\w+)'[^>]*title='([^']*)'")
_TOTAL = re.compile(r"전체 <em>([\d,]+)</em>")
_BLANK_TYPES = {f"{p}disclosureType{n}": "" for p in ("", "p")
                for n in ("01", "02", "03", "04", "05", "06", "07", "08", "09", "10", "11", "13", "14", "20")}


def _parse_page(text: str) -> List[dict]:
    """검색 결과 표 → 행. 표 전체에 긴 정규식을 걸면 백트래킹으로 멈춰서 <tr> 단위로 자른다."""
    rows = []
    for chunk in text.split("<tr")[1:]:
        tr = chunk.split("</tr>", 1)[0]
        at, code, report = _ROW_TIME.search(tr), _ROW_CODE.search(tr), _ROW_REPORT.search(tr)
        if not (at and code and report):
            continue
        rows.append({
            "time": at.group(1),
            "code": code.group(1),
            "name": html.unescape(code.group(2)).strip(),
            "rcept_no": report.group(1),
            "title": html.unescape(report.group(2)).strip(),
        })
    return rows


def _search(session: requests.Session, start: str, end: str, page: int) -> str:
    data = dict(
        method="searchDetailsSub", currentPageSize="100", pageIndex=str(page), orderMode="1",
        orderStat="D", forward="details_sub", searchCodeType="", repIsuSrtCd="", allRepIsuSrtCd="",
        oldSearchCorpName="", disclosureType="", disTypevalue="", searchCorpName="", business="",
        marketType="", settlementMonth="", securities="", submitOblgNm="", enterprise="",
        fromDate=start, toDate=end, reportNm="관리종목", bfrDsclsType="on", **_BLANK_TYPES,
    )
    for attempt in range(3):
        try:
            resp = session.post(KIND_URL, data=data, timeout=(10, 30))
            resp.raise_for_status()
            return resp.text
        except requests.RequestException:
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"KIND 검색 실패: {start}~{end} p{page}")


def harvest(last_year: int) -> List[dict]:
    session = requests.Session()
    session.headers.update({"User-Agent": "Mozilla/5.0",
                            "Referer": f"{KIND_URL}?method=searchDetailsMain"})
    session.get(f"{KIND_URL}?method=searchDetailsMain", timeout=(10, 30))
    rows: Dict[str, dict] = {}
    for year in range(FIRST_YEAR, last_year + 1):
        for start, end in ((f"{year}-01-01", f"{year}-06-30"), (f"{year}-07-01", f"{year}-12-31")):
            page = 1
            while True:
                text = _search(session, start, end, page)
                time.sleep(1)
                got = _parse_page(text)
                for row in got:
                    rows[row["rcept_no"]] = row
                m = _TOTAL.search(text)
                total = int(m.group(1).replace(",", "")) if m else 0
                if not got or page * 100 >= total:
                    break
                page += 1
        print(f"{year}: 누적 {len(rows)}건", flush=True)
    return sorted(rows.values(), key=lambda r: (r["time"], r["rcept_no"]))


def _dump(payload: dict) -> str:
    """한 줄에 한 종목 — 갱신 diff가 종목 단위로 보이게."""
    head = {k: v for k, v in payload.items() if k != "intervals"}
    lines = [json.dumps(head, ensure_ascii=False)[:-1] + ', "intervals": {']
    items = list(payload["intervals"].items())
    for i, (symbol, spans) in enumerate(items):
        comma = "," if i < len(items) - 1 else ""
        lines.append(f"  {json.dumps(symbol)}: {json.dumps(spans)}{comma}")
    lines.append("}}")
    return "\n".join(lines) + "\n"


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--raw", help="이미 저장된 수집본(JSON)으로 구축")
    ap.add_argument("--save-raw", help="수집본을 이 경로에 저장")
    ap.add_argument("--out", default=str(OUT_PATH))
    args = ap.parse_args(argv)

    if args.raw:
        rows = json.loads(Path(args.raw).read_text(encoding="utf-8"))
    else:
        rows = harvest(date.today().year)
        if args.save_raw:
            Path(args.save_raw).write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")

    coverage_from = min(effective_date(r["time"]) for r in rows)
    master = json.loads(MASTER_PATH.read_text(encoding="utf-8"))["stocks"]
    intervals = build_intervals(rows, {s["symbol"]: s["listingDate"] for s in master if s.get("listingDate")})
    payload = {
        "source": "KIND 공시 상세검색 '관리종목'(거래소 시장조치 공시)",
        "generatedAt": datetime.now().isoformat(timespec="seconds"),
        "coverage_from": coverage_from.isoformat(),
        "coverage_to": max(r["time"][:10] for r in rows),
        "counts": {"disclosures": len(rows), "symbols": len(intervals),
                   "intervals": sum(len(v) for v in intervals.values())},
        "intervals": intervals,
    }
    Path(args.out).write_text(_dump(payload), encoding="utf-8")
    print(json.dumps(payload["counts"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
