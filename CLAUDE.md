# CLAUDE.md

### 2026-10-14 KR 남은 구현 전체 반영

사용자 승인으로 앞서 남긴 세 구현을 모두 `../simons-wt/interpretation-replay-stage2`에 작성했다. 활성 KR 프론트/파서·빌더는 구조화 LLM 판정만 의미 권위로 사용하고 regex 롤백을 열지 않는다. 모든 고지 후보의 생산자/필드 근거를 최종 값과 대조한다. 서버 revision/hash/최신 요청 lease의 실제 CAS, 채팅 복원의 version 에코와 늦은 응답 차단을 연결했다. 레거시 정의는 보존하며 활성 KR 해석기로 쓰지 않는다. US·검증은 제외했고 모든 검사는 NOT_RUN, 원래 checkout backend 복사·커밋·운영 적용은 하지 않았다. 아래 격차 표는 원래 checkout 및 과거 상태를 포함한다. 현재 격리 구현의 범위는 [전체 완료 기록](docs/development/interpretation-stability-all-remaining-2026-10-14.md)을 따른다.


This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

---

# 🔴 대원칙 — 무엇을 하기 전에 먼저 읽는다

이 두 가지는 다른 모든 지침보다 우선한다. 편의·속도·"답변이 완성돼 보이는 것"보다 우선한다.

## 대원칙 1. 자연어의 의미는 LLM만 해석한다

