---
name: geo-seo-audit
description: 널스탁 공개 페이지의 GEO(생성형 AI 검색 인용)·SEO를 라이브 사이트 기준으로 측정하고 빈틈만 고치는 절차. zubair-trabzada/geo-seo-claude(MIT)의 점검 기준을 이 저장소의 Next.js 구조에 맞춰 옮긴 것이다. 사용자가 "GEO 해줘", "SEO 점검", "AI가 인용하게 해줘", "llms.txt·llms-full.txt 손봐줘", "구조화 데이터(JSON-LD) 점검", "AI 크롤러 접근 확인", "/geo-seo-audit"라고 할 때 쓴다. 네이버 등록·외부 브랜드 언급 같은 사이트 밖 작업은 다루지 않는다.
---

# GEO·SEO 점검과 수리

> 범용 점검 기준(AI 봇 분류·심각도·측정 명령의 일반형)은 전역 스킬 `geo-site-audit`(`~/.claude/skills/`)에 있다.
> 이 스킬은 널스탁의 파일 위치와 계약만 담는다.

원칙: **먼저 라이브에서 재고, 빠진 것만 고친다.** 이 사이트는 이미 크롤러 허용·llms.txt·llms-full.txt·마크다운 협상·JSON-LD가
갖춰져 있다(2026-11-30 기준). 처음부터 새로 만들지 않는다.

## 1. 측정 (읽기 전용, 라이브 `https://www.nullstock.im`)

```bash
B=https://www.nullstock.im
curl -s $B/robots.txt | head -40                       # 사설 경로 차단 + Sitemap 줄
curl -s $B/llms.txt | head -30                         # 요약 목록, llms-full.txt 링크 포함
curl -s -o /dev/null -w "%{http_code} %{size_download}B\n" $B/llms-full.txt
curl -s $B/sitemap.xml | grep -o "<loc>" | wc -l       # URL 수
for ua in GPTBot ClaudeBot PerplexityBot OAI-SearchBot Google-Extended; do
  printf "%s: " $ua; curl -s -o /dev/null -w "%{http_code}\n" -A "Mozilla/5.0 (compatible; $ua/1.0)" $B/; done
curl -sI -H "Accept: text/markdown" $B/guide/what-is-backtest | grep -i content-type   # text/markdown 이어야 한다
curl -s $B/ | grep -o '"@type":"[A-Za-z]*"' | sort | uniq -c   # 홈 JSON-LD 타입
```

판정 기준(저장소 geo-crawlers·geo-schema·geo-technical에서 추림):
- AI 봇 UA가 200이 아니면(WAF·Caddy 차단) 최우선 결함이다.
- 홈: Organization·WebSite·WebApplication, 랜딩이면 FAQPage. 글: Article·BreadcrumbList(+FAQPage·Dataset).
- 모든 글은 `Accept: text/markdown`에 마크다운을 준다.

## 2. 정본 위치 (고칠 곳)

| 대상 | 파일 |
|---|---|
| 사이트 제목·설명·키워드·홈 JSON-LD·FAQ 문구·사설 경로 | `lib/seo/site.ts` (`HOME_FAQ_KO`, `buildHomeJsonLd`, `PRIVATE_PATHS`) |
| robots·sitemap | `app/robots.ts`, `app/sitemap.ts` |
| llms.txt(요약)·RSS | `lib/guide/feeds.ts`, `app/llms.txt/route.ts`, `app/feed.xml/route.ts` |
| llms-full.txt(전문)·마크다운 판 | `lib/seo/agentMarkdown.ts`(`buildLlmsFullTxt`, `articleMarkdown`), `app/llms-full.txt/route.ts` |
| 글 JSON-LD | `lib/guide/jsonLd.ts` |
| 가이드·방법론·연구노트 본문 | `lib/guide/articles.ts`, `lib/methodology/`, `lib/notes/` |

## 3. 고칠 때의 계약

1. **구조화 데이터는 화면에 보이는 문자열과 같아야 한다.** FAQ처럼 화면과 JSON-LD가 같은 문구를 쓰면 한 상수(`HOME_FAQ_KO`)로
   공유하고, 화면에 안 보이는 페이지(로그인 후 전략 연구소 등)에는 싣지 않는다.
2. **규제 안전 표현**(CLAUDE.md): 추천·유망·전망·수익 보장 표현 금지. 면책 고지는 글마다 붙는다(`articleMarkdown`이 보장).
   AI가 인용하기 좋게 "단정 문장"을 늘리려다 "~이 유리하다"류를 넣지 않는다.
3. **한국어 본문을 정규식으로 점수화한 값으로 글을 고치지 않는다.** 저장소의 `scripts/citability_scorer.py`는 영어 문형("X is a …")
   정규식이라 한국어는 평균 28~35점(F~D)으로 나오지만 의미가 없다(2026-11-29 실측). 원문 의미 판단은 LLM·사람 몫이다.
   인용 가능성은 아래 *구조* 기준으로만 본다: 제목 바로 아래 한두 문장 정의·직답, 글 하나가 자기완결, 표·목록, 기준일·수치·출처 명시.
4. 새 지표·페이지를 sitemap에 넣을지는 색인 가치로 정한다(리다이렉트 URL·로그인 필요 URL 금지 — 서치콘솔 오류).
5. 구조 변경이면 테스트를 같이 추가한다: `lib/seo/site.test.ts`, `lib/seo/agentMarkdown.test.ts`, `lib/guide/feeds.test.ts`.

## 4. 알려진 미착수 후보 (요청 시에만)

- `llms-full.txt`가 약 2MB다. 일부 크롤러는 끝까지 읽지 않을 수 있다 — 최근 노트만 싣거나 가이드·방법론만 담도록 줄이는 선택지.
- 소개(About)·저자 페이지(E-E-A-T). 글 저자는 현재 조직(Organization)이다.
- robots.txt AI 봇별 명시 규칙·Content-Signal: 지금도 `*` 허용이라 효과 거의 없음.
- 사이트 밖(위키·레딧·유튜브 브랜드 언급, 네이버 서치어드바이저)은 코드로 고칠 수 없다.

## 5. 마무리

- 관련 테스트(`npx vitest run lib/seo lib/guide lib/notes`) 통과, 전체 스위트는 수정을 다 끝낸 뒤 한 번.
- 배포 후 1절 명령으로 라이브를 다시 재고 전후를 보고한다. 배포는 커밋·푸시 지시를 받은 뒤에만 한다.

## 출처

점검 항목은 https://github.com/zubair-trabzada/geo-seo-claude (MIT, © Zubair Trabzada)의 geo-audit·geo-crawlers·geo-schema·
geo-llmstxt·geo-technical 스킬에서 가져와 이 프로젝트에 맞게 줄였다. 그 저장소의 설치 스크립트·Python 스크립트는 쓰지 않는다.