**Regex가 사용자 원문(`user_input`)의 의미를 판정해서는 안 된다.** Regex는 LLM이 생성한
구조화 출력의 **형식**만 검증·정규화한다. 상세는 [자연어 해석 구조 원칙](#자연어-해석-구조-원칙).

> **판정 기준: 입력이 사용자 원문이면 그것은 해석이다 → LLM.
> 입력이 LLM 출력이고 표기만 보면 결정 가능하면 그것은 정규화다 → 결정론 코드.**

### 코드를 읽거나 쓰기 전에 거치는 체크

1. 지금 만지는 함수의 **입력이 사용자 원문인가?** 그렇다면 정규식·키워드 목록·어휘 매칭을
   추가하거나 확장하지 않는다. 예외는 없다.
2. **기존 코드가 이 계약을 어기고 있으면, 그것을 정상으로 설명하지 않는다.** 코드에 붙은
   주석·근거·"레드팀 QA 방지" 같은 이력은 그 코드가 *의도적*이라는 증거일 뿐
   *허용된다*는 증거가 아니다. 위반을 발견하면 **먼저 위반이라고 보고한다.**
3. **위반을 수정안으로 제시하지 않는다.** "원칙상 아쉽지만" "차선책으로" 같은 단서를 달아
   순위를 매겨 내놓는 것도 제시다. 금지는 비용이 아니다 — 가격을 매길 수 없다.
4. 버그의 원인이 "정규식에 어휘가 부족해서"로 보이면, 그건 **어휘 문제가 아니라 레인 문제**다.
   어휘를 추가하지 말고 그 판정을 LLM 레인으로 옮긴다.
5. 판단이 서지 않으면 **혼자 결정하지 말고 묻는다.** "이건 로깅이니까 괜찮다" 같은 예외
   판정은 내 권한이 아니다.

### 위반 예시 (실제 사고)

- ❌ `_FINANCE_CUE`에 `업종|섹터|테마` 추가 — 어휘 확장으로 증상만 덮는다
- ❌ 원문에 정규식 9개를 돌려 진단 로그를 만든다 — 목적이 로깅이어도 입력이 원문이면 해석이다
- ❌ LLM이 낸 의미 판정을 정규식이 원문을 다시 읽고 뒤집는다(안전망) — 재심 구조는 계약의 역전이다
- ✅ LLM이 뽑은 짧은 문자열(`stock_name`)을 registry에 넘겨 정본 매핑한다
- ✅ LLM 출력의 코드펜스·`<think>` 블록을 걷어내고 JSON 경계를 추출한다
- ✅ 라벨(`OFF_TOPIC`)을 키로 정해진 안내 문구를 고른다

## 대원칙 2. 요청받지 않은 결정을 대신 내리지 않는다

- 스코프를 임의로 넓히거나 좁히지 않는다. 넓혀야 할 근거가 보이면 **먼저 말하고 승인을 받는다.**
- 규칙과 충돌하는 선택지가 유일한 해법으로 보이면, 그 선택지를 실행하지 말고 **충돌을 보고한다.**
- 되돌리기 어려운 변경(커밋·배포·데이터 갱신·외부 전송)은 명시적 지시 없이 하지 않는다.
- 작업 도중 알게 된 사실이 사용자의 전제와 다르면, 조용히 보정하지 말고 **드러낸다.**

## 설명 스타일 — 원인·구조·사고를 설명할 때

버그 원인, 시스템 동작, 사고 경위를 사용자에게 설명할 때는 항상 이 형식을 따른다 (2026-08-05 지시).

1. **결론 한 줄 먼저** — 무슨 일이 일어났는지 비전문가도 읽히는 한 문장으로 요약하고 시작한다.
2. **번호 붙인 단계** — 일어난 순서대로, 한 단계에 한 사건씩.
3. **일상 비유로 먼저, 용어는 병기** — 내부 용어(검증·컴파일·인터프리터·레인 등)는 서류
   심사·조립 같은 일상 비유로 설명하고 실제 용어를 괄호에 병기한다.
4. **본문은 자연어로** — 파일:라인·식별자·코드 인용은 근거로만 덧붙이고 서술의 뼈대로 쓰지 않는다.
5. **"한 줄로: ..." 요약으로 닫는다.**

사용자가 상세를 원하면 기술 상세를 뒤에 덧붙이되, 쉬운 설명이 항상 먼저 온다.

---

## 프로젝트 개요

사용자가 자신만의 주식 투자 전략을 **설계 → 검증 → 최적화 → 실전 시뮬레이션**까지 원스톱으로 수행할 수 있는 종합 투자 시뮬레이션 플랫폼.

## 규제 안전 원칙 (유사투자자문업 회피)

### 핵심 원칙

- 우리 서비스는 투자 연구 및 시뮬레이션 플랫폼이다.
- 본 서비스는 투자 자문, 투자 추천, 개인 맞춤형 금융 조언을 제공하지 않는다.
- 모든 투자 판단은 사용자가 직접 수행한다.
- 시스템은 계산, 백테스트, 시뮬레이션 및 객관적인 과거 데이터 표시만 수행한다.

### 허용되는 기능

#### 전략 연구

- 사용자가 직접 전략 생성
- 조건 블록 조합
- 전략 수정 및 저장
- 전략 비교

#### 백테스트

- 과거 데이터 시뮬레이션
- CAGR
- MDD
- 샤프 비율
- Profit Factor
- 거래 통계
- 수익곡선

#### 가상계좌

- 모의투자만 제공
- 가상 체결
- 포트폴리오 추적
- 거래 내역 조회

#### 데이터 제공

- 차트
- 기술적 지표
- 재무 지표
- 과거 통계 정보

### 절대 구현하면 안 되는 기능

#### 투자 추천

다음 기능은 절대 제공하지 않는다.

- 전략 추천
- 종목 추천
- 섹터 추천
- ETF 추천
- 포트폴리오 추천

금지 예시:

- ❌ “이 전략을 추천합니다.”
- ❌ “전략 A를 사용하는 것이 좋습니다.”
- ❌ “현재는 가치 전략이 유리합니다.”
- ❌ “반도체 업종이 유망합니다.”

#### 시장 전망

다음 기능은 절대 제공하지 않는다.

- 시장 예측
- 시장 전망
- 매수 시점 제안
- 매도 시점 제안

금지 예시:

- ❌ “지금 매수하기 좋은 시기입니다.”
- ❌ “시장이 상승할 가능성이 높습니다.”
- ❌ “계속 보유하는 것이 좋습니다.”

#### 개인 맞춤형 조언

다음 기능은 절대 제공하지 않는다.

- 나이 기반 추천
- 자산 규모 기반 추천
- 소득 기반 추천
- 위험 성향 기반 추천

금지 예시:

- ❌ “40대라면 배당 전략이 적합합니다.”
- ❌ “1억 원이라면 성장주 비중을 늘리는 것이 좋습니다.”

#### AI 코치 기능

다음 기능은 절대 제공하지 않는다.

- 전략 자동 추천
- 전략 자동 개선
- 전략 우열 판단
- 사용자 행동 제안

금지 예시:

- ❌ “이 전략이 더 우수합니다.”
- ❌ “전략 B로 변경하는 것을 추천합니다.”
- ❌ “현재 시장에서는 전략 A가 더 적합합니다.”

### 안전한 표현 원칙

허용:

- ✅ “과거 데이터 기준 CAGR은 12.4%였습니다.”
- ✅ “최대 낙폭은 -18%였습니다.”
- ✅ “총 53회의 거래가 발생했습니다.”
- ✅ “결과는 과거 데이터 기반 시뮬레이션 결과입니다.”
- ✅ “미래 수익은 보장되지 않습니다.”

금지:

- ❌ “이 전략은 앞으로도 잘 작동할 것입니다.”
- ❌ “높은 성과가 기대됩니다.”
- ❌ “좋은 투자 전략입니다.”
- ❌ “추천 전략입니다.”
- ❌ “사용을 권장합니다.”

### UI 및 마케팅에서 금지되는 표현

절대 사용하지 않는다.

- ❌ AI 투자 코치
- ❌ 추천 전략 TOP 10
- ❌ 최고의 전략
- ❌ 2026년 유망 전략
- ❌ 지금 사야 할 종목
- ❌ 지금 팔아야 할 종목
- ❌ 고객 맞춤 전략
- ❌ 수익률 보장

### 권장 표현

사용 가능:

- ✅ 전략 연구소
- ✅ 투자 연구 플랫폼
- ✅ 백테스트 플랫폼
- ✅ 시뮬레이션 플랫폼
- ✅ 사용자 생성 전략
- ✅ 공개 전략
- ✅ 과거 성과 분석
- ✅ 연구 도구


## 개발 명령어

### KR 잔여 안정화 구현 상태 (2026-10-14)

사용자 지시로 US와 게이트/검증을 제외한 잔여 구현을 `../simons-wt/interpretation-replay-stage2`에 작성했다. KR primary의 역할·EMA·기간·보유/리스크 신고 의미 대조는 구조화 LLM 출력으로 옮기고 원문 override 호출을 차단했다. 도메인 그룹 보류와 KR 최종 고지 조립도 연결했다. 원래 checkout backend에는 적용하지 않았으며 모든 검증은 NOT_RUN이다. 아래 미이관 표의 다른 boundary/레거시 부채를 해결 완료로 바꾸지 않는다. [현재 범위·추가 호출·미검증 상태](docs/development/interpretation-stability-remaining-2026-10-14.md).

### 테스트
```bash
# 백엔드 (test_backtest_engine, test_engine_ai, test_ai_sell, test_api_isolation 제외 — 서버/AI 모델 필요)
cd backend && uv run --frozen pytest tests/ --ignore=tests/test_backtest_engine.py --ignore=tests/test_engine_ai.py --ignore=tests/test_ai_sell.py --ignore=tests/test_api_isolation.py

# 단일 백엔드 테스트 파일
cd backend && uv run --frozen pytest tests/test_engine_signals.py -v

# 단일 테스트 함수
cd backend && uv run --frozen pytest tests/test_engine_signals.py::test_function_name -v

# 프론트엔드 (Vitest + jsdom)
npm run test:frontend
```


## 아키텍처

아키텍처 상세 내용은 [`docs/software_architecture.md`](docs/software_architecture.md)를 참고한다.

## 코드 설계 원칙

코드를 작성하거나 수정할 때 반드시 [`docs/coding_rules.md`](docs/coding_rules.md)의 원칙들을 준수한다.
(SOLID, DRY, KISS, YAGNI, SoC, LoD, Composition Over Inheritance, Boy Scout Rule, Fail Fast)

## 자연어 해석 구조 원칙

**자연어의 의미는 LLM만 해석한다. Regex는 LLM이 생성한 제한된 구조화 출력의 형식만 검증·정규화한다.**

Regex Parser가 사용자의 자연어를 직접 분석하거나 의미를 추론해서는 안 된다.

```text
사용자 자연어 입력
    ↓
LLM 의미 해석          (동의어·정성 표현·오타·문맥)
    ↓
제한된 구조화 출력      StrategyIntent JSON (schema_version 1.0)
    ↓
형식 검증·정규화        Regex / Pydantic field_validator
    ↓
Schema 검증            Pydantic StrategyIntent
    ↓
Domain 검증            Registry + validation/ (지표 지원 여부·범위·충돌·완결성)
    ↓
컴파일 → ParsedStrategy → 백테스트 엔진
```

### 역할 분담

| 레이어 | 책임 |
|---|---|
| **LLM** | 자연어 이해, 의도 분류, 동의어·정성 표현 매핑, 조건 변환, 수정 요청 인식, 누락 정보 탐지 |
| **Regex / 형식 정규화** | LLM 출력의 JSON 경계 추출, 코드펜스·꼬리 토큰 제거, 값·enum 표기 정규화 |
| **Schema Validator** | 필드 타입·필수 필드·허용 enum 검증 |
| **Domain Validator** | 지표 지원 여부, canonical 매핑, 값 범위·단위, 유니버스 호환성, 조건 충돌, 완결성·되묻기 |

### 판정 기준

> **입력이 사용자 원문이면 그것은 해석이다 → LLM.
> 입력이 LLM 출력이고 표기만 보면 결정 가능하면 그것은 정규화다 → 결정론 코드.**

### 금지 사항

- 사용자 원문(`user_input`)을 패턴 매칭해 지표·업종·의도·수치를 추출
- Regex로 동의어를 매핑하거나 누락 조건을 추론
- 검증 실패 시 Regex·후처리 코드가 문자열을 임의 보정 (→ 오류를 LLM에 전달해 재생성)
- 사용자가 말하지 않은 값을 질문 없이 기본값으로 확정 (→ 질문 / 추천값+확인 / 명시 허용 시에만 기본값)
- 지식 조회(업종·종목 정본 매핑)를 원문에서 수행 (→ LLM이 뽑은 짧은 문자열을 입력으로 받는 registry로)

상세 계약·출력 형식·코드 리뷰 체크리스트·현행 격차는 [`docs/nl_interpretation_contract.md`](docs/nl_interpretation_contract.md)를 따른다.

### 현행 격차 (미이관 = 위반 상태)

아래는 아직 원문을 패턴 매칭하는 코드다. **정상 아키텍처가 아니라 갚아야 할 부채다** —
설명할 때 정당한 단계인 것처럼 서술하지 않는다.

| 위치 | 상태 |
|---|---|
| `engine/nl_parser.py` | 미이관 — 단계적 이관 중. **수수료·슬리피지 원문 덮어쓰기는 제거 완료(2026-09-14)**: `_apply_prompt_overrides`가 원문 낱말로 값을 다시 뽑아 LLM 값을 덮던 블록을 지웠다(정본=인터프리터 `backtest.fee_rate`·`slippage_rate`, 결정론은 10% 상한만). **손절·익절·트레일링 `risk_overrides` 원문 추출도 제거 완료(2026-09-28)**: `synthesize_risk_overrides`가 원문 정규식(`extract_risk_field_overrides`)으로 "-5% 하락하면 그대로 보유"를 손절 5%로 지어내 프론트가 LLM 해석을 덮어쓰던 경로 — 이제 해석 결과의 이전 대비 차이만 싣는다(레거시 레인의 같은 함수 호출 2곳은 미이관). **레거시 `_UNSUPPORTED_CONCEPT_PATTERNS`의 VWAP 원문 정규식 항목 삭제(2026-11-10, VWAP 지원 구현으로 미지원 개념이 아니게 됨 — 정규식 부채 1건 감소, 나머지 항목은 미이관)**. **미지원 개념 안내는 이관 완료(2026-09-10)**: `_UNSUPPORTED_CONCEPT_PATTERNS`(원문 정규식)는 레거시 레인 전용이고, primary 레인의 정본은 LLM의 `unsupported_features`(잔여 미지원 안내)와 조건의 `approximated` 신고 + 인용↔factor 대조(근사·대체 반영 안내)다 |
| `intent/strategy_builder.py` | 미이관 — 단계적 이관 중 |
| `api/coach_routes.py::_coach_scope_guard` | 미이관 — `intent/scope.py`의 원문 예측자를 그대로 호출 |
| `intent/platform_defaults.py` | 미이관 — `/query/general`이 원문에서 설정 항목을 추출 |
| `intent/glossary_facts.py` | **이관 완료(2026-09-17)** — 용어 판정은 LLM 추출(`extract_terms`), 결정론은 정본 별칭 대조만 |
| `strategy_conversation/primary.py` 조건 인용 판정(구 `_quote_belongs_to_another_slot`·`_MA_VOCAB_RE`·`_OTHER_SLOT_VOCAB_RE`·`_BREAKOUT_QUOTE_RE`·`_BOLLINGER_VOCAB_RE`) | **이관 완료(2026-09-17)** — 인용이 무엇을 말하는지(다른 설정 문구인가·신고가 돌파인가)를 어휘 정규식이 판정하던 위반(09-17 발견). 판정은 조건 인용 대조(`interpreter/quote_check.py`, LLM — 조건을 보여주고 "인용이 이 조건을 말하나" yes/no/unclear + 신호 종류 enum), 결정론은 enum 소속만. 분명한 no만 제거, unclear·실패=판정 없음. 첫 설계(칸 분류 라벨)는 9B가 이동평균 청산을 손절로 분류해 폐기. 입력 전체 인용은 같은 출력이 다른 칸도 채웠을 때만 형식 위반(1회 재생성 → 잔존 시 무안내 제거) — 9B 게이트 통과(예시 치명 0·되묻기 FAIL 0, 2026-09-17). 120B 게이트(09-19)에서 no만으로 멀쩡한 이동평균 조건을 지우는 결함 실측(예시 53 청산 소실) → 제거=no+describes=other로 좁힘(재생 120B 오제거 17→1/104, 9B 조작 제거 12→8/12). 수리 후 120B 전수 게이트 미측정(한도) |
| `strategy_conversation/primary.py::_fill_deterministic_condition_params` ② 거래대금 인용 급증 판정(`_mentions_volume_surge`) | **이관 완료(2026-09-18)** — 인용을 어휘 정규식으로 다시 읽어 LLM이 고른 trading_value를 거래량 급증(OBV)으로 뒤집던 재심 구조(09-18 발견, 안내 두 줄 사고). 블록 삭제, 정본은 엔진 v16.13 `technical.trading_value_ratio`, 옛 자리(trading_value+period·값 없음)는 검증기가 출력 형태로 옮긴다. 레거시 레인의 같은 함수는 `nl_parser.py` 행 소관 |
| `strategy_conversation/primary.py::_fill_deterministic_condition_params`의 남은 인용 의미 판정 | **미이관(2026-10-10 감사)** — `_quotes_ema`, 매수 cue, 손절·익절 인용, 보유기간·이동평균·신고가 표현을 인용 어휘로 재판정해 LLM 조건의 factor·역할·기간을 바꾸거나 삭제한다. 위 두 이관 완료 행은 이 잔여 판정까지 허용했다는 뜻이 아니다. 기존 LLM 전용 판정 레인으로 옮길 범위는 별도 결정한다 |
| `main.py::full_rewrite_clarification`·`app/analytics/new/parsedStrategyMerge.ts::shouldRemoveHallucinatedProfitGrowth` | **활성 호출 제거 완료(2026-10-11)** — primary 수정 전 원문으로 전면 재작성 요청을 가로채던 경로와 프론트가 원문으로 `net_income_growth` 필터를 제거하던 경로를 삭제했다. 전면 재작성 요청은 기존 LLM patches 레인으로 보낸다. 레거시 함수 자체의 원문 판정은 `nl_parser.py` 부채에 남는다 |
| `engine/nl_parser.py::resolve_coach_context_risk`의 `main.py` 호출 | **primary 활성 호출 제거(2026-10-13)** — 코치 문구는 수정 인터프리터의 참고 문맥으로 전달하고, 위험 값은 LLM 패치·검증·병합을 거쳐 반영한다. 레거시 함수 자체는 `nl_parser.py` 부채에 남는다 |
| `primary.fast_path_can_handle` → `nl_parser._modify_rule_based` | **primary 활성 분기 제거(2026-10-13)** — 수정 요청은 `llm_first` 패치 레인으로 보낸다. 구 `fast_path_first` 설정은 `llm_first`로 정규화한다. 레거시 함수 자체의 원문 판정은 `nl_parser.py` 부채다 |
| `engine/term_grounding.py::general_facts_block` ①② · `api/coach_routes.py::_detect_question_topics` | 미이관 — 원문에서 개념·질문 주제를 스캔(2026-09-17 발견) |
| `app/analytics/new/conversationDecision.ts`(프론트 턴 중재자) | 미이관 — `EXPLICIT_*_PATTERN`·`MODIFICATION_REQUEST_PATTERN`·`parsedStrategyMerge.isAdvisorFollowUpPrompt` 등이 원문을 정규식으로 판정. **보유 기간 선판정은 제거 완료(2026-09-20)**: `resolveStrategyAssumptions`(원문 `단기|장기|중기`)가 "단기 주가 변동에 따른 손절매는 적용하지 않는다"의 '단기'를 보고 LLM 해석 전에 "단기 매매 전략으로 이해했어요. 얼마나 오래 보유할까요?"를 띄우고 '중기'는 63일을 조용히 확정하던 블록(`ask_holding_period`·`parseHoldingPeriodDays`·`strategyAssumptions` 주입)을 지웠다 — 기간 어감·보유 기간 해석의 정본은 백엔드 인터프리터와 `completeness_validator` |
| `app/analytics/new/clarificationPresentation.ts::shouldSuppressContradictedQuestion`·`hasExplicitPortfolioSize` | **이관 완료(2026-11-12)** — 백엔드 되묻기를 숨길지 원문(`prompt`)을 정규식·`includes("배당")`으로 판정하던 위반(같은 날 발견). 종목 수 언급 판정은 인터프리터 provenance(`explicit_fields`의 `max_positions`)로 대체, 원문 '배당' 판정은 구조 대체 신호가 없어 삭제(지어낸 조건은 조건 인용 대조 LLM 레인 소관). `presentStrategyClarification`은 원문을 받지 않는다 |
| `scripts/qa_template_detect.py`의 기대값 추출 | **한국어 81개 이관 완료(2026-10-13)** — 원문 정규식 기대값 추출을 제거하고 사람이 검토한 `qa_template_expectations.json`의 의미 기대값으로 판정한다. 미국 예시는 정답표 미작성으로 게이트를 명시 중단하며 검증 완료로 세지 않는다 |
| `intent/classifier.py` 의도 분류 | **이관 완료(2026-07-30)** — 기본 경로는 `intent/interpreter.py`. 파일 안의 `_classify_deterministic`/`_classify_with_llm`과 `intent/scope.py`의 `is_*(text)` 예측자는 `INTENT_CLASSIFIER_MODE=legacy` 롤백 전용이며, 기본 경로로 되돌리지 않는다 |

**새로 작성하거나 수정하는 코드는 예외 없이 이 계약을 따른다.**

## 필수 규칙

### 코드 수정 후 유닛 테스트 전체 실행
코드를 수정할 때마다 반드시 모든 유닛 테스트를 실행하여 기존 기능이 깨지지 않았는지 확인한다.
- 테스트 실패 시 반드시 원인 파악 후 수정할 것 — 기존 버그라도 그냥 넘기지 말 것
- 사용자가 별도로 요청하지 않아도 자동으로 실행할 것

### 버그 수정 시 유닛 테스트 자동 추가
버그나 문제를 발견하고 수정한 경우, 해당 버그를 재현하는 유닛 테스트를 자동으로 추가한다.
- 이미 동일한 케이스를 검증하는 테스트가 있으면 추가하지 않는다
- 백엔드: `backend/tests/` 내 적절한 파일에 추가
- 프론트엔드: `components/__tests__/` 또는 `tests/`에 추가
- 사용자가 별도로 요청하지 않아도 자동으로 실행할 것

### 전략 예시(EXAMPLES) 추가·수정 시 파싱 검증 필수
`components/strategy/StrategyExampleTabs.tsx`의 예시를 추가하거나 문구를 바꾸면 **반드시 실제 파싱까지 돌려서 확인한다.**
```bash
uv run python scripts/qa_template_detect.py --category <카테고리>   # 치명 0이어야 함(종료 코드 0)
```
US 예시(`components/strategy/usExamples.ts`)·영어 번역(`lib/i18n/en.ts` — /us에서는 번역이 파서 입력)을 수정하면 두 게이트 모두 돌린다:
```bash
QA_TIMEOUT=420 uv run python scripts/qa_template_detect.py --source us            # 한국어 원문 게이트
QA_TIMEOUT=420 uv run python scripts/qa_template_detect.py --source us --lang en  # 영어 입력 게이트(/us 전송 경로 재현)
```

값 게이트가 끝나면 **화면 표시 전수 조사**도 돌린다 — 값이 맞아도 프론트 라벨 표에 없으면 요약 카드에
`bimonthly`·`ocf_growth` 같은 내부 식별자가 그대로 나간다(2026-09-15 실측, 값 게이트는 이걸 못 본다):
```bash
QA_DISPLAY_SWEEP=1 npx vitest run scripts/qa_kr_display_sweep.test.ts   # 위 게이트가 남긴 캐시로 81개 렌더, 결함 0이어야 함
```
게이트는 **매번 백엔드에 다시 묻는다**(캐시 재사용 없음 — 낡은 답 위에서 '치명 0'이 나오는 것을 막는다). `--refresh`는 폐지됐고(기본 동작), `--use-cache`는 판정 로직만 손볼 때 쓰는 오프라인 모드다 — **게이트 용도로 쓰지 않는다.**

### 인터프리터 프롬프트·LLM 레인/모델 변경 시 되묻기 하니스 실행 필수
`backend/strategy_conversation/interpreter/prompts.py`를 고치거나 **LLM 레인·모델을 바꾸면**(`.env`의 `LLM_PROVIDER`·`OPENROUTER_MODEL`·`NL_OLLAMA_MODEL`, 또는 Ollama 모델 교체) 같은 작업에서 되묻기 자유 답변 하니스를 **바뀐 레인으로** 돌려 전후를 대조한다.
```bash
uv run python scripts/qa_free_input.py modify   # 되묻기 자유 답변(수정 질문 계열)
uv run python scripts/qa_free_input.py fill     # 진행 골격 질문 계열
```
- 2026-09-07 사고: 09-06 OpenRouter(nemotron-120b) 전환 때 게이트를 돌리지 않아, 08-26 9B에서 통과하던 "10년" 답변이 합법 버킷 "full"로 뭉개진 채 열흘 가까이 잠복했다 — 모델 교체는 프롬프트 수정과 같은 무게의 변경이다
- 어느 모델로 측정했는지 결과에 남긴다 — 트레이스 span 이름은 `llm_backend.active_chat_model`(실제 레인 모델)로 찍힌다. Ollama 슬롯명만 보고 로컬 9B라고 단정하지 않는다
- 무료 한도(OpenRouter free 1000건/일)를 소모하므로 실행 전 사용자에게 알린다
- 규칙 위반이 실측되면 **규칙 문구를 늘리지 말고 출력 형태를 바꾼다** — "넷 중 하나가 아니면 계산하라" 같은 조건부 규칙은 9B·120B 모두 안 지켰고, "말한 그대로 옮겨 적기"(`<N>y`/`<N>m`/`full`)로 형태를 바꾼 뒤 변환은 결정론 코드(`BacktestSpec._normalize_period`)가 한다

### /us 영어 레인 수정 시 QA 하니스
`/us` 파싱·분류·되묻기 경로를 고치면 아래 영어 판 하니스로 확인한다(전부 `--lang en`).
```bash
uv run python scripts/qa_redteam_validation.py --lang en   # 레드팀 51케이스(규제·시장 경계·달러 단위)
uv run python scripts/qa_free_input.py modify --lang en    # 되묻기 자유 답변 35케이스(fill 계열도)
uv run python scripts/qa_multiturn_binding.py --lang en    # 멀티턴 결속 6시나리오
```
- 판정은 사람이 결과(JSONL·로그)를 읽고 한다 — 되묻기는 실패가 아니다(값 없는 팩터를 묻는 것은 정상)
- `--lang en`의 계약: **파서 입력만 영어**이고 백엔드 되묻기 문구는 한국어 정본이다(표시 번역은 프론트 `t()` 소관)
- 어휘·상품명·업종이 정본에 매칭되는지 확인하는 것만으로는 부족하다 — 2026-07-27 사고: 매칭만 확인하고 파싱을 돌리지 않아 재무+랭킹 복합 예시가 빈 전략으로 나가는 것을 사용자가 먼저 발견했다
- 예시가 조건을 **조용히** 잃으면(질문도 없이 사라지면) **예시 문구를 바꾸기 전에 파서 쪽 원인을 먼저 규명한다**(엔진이 표현할 수 없는 문구일 때만 예시를 고친다)
- **되묻기는 실패가 아니다** — 값이 빠진 팩터를 묻는 것은 전략 agent의 정상 동작이다(말하지 않은 값을 기본값으로 확정 금지). 되묻는 팩터를 치명·미탐지로 세지 않는다(2026-07-29 판정 수정, 회귀 `backend/tests/test_qa_template_detect_verdict.py`)

### 백테스트 성능 경로 수정 시 결과 동일성 게이트 실행 필수
`backend/engine/phase1.py`·`phase1_pool.py`·`prep_cache.py`·`wfa_workers.py`·`rebalance_comparison.py`·`walk_forward.py`·`grid_optimizer.py`·`optuna_optimizer.py` 또는 `backtest_engine.py`의 Phase1/세션/풀 구간을 수정하면 **실제 데이터 전수 대조를 돌려 불일치 0을 확인한다**(종료 코드 0).
```bash
uv run python scripts/qa_backtest_equivalence.py --wfa      # 세션 캐시·Phase1 풀·창 병렬 vs 기준 경로, 28개 전략 전수 대조
```
- 성능 경로는 "답을 바꾸지 않는다"가 계약이다 — 캐시·병렬 유무로 거래·자산곡선·지표가 1비트라도 다르면 최적화가 아니라 버그다
- 새 지표가 새 이름의 파라미터를 읽으면 `engine/prep_cache.py`의 `STRUCTURAL_PARAM_KEYS`에 추가한다(`tests/test_prep_cache.py` 소스 스캔이 강제)

### parquet 데이터의 방향은 프로덕션 → 로컬 하나뿐이다 (정본=프로덕션)
`data/ohlcv`·`data/ohlcv-us`·`data/index`의 parquet은 **프로덕션이 정본**이다(2026-09-21 사용자 지시).
- parquet을 바꾸는 백필·수리·재병합은 **프로덕션에서 실행**하고, 로컬은 그 결과를 pull 한다(`uv run python scripts/mirror_data.py` — pull 전용, `--push`는 폐지).
- **로컬 parquet을 프로덕션에 올리지 않는다** — `mirror_data.py`든 rsync·scp 직접 실행이든 같다. 로컬에서 돌린 백필은 검증용이고, 그 parquet은 다음 pull이 덮어쓴다.
- 새 컬럼을 더하는 백필은 **빈 칸만 채우는 병합**(`fundamental_backfill.merge_fundamentals`)만 쓴다. 캐시가 이기는 재구축(`rebuild_fundamental_columns`)은 캐시 밖에서 채워진 기존 값을 지운다 — 오염 수리처럼 캐시가 그 컬럼들의 정본일 때만 쓴다.
- 프로덕션 데이터를 쓰기 전에는 **프로덕션 사본을 임시 폴더로 받아 로컬과 전수 대조**한다(읽기 전용) — 방향별로 센다: 로컬=빈값·운영=값 / 로컬=값·운영=빈값 / 양쪽 값이 다름.
- 2026-09-21 사고: ROIC·FCF 마진 백필을 로컬에서 돌린 뒤 올리려다 대조에서 멈췄다 — 로컬은 운영보다 하루 뒤였고, 운영에만 있는 컬럼 2개가 없었고, 백필을 거친 199종목의 EPS·BPS·부채비율·ROE·PBR이 비어 있었다(캐시 우선 재구축이 지움). 그대로 올렸다면 운영 데이터가 그만큼 손상됐다.
- 같은 방향을 따르는 parquet 아닌 데이터: 지수 구성종목 시점별 명단(`data/index-membership/` — 박스의 야간 동기화가 매일 덧붙인다, git 미추적, 로컬은 `mirror_data.py --membership`).
- git으로 추적하는 작은 JSON(`data/quarterly-earnings/` 등 — 박스가 스스로 갱신하지 않는 것)은 이 규칙의 대상이 아니다 — 그쪽은 로컬에서 수집해 커밋으로 내려보낸다(배포가 `git reset --hard`라 박스에서 고친 추적 파일은 되돌아간다).

### Agent 구조 변경 시 시각화 동기화 필수
agent 파이프라인(전략 해석·플래너·분류기·빌더·수정·검증·AI 리포트·테마 학습·종목 대응)의 **처리 흐름 구조**가 바뀌면 — 단계 추가/삭제, 실행 순서, 분기, 되묻기 조건, 안전장치(가드) 추가/제거 — 같은 작업에서 운영 콘솔 시각화(`components/admin/AgentsTab.tsx`)의 해당 agent 흐름도 데이터를 함께 갱신한다.
- 해당 경로를 수정하면 PostToolUse 훅(`.claude/settings.json`)이 자동으로 리마인드한다
- 구조와 무관한 수정(파라미터 값, 프롬프트 문구, 버그 수정, 리팩터링)은 갱신 불필요
- 새 agent 파이프라인을 신설하면 AgentsTab에 서브탭을 추가하고 훅의 경로 목록에도 추가한다

### 실패 루프 — Trace triage · 계약 검토 · 가드 훅 · 세션 격리 (2026-10-11)
실패를 사람이 화면에서 우연히 보기 전에 시스템이 먼저 꺼내고, 반복 실패는 글이 아니라 실행되는 장치로 고정한다.
- **Trace triage**: 세션 시작 시 `[trace-triage]` 요약 줄이 뜬다(SessionStart 훅). 결함 후보가 있으면 `trace-triage` 스킬로 묶음을 보고 고른 뒤 `strategy-interpretation-fix`로 넘긴다. 직접 실행: `cd backend && uv run --frozen python scripts/triage_traces.py`. 판정은 구조 신호만(원문 판정 금지), 리포트(`backend/logs/triage/`)도 원문 3일 보관.
- **계약 검토**: 커밋 전에 `contract-reviewer` 서브에이전트에 **내가 만진 경로 목록**을 넘겨 diff를 검토받는다(원문 정규식·규제 표현·의무 게이트·회귀 테스트). '위반'이 남아 있으면 커밋하지 않는다.
- **가드 훅**(`.claude/hooks/guard_bash.py`, PreToolUse): `git add -A/./-u`·`git commit -a`·`git stash`와 로컬 parquet의 원격 rsync/scp를 실행 전에 막는다. 막히면 우회하지 말고 경로 명시 스테이징·프로덕션 실행으로 바꾼다.
- **세션 격리**: 다른 세션과 겹칠 작업(특히 `backend/` 편집 — 남의 `--reload`를 끊는다)은 `scripts/worktree.sh new <slug>`로 `../simons-wt/<slug>`에서 한다. 데이터·의존성·`.env`·`backend/logs`는 원본 링크라 공유된다(데이터를 쓰면 원본도 바뀐다). 끝나면 `scripts/worktree.sh rm <slug>`.
- 반복 실패를 고정 장치로 승격할 때(훅·스킬·테스트·계측) `trace-triage` 스킬 4절과 `triage_traces.py`의 `SIGNALS`를 함께 갱신한다.

### 버그 수정·새 기능은 자유게시판 업데이트 소식으로 (2026-11-13 상시 승인)
사용자에게 보이는 버그 수정·새 기능을 커밋하면 `board-release-note` 스킬로 대기 초안을 만들고, 배포(CI deploy 성공)를 확인하면 건마다 묻지 않고 자유게시판에 게시한다. 배포 전에는 게시하지 않는다.

### 계획서 완료 표시 자동 업데이트
작업 완료 시 `docs/PROJECT_PLAN.md`의 해당 항목을 자동으로 `✅ 완료`로 업데이트한다.

### 작업 완료 후 관련 문서 자동 업데이트
작업이 끝날 때마다 작업 내용을 관련 문서에 반영한다. 최소한 아래 문서들 중 해당되는 문서를 검토하고 업데이트한다.
- `docs/PROJECT_PLAN.md`
- `docs/software_architecture.md`
- `docs/SRS.md`

### UI 가이드라인 준수
새 페이지나 컴포넌트 작성 시 반드시 `docs/UI_GUIDELINES.md`를 참고한다.
 기존 페이지 수정 시도 가이드라인과 불일치하는 부분이 있으면 맞춰서 수정할 것

---

## Gotchas — Claude가 실제로 저지른 실수

형식: `[날짜] 증상 → 원인 → 규칙` 한 줄. **Claude가 실수해 사용자가 지적하거나 사고가 나면, 고친 뒤 같은 작업에서 이 목록 맨 아래에 한 줄을 추가한다.** 사고 경위가 길면 `docs/incidents/`에 쓰고 여기엔 한 줄과 링크만 둔다. 반복되면 훅·테스트·`triage_traces.py` `SIGNALS`로 승격하고 그 사실을 줄 끝에 적는다.

- [07-26] 원문 정규식에 어휘(`업종|섹터|테마`)를 더해 해석 버그를 덮음 → 레인 문제를 어휘 문제로 오진 → 원문 의미 판정은 어휘를 늘리지 말고 LLM 레인으로 옮긴다
- [07-27] 예시가 빈 전략으로 나가는 걸 사용자가 먼저 발견 → 정본 어휘 매칭만 보고 파싱을 안 돌림 → 예시를 고치면 `qa_template_detect.py`로 실제 파싱까지 돌린다
- [07-30] dev 서버가 깨짐 → dev 실행 중 `npm run build`가 `.next`를 덮어씀 → dev 중엔 `npx tsc --noEmit`·`npm run test:frontend`로 대신한다
- [09-03] 워킹트리에선 전부 통과, 커밋본은 문법 오류 → 공유 디렉터리의 남의 미커밋 수정이 결함을 가림 → 배포 전엔 임시 워크트리에서 커밋 스냅샷을 검사한다
- [09-07] "10년" 답변이 `full`로 뭉개진 채 열흘 잠복 → LLM 모델 교체 때 되묻기 하니스를 안 돌림 → 레인·모델 변경은 프롬프트 수정과 같게 보고 `qa_free_input.py`를 돌린다
- [09-15] 요약 카드에 `ocf_growth` 같은 내부 식별자 노출 → 값 게이트만 보고 화면 표시를 안 봄 → 값 게이트 뒤 `qa_kr_display_sweep` 화면 전수 조사를 돌린다
- [09-21] 다른 세션의 미커밋 작업이 커밋·푸시·배포까지 나감 → 공유 디렉터리에서 `git add -A` → 경로를 명시해 스테이징한다(`guard_bash.py`로 차단 승격)
- [09-21] 운영 parquet 199종목 재무값을 지울 뻔함 → 로컬 백필 결과를 올리려 함 → parquet은 프로덕션→로컬 단방향, 백필은 프로덕션에서 실행한다(`guard_bash.py`로 차단 승격)
- [10-02] 사용자가 "데이터가 맞는지 내가 어떻게 알아"로 거절 → 추출 데이터 정오를 사람 검수로 넘김 → 합계·재계산 같은 객관 대조를 먼저 설계한다
- [10-14] 다른 프로젝트(3100) dev 서버까지 죽임 → `pkill -f 'next dev'` → PID·cwd를 확인하고 개별 종료한다
- [10-15] 로컬은 전부 통과, CI 27건 실패 → 로컬 `.env`의 실제 LLM이 테스트를 우연히 통과시킴 → `.env` 없는 깨끗한 체크아웃 기준으로 판정한다
- [10-15] 삭제된 기능의 테스트를 영어 레인으로 "고정"해 살림 → 테스트를 기능과 분리해 봄 → 기능을 지우면 그 테스트도 같이 지운다
- [10-27] 작업마다 전체 스위트를 반복해 시간 낭비 → "수정 후 전체 실행"을 매 수정으로 해석 → 중간엔 관련 테스트만, 전체는 수정을 다 끝낸 뒤 한 번 돌린다
- [11-12] 상류 장애 대응으로 예비 모델·K-EXAONE 전환을 추천했다가 둘 다 더 느려 되돌림 → "OK" 한 마디 지연과 가동률만 보고 판단 → LLM 레인 비교는 실제 해석 한 턴(3만 토큰 프롬프트)의 단계별 시간으로 잰다
- [11-12] 선택지 요청을 분류 규칙 한 줄로 고쳤다가 '손절 옵션은?'을 사용자가 먼저 발견 → 규칙 예시와 닮은 문장만, 열린 질문 없이 실측 → 분류 수리는 말투 변형·열린 질문 유무를 섞어 재고, 라벨 규칙보다 라벨과 직교하는 출력 칸을 먼저 검토한다
- [11-13] 실험 A/B·재표본으로 OpenRouter 무료 한도(1000건/일)를 07:40에 소진, 09:00까지 9B 폴백 → 호출 수를 세지 않고 "한도를 쓴다"고만 알림, 운영이 같은 키를 쓰는 것을 계산에 안 넣음 → LLM 실험 전에 예상 호출 수를 적고 남은 한도(429 헤더·누적)를 확인하며, 하루 300건을 넘길 실험은 승인을 따로 받는다
- [11-16] 로컬 5,943 통과 뒤 푸시, CI 1건 실패로 배포 건너뜀 → 모델 설정 오류까지 '출력 형식 실패'로 라벨했는데 로컬 `.env`의 실제 모델이 그 경로를 가림([10-15] 재발) → 해석 경로를 고친 날은 푸시 전에 모델 env를 비운 채(`STRATEGY_INTERPRETER_MODEL= NL_OLLAMA_MODEL= LLM_PROVIDER=`) 전체 스위트를 돌린다
- [11-26] 워크트리에서 `npx prisma generate`를 돌려 원래 checkout의 공용 Prisma 클라이언트를 새 스키마로 덮음(운영 DB에 없는 칸, 즉시 원래 checkout에서 재생성해 복구) → `node_modules`가 원본 링크라 생성물이 공유된다([11-20] 재발) → 스키마를 바꾸는 워크트리는 `node_modules`를 실제 폴더로 만들고 `.prisma`·`@prisma`만 복사본으로 둔 뒤 generate 한다
- [11-28] 프롬프트 게이트 도중 OpenRouter 한도 소진, 예시 22개 무효·운영 09:00까지 EXAONE 폴백 → 앞선 재현·다른 세션 사용분을 더하지 않고 남은 한도를 조회하지 않음([11-13] 재발) → 게이트도 시작 직전 남은 한도를 조회하고, 예상 호출의 1.5배 미만이면 다음 날 09:00 직후로 미룬다
- [12-04] 엔진 직접 실행 스크립트가 풀 경로에서 잇달아 타임아웃 → pykrx 탓으로 오진하고 수리까지 함, 실제 원인은 `POLARS_MAX_THREADS=1` 누락(서버는 main.py가 설정) + 부모만 kill해 남은 고아 작업자(각 ~5GB)의 메모리 점유 → 엔진을 직접 돌릴 땐 `POLARS_MAX_THREADS=1`을 켜고, 끊을 땐 `ps -Ao pid,ppid,command | grep multiprocessing`로 작업자까지 정리한다
- [12-06] 새 유니버스 칸 '시가총액 하위 X%만'을 배포했는데 실제 해석은 3/3 이름이 닮은 기존 칸(하위 X% 제외)으로 들어가 정반대 전략이 됨 → 유닛·엔진 직접 실행만 보고, 사고 원문을 실서버 해석으로 재표본하지 않음(예시 게이트에도 그 문장이 없음) → 새 해석 칸은 푸시 전에 그 칸을 쓰는 문장을 실서버에서 3회 이상 돌려 칸 값을 확인한다
- [상시] 실패 테스트를 "기존 버그·내 변경과 무관"으로 넘김 → 원인 규명 생략 → 실패는 원인을 밝히고, 무관하면 설명 후 수정 여부를 묻는다

---

# Behavioral Guidelines

**Tradeoff:** These guidelines bias toward caution over speed. For trivial tasks, use judgment.

## 1. Think Before Coding

**Don't assume. Don't hide confusion. Surface tradeoffs.**

Before implementing:
- State your assumptions explicitly. If uncertain, ask.
- If multiple interpretations exist, present them - don't pick silently.
- If a simpler approach exists, say so. Push back when warranted.
- If something is unclear, stop. Name what's confusing. Ask.

## 2. Simplicity First

**Minimum code that solves the problem. Nothing speculative.**

- No features beyond what was asked.
- No abstractions for single-use code.
- No "flexibility" or "configurability" that wasn't requested.
- No error handling for impossible scenarios.
- If you write 200 lines and it could be 50, rewrite it.

Ask yourself: "Would a senior engineer say this is overcomplicated?" If yes, simplify.

## 3. Surgical Changes

**Touch only what you must. Clean up only your own mess.**

When editing existing code:
- Don't "improve" adjacent code, comments, or formatting.
- Don't refactor things that aren't broken.
- Match existing style, even if you'd do it differently.
- If you notice unrelated dead code, mention it - don't delete it.

When your changes create orphans:
- Remove imports/variables/functions that YOUR changes made unused.
- Don't remove pre-existing dead code unless asked.

The test: Every changed line should trace directly to the user's request.

## 4. Goal-Driven Execution

**Define success criteria. Loop until verified.**

Transform tasks into verifiable goals:
- "Add validation" → "Write tests for invalid inputs, then make them pass"
- "Fix the bug" → "Write a test that reproduces it, then make it pass"
- "Refactor X" → "Ensure tests pass before and after"

For multi-step tasks, state a brief plan:
```
1. [Step] → verify: [check]
2. [Step] → verify: [check]
3. [Step] → verify: [check]
```

Strong success criteria let you loop independently. Weak criteria ("make it work") require constant clarification.

---

**These guidelines are working if:** fewer unnecessary changes in diffs, fewer rewrites due to overcomplication, and clarifying questions come before implementation rather than after mistakes.
