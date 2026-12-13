# Software Architecture

### 본인 탈퇴 Telegram 운영 알림 — 2026-11-18

`DELETE /api/user/account`에서 탈퇴 DB 저장이 성공한 뒤 `nullStock 회원 탈퇴` 알림에 원래 계정 이메일·사용자 ID·한국 시각을 전송한다. 기존 Telegram 환경변수를 사용하며 미설정 시 건너뛴다. 전송 대기는 3초로 제한하고 실패해도 탈퇴는 성공한다. 탈퇴 거부·저장 실패·관리자 제재는 전송하지 않는다. 재시도 큐는 없으며 실제 탈퇴를 통한 운영 종단 검증은 미실행.

### 신규 가입 Telegram 운영 알림 — 2026-11-16

2026-11-18: 알림 제목을 `nullStock 신규 가입`으로 정정하고, 이메일·Google 가입 모두 가입 계정 이메일과 서비스 내부 사용자 ID(`User.id`), 해당 ID 이하의 DB 계정 수를 가입 순서로 표시한다. 소프트 삭제 계정도 포함하며 물리 삭제된 과거 계정은 집계할 수 없다.

이메일 가입 및 Google 최초 계정 생성 직후 운영자에게 가입 방식·한국 시각을 전송한다. 기존 계정 로그인은 전송하지 않는다. 서버 환경변수 `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`가 필요하며 미설정 시 건너뛴다. 전송은 최대 3초 대기하고 실패해도 가입을 유지한다. 가입 계정 이메일·가입자 ID·가입 순서를 운영 알림에 포함하며 이름·토큰·API 오류 본문은 포함하지 않는다. 토큰·API 오류 본문은 로그에도 포함하지 않는다. 재시도 큐는 없으므로 전송 실패 시 알림이 유실될 수 있다. 운영 배포에는 동일 환경변수 설정이 필요하다.

### 2026-10-26 수익률 랭킹의 하한 대조

- Primary 생성은 랭킹 중복 정리(`_dedupe_relative_return_against_ranking`) 뒤, 위쪽 순위 기간 수익률 랭킹이 있고 `portfolio.absolute_momentum_threshold_percent`가 비어 있을 때만 `interpreter/return_floor_check.py`의 짧은 LLM 판정을 부른다. LLM은 `stated|none|unclear`와 하한 숫자 표기(`value_text`)를 옮겨 적고, 코드는 그 표기가 입력에 실재하고 숫자+% 꼴인지만 확인해 칸을 채운다. 실패·애매함은 칸을 그대로 둔다(fail-open). 메인 프롬프트는 바꾸지 않았다.
- Primary 생성은 지어낸 조건 제거(`_drop_fabricated_conditions`) 뒤·검증 전에, 순위 항목이 2개 이상이고 그중 재무 지표 항목이 있을 때만 `interpreter/ranking_check.py`를 부른다(2026-11-29). 순위 항목은 근거 인용이 비어 조건 인용 대조가 볼 수 없으므로, LLM이 요청 문장 전체를 보고 항목마다 `yes|no|unclear`를 답한다. 두 번 연속 no인 항목만 빼고 안내하며, 실패·애매함·불일치는 남기고 순위 항목을 전부 빼지는 않는다. 같은 날 조건 인용 대조(`quote_check`) 대상에도 값 없는 재무 조건(시총·거래대금 제외, 생성 턴만)을 더했다.
- 같은 정리 단계는 걷어낸 조건의 인용이 입력에 그대로 있을 때만 "랭킹으로 반영" 안내를 낸다. LLM이 원문에 없는 말을 덧붙인 인용("30% 이상 오른 (시장 대비)")을 사용자 말처럼 되돌려 주지 않는다.
- 전략 그래프의 순위 선정 칸은 수익률 랭킹에 하한이 있으면 "최소 수익률 N% 초과" 줄을 보인다(엔진은 `momentum > N%`만 후보로 남긴다, `backtest_engine.py` 절대 모멘텀).

### 2026-10-15 보유기간 복구의 정본 개념 제외

생성 턴의 미지 청산 조건 복구 대상은 잎 registry 외에도 기존 concept ontology의 전개 선언을 확인한다. 데드크로스 같은 정상 개념은 기존 quote/도메인/컴파일 경로로 보내며 holding 미해결을 잘못 부여하지 않는다. 실제 미지 시간 조건의 복구/보류 정책은 유지한다. 원문 어휘 분기·새 호출·모델/엔진 변경은 없다. 최소 재현/API 5 PASS, 직접 관련 53 PASS이며 전체 검사 실패와 live 미실행을 구분한다. [수리 기록](development/interpretation-stability-first-fail-2026-10-15.md).

### 2026-10-15 실모델 예시 측정

승인된 KR 81예시를 새 8017 서버의 현재 작업트리 parse 코어에서 실행했다. 모델 ID·제품 해석 정책을 유지하고 학습 어휘집·revision ledger를 임시 저장소로 격리했다. 결과는 71 PASS / 8 FAIL / 전송 오류 분리 2건, 전송 312회, 완료 모델 응답 310개 모두 Nemotron 무료 120B다. 데드크로스 6건은 초기 추출 뒤 required_holding에서 잘못 보류된 후처리 실패다. 도메인/quote 보류 2건과 표시 식별자 노출도 남아 있다. 하네스 요약 함수 충돌만 수리해 관련 회귀 76 PASS이며 backend 회귀는 470 FAIL / 11 ERROR다. 전용 서버는 종료했다. [실행 조건 및 결과](development/interpretation-stability-live-gate-2026-10-15.md).

### 2026-10-14 KR 예시 재생 검사

격리 작업트리의 revision 요청 스키마 Field import 누락을 수정했다. 고정 Interpreter/보조 판정/외부 결과를 사용하는 KR 9개 예시가 현재 primary→실제 API 후처리→프런트 표시까지 PASS했다. 하네스 회귀 75 PASS이며 실모델 81개 및 호출/지연은 사전 승인 전 NOT_RUN이다. backend 회귀는 4,552 PASS / 470 FAIL / 11 ERROR로 실패했다(US 이름 필터 제외). 빌더의 주입 interpreter 예외 미처리와 파서 미정의 변수 등 실행 오류가 남아 있어 전체 새 구현 검증 완료를 뜻하지 않는다. [게이트 기록](development/interpretation-stability-example-gate-2026-10-14.md).

### 2026-10-14 KR 전체 잔여 구현의 현재 구조

의도 분류의 정형 turn/research/기간 축이 프론트 턴 분기를 소유하며, KR builder ops와 primary가 자연어의 의미를 해석한다. KR의 legacy/off 설정은 raw lexer를 다시 열지 않는다. NoticeText/NoticeList의 내부 근거는 기존 고지 생산자의 문자열 계약을 유지하면서 최종 필드 값과 CURRENT/STALE를 대조한다. 거부 사건은 TRANSITION으로 보존하며 두 내부 근거 handoff를 응답 전에 제거한다. 기존 최소값 계산은 유지한다.

서버 revision ledger는 같은 파일 저장소의 process lock·원자적 교체로 요청 간 revision/hash 및 최신 요청 lease를 시작/최종 반영 시 대조한다. 본문 대신 hash/counter만 저장하고 DB schema는 바꾸지 않는다. 옵션 요청 version과 응답 strategy_version을 SSE/비-SSE에 추가한다. 프론트는 채팅 메시지에 version/서버 parsed를 보관·복원하며 늦은 응답 적용을 막는다. 구현은 기존 격리 작업트리, 모든 검증은 사용자 지시로 NOT_RUN이다. [전체 범위·계약](development/interpretation-stability-all-remaining-2026-10-14.md).


### 2026-10-14 KR 잔여 구현의 현재 구조

기존 격리 작업트리에 domain_approval(실제 validator의 그룹별 되돌림 결과 대조), 연속 사본의 조건 정체성 이월, KR universe 범위 질문/시장 소속 실패의 선택적 보류를 연결했다. notice_assembly는 KR 생성·수정·fill·ETF receipt와 실제 컴파일 결과를 마지막 API 상태에 다시 투영하며 내부 handoff를 공개 응답 전에 제거한다. 구조화 semantic_reconciliation의 배치 LLM 대조로 KR primary의 역할·EMA·기간 어휘 판정을 비활성화했고 원문 override 호출을 차단했다. 의미 판단은 LLM, 결정론은 출력 표기·인용·enum·수량 환산이다. 새 대조 대상이 있으면 런타임 호출 최대 1회 증가한다. 사용자가 검증을 제외했으므로 현재 변경은 NOT_RUN이며 아래 단계별 검사 수치는 이전 코드 기록이다. 다른 boundary의 원문 의미 부채와 서버 간 버전 검사, US는 범위 밖이다. [구현과 제한](development/interpretation-stability-remaining-2026-10-14.md).


> 한국/글로벌 주식 퀀트 투자 플랫폼 — Simons
> **최종 갱신일:** 2026-06-12

### 안내 조립과 승인 경계의 현행 격차 — 2026-10-14 조사

- 승인된 5단계는 Request-local RequiredChecks로 기존 검사 대상·필수 여부와 후보별 근거를 연결한다. 미해결 신규 조건/패치를 보류하고 PatchApproval의 안정적 정체성·사본 선택으로 이전 교체와 독립 변경을 보존한다. 실제 holding 대조의 LLM 수량 출력 정규화·정본 단위 환산과 universe 후보 연결을 보완했고, 정당한 breakout/적립식 복구는 별도 후보와 부모·근거를 남긴다. 원 REJECT는 부활시키지 않으며 superseded 과거 후보는 이력으로 보존한다. 상태·공개 스키마·검사 호출 대상/예산은 유지했다. 전체 domain/notice 통합과 실제 서버 요청 간 버전 검사는 별도 범위다. [5단계 구현·검증](development/interpretation-stability-stage5-implementation-2026-10-14.md).

- 5단계 정책안 작성 당시에는 구현되지 않았다. 검사 적용 계획과 후보별 성공 근거를 구분해 기존 대상 중 필수 미해결/거부 그룹만 보류하는 안을 보고한 뒤 사용자 승인을 받았다. 현재의 구현 결과와 당시 영향 추정은 구분한다. [승인 정책과 당시 측정 한계](development/interpretation-stability-stage5-policy-2026-10-14.md).

- 4단계 격리 구현은 요청별 DecisionLog로 기존 보조 가족의 결과·근거·후보·변경 그룹을 연결한다. 마지막 후보/단계 판정으로 `REJECT > UNRESOLVED > ACCEPT`를 계산하고 충돌 기록을 유지한다. 수정의 기존 적용 정책과 조건 제외 REJECT 행을 소비하며, 같은 조건/확인된 교체 그룹을 보류하고 독립 변경을 유지한다. PatchApproval은 순차 배열 정체성·JSON Pointer 재배치·로컬 기준 초안 해시를 관리한다. 선택 제안·검증 후 실제 StrategySpec 차분·최종 ParsedStrategy를 따로 기록한다. 공개 스키마·State DAG·보조 실패 계약은 유지한다. contribution/liquidity·전역 검증/복구 lineage·전체 안내의 공통화는 남아 있다. [4단계 범위·검증](development/interpretation-stability-stage4-2026-10-14.md).

- 3단계 격리 구현: 생성 KR sector 검증 소스는 PrivateAttr finding으로 errors/unsupported 두 기록을 연결하고 즉시 notices 복사를 예약한다. term-in/mini-planner/planner-first가 표현별 실제 적용 값을 기록하며, 마지막 값과 대조한 notice_assembly가 해소·미해결·범위 선택 대기를 구분한다. 원본 진단은 추적에 남고 공개 응답/보조 실패 계약은 유지한다. 일반 조건·warnings·수정/ETF/US 안내의 공통 조립은 확장 대상이다. [3단계 경계와 검증](development/interpretation-stability-stage3-2026-10-14.md).

- 테스트 계층은 기록된 Interpreter 완료 intent·원본 출력·보조/지식 결과로 primary→실제 API 후처리→기존 프런트 표시 함수를 재생한다. 전 단계를 새 LLM 호출 없이 실행하며 녹화가 빠지면 HARNESS_INVALID다. 로컬 Trace는 full JSON+hash와 실제 응답 모델/생성 메타·요청·최종 API를 3일만 보관하고 외부 telemetry는 preview를 유지한다. API 외부 상태는 converter가 소비한 목록/종목명 projection으로 고정하며 전체 profile 기록과 구분한다. Trace→fixture는 사람 기대를 요구하고 임시 메모리에서만 실행한다. 초기 해석·recall·복구 품질, 공통 승인·안내 조립은 바꾸지 않았으며 과거 잘린 Trace는 복구되지 않는다. [2단계 실행 계약](development/interpretation-stability-stage2-2026-10-14.md).

- 1단계 조사 시점의 생성은 검증 errors를 notices에 복사한 뒤 테마/업종 체인으로 parsed를 변경한다. 체인 성공 시 unsupported_features만 정리해 오류 복사본이 남는다. 최종 output_guard는 규제 문구와 질문/칩 결속을 검사하며 최종 전략과 안내의 모순은 검사하지 않는다. 수정·ETF·지정종목의 중간 안내 생산도 조사했지만 동일 결함으로 일괄 확정하지 않았다.
- 1단계 조사 당시 보조 판정은 서로 다른 enum/객체/인덱스 결과이며 공통 승인 단계가 없었다. 현재 격리 구현의 위 공통 기록/그룹 승인과 구분한다. 정체성이 확인되지 않은 같은 목록의 삭제는 보수적으로 함께 보류하므로 독립 변경 보존을 모든 삭제의 보장으로 읽지 않는다. 1단계 이전 Trace는 JSONL 저장 전에 프롬프트도 4,000자로 잘라 정식 replay 원본으로 사용할 수 없는 사례가 있다. 당시 구현 변경 없이 [1단계 조사](development/interpretation-stability-stage1-2026-10-14.md)에 격차를 기록했다.

### 검증 오류의 사용자 표기 — 2026-10-13 후속

- `capability_validator`는 구조화 조건의 허용 연산자와 역할 방향을 기존과 동일하게 판정한다. 오류를 `report.errors`로 내기 직전에 교차 연산자 enum을 사용자 언어의 상향/하향 돌파 표기로 바꾼다. Primary의 `notices`에는 이 문구가 그대로 전달된다. 저장 QA 캐시의 옛 문구는 새 파싱 전까지 남는다. [안정화 진단 후속 실행 21](development/interpretation-stability-audit-2026-10-10.md).

### 정성적 수익률 대조와 수정 거래량 패치 — 2026-10-13 후속

- Primary 생성에서 `technical.relative_return > 0`과 출처 인용이 함께 나온 경우, 전용 LLM 대조가 명시적 시장 비교·절대/상대 수익률 상위 선정·임계값 없는 정성 조건 중 하나를 답한다. 인용이 정확한 유효 판정만 랭킹 이동 또는 값 대기 조건으로 반영한다. 형식 오류·불명확은 기존 출력 유지다. 원문 어휘를 읽는 결정론 분기는 두지 않는다.
- Primary 수정에서 거래대금 보조 판정의 `volume`은 잘못된 조건 add를 제외하고 안내한다. 같은 조건 목록의 기존 조건 삭제·교체는 짝으로 보류한 뒤 남은 패치를 원본 초안에 다시 적용한다. 따라서 독립 패치와 이전 조건은 서로 영향을 주지 않는다. 운영 120B 새 검증은 한도 회복 뒤 필요하다. [안정화 진단 후속 실행 20](development/interpretation-stability-audit-2026-10-10.md).

### 매수·매도 역할 환각의 독립 출처 대조 — 2026-10-13 후속

- 120B 첫 출력이 `20일선 이탈 시 청산`에서 요청하지 않은 `20일선 위에 있는 동안` 매수까지 만든 사례가 있었다. 인용의 네 글자 부분 에코와 1차 통합 LLM 대조는 이를 통과시켰다. 기존 `quote_check`의 반대 역할 재확인(원문에 그대로 없는 인용, 다른 역할에 같은 정본 지표)은 이제 매수·매도 양방향에 적용된다. 조작 인용을 후보 질문에서 제외하고 원문과 조건 역할만 독립 LLM에 두 차례 물어 모두 `no`일 때만 제거한다. 실패·불일치는 보존하고 실제 리터럴 인용은 추가 호출하지 않는다. 원문을 결정론으로 의미 재심하는 규칙은 추가하지 않았다. 120B 직접 3/3에서 조작 매수만 제거 대상으로 판정했고 정상 청산을 보존했다. 보강 후 한국 34개 게이트는 23개 완료 뒤 429로 중단했으므로 전수 검증은 남았다. [안정화 진단 후속 실행 19](development/interpretation-stability-audit-2026-10-10.md).

### 생성 조건의 보유 기간·거래량 출처 대조 — 2026-10-13 후속

- Primary 생성은 인용이 있는 미지원 청산 조건 하나가 나왔을 때 기존 `holding_period_check`의 짧은 LLM 판정으로 명시 보유 기간인지 확인한다. 인용·수량·단위가 맞고 포트폴리오 기간 칸이 비어 있을 때만 그 조건을 기간으로 옮기고 안내한다. 다른 매도 조건과 질문은 보존한다. 정본에 없는 조건을 원문 정규식으로 분류하지 않는다.
- 값 없는 거래대금 조건은 생성에서 유동성 미지원 회수 **이후** 거래대금 비교 대조에 들어간다. 대조 enum `volume`은 주식 거래량 인용을 뜻하며, 이를 금액 조건으로 확정하지 않고 안내한다. 통합 LLM 응답이 `unclear`인 거래대금 검사만 단독으로 재시도한다. 판정 실패는 기존 해석을 유지한다. 수정 턴은 패치 원자성 때문에 이번 생성 전용 제외 경로를 사용하지 않는다. 영향 카테고리 새 33건은 운영 120B에서 치명·미탐지 0이었다. [안정화 진단 후속 실행 18](development/interpretation-stability-audit-2026-10-10.md).

### 한국어 fill 질문의 측정 정본 — 2026-10-13 후속

- `scripts/qa_free_input.py`의 fill 질문은 화면 정본 `app/analytics/new/__fixtures__/slot-prompts.json`과 일치해야 한다. 옛 청산 질문에서는 같은 합성 초안의 `한 달 지나면 정리`가 운영 120B 최초 출력 3/3에서 MA 데드크로스로 흔들렸지만, 실제 화면 질문에서는 3/3 처음부터 `hold_period_days=21`이었다. 다른 4개 슬롯을 포함한 5개 불일치를 정본에 맞추고 회귀 테스트로 묶었다. 제품 해석기와 프롬프트는 이번 수정에서 불변이다. 캐시 미스 운영 120B fill·modify 각 43/43, 각 게이트의 LLM span 50개 모두 동일 모델이었다. 기존 9B 통과 수치와 별개다. [안정화 진단 후속 실행 17](development/interpretation-stability-audit-2026-10-10.md).

### 한국어 fill의 불완전한 독립 조건 분리 — 2026-10-13 후속

- `primary.run_primary_modification`은 같은 entry/exit 조건 목록에 복수 add가 있을 때 `value=None` 후보를, 질문의 구조 필드가 조건 인덱스가 아니더라도 기존 `condition_patch_scope_verdicts`에 보낸다. 보조 LLM이 명시적으로 `no`를 낸 후보만 검증 전에 제외하고 안내한다. 다른 후보의 출처·값은 그대로 보존하며 판정 실패는 fail-open이다. 로컬 9B의 PER≤10+불완전 시가총액 실서버 사례에서 검증이 전체를 ASK로 만들던 경로가 사라졌다. 한국어 fill·modify 각 43/43 PASS(LLM span 각 52개 모두 로컬 9B), 가치투자 신규 파싱 15/15 치명 0(span 37개 같은 모델)이었다. 단계 추가나 사용자 응답 계약 변경은 없다. [안정화 진단 후속 실행 15](development/interpretation-stability-audit-2026-10-10.md).

### 한국어 fill QA 초안의 조건 정체성 — 2026-10-12 후속

- `qa_free_input.py`는 진입 또는 청산 조건이 비었다는 fill 질문을 보낼 때 `previous_parsed`의 해당 신호 목록과 오래된 신호를 적은 설명을 비운 사본을 사용한다. 기준 전략 원본과 다른 칸은 유지한다. `sig_entry`·`sig_exit`는 같은 indicator의 모든 후보를 검사해 첫 후보만 보고 실패하는 판정을 막는다. 이는 QA 입력·판정기의 수정이며 `primary`의 해석·병합 동작은 바꾸지 않는다. 앞서 운영 120B·로컬 9B의 30일 오해석이라 보고한 직접 호출은 트레이스의 잘린 4,005자 시스템 프롬프트를 사용해 무효 측정이다. 실제 66,033자 프롬프트의 로컬 9B는 일관된 초안과 기존 초안에서 각각 3/3 월 보유 21일을 처음 냈으며, 일관된 초안의 `run_primary_modification` 한 턴도 최종 보유 21일과 기존 진입 신호 보존을 확인했다. 운영 120B의 일관된 초안 대조는 자동 승인 검토로 미실행이다. [안정화 진단 후속 실행 14](development/interpretation-stability-audit-2026-10-10.md).

### KR fill 게이트의 초안·질문 경계 — 2026-10-12 후속

- 기준 초안에 이미 20일 고점 돌파 매수 신호가 있는데 “매수 조건이 빠져 있습니다”라고 묻고 `60일 신고가 뚫을때`를 답하게 하면 추가와 교체가 지정되지 않는다. 현재 하니스의 `sig_entry`는 동일 indicator의 첫 신호만 보므로 기존 20일과 새 60일이 공존한 결과도 실패로 센다. 일관된 빈 초안 fill, 명시적 교체, 명시적 추가는 운영 120B에서 각 3/3으로 기대 의미를 보존했다. 제품의 기존 조건을 무단 삭제하는 수리는 하지 않는다. 실제 모델·전체 백엔드 결과는 [안정화 진단 후속 실행 10](development/interpretation-stability-audit-2026-10-10.md)에 기록한다.

### 수정 조건 범위 대조와 월 보유 기간 회복 — 2026-10-12 검증

- `output_repair`는 내용이 완성된 마지막 배열/객체 뒤 최상위 `}`만 빠진 JSON을 닫는다. 값이나 내부 컨테이너가 잘린 출력은 재생성 경로에 남긴다. `primary.run_primary_modification`은 시장 범위 patch를 별도 LLM 출처 판정에 보내며, 한 조건 목록의 여러 추가 patch 중 특정 조건을 되묻는 경우에는 `patch_scope_check`의 묶음 판정으로 근거 없는 조건과 그 질문만 제거하고 안내한다. 보조 판정 형식이 틀리거나 불명확하면 기존 patch 판정을 유지한다. 원문을 결정론으로 의미 재심하지 않는다.
- 기존 `holding_period_check`의 제한적 복구는 운영 120B 캐시 미스 5/5에서 `한 달 지나면 정리`의 잘못된 MA 청산을 인용 대조로 거부한 뒤 최대 보유 21거래일을 확정했고, 원래 매도 조건을 보존했다. 프롬프트 v8.12와 StrategySpec·ParsedStrategy 계약은 그대로다. 복합전략 18건의 실제 LLM 호출 61회도 전부 운영 120B였다. 이전 10-11 절의 “아직 미검증”은 이 측정 이전의 상태를 기록한 것이다.
- `numeric_patch_check`는 명시 수량을 옮겨 적는 보조 LLM의 단위 선택지에 day/month/year를 포함한다. 보유 기간 경로에서만 기존 1/21/252거래일 환산표를 적용해 LLM patch 값과 대조한다. 영어 `close it out after a month`의 첫 patch가 이미 21일이었는데 보조 LLM이 기간 단위 선택지가 없어 `total_multiplier`로 답해 버리던 결함을 막는다. 기간 판정이 틀리거나 인용·값이 불일치하면 그 patch를 새로 확정하지 않는다. 운영 120B 재표본 3/3에서 21일로 보존했다.

### 거부된 조건의 보유 기간 재확인 — 2026-10-11 후속

- 수정 턴에서 유일한 새 조건 추가 또는 조건 교체가 인용 대조로 거부되면 `primary.run_primary_modification`이 기존 `interpreter/holding_period_check.py`의 짧은 LLM 판정에 발화·조건 인용·직전 질문을 보낸다. 판정은 `max_hold`·`min_hold`·`none`, 인용, 수량, 단위를 돌려준다. 코드는 출처·숫자 형식과 기존 일/월/년 거래일 환산 계약을 검증한 뒤 원본 초안에 보유 기간 patch 하나를 적용한다. 다른 조건이나 패치 조합은 이 경로를 타지 않는다.
- 불완전한 판정이나 patch 적용 오류는 기존 결과를 유지한다. 거부된 신규 조건과 기존 청산 조건의 원자성 가드는 그대로 작동한다. 로컬 9B의 작은 판정 5건과 고정 회귀는 통과했으나, 운영 120B와 실서버 예시 게이트가 완료되지 않아 운영 레인의 월 표현 회복률은 아직 측정되지 않았다.

### 인용 거부된 조건 교체의 원자성 — 2026-10-11 후속

- `primary.run_primary_modification`은 새 조건을 인용 대조로 제거한 뒤 같은 조건 목록의 `remove`뿐 아니라 `replace` 패치도 확인한다. 기존 조건을 덮어쓴 새 조건이 거부되면 원래 `ParsedStrategy`를 반환하고 미반영을 안내한다. 조건 목록 하나를 비워 컴파일하는 부분 적용을 막는다.
- 거부 조건을 메인 `StrategyInterpreter`에 다시 보내는 실험은 운영 120B 2/2에서 이동평균 조건을 다시 냈고, 하나는 기존 매도 조건을 `replace`하려 했다. 이 재해석 경로와 당시 v8.13 프롬프트 버전은 되돌렸다. **이 문장은 10-11 당시 상태**이며, 현재 복구·운영 재표본은 위 10-13 절에 기록했다.

### primary 수정 조건의 출처와 인용 판정 — 2026-10-11 후속

- `primary.run_primary_modification`은 숫자 스칼라 patch가 기존 숫자 출처 게이트에서 거부됐을 때 `interpreter/numeric_patch_check.py`에 경로·출처를 넘긴다. 보조 LLM은 원문 수량을 독립적으로 옮겨 적고 코드는 인용 포함·값·단위만 검증한다. 실패·모호함이면 거부를 유지한다. `patch_pair_check.py`는 같은 조건 목록의 add와 인용 없는 remove 한 쌍을 교체/추가/불명확으로 분류한다. 불명확하면 둘 다 보류한다.
- (2026-10-22) `quote_check.check_quotes`는 인용 대조가 `no`이면서 신호 종류가 `moving_average`·`bollinger`인 조건에 한해 칸 역할 대조(`_SIDE_SYSTEM`, buy/sell/unclear)를 두 번 묻는다. 두 답이 같은 반대 역할이면 `Verdict.move_to`를 싣고 `primary._check_condition_quotes`가 그 조건을 반대 칸으로 옮긴다(판정은 yes로 바뀌어 `required_checks`의 판정 보류에 잡히지 않는다). 불일치·실패는 옮기지 않는다. 같은 날 배수 없는 거래량 급증의 정본을 `technical.volume_ratio`(값 대기 → 1.5·2·3배 칩, `strategy_slots.VOLUME_RATIO_CHIP_VALUES`로 신호 전체 결속)로 옮겼다. `volume_spike`(OBV)는 OBV 명시 때만이다(프롬프트 8.16).
- 패치 적용 후 새로 추가된 조건에 한해서 생성 턴의 `_drop_fabricated_conditions` 인용 대조를 사용한다. 기존 조건을 현재 발화로 다시 검사하지 않으며, 짧은 수정 답변 전체를 인용한 것을 생성 턴의 형식 위반으로 취급하지 않는다. 새 조건이 부정 판정으로 제거되고 짝 remove가 있으면 교체 전체를 보류하고 안내한다. `AgentsTab` 흐름에도 두 보조 판정과 부정 판정 소비를 반영했다.
- 운영 120B의 “한 달 지나면 정리” 1차 출력이 MA/신고가 청산으로 틀릴 수 있었다. 당시 인용 대조는 거짓 신호만 막고 보유 기간 21일은 복구하지 못했다. 이후의 제한적 복구와 실제 UI 질문 재표본은 위 10-12·10-13 절 및 [안정화 진단 후속 실행 17](development/interpretation-stability-audit-2026-10-10.md)을 따른다.

### 수정 패치의 보유 거래일 대조 — 2026-10-11 후속

- `StrategyInterpreter`의 1차 JSON·형식 수리 뒤, 수정/되묻기 패치의 보유 기간 숫자가 기존 수치 반영 대조에 걸리면 `interpreter/holding_period_check.py`가 같은 LLM 레인에 인용·숫자·단위를 한 번 묻는다. 형식·출처가 검증되고 단위가 일인 경우에만 해당 patch의 value를 교체한다. 응답이 모호하거나 실패하면 원래 patch를 유지한다. 이 단계는 원문을 정규식으로 읽어 의미를 재심하지 않는다.
- 보유 기간 패치가 없거나 기존 값이 이미 수치를 반영했다면 호출하지 않는다. 추가 호출은 인터프리터 LLM span에 기록되며 모델은 실제 span `metadata.model`로 확인한다. 다른 수정 패치와 최소·최대 보유 기간 경로는 id로 별도 대응한다. 실측·미검증 범위는 [안정화 진단 후속 실행 5](development/interpretation-stability-audit-2026-10-10.md)를 따른다.
- 이 검사 이후의 출처 게이트가 수사 스칼라를 거부하거나 교체 patch를 반쪽만 적용한 사고는 위 후속 출처 대조·교체 판정에서 수리했다. 이 문단은 수리 전 구조 기록이다.

### primary 수정 선차단과 보유 기간 출력 형태 — 2026-10-11

- `main._run_nl_parse_impl`의 primary 수정 경로는 칩의 정확 일치 결속 이후 `run_primary_modification`으로 전달한다. `full_rewrite_clarification`의 원문 정규식 선차단 호출은 제거했다. 2026-10-13부터 `fast_path_first`도 `llm_first`로 정규화하고 수정 fast-path와 레거시 실패 폴백을 호출하지 않는다. 직전 코치 문구는 되묻기가 없을 때만 수정 인터프리터의 참고 문맥으로 전달하며, 수정 뒤 `resolve_coach_context_risk`의 원문 재판정 호출은 제거했다.
- Interpreter 프롬프트 v8.12의 portfolio 출력 형태는 `min_hold_period_days`와 `hold_period_days`를 나란히 두고 최소/최대 각각의 옮겨 적기 규칙을 한 줄로 제시한다. 최소 보유 미지원이라는 상충 지시와 중복 최소 규칙은 제거했다. 스키마·compiler·엔진 모델을 새로 만들지 않는다.
- 로컬 Qwen3.5-9B 실서버 최소/최대 표본 3건 및 새 복합전략 파싱 18건의 보존을 확인했다. 수정/빈칸 답변 86턴은 값 누락·오변환·유니버스 침범이 남아 전체 합격이 아니다. 모델이 다른 과거 120B 결과를 같은 모델의 전후 대조로 쓰지 않는다. 상세 기록은 [안정화 진단](development/interpretation-stability-audit-2026-10-10.md)의 후속 실행 4를 따른다.

2026-10-13 현재 한국어 QA는 예시별 사람이 적은 의미 기대값(`scripts/qa_template_expectations.json`)을 읽어 최종 `ParsedStrategy`와 대조한다. 원문 정규식으로 기대값을 생성하지 않는다. 위 2026-10-11 게이트 실패 기록은 당시 상태이며, 이후 로컬 9B `modify`·`fill`은 각각 43/43으로 재검증했다. 초기 해석 81개 전수는 이 수치에 포함되지 않는다. 운영 120B의 별도 후속 재표본은 위 fill 질문 정본 절을 따른다.

### 형식 재생성 보존 및 부분 조립 — 2026-10-10

- Interpreter는 형식 재생성 직전의 스키마 유효 출력에서 오류 대상 밖 조건과 다른 전략 칸을 기록한다. 새 출력에서 독립 조건만 빠졌다면 원 조건을 그대로 복원한다. 같은 factor를 다른 값으로 재작성했거나 다른 전략 칸이 달라졌다면 병합하지 않고 원출력을 사용한다. 볼린저 분할 형식 판별은 동일 종류의 조각이 여러 개면 모든 조각 경로를 오류 대상으로 표기해 형식 오류 조각을 복원하지 않는다. 기존 1회 재생성 예산은 유지한다.
- Parameter validator는 분할 익절 수익률·포지션 사이징·분할 매수 회차/간격/단계의 엔진 범위를 조립 전에 검사한다. 잘못된 값은 오류로 기록하고 미정 상태로 내려 완결성 검증기가 질문하게 한다. `compile_partial`은 나머지 유효 조건을 유지하며 primary 생성 응답은 검증 오류를 `notices`로 전달한다.

### 복합 랭킹 기간 보존 — 2026-10-10

- 검증 완료된 `StrategySpec.ranking`은 compiler에서 `ParsedStrategy.ranking_components`로 조립된다. 동일 metric·direction이라도 `lookback_days`가 다르면 별도 구성 요소다. 중복 제거 키는 metric, direction, lookback_days, skip_days, group을 사용한다.
- 동일 구성 요소의 반복은 한 번만 계산한다. `compile → decompile → compile`에서 복합 랭킹의 기간과 구성 요소가 유지되며, 입력 순서는 구성 요소의 의미를 바꾸지 않는다.

### 진입·청산 신호의 기간 구분 — 2026-10-10

- `StrategySpec`의 값 없는 미러 청산 복구는 같은 factor·방향이라도 양쪽에 명시된 parameter가 다르면 청산을 보존한다. 기간이 서로 다른 이동평균 신호를 하나의 복제 조건으로 취급하지 않는다. 어느 한쪽 parameter가 비어 있으면 기존 드리프트 복구를 유지한다.

### 수정 패치의 경로·승격 처리 — 2026-10-10

- 없는 조건 인덱스의 필드별 replace는 factor가 있는 그룹만 조건 add로 승격한다. 승격되지 않은 그룹은 원래 경로 검증에서 `PatchError`를 내며 조용히 사라지지 않는다. 배열 중간 경로는 음수 인덱스를 허용하지 않는다.

### 조건부 납입 규칙의 정체성 — 2026-10-10

- capability validator의 조건 중복 키는 factor·연산자·값·기간 외에 `buy_amount`와 정규화된 `buy_amount_mode`를 포함한다. 같은 기술 신호라도 납입액이나 set/add 모드가 다르면 별도 `contribution_rules`로 compiler에 전달된다.

### 분기 영업이익 직접 비교 경로 — 2026-10-06

- 해석기의 `fundamental.operating_income_yoy_direction` 조건은 검증·컴파일 후 동일한 이름의 `FundamentalFilter.metric`으로 전달된다. 조건 `> 0`은 최근 발표 분기 영업이익이 전년 같은 분기보다 큰 경우다. 백분율 성장률 지표와 구분한다.
- `engine.quarterly_earnings.quarterly_comparison_series`는 공시일 순서로 알려진 분기를 갱신하고, 그 날짜에 알려진 최신 결산 분기를 기준으로 전년 동기를 찾는다. 전년 공시가 늦게 도착해도 최신 분기 비교를 다시 계산한다. 비교 불가 상태는 NaN으로 두고 `DataResolver`가 종목을 통과시키지 않는다. 과거 금액은 DART 최신 정정본일 수 있어 정정 전 시점의 금액까지 재현하지는 못한다.
- 로컬 분기 캐시 498개에는 영업이익 값이 아직 없어 실제 종목 결과는 데이터 백필에 의존한다. 운영 캐시 커버리지는 별도 확인이 필요하다.

### 모니터링 후보 상장 상태 계약 — 2026-09-29

- 가상계좌의 공통 후보 필터는 고정 코드 목록 대신 `data/delisted-stocks.json`, `data/stock-master.json` 및 `data/etf-master.json`의 한국 시간 기준 해당 날짜까지 완료된 상폐 이력, DB `DELISTED`/`TRADING_SUSPENDED` 상태를 조회한다. 호출마다 최신 자료를 읽고 미래 상폐 날짜는 제외하지 않는다. 필수 자료의 누락/형식 오류 또는 DB 조회 실패를 정상 거래로 취급하지 않는다.
- 계좌 생성·전략 변경·전략 시작, 수동 POST/PATCH, 저장 상태 GET, 상태만 변경하는 재개 PATCH, 표시용 새로고침, 장 시작 자동 실행/재개는 같은 필터를 사용한다. 자동 실행은 이미 실행 중인 목록도 다시 검증하며, 전부 제외되면 빈 목록으로 저장하고 일시정지 상태를 유지/적용한다. 기존 저장 목록에서 제외된 종목은 비교 후 갱신해 동시 사용자 수정을 덮어쓰지 않는다.
- 정리 대상은 모니터링 후보 목록이다. 보유 포지션·주문·거래 이력과 상장폐지 평가/청산 정책을 삭제하거나 변경하지 않는다.

### 상장폐지 종목명 저장·조회 계약 — 2026-09-29

- `data/delisted-stocks.json`의 기존 `symbols` 배열을 유지하고 `names` 코드→이름 맵을 함께 저장한다. 현재/과거 종목 마스터에서 복원하며 이름 없는 신규 등록은 거부한다.
- 명부에서 빠진 종목은 동기화 전에 확보한 이름을 등록 API에 전달한다. 이름 조회는 과거 마스터·상장폐지 원장·현재 명부를 병합하며 현재 명부의 이름을 우선한다.
- 가상계좌의 비동기 계좌/모니터링 응답은 최신 이름 메타데이터를 사용한다. 상장폐지 판정과 시세 차단 의미는 유지한다.
- 구현: `DelistedSymbolStore.mark(symbol, name=None)`가 이름을 검증/복원하고, `/market/delist/{symbol}`은 이름을 확인하지 못하면 422를 반환한다. 이름 메타데이터가 잘못된 기존 원장도 코드의 상장폐지 판정은 보존한다. Next.js 이름 캐시는 현재 명부·과거 마스터·원장의 수정 시각/크기를 함께 확인한다.
- 기존 원장 78개 이름을 보완했다. 마스터에 없는 3개는 `universe-history.json`의 제거 전 이름, `266350`은 [KRX 발행회사 공시](https://kind.krx.co.kr/external/2026/04/01/000273/20260401000520/00636.htm)의 `팡스카이`를 사용했다. 원장의 코드 목록은 바꾸지 않았다.

### 개발 도구 업데이트 — 2026-09-28

- 전략 해석 유지보수 skill: `.agents/skills/strategy-interpretation/SKILL.md`. Codex 작업에서 원문 → LLM 출력 → StrategyIntent → 검증/병합 → 컴파일 → 실행 요청 → 표시 중 최초 손실을 추적한다.
- skill은 개발 지침이며 backend가 로드하는 프롬프트나 새 실행 계층이 아니다. 기존 자연어 해석 계약과 API를 유지한다.
- skill 문서의 소유 boundary는 G다. 실제 버그 수정은 별도로 선택한 단일 boundary에서 수행하며, 조사 대상 경로가 곧 수정 허용 경로가 되지는 않는다.

---

## 목차

1. [프로젝트 개요](#1-프로젝트-개요)
2. [전체 디렉토리 구조](#2-전체-디렉토리-구조)
3. [프론트엔드 아키텍처](#3-프론트엔드-아키텍처)
4. [백엔드 아키텍처](#4-백엔드-아키텍처)
5. [데이터 레이어](#5-데이터-레이어)
6. [API 통신 구조](#6-api-통신-구조)
7. [AI/ML 파이프라인](#7-aiml-파이프라인)
8. [테스트 구조](#8-테스트-구조)
9. [외부 의존성](#9-외부-의존성)
10. [환경 설정](#10-환경-설정)
11. [데이터 흐름](#11-데이터-흐름)

---

## 1. 프로젝트 개요

사용자가 **LLM과 대화**하여 자연어로 투자 전략을 설계하고, 백테스트(과거 데이터)와 가상매매(모의 시장)로 검증하는 풀스택 퀀트 플랫폼.

### 서비스 규제 포지셔닝

- Simons는 투자 연구 및 시뮬레이션 플랫폼이며 투자 자문, 투자 추천, 개인 맞춤형 금융 조언을 제공하지 않는다.
- 시스템은 계산, 백테스트, 시뮬레이션, 객관적인 과거 데이터 표시만 수행하고 모든 투자 판단은 사용자가 직접 수행한다.
- 아키텍처 차원에서 전략 추천, 종목 추천, 섹터/ETF 추천, 포트폴리오 추천, 시장 전망, 매수/매도 시점 제안, 개인 맞춤형 조언 기능은 지원 대상이 아니다.
- AI 코치, Advisor, 리포트, 마케팅 카피는 미래 성과 보장, 우열 판단, 사용 권장, 맞춤 추천 표현을 생성하거나 노출해서는 안 된다.

| 항목 | 기술 |
|------|------|
| 프론트엔드 | Next.js 14 (App Router) + TypeScript + Tailwind CSS |
| 백엔드 | FastAPI (Python) + Uvicorn |
| ORM / DB | Prisma + Supabase Postgres |
| 백테스팅 엔진 | VectorBT + Polars + Pandas |
| AI/ML | PyTorch Transformer + XGBoost + SHAP |
| 전략 조언 | RAG (bge-m3 의미 임베딩 + ChromaDB 벡터 코퍼스) + Experience Memory + 백테스트 개선 전/후 평가 |
| 자연어 파싱 | Rule-first parser + LLM (MLX / Ollama) + JSON repair/fallback |
| 테스트 | Vitest (프론트) + Pytest (백엔드) |

### 전략 설계 방식

사용자는 UI 블록 조합 없이 **자연어 채팅**으로 전략을 설계한다:

```
사용자: "RSI 30 이하일 때 매수하고 20% 수익 나면 팔아줘. KOSPI200에서"
    ↓
LLM (MLX or Ollama) → ParsedStrategy (구조화된 JSON)
    ↓
strategy_converter → BacktestRequest
    ↓
백테스트 엔진 실행 → 결과 시각화
```

---

## 2. 전체 디렉토리 구조

```
simons/
├── app/                             # Next.js App Router (페이지 + API 라우트)
│   ├── api/                         # API 라우트 (Next.js → FastAPI 프록시)
│   │   └── strategy/
│   │       ├── batch-runs/route.ts  # 독립형 배치 백테스트 queue/worker + 이력 API
│   │       ├── backtest-stream/route.ts # 단일 전략 SSE 백테스트 + cache
│   │       ├── route.ts             # Strategy 저장/조회 (strategy_id 기반)
│   │       └── save-with-backtest/route.ts # 전략 저장 + 백테스트
│   ├── analytics/
│   │   ├── new/page.tsx             # 전략 Lab 메인 (LLM 채팅 + 백테스트)
│   │   └── [id]/page.tsx            # 저장된 전략 상세 조회
│   ├── backtest/[id]/               # 백테스트 결과 상세 페이지
│   ├── kospi/                       # KOSPI 시장 페이지
│   ├── login/, register/            # 인증 페이지
│   ├── stock/[symbol]/              # 개별 종목 상세 페이지
│   ├── stock-order/                 # 가상 주문 실행 페이지
│   ├── virtual-account/             # 가상 계좌 관리 페이지
│   ├── watchlist/                   # 관심 종목 페이지
│   └── layout.tsx, page.tsx         # 루트 레이아웃 + 대시보드 홈
│
├── components/
│   ├── dashboard/                   # 대시보드 위젯
│   ├── strategy/
│   │   ├── backtest/                # BacktestDashboard, BacktestConfig, BacktestStatsSummary 등
│   │   ├── RunAllTestsModal.tsx     # 독립형 Batch Backtest Results 모달
│   │   ├── StrategyExampleTabs.tsx  # 전략 예시 프롬프트 탭
│   │   └── legacyBreakout.ts        # 레거시 데이터 정규화 유틸
│   ├── stock/                       # 종목 관련 컴포넌트
│   │   └── NewsImpactPanel.tsx      # 뉴스·공시 + Alpha 시그널 패널 (stock-order 뉴스 탭)
│   ├── portfolio/                   # 포트폴리오 분석 컴포넌트
│   ├── order/                       # 주문서 및 호가 컴포넌트
│   ├── layout/                      # 전역 레이아웃 (TopMenuBar, TopNavigation)
│   ├── ui/                          # 기본 UI (Input, Button, Modal 등)
│   ├── virtual-account/             # 가상 계좌 컴포넌트
│   └── watchlist/                   # 관심 종목 컴포넌트
│
├── lib/
│   ├── strategy/
│   │   ├── BacktestService.ts       # 백테스트 실행 오케스트레이터
│   │   └── pipeline/UniverseResolver.ts  # 유니버스 종목 목록 캐싱
│   ├── server/
│   │   ├── backend.ts               # FastAPI 프록시 fetch wrapper
│   │   ├── backtestCache.ts         # strategy_id 기반 캐시/영구 저장 유틸
│   │   └── stock-prices.ts          # 서버 사이드 주식 가격 조회
│   ├── hooks/                       # React Hooks (useDelistingStatus 포함)
│   ├── stock-api/                   # 주식 데이터 API 공급자
│   ├── listing-status.ts            # 상장 상태 유틸 (isBuyAllowed, getStatusBadge 등)
│   ├── backtest-engine.ts           # 프론트엔드 백테스트 흐름 조율
│   └── prisma.ts                    # Prisma Client 싱글톤
│
├── types/
│   ├── strategy.ts                  # StrategyDSL, Condition, BacktestResult 등
│   ├── stock.ts                     # StockQuote, StockHistoricalData 등
│   ├── portfolio.ts                 # VirtualAccount, PortfolioHolding, Transaction
│   ├── market.ts                    # 시장 지표 타입
│   └── dashboard.ts                 # 대시보드 데이터 타입
│
├── backend/
│   ├── main.py                      # FastAPI 앱 진입점
│   ├── backtest_engine.py           # 백테스트 실행 오케스트레이터
│   ├── schemas.py                   # Pydantic 모델 (Request/Response)
│   ├── engine/
│   │   ├── loader.py                # DataLoader (OHLCV 로드 + 캐싱)
│   │   ├── indicators.py            # IndicatorEngine (지표 계산)
│   │   ├── signals.py               # SignalEngine (조건 평가, 벡터화)
│   │   ├── simulator.py             # Simulator (루프=의도 결정 + vbt from_orders 목표비중 체결 — NAV 사이징·정수주·장중 스탑·거래정지 이월·매도 거래세 시행일 스케줄(transaction_tax.py)·트림 매도 비용 2패스) **MDD 한도(v16.24)**: `_run_with_mdd_limit`이 자산곡선 감시→노출 0 덮어쓰기→재실행으로 `max_mdd_limit_pct`를 집행(재편입=다음 리밸런싱일, 고점 재설정) **목표 변동성(v16.25)**: `_apply_volatility_target`이 1회 실행 자산곡선의 20일 변동성으로 노출(≤1, 5%p 계단)을 정해 재실행 **계절 필터(v16.25)**: 엔진이 달력으로 노출 0/1과 사유 배열(`exposure_reasons`)을 넘긴다 — 세 제어의 노출 축소 사유는 `day_reasons` 채널 하나로 시뮬레이터에 들어온다 **경쟁 격차 1차(v16.28)**: `run(alloc_ctx·cash_asset_idx·size_df·adv_df)` — 비중 방식(`portfolio_weights.AllocationContext`: 시총·최소분산·ERC·최대샤프·최소CVaR·고정)은 두 경로가 리밸런싱일마다 `weights(i, sel)`로 받고 못 구하면 동일가중 폴백(횟수 고지), 밴드 리밸런싱은 전일 종가 드리프트로 비중 리셋, 조건 루프 전용(최소 보유일·재진입 금지·트레일링 활성화·지정가·분할 매수/익절·ATR/켈리 사이징)은 `loop_only`로 순수 경로를 우회, 현금 대체 자산은 미투자 몫 주문을 매일 덧붙임, 거래량 비례 슬리피지는 `_run_controlled` 2패스(1차 주문 규모→셀별 슬리피지 행렬→재실행)
│   │   ├── rebalance.py             # 달력 기준 리밸런싱일 계산 (vbt 비의존; daily/weekly/monthly/bimonthly/quarterly/semiannual/yearly)
│   │   ├── result_handler.py        # ResultHandler (지표 계산 + 직렬화)
│   │   ├── version.py               # 엔진 버전 SOT(ENGINE_VERSION·CHANGELOG). MAJOR=결과값 변경, MINOR=표시/버그. 결과에 기록됨(BacktestResponse.version)
│   │   ├── nl_parser.py             # 자연어 → ParsedStrategy (LLM)
│   │   ├── strategy_converter.py    # ParsedStrategy → BacktestRequest
│   │   ├── residual_factor.py       # 잔차 반전 시그널 랭킹(residual_reversal, v16.17) — 시장·섹터 회귀 잔차 원점수 + 횡단면 윈저라이즈·z-score·부호 반전, data/factor_cache 사전계산(지문 일치 시만 사용)
│   │   ├── earnings_factor.py       # 실적 서프라이즈 시그널 랭킹(pead, v16.19) — SUE + 발표일 초과수익률의 횡단면 z-score 평균, 발표 자격 창(편입 지연·제외)으로 후보 한정
│   │   ├── contributions.py         # 정액 적립식(DCA, v16.20) 장부 — 대상 종목(지정 종목 또는 ETF 상품 유니버스 전체 균등 분할, 2026-09-22)을 납입 일정대로 조건 없이 매수(일반 체결 경로 미경유). 납입 일정(리밸런싱 달력 재사용)·정수 주 장부·시간가중 수익률·금액가중 수익률(XIRR)·같은 납입을 받은 벤치마크 곡선. 결과 조립은 result_handler.format_contribution_results **조건부 납입액(v16.21)**: `risk.contribution_rules`=[{condition, amount, mode}] — 납입일마다 기본액→set(최대)→add로 회차 납입액을 정하고(`rule_symbol_flows`, 종목별 몫) 장부는 종목별 납입 행렬을 받는다. 조건 평가는 `backtest_engine._contribution_rule_hits`가 SignalEngine으로 직접 계산(Phase1 미경유), next_open은 신호를 지연 봉만큼 민다(미래 참조 금지). 해석 쪽은 **적립식 통합 판정** `interpreter/contribution_plan_check.py`(2026-09-22 — 계획·조건별 금액 꼬리표 `buy_amount`·`buy_amount_mode`·상태 연산자·현금 관리를 한 호출로, 인용 문자열 대조, 파라미터 보정보다 먼저; 메인 프롬프트 무수정)가 채우고 → `ParsedStrategy.contribution_rules` **현금 풀(v16.22)**: `risk.contribution_funding='cash_pool'` — 초기 자본을 현금으로 들고 회차 매수액을 풀에서 꺼낸다(`simulate_cash_pool`): min(정한 금액, 보유 현금×max_buy_cash_pct, 보유 현금−하한), 납입 흐름=초기 자본 하나. 해석은 같은 통합 판정 + 되묻기 답 전용 옮겨 적기(`cash_pool_check.check_reserve_answer`·`contribution_amount_check.check_symbol_answer`), 수정 턴 초안에서는 현금 풀을 가린다(`primary._draft_for_interpreter`) **계획 소실 그물(FR-BT-079)**: 1차 해석이 적립 계획을 빠뜨린 턴은 `condition_recall.recover_contribution_plan`(흔적이 남은 턴만, 엄격 출처 대조)이 되살리고, 인용이 다른 지표를 부르는 거래대금 조건은 인터프리터가 형식 위반으로 1회 재생성(`output_repair.misfiled_trading_value_fields`), 교차 사건으로 온 연산자는 조건부 납입액 판정의 `state` 칸(LLM)으로 비교 연산자를 채운다
│   │   ├── virtual_contributions.py # 가상계좌 정기 납입 — 새 납입 주기 판정(_period_key 재사용)과 하루 한 번 입금 기록(VirtualCashEvent (accountId,date) 유니크, 입금·잔액 증가 한 트랜잭션), 플랜 한도(contributionCap) 집행. 소비자 virtual_trader._run_contribution
│   │   ├── quarterly_earnings.py    # 분기 EPS·실적 발표일 수집(DART 분기보고서, 2016~) — pead의 원재료, 연결/별도는 종목 단위 고정
│   │   ├── market_index.py          # 시장지수 저장소 로더(data/index) + 종목→지수 종가 날짜 조인(attach_index_close) — relative_return 지표
│   │   ├── universe_pit.py          # PIT(생존편향 제거) 유니버스 + 섹터 유니버스(CANONICAL_SECTORS·normalize_sector·filter_by_sector) + ETF 유니버스(resolve_etf_symbols·filter_etf_by_theme·extract_etf_theme)
│   │   ├── universe_capabilities.py # 유니버스별 지원 팩터 레지스트리(ETF=기업 재무지표 불가, FR-STR-067)
│   │   ├── term_grounding.py        # 용어 그라운딩 — 어휘집→지식그래프→LLM→검색 체인으로 테마 용어를 정본 섹터에 매핑(FR-STR-069)
│   │   ├── lexicon_store.py         # 학습 어휘집 저장소 — 정본=공유 DB(TermLexiconEntry), 로컬·운영이 같은 어휘집을 읽고 씀(TTL 캐시·키 단위 upsert, FR-STR-069, 2026-09-30)
│   │   ├── knowledge_graph.py       # Investment Knowledge Graph — 개념·공급망·기업·ETF 노드/엣지 합성·탐색(FR-STR-070, docs/knowledge_graph.md)
│   │   ├── us_knowledge_graph.py    # 미국 지식그래프 — 시드+테마 카탈로그+공시 학습 오버레이 합성, 테마어→구성 티커 해석(US 레인, docs/knowledge_graph.md 미국 섹션)
│   │   ├── us_industry_registry.py   # 미국 업종 분류 registry — GICS 섹터·산업 정본 → 종목 명부(테마와 다른 축, 표기 변종 병합, FR-STR-074 ⑦)
│   │   ├── us_term_grounding.py     # 미국 용어 그라운딩 — 카탈로그 밖 테마어 + 회사 앵커 'X 관련주'를 SEC 공시 전문검색(EDGAR FTS)으로 학습, CIK 정본 조인+LLM 심사(테마=사업 영위 / 앵커=관계 실재, FR-STR-074 ⑪)
│   │   ├── data_resolver.py         # 유니버스 필터링
│   │   ├── virtual_trader.py        # 가상매매 실시간 엔진 (상장 상태 체크 포함)
│   │   ├── listing_status.py        # 상장 상태 머신 (7단계) + DART 분류 + DB 동기화
│   │   ├── walk_forward.py          # 워크포워드 분석 (창 단위 spawn 프로세스 병렬, FR-BT-049c)
│   │   ├── wfa_workers.py           # 워크포워드 창 병렬 워커 + 부모 풀 헬퍼(WindowPool) — 진행률 mp.Queue·취소 mp.Event
│   │   ├── prep_cache.py            # 최적화 세션 Phase1 산출물 캐시(종목별 지표·전처리 재사용, 구조 파라미터 서명 키)
│   │   ├── phase1.py                # 종목별 Phase1 파이프라인 정본(순수 함수, ctx 입력) — 스레드/프로세스 경로 공용
│   │   ├── phase1_pool.py           # Phase1 상주 spawn 프로세스 풀(결정적 샤딩, 세션 브로드캐스트) — 모든 백테스트 코어 병렬
│   │   ├── market_data.py           # 시장 데이터 조회
│   │   └── providers/               # 데이터 공급자 (KIS, pykrx, Naver, yfinance)
│   ├── ai/
│   │   ├── ai_engine.py             # Hybrid Transformer+XGBoost 추론 엔진
│   │   ├── models.py                # PyTorch 모델 정의
│   │   ├── xai_engine.py            # SHAP 기반 설명 가능 AI
│   │   └── summarize.py             # 백테스트 결과 AI 요약 (Claude API)
│   ├── advisor/                     # RAG + Experience Memory 전략 조언 Agent
│   │   ├── agent.py                 # 전략 진단/조언 오케스트레이터
│   │   ├── strategy_identity.py     # canonical DSL + SHA-256 strategy_id
│   │   ├── similarity.py            # 텍스트/구조 기반 유사도 계산
│   │   ├── memory_retriever.py      # 과거 유사 전략/경험 검색
│   │   ├── memory_repository.py     # AdviceExperience 저장/조회
│   │   ├── candidate_generator.py   # 개선 후보 전략 생성
│   │   ├── advice_evaluator.py      # 개선 전/후 성과 평가
│   │   └── response_composer.py     # 사용자 답변 섹션 구성
│   ├── observability/               # Trace 관찰 계층(LangSmith 기본 off + 로컬 기본 on — 실행 경로 불변, docs/observability.md)
│   │   ├── tracing.py               # span 파사드 + 스레드 경계 전파(current_parent/use_parent)
│   │   ├── metrics.py               # Trace 단위 성능 지표 누적기(contextvar)
│   │   ├── agent_trace.py           # Action DAG·State diff·응답·토큰 어댑터(덕타이핑 — 실행 계층 미import)
│   │   ├── identity.py              # Trace 식별자 파생(user_id 없음 — 지어내지 않는다)
│   │   ├── dataset.py               # Evaluation Dataset 21개(정답 전략 미포함)
│   │   └── evaluators.py            # 결정론 evaluator 6축(LLM judge 없음)
│   ├── vector_memory/               # ChromaDB 벡터 메모리(적재/쿼리 스키마·정규화·임베딩)
│   │   └── embedding.py             # bge-m3 의미 임베딩(1024차원) + 해싱 폴백
│   ├── corpus/                      # RAG 코퍼스 생성기(비-AI 전략 + NL 템플릿 설명)
│   │   ├── generator.py             # 다양한 비-AI 전략 DSL 샘플링(strategy_hash dedup)
│   │   └── nl_templates.py          # DSL→한국어 설명 결정적 렌더러
│   ├── scripts/build_strategy_corpus.py  # 생성→병렬 백테스트→bge-m3 임베딩→Chroma 적재
    │   ├── news/                        # 뉴스 Impact AI Agent
    │   │   ├── schemas.py               # NormalizedArticle, NewsImpact Pydantic 모델
    │   │   ├── dedup.py                 # 중복 제거 (Jaccard + body hash, 24h 윈도우)
    │   │   ├── collector.py             # 뉴스 수집 오케스트레이터
│   │   ├── analyzer.py              # 이벤트 분류 + alpha 계산
│   │   ├── storage.py               # DB 저장/조회
│   │   ├── news_routes.py           # FastAPI 라우터 (6개+ 엔드포인트)
    │   │   └── providers/
    │   │       ├── naver_news.py        # Naver Finance RSS (4피드, 무인증)
    │   │       └── rss_provider.py      # 한국경제·연합뉴스·매일경제 RSS
    │   ├── news_v2/                     # 종목 뉴스탭 캐시 파이프라인
    │   │   ├── models.py                # raw/analysis/cache/priority/queue 모델
    │   │   ├── repository.py            # 캐시 조회, dedup, mapping, priority 저장소
    │   │   ├── service.py               # collector→analysis→cache 오케스트레이션
    │   │   ├── priority.py              # 사용자 수요 기반 Priority Engine
    │   │   ├── tasks.py                 # Celery collect/analyze/maintenance tasks
    │   │   ├── scheduler.py             # Hot/Warm/Cold queue scheduler + worker autostart
    │   │   └── routes.py                # 캐시 전용 종목 뉴스 API
    │   ├── research/                    # Strategy Research Agent
│   │   ├── agent.py                 # StrategyResearchAgent 오케스트레이터 (상태머신)
│   │   ├── generator.py             # 후보 전략 생성기 (SHA256 dedup, seeded)
│   │   ├── search_space.py          # 템플릿별 파라미터 탐색 공간
│   │   ├── scoring.py               # 복합 스코어 (tanh-bounded, Deflated Sharpe)
│   │   ├── safeguards.py            # HoldoutGuard / CircuitBreaker / AIModelLeakGuard
│   │   ├── events.py                # SSE 이벤트 팬아웃 (DB + asyncio.Queue)
│   │   ├── prescreen.py             # 50종목 샘플 프리스크린
│   │   ├── robustness.py            # MC + WFA 견고성 검증
│   │   ├── promoter.py              # VirtualAccount 자동 승격
│   │   └── templates/               # 전략 템플릿 (momentum/mean_reversion/value/volume_breakout/ai_signal)
│   ├── intent/                      # 사용자 질문 의도 분류 (STRATEGY / STOCK_ANALYSIS / …)
│   │   ├── classifier.py            # 결정적 하이브리드 분류기 (규칙 + LLM 폴백)
│   │   ├── stock_facts.py           # 종목 지표 값 조회 — 닫힌 목록 + 엔진 parquet 조회 + 정해진 문장 틀(LLM 미개입, FR-SA-002c-9)
│   │   ├── stock_lists.py           # 업종·테마 소속 목록 — 섹터 지도·KG 카탈로그 조회 + 가나다순 목록 틀(LLM 미개입, FR-SA-002c-11)
│   │   └── schemas.py               # IntentResult Pydantic 모델
│   ├── stock_analysis/              # 종목 해석 유틸 (개별 종목 '분석' 파이프라인은 제거 — 종목 질문은 전략 설계 전환 안내로 응답)
│   │   ├── stock_master.py          # 종목 마스터 (Ground Truth) + 별칭/티커 해석
│   │   ├── symbol_resolver.py       # 자연어 → 종목코드 해석 (find_in_text)
│   │   ├── news_service.py          # news_v2 DB(감성) async 조회 (advisor 뉴스 보강에서 사용)
│   │   └── guardrails.py            # 금지 표현 필터 + 면책 문구 (/query/general에 적용)
│   ├── api/
│   │   ├── coach_routes.py          # FastAPI AI 전략 코치 라우터 (단건 + SSE 스트리밍)
│   │   ├── advisor_routes.py        # RAG/Experience Memory 전략 리뷰 라우터
│   │   ├── news_routes.py           # 뉴스 FastAPI 라우터
│   │   ├── intent_routes.py         # 질문 의도 분류·전략 빌더·일반 질문 API (/query/classify 등). LLM 어댑터 2갈래: `_mlx_llm_structured`(greedy — 라벨·지표 키·ops JSON·용어 추출) / `_mlx_llm_prose`(샘플링 — /query/general 설명문)
│   │   └── research_routes.py       # FastAPI 연구 에이전트 라우터 (9개 엔드포인트, SSE)
│   └── tests/                       # 백엔드 단위 테스트
│
├── data/
│   ├── ohlcv/                       # 4052개 한국 주식 OHLCV Parquet 파일
│   ├── ohlcv-us/                    # S&P 500 미국 주식 OHLCV Parquet (한국과 동일 스키마)
│   ├── index/                       # 시장지수 일봉(KOSPI·KOSDAQ) — 토스+KIS 백필, relative_return 지표용
│   ├── fundamentals/                # 재무 지표 (ROE, EPS, BPS 등)
│   ├── korea-stocks.json            # 한국 주식 메타데이터
│   ├── us-stocks.json               # 미국 주식(S&P 500) 메타데이터
│   └── kospi200-cache.json          # KOSPI200 캐시
│
├── model/
│   ├── xgboost_head.json            # XGBoost 모델
│   ├── transformer_engine.pt        # PyTorch Transformer 체크포인트
│   ├── feature_scaler.joblib        # 입력 특성 스케일러
│   └── v2/                          # 모델 v2 (업/다운 분리 XGBoost)
│
├── prisma/schema.prisma             # DB 스키마
├── scripts/                         # 유틸 스크립트 (scheduler, sync, train)
└── contexts/OrderAccountContext.tsx # 주문 페이지 선택 계좌 상태
```

---

## 3. 프론트엔드 아키텍처

### 3.0 지역 기반 서비스 구조 (한국 `/` · 글로벌 `/us`)

KR/EN 언어 토글을 폐지하고 **URL 경로 기반의 지역 서비스**로 운영한다 — `/` 트리는 한국 서비스(한국어·KRW·토스페이먼츠), `/us` 트리는 글로벌 서비스(영어·USD·PayPal 예정). 지역의 단일 진실 원천은 경로다.

- **미들웨어** (`middleware.ts`): **2026-09-20 현재 `/us` 글로벌 서비스는 일시 차단 상태다** — `lib/geo/region.ts::US_REGION_BLOCKED = true`인 동안 `/us` 트리 전체를 없는 경로로 취급해 Next 기본 404를 404 상태로 돌려주고(지역 쿠키도 남기지 않는다), 같은 스위치로 사이트맵(`app/sitemap.ts`)과 홈 hreflang(`app/page.tsx`)에서도 `/us`를 뺀다(2026-11-04 — 404 URL을 검색엔진에 안내하지 않는다). 재개는 그 상수를 `false`로 바꾸고 배포하면 된다. 차단을 풀면 아래 동작으로 돌아간다: `/us/*` 요청을 같은 라우트 트리로 rewrite(페이지 파일 중복 없음)하면서 내부 헤더 `x-nullstock-region`에 지역을 실어 준다(외부 위장 헤더는 덮어씀). **자동 지역 리다이렉트는 없다** — `www.nullstock.im/*`는 무조건 한국 서비스이고 글로벌 서비스는 `/us` 경로로만 진입한다(2026-09-15: Accept-Language 폴백 기반 첫 방문 리다이렉트를 폐지, `lib/geo/country.ts` 삭제 — 영어 브라우저의 한국 방문자가 `/us`로 튕기던 사고. 회귀 `lib/geo/__tests__/middleware.test.ts`). 입력한 경로를 항상 존중하며, 마지막 방문 지역을 쿠키에 기억한다(차단 해제 시 양쪽 색인은 홈 hreflang `alternates`로 안내).
- **지역 코어** (`lib/geo/`): `region.ts`(순수 — `regionFromPathname`/`withRegionPath`/`stripRegionPrefix`, 지역↔언어·통화 매핑), `country.ts`(순수 — 최초 방문 국가 판별), `server.ts`(`getRequestRegion()`: 미들웨어 헤더 → 지역 쿠키 폴백. API 라우트는 미들웨어 매처 밖이라 쿠키로 읽는다), `useRegion.ts`(클라이언트 훅 `useRegionHref()` — 내부 링크·`router.push` 경로에 지역 프리픽스 부여).
- **i18n**: `t()` 사전 구조는 유지하되 언어를 지역에서 파생한다 — 서버는 `getRequestLanguage()`가 `getRequestRegion()`을 읽고, 클라이언트는 `window.location.pathname`에서 읽는다. 언어 쿠키(`nullstock.lang`)·localStorage·`persistLanguage`·`LanguageToggle`은 제거되었다. 백엔드 `X-UI-Language` 헤더(`lib/server/backend.ts`)도 지역에서 파생한다.
- **가격** (`lib/pricing/`): `kr.ts`(KRW — 진실 원천은 토스 결제 경로가 읽는 `lib/plans.ts`, 어댑터로만 노출)·`us.ts`(USD — 독립 관리)·`getRegionPricing(region)`.
- **결제 추상화** (`lib/payment/`): 1회성 결제 계약 `PaymentProvider`(`createCheckout`/`verifyPayment`/`cancel`/`refund`)와 정기구독 계약 `SubscriptionProvider`(`createSubscription`/`getSubscription`/`cancelSubscription`)를 나눠 둔다. `TossProvider`는 기존 `lib/server/tossPayments.ts`를 감싸는 어댑터이며 심사 중인 기존 결제 라우트는 아직 이관하지 않았다. `PaypalProvider`는 둘 다 구현한다(구독=Subscriptions v1, 1회성=Orders v2, `PAYPAL_*` 환경변수).
- **두 지역의 갱신 주체가 다르다**: 한국(토스 자동결제)은 **우리 스케줄러가 청구**하고(`lib/server/billingRenewal.ts`, 매시 실행), 글로벌(PayPal 정기구독)은 **PayPal이 갱신하고 우리는 웹훅으로 반영**한다. 그래서 갱신 잡은 `User.paymentProvider = 'toss'`인 구독만 조회한다 — 이 필터가 빠지면 PayPal 구독자가 토스 청구를 맞고 연속 실패 끝에 FREE로 강등된다(회귀 테스트 `lib/server/billingRenewal.test.ts`).
- **PayPal 구독 경로** (`app/api/payment/paypal/`): `subscription`(구독 생성 → 승인 URL, 승인 전에는 플랜을 올리지 않고 구독 ID만 저장) · `subscription/sync`(승인 복귀 화면용 상태 반영) · `subscription/cancel`(PayPal 취소 + 해지 예약 기록, 남은 기간 유지) · `webhook`(**유료 승격·강등의 정본**). 웹훅은 원문(`request.text()`)으로 서명을 검증하고(미설정·실패는 fail closed), `PaymentWebhookEvent`로 재전송을 걸러낸다. 반영 로직은 `lib/server/paypalSubscription.ts` 한 곳에 모아 승인 복귀와 웹훅이 같은 멱등 경로를 쓴다. 해지 예약된 구독의 기간 만료는 `lib/server/paypalSubscriptionExpiry.ts`가 스케줄러에서 처리한다(토스 갱신 잡은 PayPal을 보지 않으므로 여기가 유일한 강등 경로다).
- **PayPal이 정본인 두 가지**(2026-08-31 prod E2E에서 각각 버그로 드러남): ① **이벤트 순서** — `PAYMENT.SALE.COMPLETED`가 `BILLING.SUBSCRIPTION.ACTIVATED`보다 먼저 올 수 있다. 우리 DB 상태가 비어 있으면 구독을 조회해 플랜을 알아낸다(안 하면 첫 결제 이력이 조용히 사라진다). ② **다음 청구일** — 갱신 주체가 PayPal이므로 날짜 산술을 우리가 하지 않고 `next_billing_time`을 그대로 저장한다(우리가 +1개월을 더해 첫 결제에서 한 달이 밀렸고, 해지 시 만료 스윕이 그 날짜를 보므로 결제하지 않은 한 달을 유료로 유지하게 된다). 토스는 우리가 청구하므로 +1개월 계산을 그대로 쓴다.
- **플랜 변경**: 방향에 따라 갈린다. **다운그레이드**는 PayPal revise로 빌링 플랜만 예약 교체 — 남은 기간은 기존 플랜(planTier) 유지, `subscriptionPlanId`가 다음 청구 플랜을 들고 있다가 다음 결제가 확정될 때 등급이 전환된다(두 필드가 다르면 "예약 중"이며 조회 경로는 등급을 앞당기지 않는다). **업그레이드**는 즉시 전환·즉시 청구·**갱신일 고정** — 기본 상위 플랜으로 새 구독을 만들어 변경일이 새 결제 기준일(+1개월)이 되고, 옛 플랜의 미사용 백테스트 횟수는 새 사용량 주기에 병합된다(`activatePaypalSubscription`의 음수 카운터 이월, 표시는 `getPlanUsage`가 한도에 가산). 이전 구독은 `paypalPriorSubscriptionId`에 보관했다가 새 구독 활성화 웹훅에서 해지한다(먼저 해지하면 승인 이탈 시 구독 소실, 해지 실패는 500으로 드러내 웹훅 재전송이 재시도). 어느 쪽이든 새 구독을 겹쳐 만드는 일반 생성 경로는 409로 차단된다.
- **결제 스키마**: `User.paymentProvider`(toss|paypal)·`paypalSubscriptionId`·`paypalPayerId`, `PaymentOrder.provider`·`currency`(금액은 통화 최소 단위 — KRW=원, USD=센트), `PaymentWebhookEvent`(PSP 웹훅 재전송 멱등 키). 마이그레이션 `20260830000000_add_paypal_subscription`은 additive이며 **prod 수동 적용 대상**이다.
- **요금제 분기**: `/us/pricing`은 `app/pricing/page.tsx` 최상단에서 지역 분기로 `components/pricing/us/UsPricingPage.tsx`(영어·USD 전용, PayPal 배선 전까지 유료 CTA는 준비 중 표시)를 렌더한다. 카드 자체는 `components/pricing/us/UsPricingPlans.tsx`가 한국 카드(`PricingPlans`)와 **동일한 레이아웃·8행 기능 목록**으로 그리며, 결제 배선만 다르다(토스 체크아웃 미사용 → CTA 비활성). 표시 금액은 `lib/pricing/us.ts`의 `monthlyPrice`·`initialInvestmentAmount`(둘 다 확정 필요한 초기값)에서 온다. 한국(토스) 경로는 변경 없이 유지된다.
- **SEO** (2026-09-13 정비): 문구·URL·구조화 데이터의 정본은 `lib/seo/site.ts` 하나다(제목·설명·키워드는 '퀀트'·'백테스트'를 앞세우고 추천·전망·보장 표현을 쓰지 않는다 — 회귀 `lib/seo/site.test.ts`). `app/layout.tsx`가 지역별 제목 템플릿(`%s | 널스탁`)·설명·키워드·robots·Open Graph(siteName·locale)·Twitter 카드·검색엔진 소유 확인 메타(`GOOGLE_SITE_VERIFICATION`·`NAVER_SITE_VERIFICATION`, 비우면 미출력)를 낸다. 홈(`app/page.tsx`)은 absolute 제목+hreflang(ko-KR·en-US·x-default)+JSON-LD(`components/seo/HomeStructuredData.tsx`: Organization·WebSite·WebApplication)를 싣고, 약관·개인정보 쿼리 뷰는 제목·canonical만 바꾼다. 랜딩 헤드라인은 페이지 유일 `h1`이다(랜딩 소개 섹션은 사용자 결정으로 넣지 않는다 — 본문 노출은 별도 콘텐츠 페이지로). 파비콘·OG 이미지는 파일 규약(`app/icon.png`·`apple-icon.png`·`opengraph-image.png`, 로고에서 잘라냄). 2026-09-14 로고 마크를 따뜻한 다크 팔레트에 맞춰 테라코타(`#E0805C`)/배경 `#141413`으로 재채색했다 — 자산은 `public/nullStock.png`(정본)·위 3개 PNG 넷뿐이고, 화면 표시는 모두 `components/layout/NullstockLogoMark.tsx`(배경 제거 필터, 인스턴스마다 다른 `filterId`)를 거친다(모바일 내비도 2026-09-14부터 같은 컴포넌트 — 그 전에는 필터 없는 `<image>`라 마크 뒤 상자가 비쳤다). `app/sitemap.ts`는 공개 진입점(`/`·`/us`·`/us/pricing`)과 백테스트 가이드(`/guide`·`/guide/<slug>` 9편)·연구노트(`/notes`·`/notes/<slug>`, 글이 있을 때만)만 담고 홈 쌍에 hreflang을 붙인다 — 한국 `/pricing`은 비로그인 요청을 `/`로 리다이렉트하므로 넣지 않는다. `app/robots.ts`는 로그인 뒤 앱 화면(`PRIVATE_PATHS`, 양 지역 프리픽스)을 차단한다. Next는 `openGraph`를 얕게 덮어쓰므로 페이지가 OG를 주면 `buildOpenGraph()`로 siteName·locale까지 다시 채운다. **백테스트 가이드**(2026-10-13): 검색어 '백테스트'에 답하는 공개 한국어 설명 글 — 콘텐츠 정본 `lib/guide/articles.ts`(순수 데이터, 회귀가 추천·전망·보장 표현 차단), 라우트 `app/guide/page.tsx`·`app/guide/[slug]/page.tsx`(정적 생성, 목록 밖 slug 404), 컴포넌트 `components/guide/`, JSON-LD `lib/guide/jsonLd.ts`. 노출은 전략연구소 푸터 링크이며 `/us`에는 두지 않는다(영어판 없음). 글을 더하면 `articles.ts`에만 추가하면 sitemap·목록·JSON-LD가 따라온다. **FAQ·llms.txt·RSS·연구노트**(2026-10-21): 글마다 `faq`(질문·직답)를 화면 섹션과 FAQPage JSON-LD가 같은 문자열로 낸다. `app/llms.txt/route.ts`·`app/feed.xml/route.ts`는 `lib/guide/feeds.ts`가 가이드·연구노트 목록에서 만든다. **에이전트용 마크다운**(2026-11-17): 요청 `Accept`가 `text/markdown`을 `text/html` 이상으로 앞세우면 `middleware.ts`가 홈·`/guide`·`/notes`·`/methodology`(목록·글)를 `app/api/agent-markdown/[[...path]]/route.ts`로 rewrite 하고, `lib/seo/agentMarkdown.ts`가 같은 글 정본에서 마크다운을 만든다(홈=llms.txt 내용, 면책 포함, 없는 글은 404). 협상 판정은 `lib/seo/markdownNegotiation.ts`(헤더 형식 파싱, 회귀 `agentMarkdown.test.ts`). rewrite 대상의 쿼리는 라우트 핸들러에 전달되지 않아 원래 경로를 라우트 경로 뒤에 붙인다. 소개 페이지 예시 흐름(`ExampleFlow`)은 클라이언트 컴포넌트다 — 서버 컴포넌트면 카드 82장이 HTML과 RSC 페이로드에 이중으로 실려 홈 HTML이 37만→21만 바이트로 차이 났다. **연구노트**는 널스탁 엔진으로 직접 계산한 숫자를 기준일·설정·엔진 버전과 함께 싣는 공개 글이다 — 정본은 **DB `ResearchNote` 테이블**(2026-10-21 이관 — 행만 넣으면 배포 없이 `/notes`·sitemap·`feed.xml`·`llms.txt`에 반영; 조회 `lib/notes/notesStore.ts`가 5분 캐시, 행↔글 변환 `noteRow.ts`, 관련 라우트는 모두 `force-dynamic`이라 빌드 시 DB를 읽지 않고 없는 slug는 404, 시드 원본 `SEED_NOTES`·`scripts/seed-research-notes.ts`는 create-only). 글 모양은 `GuideArticle` 재사용(결과 표는 `GuideSection.table`), 라우트 `app/notes/page.tsx`·`app/notes/[slug]/page.tsx`, 상세 화면은 `GuideArticlePage`를 `ArticleCollection`(기본 경로·제목·면책·조회) 매개변수로 가이드와 공유한다. 글이 0편이면 목록은 `noindex`이고 사이트맵에서 빠진다. 숫자의 원천은 `scripts/research_*.py` 실험 결과이며 글에는 그 값만 옮긴다. **비로그인 열람 조건**: 새 공개 페이지는 `components/providers/QueryProvider.tsx`의 공개 경로 목록(`PUBLIC_PATHS`·`PUBLIC_PATH_PREFIXES`)에도 넣어야 한다 — 빠지면 전역 세션 가드가 비로그인 방문자를 홈으로 되돌린다(`/guide`·`/notes`는 접두사로 등록, 회귀 `components/__tests__/AuthSessionGuard.test.tsx`). **방법론·리포트 보강**(2026-11-04): `/methodology`(`lib/methodology/methodology.ts`)는 basePath가 빈 `ArticleCollection`으로 같은 `GuideArticlePage`를 쓴다(엔진 동작이 바뀌면 함께 고친다). 연구노트 묶음은 `summaryNote`(요약 곁 짧은 면책)·`linksMethodology`를 켜고, 속설 노트는 `mythNoteOpenPrompt`·`mythNoteDataset`(slug로 `mythNotes.ts` 조회 — DB 컬럼 없음)으로 "이 전략 그대로 열기" 링크와 Dataset JSON-LD를 붙인다. 뉴스 전략 노트도 `newsNoteOpenPrompt`·`newsNoteDataset`(`newsNotes.data.json` 조회)으로 같은 두 가지를 붙인다. 유명 기법 노트(`classicNotes.ts` — 기법 10개×KOSPI·KOSDAQ 기록 20편, 계열별 모음 5편, 종합 1편을 `classicResults.ts` 하나에서 생성)는 개별 기록에만 Dataset을 붙이고 열기 링크는 달지 않는다. 시드의 덮어쓰기는 `--slug-prefix`로 범위를 좁힌다(DB에서 고친 다른 노트 보호). **뉴스 전략 노트·목록 쪽**(2026-11-07): 뉴스 전략 테스트 결과는 `build_news_notes.py`(스킬 `news-strategy-test`)가 `lib/notes/newsNotes.data.json`·`public/notes/news/` 사진으로 옮기고 `newsNotes.ts`가 글로 조립해 시드(`--slug-prefix=news-`)로 DB에 넣는다 — 사진은 `GuideSection.images`(정적 파일이라 배포가 있어야 보인다), 기사 링크는 `GuideSection.source`, 열기 링크는 `newsNoteOpenPrompt`. 목록 `/notes`는 `NOTES_PAGE_SIZE`(10)편씩 `?page=`, 검색 `?q=`는 GET 폼(`searchNotes` — 제목·소개·요약의 글자 그대로 포함 여부, 의미 해석 없음)이고 검색 결과는 noindex, 구조화 데이터는 지금 쪽의 글만 싣는다. 노트가 근거로 삼은 엔진 원본 결과(요청·응답·시작일별 요약)는 **DB `ResearchNoteResult`**(slug 기본키)에 보관한다 — 업로드 `scripts/upload-research-note-results.ts`(dry-run 기본), 화면은 읽지 않는다. **소개 문장·질문형 제목·블로그 복사**(2026-11-06): 서비스 소개 한 문장의 정본은 `SITE_SUMMARY_KO`(`lib/seo/site.ts`) 하나이고 랜딩 FAQ·가이드 본문·`/intro` 메타가 같이 쓴다. 가이드·방법론 소제목은 질문형('?' 종결, 회귀 `articles.test.ts`·`methodology.test.ts`). 연구노트 상세의 '블로그용 요약 복사' 버튼(`components/notes/BlogCopyButton.tsx`, 내용 `lib/notes/blogExport.ts`)은 `NODE_ENV=development`에서만 렌더하며 운영 화면에는 나오지 않는다(회귀 `app/notes/[slug]/page.test.tsx`). 복사본은 `lib/notes/blogHooks.ts`(slug별 블로그 제목·결론 한 문장, 2026-11-15)가 있으면 그 제목·문장으로 시작하고, 모든 노트가 FAQ 뒤에 댓글을 청하는 한 줄(`BLOG_COMMENT_LINE`)을 싣는다. 뉴스 노트의 기사↔결과 인과 질문(`NEWS_CAUSE_QUESTION`)은 복사본 FAQ에서 뺀다(페이지 FAQ에는 남음, 2026-11-16). 끝 태그(`blogTags`)에는 뉴스 전략 이름·속설 규칙 이름의 단어(최대 5개, 글자·숫자만)를 핵심 단어로 더한다(2026-11-16). **홍보 링크 utm**(2026-11-06): 밖으로 나가는 링크는 모두 `utm_source`·`utm_medium`·`utm_campaign`을 단다 — X 게시 `scripts/post_to_x.py`(x/social/`--campaign`), 연구노트 열기 `strategyOpenHref`(notes/referral/slug), 블로그 요약 `blogExport.ts`(naver_blog/referral/slug), 뉴스·트윗 테스트 `make_note.py`(news·tweet/referral/폴더 이름), 홍보 영상(x/social/cf-이름). **AdSense 광고**(2026-11-06): 스크립트는 `app/layout.tsx`가 KR 페이지에만 싣고(자동 광고는 끔 — 켜면 앱 화면에도 뜬다), 광고 칸은 `components/ads/AdSlot.tsx`(개발 모드는 `data-adtest`) 하나이고, 게시자 ID·slot 번호는 `lib/ads/adsense.ts`에 둔다 — `"use client"` 파일에서 상수를 export하면 서버 컴포넌트가 값 대신 클라이언트 참조를 받아 글 페이지가 500이 난다(회귀: AdSlot 모듈은 컴포넌트만 export). `ArticleCollection.showsAds`를 켠 가이드·연구노트만 `GuideArticlePage`가 둘째 단락 뒤(단락 셋 이상)·'함께 읽을 글' 뒤에 두 칸, xl 이상 화면에서는 본문 양옆 여백에 160×600 세로 광고 두 칸(반응형 단위를 크기 고정, 스크롤을 따라오는 sticky)을 둔다. 양옆 칸은 `components/ads/AdSideRails.tsx` 공통 부품이고, 목록 페이지(`/guide`·`/notes`)도 같은 양옆 칸과 목록 아래 한 칸을 싣는다(글 링크 사이에는 끼우지 않고, 글이 0편인 연구노트 목록에는 싣지 않는다) — 방법론 페이지는 끔, '이 전략 그대로 열기' 버튼과는 떼어 둔다(회귀 `GuidePages.test.tsx`). 칸은 글 slug를 key로 다시 마운트해 클라이언트 이동 때 새 광고를 받고, 채울 광고가 없으면(`data-ad-status="unfilled"`) `globals.css` 규칙이 '광고' 표지까지 숨긴다. 개인정보처리방침 제6조·제7조에 광고 쿠키와 거부 방법을 적었다.
- **연구노트 조회 캐시** (2026-12-13, `lib/notes/notesStore.ts`): 운영은 5분 `unstable_cache`다. 캐시 항목이 2MB를 넘으면 Next가 조용히 저장하지 않으므로 목록(`listNotes`)은 본문 없는 요약만, 글 열기(`findNote`)는 그 글 한 편, `llms-full.txt`(`listFullNotes`)는 100편씩 나눠 담는다. 개발 서버는 전문을 메모리에 5분 보관한다(만료되면 새로 읽음).

### 3.1 페이지 구조

| 경로 | 용도 | 핵심 컴포넌트 |
|------|------|-------------|
| `/` | 대시보드 홈 | `PortfolioSummaryBar`, `AccountProfitChart`, `VirtualTradingStatus`, `MarketSnapshot` |
| `/analytics/new` | **전략 Lab** — LLM 채팅으로 전략 설계 + 백테스트 + 독립형 배치 테스트 | `StrategyExampleTabs`, `RunAllTestsModal`, `BacktestDashboard` |
| `/analytics/[id]` | 저장된 전략 상세 조회 | `BacktestDashboard` |
| `/backtest/[id]` | 백테스트 결과 상세 | `BacktestDashboard` |
| `/kospi` | KOSPI 시장 현황 | `MarketSnapshot` |
| `/login`, `/register` | 사용자 인증 | `AuthCard` |
| `/guest` | 게스트(테스터) 입장 — 발급 입장 링크(`/guest#<아이디>.<비밀값>`, 자동 입장) 또는 아이디·비밀번호(`/api/guest/login`). 이용 기한(`User.accessExpiresAt`)이 지나면 로그인·기존 세션 모두 거부(`lib/accountAccess.ts`) | `GuestLoginForm` |
| `/stock/[symbol]` | 종목 상세 (차트, 호가, 뉴스) | `StockDetail`, `CandlestickChart`, `OrderBook` |
| `/stock-order` | 종목 거래 (5탭) | 차트·호가 / 종목정보 / 뉴스·공시(`NewsImpactPanel`) / 거래현황 / 커뮤니티 |
| `/virtual-account` | 가상 계좌 목록 | `VirtualAccountCard` |
| `/virtual-account/[id]` | 가상 계좌 상세 (포트폴리오) | `VirtualAccountMainView` |
| `/shared/virtual-account/[id]` | 공개(`isPublic`) 가상계좌 읽기 전용 열람(비로그인, 같은 상세 화면 · noindex) | 상세 페이지 재사용(경로로 읽기 전용 판정) |
| `/my-strategies` | 내 전략 — 저장 전략 목록·삭제·공개 전환(상단 메뉴 '백테스트 기록' 오른쪽). 전략연구소 탭에서 이동 | `GET /api/dashboard/strategy-list`, `PATCH/DELETE /api/strategy/[id]` |
| `/strategy-share` | 전략공유 — 공개(`Strategy.isPublic`) 전략 카드 + 그 전략을 쓰는 공개 계좌 수익률(수익률 순). 대시보드 메뉴 자리 | `GET /api/shared/strategies` → `lib/server/sharedStrategies.ts`(계좌 값은 `mapAccount` 공용) |
| `/watchlist` | 관심 종목 관리 | `Watchlist` |
| `/console` | **관리자 콘솔** (운영자 전용, 단일 화면 탭 — Overview/Architecture/Users/Backtests/Accounts/Strategies/Plans/Knowledge/Agents/Q&A/Audit) | `AdminConsole` + `components/admin/*Tab` |
[2026-10-07 사용 이력] 월 사용량 갱신은 기존 플랜·주기·카운터를 WHERE 조건으로 포함하는 compare-and-swap이며, 충돌 시 최대 10회 재조회 후 실패를 반환한다. 누적 카운터와 마지막 요청 시각을 같은 write에서 갱신한다. 관리자 조정은 충돌 시 409이며 변경을 덮어쓰지 않는다. `backtestRunTotal`/`lastBacktestAt`은 한도 승인을 받은 요청 기준(백엔드 실패 포함, 2026-09-30부터)으로 성공 완료 건수가 아니다. console의 최근 저장 결과는 `UserBacktestHistory.savedAt` 기준이며 실행 건별 원장이 아니다. 기존 응답 필드명 `recentRuns`는 API 호환을 위해 유지한다.


`/stock-order`의 종목정보 탭은 실시간 시세와 분리된 비실시간 종목 프로필 레이어를 사용한다. 종목명, 상장일, 섹터, 회사 기본 정보, 재무 요약, PER/PBR 같은 저빈도 갱신 값은 DB에 저장하고, 현재가/등락률/거래량 등 실시간 값은 기존 실시간 시세 경로에서 조회한다.

요금제 & 플랜 제한 시스템(`lib/plans.ts`, `lib/server/planLimits.ts`)이 가상계좌의 자금과 사용량 한도를 결정한다. 과거의 공유 "자산 지갑" 풀(`UserAsset.availableCash`에서 차감·반환) 모델은 폐기되었다. 각 가상계좌는 사용자의 현재 플랜(`User.planTier`, FREE/PRO/PREMIUM)에 정의된 **계좌당 초기 투자금**으로 독립 생성되며(`createFundedAccount`는 풀 차감 없이 계좌만 생성), 클라이언트가 보낸 금액은 무시하고 서버가 플랜 기준으로 결정한다. 플랜별 한도는 가상계좌 수(`assertCanCreateAccount`)·저장 전략 수(`assertCanSaveStrategy`)·월 백테스트 횟수(`consumeBacktestQuota`)로 enforce한다. 유료 플랜(PRO/PREMIUM) 구독이 결제 승인으로 시작되면 그 시점을 `User.planStartDate`로 기록하고(FREE 전환 시 null로 초기화), 월 백테스트 횟수는 `currentPlanCycle()`이 계산하는 **구독 시작일 기준 롤링 1개월 결제 주기**(`User.backtestUsageMonth`/`backtestCountThisMonth`로 주기 키 저장)로 리셋된다 — 구독 이력이 없는 사용자(FREE)는 가입일(`createdAt`) 기준 롤링 1개월 주기를 쓰고, 앵커가 모두 없는 비정상 데이터만 KST 캘린더 월로 폴백한다. 저장된 카운터는 반드시 `backtestUsageInCurrentPeriod()`로 읽는다(한도 소비·사용자 화면·관리자 콘솔 공통 — 콘솔이 달력 월 키로 따로 비교해 전원 사용량을 0으로 보이던 사고, 2026-09-29). 가상계좌 수·저장 전략 수 한도는 주기 리셋 없이 상시 캡으로 유지된다(활성 계좌/저장된 전략 개수). 플랜 변경은 `planTier`만 변경하며 이미 생성된 계좌의 초기 투자금·잔고는 소급 변경하지 않는다. 플랜별 한도 기본값은 `lib/plans.ts`에 하드코딩되어 있고, 관리자 콘솔의 `PlanConfig` 오버라이드가 있으면 `getEffectivePlan()`이 병합해 적용한다(null 필드=기본값, `maxStrategies=-1`=무제한).

**토스페이먼츠 자동결제(빌링) 연동** (유료 플랜 구독 결제, FR-PLAN-011/011a): v2 SDK(`@tosspayments/tosspayments-sdk`)의 빌링 방식을 사용한다 — 카드를 한 번 등록해 빌링키를 발급받고, 이후 매월 서버가 자동 청구한다. 시작 흐름은 ① `/pricing`에서 유료 플랜 "구독 시작하기" → `/pricing/checkout?plan=` 이동 ② `PaymentCheckout`(클라이언트)이 `POST /api/payment/order`로 주문 생성 — 금액은 서버의 `lib/plans.ts`에서만 계산해 `PaymentOrder`(PENDING)에 기록, `customerKey`는 사용자당 1회 생성한 UUID(`User.tossCustomerKey`) — 하고 자동갱신 결제 조건(월 금액·자동 청구·해지 방법)을 화면에 고지 ③ `tossPayments.payment({customerKey}).requestBillingAuth({method:"CARD"})`로 카드 등록창 호출(successUrl=`/pricing/success?orderId=`, failUrl=`/pricing/fail`) ④ 성공 페이지가 `POST /api/payment/confirm` 호출 — successUrl로 돌아온 `customerKey`를 서버 저장 값과 대조한 뒤 `authKey`로 빌링키 발급(`/v1/billing/authorizations/issue`) → 첫 달 이용료를 서버 저장 주문 금액으로 즉시 청구(`/v1/billing/{billingKey}`, `lib/server/tossPayments.ts`, Basic 인증=`base64(시크릿키:)`, 멱등키=orderId)하고, 성공 시에만 트랜잭션으로 `PaymentOrder`를 DONE 처리하고 `planTier`/`planStartDate`/`tossBillingKey`/`subscriptionPlanId`/`nextBillingAt`(+1개월)을 갱신한다. 같은 주문의 재승인 요청(성공 페이지 새로고침)은 기존 결과를 반환한다(멱등).
**자동 갱신**: 인-프로세스 스케줄러(`lib/scheduler.ts`)가 매시 정각(주말 포함) `lib/server/billingRenewal.ts::processDueBillingRenewals()`를 실행한다 — `nextBillingAt`이 지난 구독을 빌링키로 청구(갱신 결제도 `PaymentOrder` 기록)하고 성공 시 `nextBillingAt`을 **예정 시각 기준** 구독의 청구 주기만큼(월간 +1개월, 연간 +12개월) 굴린다(재시도 지연으로 주기가 밀리지 않게). 실패 시 1일 후 재시도, 연속 3회(`BILLING_MAX_FAIL_COUNT`) 실패 시 FREE 전환 + 빌링 상태 해제. 사용자별 실패는 격리된다. **실패 안내(2026-11-26)**: 실패 중인 토스 구독자(해지 예약 아님)에게 상단 메뉴 아래 배너(`components/layout/BillingFailureBanner.tsx` ← `GET /api/user/billing-status`, 1회 조회)로 실패 횟수·다음 시도 시각·고객센터를 알린다. SMTP가 설정된 경우에만 실패·FREE 전환 메일(`lib/server/mailer.ts`)도 보낸다 — 메일 발송 실패는 갱신을 막지 않는다. **해지**: `POST /api/payment/billing/cancel`은 즉시 다운그레이드가 아니라 `subscriptionCanceledAt`만 기록(해지 예약, 멱등)하고, 다음 결제일에 갱신 잡이 청구 없이 FREE로 전환한다 — 요금제 페이지가 다음 결제일/해지 버튼(자동갱신 중) 또는 만료일(해지 예약)을 표시한다. `POST /api/user/plan`은 FREE 다운그레이드만 허용해 결제 없는 유료 전환을 차단하며, FREE 전환 시 빌링키·구독 상태를 함께 해제한다. 빌링키(`User.tossBillingKey`)와 시크릿 키는 서버 전용이다. 환경변수: `NEXT_PUBLIC_TOSS_CLIENT_KEY`(클라이언트), `TOSS_SECRET_KEY`(서버 전용) — 현재 문서 공용 테스트 키이며 프로덕션 배포 시 **자동결제(빌링) 계약이 완료된 상점의 라이브 키**로 교체(미계약 키는 `NOT_SUPPORTED_METHOD` 에러)하고 `prisma migrate deploy`(PaymentOrder + User 빌링 컬럼)를 실행해야 한다.

**정책 스위치(2026-09-13, 현재 OFF)**: 연간 결제와 일할 정산 환불은 코드를 남긴 채 `lib/plans.ts`의 `ANNUAL_BILLING_ENABLED`·`PRORATED_REFUND_ENABLED`로 꺼 두었다(사용자 결정). 꺼진 동안 요금제 화면은 월간만 보이고 연간 주문 생성은 400, 관리자 콘솔은 전액 환불(12조 2항)만 집행한다. 약관은 연간 도입 전 문구다. 아래 두 문단은 스위치를 켰을 때의 동작이며, **켜기 전에 약관을 먼저 되살린다**. 기존 연간 구독은 계약대로 유지된다(갱신 잡은 `User.billingCycle`을 그대로 읽는다).

**결제 주기(월간·연간, 2026-09-13, FR-PLAN-011b)**: 유료 플랜은 월간과 연간(1년 선불, 월가×12에서 20% 이상 할인 — Pro 240,000원·Premium 470,000원) 중 하나로 결제한다. 주기는 **주문 생성 시점에 서버가 확정**해 `PaymentOrder.billingCycle`에 박고, 승인 단계는 그 값만 읽어 금액·다음 결제일(+1개월 / +12개월)·`User.billingCycle`을 정한다 — 클라이언트가 승인 시점에 주기를 바꿔치기할 수 없다. 잘못된 주기 값은 월간으로 보정하지 않고 400으로 거부한다. **연간 구독 기간에는 플랜·주기 변경을 잠근다**: 우리 KR 레인은 플랜 변경이 곧 즉시 재결제라, 연간 구독자가 다른 플랜을 누르면 이미 낸 잔여 기간(최대 11개월)이 소멸한다. 요금제 화면이 유료 플랜 CTA를 비활성화하고 사유를 안내하며, `POST /api/payment/order`가 같은 조건을 서버에서 재검증해 409로 거부한다(화면만 막으면 우회 가능). 해지는 주기와 무관하게 열려 있고 기존과 같은 해지 예약이다. 백테스트 사용량 리셋 주기는 결제 주기와 무관하게 1개월 롤링을 유지한다 — 연간 구독자도 매달 한도가 리셋된다. 할인율 표기는 정수 금액으로 계산한다(`yearlyDiscountPercent`): 비율을 실수로 먼저 구하면 부동소수 오차로 20%가 19%로 찍힌다.

**중도 해지 정산(부분 환불, 2026-09-13)**: 약관 제12조 제9항의 정산을 실제 집행 경로로 배선했다. **적용 범위는 한국(토스) 레인만**이다 — PayPal 구독은 `loadRefundPreview`가 거부한다(연간 상품 없음·환불 API 미배선). 산식은 월간·연간이 같은 **일할** 하나다: 환불액 = 결제 금액 × (잔여 일수 / 결제 기간 전체 일수), 원 단위 미만 버림. 이용 일수는 개시일을 1일로 세고, 기간 일수는 달마다 다르므로 실제 경과로 센다. 약관 9항의 문구가 `lib/server/refundSettlement.ts::computeProratedRefund`와 1:1로 대응하므로 **한쪽만 고치면 안 된다**. 집행 순서가 계약이다 — 토스 부분 취소(`cancelPayment`, `/v1/payments/{paymentKey}/cancel`, `cancelAmount`=정산액, Idempotency-Key=`refund:{orderId}`)가 성공한 뒤에만 우리 기록을 바꾸고, 실패하면 주문도 등급도 그대로다. 환불이 처리되면 `freeDowngradeData`(갱신 잡과 공유)로 즉시 FREE 전환하고 `PaymentOrder.refundedAmount`·`refundedAt`에 기록한다(정산 대상은 최신 토스 DONE 중 `refundedAt=null` 한 건). 집행 주체는 관리자다(약관의 "고객센터를 통해 신청"과 정합) — `GET /api/admin/users/refund`가 미리보기(돈 안 나감), `POST`가 집행이며 **화면에서 확인한 금액을 되돌려 보내야 집행된다**(날짜가 넘어가 금액이 달라지면 409). 감사 로그는 `USER_REFUND_SETTLEMENT`. **미사용 전액 환불(제12조 2항)**도 같은 라우트의 `mode: 'full'`로 집행한다(`settleFullRefund`, `cancelAmount` 없는 전액 취소, 감사 액션 `USER_REFUND_FULL`, 결제 금액을 되돌려 보내야 집행). 2항 해당 여부는 코드가 단정하지 않는다 — 미리보기가 결제 이후 사용 흔적(`PaidUsageEvidence`: 이번 주기 백테스트 수·결제 후 만든 전략/계좌/검증 수)을 보여주고 관리자가 판단한다. 마이그레이션 `20260913010000_add_refund_settlement`는 additive이며 **prod 수동 적용 대상**이다. 미배선: 사용자 셀프 환불 신청 UI·영어 약관·PayPal 레인.

**KR↔US 교차 이중 결제 차단(2026-09-13)**: 계정은 KR/US 공용이라 글로벌(/us)에서 PayPal로 구독한 사용자가 `/pricing`에 들어와 토스로 겹쳐 결제할 수 있다. 가드는 양방향이다 — PayPal 생성 라우트가 토스 구독을 409로 막는 것(기존)과 대칭으로, `POST /api/payment/order`와 `POST /api/payment/confirm`(청구 직전 재검증 — 주문을 만들어 둔 사이 PayPal 구독이 활성화되는 틈)이 PayPal 활성 구독(`subscriptionPlanId` + `paymentProvider="paypal"`, 해지 예약 포함)을 409로 거부한다. 요금제 화면(`PricingPlans`)도 `subscription.provider`를 받아 PayPal 구독자의 유료 CTA를 잠그고 글로벌 요금제로 안내하며, 해지(FREE 카드)는 서버가 PSP를 분기하므로(`lib/server/subscriptionCancel.ts`) 열어 둔다. 토스 승인은 성공 시 `paymentProvider`를 `"toss"`로 기록한다 — 과거 PayPal 이력이 남은 사용자가 토스로 재구독하면 갱신 잡(`paymentProvider='toss'` 조회)에서 빠지기 때문이다.

**관리자 콘솔** (`/console` — `app/console/page.tsx` + `components/admin/`): 운영자 전용 단일 화면. 서버 컴포넌트가 `lib/server/adminAuth.ts::requireAdmin()`(JWT 쿠키 + `User.role='ADMIN'` + `status='ACTIVE'`)으로 검증해 실패 시 `notFound()`(404)로 존재를 숨긴다. 기능별 API `/api/admin/{overview,users,backtests,accounts,strategies,plans,qa-logs,audit}` 8종도 각각 requireAdmin 게이트를 거치며, 모든 변경 작업은 `writeAuditLog()`가 `AdminAuditLog`(before/after JSON + IP)에 기록한다 — 감사 로그 삭제 API는 없다. ADMIN 부여는 DB 직접 변경으로만 가능하다. 사용자 정지/삭제는 `User.status`(SUSPENDED/DELETED) soft 처리로, 로그인(403)과 기존 세션(`getCurrentUser`가 null)을 모두 차단한다. 가상계좌 '일시 중지'는 `status='PAUSED'`로, 기존 `assetService`의 `status !== "ACTIVE"` 주문 가드가 거래를 자동 차단한다.
가상계좌 해지 요청(`DELETE /api/virtual-account/[id]`)은 보유 포지션을 현재가 기준으로 강제 매도하고 계좌를 `CLOSED`로 전환하되, 남은 현금·평가금액을 다른 계좌나 사용자 자산으로 **이전하지 않는다**. 정산값은 `ACCOUNT_LIQUIDATION_RETURN` 원장에만 기록되어 닫힌 계좌의 최종 평가금액/수익률 조회(`getAccountSettlementValues`)에 쓰인다.

가상계좌 총 자산은 모든 화면(가상계좌 목록·상세, 대시보드, 전략 목록, 전략공유, 관리자)이 같은 규칙으로 센다: `현금 + Σ 보유 수량 × 현재가`, 현재가는 실시간 시세 → 저장된 현재가 → 평균 매수가 순서(`lib/server/accountValuation.ts`), 닫힌 계좌는 정산금. 손익·수익률의 분모는 총 납입액(초기 자본 + 적립 납입). 여러 계좌를 더하는 합계(대시보드 요약)는 요청 지역의 통화 계좌만 더한다(KRW·USD를 환율 없이 섞지 않는다, 2026-10-30).

**일별 수익률(2026-10-30)**: 총 자산은 화면을 열 때 계산할 뿐이라, 체결·입금 내역과 일별 종가로 계좌 개설일부터 장 마감 기준 총 자산을 복원해 `VirtualAccountSnapshot`에 한 날짜 한 줄로 저장한다(`lib/virtual-account/dailyReplay.ts` 순수 복원 + `lib/server/accountDailySnapshots.ts` 저장, 종가는 백엔드 `/stock/{symbol}/ohlcv`). 현금 규칙은 실제 체결 경로와 같다 — 시장가 매수=체결가 `calcBuyCost`, 지정가 매수=주문 시점 지정가 예약(체결 차액 무시, 취소=같은 날 환불로 간주), 매도=체결가 `calcSellProceeds`, 정기 납입=그날 입금. 복원한 마지막 현금·보유 수량이 실제 계좌와 다르면 그 계좌는 저장하지 않는다(지어내지 않음). 인-프로세스 스케줄러가 서버 시작 때와 매일 06:30 KST에 빠진 날짜만 채운다(이미 저장된 날짜 불변). `GET /api/virtual-account/[id]/snapshots?range=1m|3m|all`이 저장값에 오늘의 현재 값을 붙여 `lib/virtual-account/returnSeries.ts`로 수익률 점(= (총 자산 − 총 납입액) ÷ 총 납입액)을 만들고, 상세 페이지 KPI 카드 아래(탭과 무관)의 `AccountReturnChart`가 그린다. 시간별 기록은 하지 않는다(사용자 결정).
가상계좌 목록 카드의 해지 버튼은 즉시 삭제하지 않고 해지 확인 모달("남은 현금과 보유 종목은 다른 계좌로 이전되지 않습니다")을 먼저 표시하며, 사용자가 확인해야만 위 해지 로직이 실행된다.

**대화 기록 (Q&A 로그, FR-ADM-007)**: 전략연구소에서 오간 질문과 답변을 한 턴에 한 행씩 `ChatQaLog`에 남기고, 콘솔 `Q&A Logs` 탭(`components/admin/QaLogsTab.tsx`)에서 열람한다. 수집 지점은 **화면 메시지 목록 한 곳**이다(`app/analytics/new/page.tsx`의 효과 하나 + 순수 모듈 `app/analytics/new/qaLog.ts`) — 대화 화면은 한 질문에 여러 백엔드 엔드포인트(`/query/classify` → `/query/general`·`/strategy/coach/stream`·`/strategy/parse/stream`·`/strategy/builder/step`)를 타므로 호출부마다 기록을 붙이면 새는 경로가 생긴다. 메시지 갱신이 `QA_LOG_SETTLE_MS`(1.5초) 동안 멎으면 그 턴이 끝난 것으로 보고(코치 스트리밍이 답변을 여러 번 갱신한다) `POST /api/chat-log`으로 비동기 전송한다. [2026-10-07] 완료된 턴은 계정별 sessionStorage 대기함에 먼저 보관하고 204 수신 후 제거한다. 실패하면 5초마다 또는 online 이벤트에 재시도하며, 같은 탭에서 전략연구소를 다시 열 때도 이어진다. delivery ID와 서버 사용자 ID의 해시를 기존 ChatQaLog PK로 사용해 재전송을 중복 저장하지 않는다. 전송 시점 세션이 원래 ownerId와 다르면 409로 거부하며 다른 사용자로 재귀속하지 않는다. 각 요청은 15초 제한을 두고, 60KB 이상 본문은 keepalive를 사용하지 않는다. 대화 편집으로 같은 턴 번호의 내용이 바뀌면 별도 revision으로 남긴다. 탭 종료·저장소 삭제·큐 적재 전 강제 종료는 복구 보장 대상이 아니다. 세션 id는 대화 복원 스냅샷(`STRATEGY_CHAT_STATE_KEY`)에 함께 실려 다른 페이지를 다녀와도 같은 대화로 이어지고, 대화 초기화 시 새로 발급된다. 기록되는 답변은 우리가 이미 화면에 그린 메시지 객체를 텍스트로 옮긴 것이며(전략 요약 카드는 `[전략 요약 카드]` 표시), 사용자 원문의 의미를 다시 판정하지 않는다(대원칙 1). 실측 용량은 한 건 약 2KB(질문 평균 85자·답변 평균 500자, 한글 3바이트 기준 + 메타·인덱스). 관측 계층(`backend/observability/`)의 span 트리 JSONL은 3일 보관 정책을 가진 개발자 디버깅용 별개 채널이며 이 기록을 대체하지 않는다. **[2026-09-30] 전략 카드 스냅샷**: 텍스트에는 카드가 자리표시자로만 남아 사용자가 입력한 전략을 어떻게 해석했는지 볼 수 없었다 — 턴마다 마지막으로 보여 준 카드를 `ChatQaLog.strategySnapshot`(JSON `{summaryItems: 화면 카드 항목 그대로(확정 카드 우선, 없으면 되묻기 중 카드), parsed: 해석 원본}`, 20만 자 초과 시 원본 생략 `parsedOmitted`)에 함께 싣는다(`qaLog.ts::strategySnapshotOf`, 형식 `lib/server/qaLogStrategy.ts`). 칸 도입 전 턴은 콘솔 조회 시 같은 세션의 `StrategyChatLog` 스냅샷에서 같은 번호의 턴 카드를 복원해 보여 준다(읽기만, 계정당 최근 30개 대화 한도 — `strategySource: chat_snapshot`). 콘솔 Users 탭에서 사용자를 고르면 `UserConversationPanel`이 그 사용자의 전략 카드 턴(토글로 전체 대화)을 입력 원문·응답·카드와 함께 보여 준다.

**실패 분류 (Failure Triage, FR-ADM-008)**: 콘솔 `Failure Triage` 탭(`components/admin/TraceTriageTab.tsx`) → `GET /api/admin/trace-triage`(requireAdmin, 404 은닉) → 백엔드 `GET /admin/trace-triage`(`api/observability_routes.py`) → `observability/triage.py::load`. 분류 로직은 CLI(`backend/scripts/triage_traces.py`, 세션 시작 요약·리포트)와 공용이며, 판정은 구조 신호만 본다(docs/observability.md §4.3). 운영 Trace는 `logs/agent_traces/`만 호스트 볼륨에 남는다.
[2026-10-07 과거 기록 복구] `lib/server/consoleHistoryRecovery.ts`는 보존된 StrategyChatLog에서 완료된 응답만 읽고 사용자·세션·턴·질문·답변·종류·칩 여부가 일치하는 로그의 빈 카드만 보완한다. 다른 응답은 기존 로그를 덮어쓰지 않고 결정적 `qa-recovered-v1-` ID로 추가한다. 카드에는 recovery 출처·해시를 보관한다. 복구 행의 createdAt은 턴별 실제 시각이 아닌 스냅샷 저장 시각이며, 관리자 API의 `recoveredFromSnapshot`과 UI 안내로 구분한다. 운영 DB에 응답 4건·카드 109건 복구, 재검증 변경 0건. 정확한 횟수 근거가 없는 백테스트 카운터는 보정하지 않았다.


**대화 로그 (사용자용, 2026-09-03 → 계정별 DB 저장 2026-09-14)**: 위 Q&A 로그와 별개로, 전략연구소 화면 왼쪽(오른쪽은 진행률 패널)에 **지나간 대화 목록**을 보여주고 다시 열 수 있게 하는 채널이다. 저장소는 **계정별 DB**(`StrategyChatLog`, 사용자당 최대 30건)이며, 브라우저 localStorage(`simons.strategyChatLog`)에 두던 09-03 구현은 같은 브라우저의 다른 계정에게 보이는 사고(09-14 게스트 계정)로 폐기했다 — 옛 키는 `strategyChatStorage.ts`가 지우기만 한다. 공통 규칙은 `lib/strategy/chatLogEntry.ts`(상한·제목·스냅샷 직렬화·모양 검증), 서버 정본은 `lib/server/strategyChatLog.ts`, API는 `GET /api/strategy-chat-log`(목록, 스냅샷 제외)·`GET|PUT|DELETE /api/strategy-chat-log/[sessionId]`(스냅샷 읽기·저장·삭제)이고 모든 쿼리는 세션 사용자로 묶는다(NFR-SEC-006). **LRU**: 목록 조회가 곧 정리다 — 사용자의 항목을 `updatedAt` 내림차순으로 읽어 30건을 넘는 꼬리를 지운다(어떤 경로로 들어와도 30건을 넘긴 채 남지 않는다). `updatedAt`은 **대화가 진전됐을 때(메시지 수 변화)만** 올린다(`@updatedAt` 아님) — 열어 보기만 한 대화나 결과만 갱신된 재저장은 순서를 바꾸지 않는다(09-03 결정 유지). 제목은 서버가 스냅샷의 첫 사용자 발화 첫 줄을 표시 길이만 잘라 만든다(원문 의미 판정 없음, 대원칙 1). 스냅샷 상한 2,000,000자 — 클라이언트가 넘치면 백테스트 결과(`result`)를 떨어뜨리고 done을 ready로 강등해 보내며 그래도 넘치면 저장하지 않는다. 화면(`app/analytics/new/page.tsx` + `chatLog.ts` 클라이언트): 진행 중 대화의 세션 스냅샷(`STRATEGY_CHAT_STATE_KEY`, sessionStorage)은 즉시 저장하고, 같은 스냅샷의 DB 저장은 **갱신이 1.5초 멎은 뒤 한 번**(`CHAT_LOG_SAVE_SETTLE_MS`, 코치 스트리밍이 답변을 여러 번 갱신) 보내며, 화면을 떠날 때 남은 저장분은 `keepalive`로 보낸다. 응답 순서가 뒤바뀔 수 있어(저장 중 삭제) 마지막에 보낸 요청의 목록만 반영한다(`chatLogRequestSeqRef`). 항목을 열면 현재 대화의 남은 저장분을 먼저 보내고 그 대화의 스냅샷을 서버에서 받아 `applyChatSnapshot`(마운트 복원과 같은 함수)으로 되살린다. 보고 있는 대화를 지우면 보내지 않은 저장분도 버린다(두면 삭제 뒤 되살아난다). 목록은 채팅 화면에서, 지금 지역(KR/US)의 대화만 보인다(`/us` 격리). 레일 머리의 접기 아이콘으로 패널을 넣었다 뺄 수 있고, 이 열림 상태는 화면 상태로만 둔다. **계정 격리**: 브라우저에 남는 것은 진행 중 스냅샷뿐이며, 주인 표식(`simons.strategyChatOwner` = 사용자 id)을 `reconcileStrategyChatStorage()`가 읽기 전에 대조해 다른 계정·표식 없음·비로그인이면 지운다. 화면은 `/api/user`로 계정이 확정된 뒤에만 스냅샷 복원·목록 요청·저장을 한다(`chatOwner`, null=미확정). 로그아웃은 `clearStrategyChatStorage()`로 표식까지 지운다. 회귀: `lib/strategy/chatLogEntry.test.ts`, `lib/server/strategyChatLog.test.ts`(LRU·진전 판정), `app/api/strategy-chat-log/[sessionId]/route.test.ts`, `chatLog.test.ts`(클라이언트), `page.chatLog.test.tsx`(다른 계정·비로그인·표식 없음·삭제 후 되살아나지 않음), `strategyChatStorage.test.ts`, `TopNavigationQuickSearch.test.tsx`(로그아웃 정리). **prod 반영 시 마이그레이션 수동 적용 필요**(`prisma/migrations/20260914010000_add_strategy_chat_log`).

### 3.2 전략 Lab 컴포넌트 구조 (`/analytics/new`)

**캔버스 레이아웃(2026-10-28)** — 화면은 4영역이다(툴바·왼쪽 서랍·캔버스·하단 채팅). 대화·되묻기·확정·실행 로직(상태·핸들러)은 그대로
`page.tsx`에 있고, 렌더만 `components/strategy/lab/`의 레이아웃이 맡는다.

```
StrategyLabPage (app/analytics/new/page.tsx — 상태·대화 턴·백테스트 실행)
└── StrategyLabLayout (components/strategy/lab/)
    ├── [A] TopToolbar            — 전략 이름(화면 한정 이름 바꾸기, TODO 저장), 상태, ▶ 백테스트 실행(대기→실행 중/중지→완료·실패),
    │                               실행 불가 이유(getNextMissingBacktestCondition 준비 판정), 확대 비율, 공유 자리
    ├── [B] SideDrawer(left) — 탭 2개(기본 "대화 기록")
    │       ├── ConversationDrawer   — 계정별 대화 로그(/api/strategy-chat-log) 목록·검색·새 전략·삭제
    │       └── ExampleCardsDrawer   — "전략 예시" 20장(분류 필터, 클릭=입력창 채우기·자동 전송 없음)
    │                                  오늘 둘러볼 예시 1장: 기기 날짜 해시로 예시 전체에서 선택(성과로 거르지 않음), 맨 위·테두리 반짝임·말풍선(dailyExample.ts)
    ├── [C] StrategyCanvas        — React Flow(@xyflow/react 12.8.4), 점 그리드, 고정 파이프라인 칸
    │       ├── labGraph.ts       — 전략 그래프(lib/strategy-graph) → 칸 노드·조건 노드·엣지(순수). 칸 순서 고정 = 순환 불가. 손절·익절 등 청산 조건 노드는 위험 관리 칸+매도 칸 두 곳에 연결, 종목 교체 리밸런싱(매수·매도 조건 없음)은 매수·매도 칸을 풀어 그림(derivedFrom)
    │       ├── StrategyNode.tsx  — 칸 노드(아이콘·이름·좌/우/하단 포트·＋) / 조건 노드(보조 포트에 매달림)
    │       └── useLabGraph.ts    — 입력: 마지막 확정 스냅샷이 지금 parsed와 같으면 그것, 아니면 초안 컴파일(X-Graph-Draft)
    └── [D] ChatPanel             — 대화 스크롤 영역 + 입력창(또는 칩 전용 되묻기 카드), 높이 조절·숨기기
BacktestDashboard (결과 화면 — 기존과 같이 전체 화면 전환)
```

- 캔버스 편집 계약: 노드 이동·배치 되돌리기는 화면 상태다. **값 바꾸기(2026-10-28)**: 노드를 더블클릭한 상세 패널(설정만, 입력·출력 칸 없음)에 편집 칸이 나온다 — 조건 노드는 그 조건에서 온 전략 항목 하나만(노드 경로 `request.entry.conditions[i]`와 지표 id·값 구조 대조, 엔진이 덧붙인 조건은 편집 칸 없음), 칸 노드는 칸 전체(`app/analytics/new/canvasEdits.ts` — 숫자는 그 필드에 그대로·범위 검사, 정해진 선택지는 칩=값 결속 표). 적용하면 블록과 같은 로컬 레인(`commitLocalChoice`)으로 즉시 전략에 반영되고 채팅이 다시 확정을 묻는다(원문 해석 없음). **지우기**는 칸의 후보 항목(`itemsForStage` ← `listStrategyItems`)을 사용자가 골라 기존 '다시 정하기' 경로(`submitKeepSelection` → 항목 비우기 → 되묻기)로 보낸다 — 엔진 요청 조건과 해석 항목이 1:1이 아니라 짐작으로 하나를 고르지 않는다. **추가(＋)**는 캔버스 위에서 **블록 트레이**(`BlockTray.tsx`)를 내린다(트레이 밖을 누르거나 Esc로 접힘). **채팅 + 캔버스 공동 편집(2026-10-28 결정)**: 블록 = 값이 정해진 되묻기 칩이다(`app/analytics/new/canvasBlocks.ts` — 칸별로 그 슬롯의 정본 칩을 모으고 매수 칩은 `entryChoiceKind`로 진입 신호·종목 필터·순위 선정을 가른다, '안 함' 거부 칩 제외). 사용자가 직접 올린 블록은 **그 즉시 전략에 포함**된다 — 칩 답변과 같은 로컬 레인(`commitLocalChoice`: 칩=값 결속 표 `applyDeterministicConditionChoice`로 화면의 전략을 바꾸고 명시 필드를 기록한 뒤 다음에 정할 조건을 채팅 되묻기 카드로 낸다, 백엔드 왕복·원문 해석 없음). 목록 칸(매수·매도·필터)은 기존 조건 뒤에 잇고 값 칸은 바꾼다. 캔버스는 바뀐 전략의 초안 컴파일로 다시 그려진다. 다음 채팅 턴은 화면의 전략을 `previous_parsed`로 보내므로 백엔드도 이어받는다. 연결 편집은 고정 파이프라인이라 없다.
- 노드별 입력/출력(단계별 통과 종목 수)은 백엔드가 아직 내주지 않아 설정 패널에 "제공하지 않음"으로 표시한다(TODO).

### 3.2a 검증 연구소 (결과 화면 → 전략 최적화, 2026-10-31, FR-BT-050a)

워크포워드·몬테카를로 화면(`components/strategy/backtest/OptimizationPage.tsx`)은 전략 Lab과 같은 캔버스 언어를 쓴다.
실행 로직(워크포워드 요청·몬테카를로 in-browser 시뮬레이션)은 그대로이고 렌더 구조만 바뀌었다.

```
OptimizationPage (상태: 선택 실험·몬테카를로 설정/결과·워크포워드 설계 스냅샷)
├── 툴바        — 검증 연구소 · 실험 탭(E1 워크포워드·E2 몬테카를로, 설명은 ? 도움말) · 저장된 검증 결과 불러오기 · 전략 이름 / 오른쪽 끝=실행 버튼(워크포워드 '분석 시작'=WalkForwardPanel runButtonContainer 포털 · 몬테카를로 '실행'=페이지 포털)
├── (왼쪽 레일 없음 — 검증 대상 전략은 캔버스 참고 노드, attachContextNodes. 방법·참고 문헌 노트는 삭제)
├── 결과 화면    — 캔버스·조정 칸 대신 보이는 별도 화면(walkForwardView·monteCarloView=result, 결과 생기면 자동 전환, 돌아오는 길=재설정). 워크포워드=WalkForwardPanel 결과+재설정·저장 포털, 몬테카를로=페이지가 그림·표·재설정·저장을 포털
├── 실험 모니터  — ExperimentCanvas(React Flow, 노드 끌기·크기 조절(NodeSizer=NodeResizer, 내용=폭 비례 CSS zoom) 가능·옮긴 자리와 바꾼 크기 유지, 기본=자동 맞춤·오른쪽 위 확대·축소(20~200%)·화면에 맞춤 버튼, 사용자가 확대하면 맞춤 정지+빈 곳 끌기 이동, 높이=내용 측정 높이, 폭 부족 시만 축소)
│                   ← experimentGraph.ts: buildWalkForwardGraph / buildMonteCarloGraph(순수) + stackNodes(측정 높이로 세로 쌓기)
│                   단계 노드(값이 바뀌면 깜빡임, 클릭=고칠 값이 있으면 그 자리 입력 칸(RowEdit → onEdit → 조정 칸과 같은 경로), 없으면 조정 칸으로 스크롤)
│                   워크포워드: 창 배치 노드(창 분할 밑) · 실행 계획 노드(총 백테스트·예상 시간·실행 불가 사유, 실행 전만)
│                   결과 판 노드(결과 단계 밑) — 내용은 결과를 쥔 쪽이 slot 요소에 createPortal로 그린다
└── 조정 칸      — 워크포워드: WalkForwardPanel(monitorMode — 슬라이더·버튼·실행/재설정/저장만, 요약·예상 시간 카드 숨김,
                   resultContainer=결과 판으로 결과 포털, onDesignChange로 설계·파라미터 범위·실행 계획 통지)
                   몬테카를로: 반복 횟수·방식·실행 → 결과(그림 1 경로 분포 · 그림 2 분포 · 표 1 요약)는 결과 판으로 포털
```

- 2026-11-01: 아래=조정 칸, 위=모니터로 역할을 나눴다(사용자 지시). 결과도 모니터 안 결과 판에 그린다.
- 2026-11-03: 노드 끌기와 노드에서 값 직접 수정을 열었다(사용자 지시). 워크포워드 값은 `WalkForwardPanel editRef`로 패널의 setter(같은 clamp)를, 몬테카를로 값은 조정 칸 버튼과 같은 선택지 상수·`applyMonteCarloMethod`를 거친다 — 노드와 조정 칸이 한 상태를 공유한다.
- 창 배치는 결과가 있으면 결과 창의 실제 기간(`scheduleFromPeriods`), 없으면 폼 설정(`buildWindowSchedule` — 백엔드 `_split_windows` 명시 bars 규칙과 같다).
- 몬테카를로 `fan`은 `monteCarloFan.ts`가 체크포인트별 백분위로 모은다(난수 소비 없음 → 기존 분포 불변).

전략 Lab의 코치 UX는 오른쪽 고정 패널을 사용하지 않는다. 파싱 완료 후 `/api/advisor/review` 결과를 같은 대화 흐름의 말풍선으로 표시하며, 사용자에게 RAG/Experience Memory/유사 사례 출처를 설명하지 않고 성과 신호, 비교 후보, 리스크 조치만 노출한다. 조언은 우선순위 상위 3개만 표시하고 나머지는 백테스트 결과 확인 후 이어서 볼 수 있다는 짧은 안내로 접는다. advisor learning evidence는 내부 참고용이며, "백테스트 학습 사례 N건", 성과 중앙값, 복수 파라미터 후보를 나열하는 옛 템플릿 문장은 코치 입력 압축 단계와 최종 응답 파싱 단계에서 차단한다.

**턴 중재 구조(2026-07-31, FR-SA-017)**: 한 턴은 `상태 재평가 → 실행 가능한 액션 선택 →
응답 조립` 순서로 처리된다.

```
사용자 발화
  → 상태 재평가   currentSlotState()  = isSlotFilled 정본 술어 하나(다음에 정할 조건)
  → 액션 선택     decideConversationTurn(prompt, context{slots}, classification?)
                  L0 워크플로 제어(라벨) → L1 진행 중 하위 대화(상태)
                  → L2 발화 지목 규칙(원문, 이관 부채) → L3 라벨 분기
                  → L4 상태 기본 액션(ask_next_condition) → L5 파싱 폴백
  → 응답 조립     buildTurnMessage(decision, {presentation, openClarification, parsed})
  → 발행          emitAssistant  (자리표시자 있으면 patch, 없으면 append)
```

`decideConversationTurn`은 순수 함수이며 슬롯 판정을 **하지 않고 결과만 받는다**(`context.slots`)
— 같은 판정이 두 곳에서 갈라지지 않게 하기 위해서다. **L2가 L4를 이기고**(사용자가 지목한
항목이 진행 순서보다 우선), **L4는 L5를 가로채지 않는다**(새 조건을 말한 발화를 되묻기로
흡수하면 방금 말한 조건이 반영되지 않는다 — "새 정보인가"의 판정자는 파서 LLM이다).
액션당 핸들러는 **하나뿐**이다: 예전에는 로딩 자리표시자 유무 때문에 분류 전(append)/후(patch)
핸들러가 두 벌이었고 한쪽만 고치는 드리프트가 실제로 발생했다.

**부가 발화는 열려 있는 되묻기를 삼키지 않는다(2026-07-31, FR-SA-015)**: 되묻기 블록은
**마지막 assistant 메시지에만** 렌더되므로, 전략을 만드는 중에 들어온 부가 발화(인사·역할
밖·미제공 기능·맞춤 조언·실계좌 안내 라벨과 용어·지식 질문)에 안내만 응답하면 질문과 선택지가
화면에서 통째로 사라진다(실측: 리밸런싱 되묻기 중 "안녕" → 인사 응답만 남고 질문·칩 소실).
`decideConversationTurn`이 그 라벨 분기에 `preservesOpenQuestion`을 붙이고, `page.tsx`가
직전 되묻기 스냅샷(`openClarificationRef` — 질문·선택지·요약 카드·되돌아가기 상태)을 응답에
되붙인다. 다시 세우는 것은 **화면 상태뿐**이라 전략 파싱을 다시 돌리지 않으며, 칩 클릭의
결정론 귀속(`clarificationSuggestions` 일치)과 `pending_ask` 에코도 그대로 유지된다. 판정은
분류 LLM 라벨만 쓰고 원문을 다시 읽지 않는다(대원칙 1). 설계 스펙 § 21의 UI 쪽 구현이다.

**후속 질문 턴의 다음 할 일은 진행 골격 순서가 정한다(2026-07-31, FR-SA-016)**: "어떻게 해야
할까?"는 분류기까지 가지 않고 `isAdvisorFollowUpPrompt`(레거시 원문 정규식, § 11 이관 대상)에
걸려 `answer_follow_up`으로 간다. `page.tsx`의 `nextConditionClarification`이 아직 정하지
않은 조건을 진행 골격 순서로 찾아(`getNextMissingBacktestCondition`) **질문·선택지·진행률
카드를 한 판정에서** 만들고, 그 조건이 남아 있는 동안에는 검증 agent를 호출하지 않는다
(답이 이미 상태에 있어 LLM 왕복이 필요 없다). 검증 agent 문구를 질문으로 쓰지 않는 이유는
그것이 상태와 무관하기 때문이다 — 미완성 전략에는 어떤 후속 질문에도 자기 순서의 "X 조건을
입력해 주세요"만 돌려주므로, 질문만 그 문구로 채우면 **질문(익절)과 선택지(리밸런싱)가
어긋나고** 매번 같은 항목만 묻게 된다(2026-07-31 실측). 정할 것이 남지 않은 턴(전략 완성)은
그때의 진단이 곧 답이므로 기존 '전략 검증' 말풍선 경로 그대로다.

**전략 확정 즉시 백테스트 버튼(2026-09-28, FR-SA-025)**: 확정 턴은 '전략 요약' 배지 카드
(`ParsedSummaryBubble`, 삭제)도, 검증 로딩·'전략 정의가 완료되었습니다' 카드도 그리지 않는다.
되묻기 턴의 요약 카드(`BuilderStrategyOverview`)를 같은 판정(`buildBuilderTurnPresentation`)으로
만든 `confirmedSummaryItems`로 그대로 그리고 그 아래에 실행 버튼을 둔다 — 진행률 패널이 확정
뒤에 되살아나지 않도록 `builderPresentation`과 칸을 나눴고, 카드는 되묻기·확정을 통틀어 가장
새 것 한 장만 그린다. `page.tsx`의 `generateCoachResponse`는 확정 직후 검증 agent를
로딩 메시지 없이 뒤에서 부르고, `validationIssueMessage`가 알릴 문제를 돌려줄 때만 검증을
시작한 확정 메시지(인덱스 고정)에 `coachText`를 붙인다 (2026-10-28: 대화 안 '백테스트 시작하기' 버튼과 확정 요약 카드는 삭제되어
실행은 툴바 버튼 하나다). 호출 실패는 표시하지 않는다(실행 게이트는 `getNextMissingBacktestCondition`).
검증 결과 자체는 `coachConversationRef`에 계속 남아 후속 질문·진행 확인 판정의 맥락이 된다.
후속 질문(`answer_follow_up`)의 검증 말풍선 경로는 바뀌지 않았다.

### 3.3 상태 관리

| 방식 | 용도 |
|------|------|
| React Query (`useQuery`) | 서버 데이터 캐싱 (백테스트 이력, 계좌 목록 등) |
| React Query (`useMutation`) | 서버 상태 변경 (전략 저장, 주문 체결 등) |
| React Context (`OrderAccountContext`) | 주문 페이지에서 공유하는 선택된 계좌 ID |
| `useState` | 채팅 메시지 히스토리, 파싱된 전략 상태, 백테스트 결과, 배치 실행 UI 상태 |

### 3.3.1 사용자 자산 API

| 메서드 | 경로 | 역할 |
|--------|------|------|
| GET | `/api/user/assets` | 사용 가능 자산, 활성 계좌 평가금액 합계, 계산된 총자산, 활성 계좌 목록 조회 |
| GET | `/api/user/assets/ledger` | `INITIAL_GRANT`, `ACCOUNT_ALLOCATION`, `ACCOUNT_LIQUIDATION_RETURN`, `FORCE_SELL` 등 자산 이동 내역 조회 |
| POST | `/api/virtual-account` | 사용 가능 자산 검증 후 계좌 초기 투자금 배정 |
| DELETE | `/api/virtual-account/[id]` | 포지션 강제청산, 자산 반환, 계좌 `CLOSED` 처리 |

프로필 메뉴의 `자산` 항목은 현재 위치에서 자산 요약 모달을 열고 `/api/user/assets` 계산값을 표시한다. `/assets` 화면도 저장된 총자산 값을 사용하지 않고 같은 자산 조회 로직을 서버에서 다시 계산해 상세 내역을 표시한다.

### 3.4 핵심 타입 (`types/`)

```typescript
// 전략 DSL — 백테스트 엔진이 받는 최상위 타입
interface StrategyDSL {
  name: string
  version: string
  universe: Universe
  entry: ConditionGroup[]
  exit: ConditionGroup[]
  risk: RiskManagement
}

// 리스크 관리
interface RiskManagement {
  stop_loss_pct?: number
  take_profit_pct?: number
  trailing_stop_pct?: number
  max_holding_days?: number
  max_positions?: number
}

// 백테스트 결과
interface BacktestResult {
  totalReturn: number
  cagr: number
  sharpe: number
  sortino: number
  maxDrawdown: number
  winRate: number
  profitFactor: number
  trades: number
  kelly: number
  dates: string[]
  equity: number[]
}
```

### 3.5 독립형 배치 백테스트 UI

- `RunAllTestsModal`은 기존 `backend/research/*`와 연동하지 않는다.
- 프롬프트 데이터셋은 빈 줄 단위로 분할해 서버 `BatchRun`으로 전달한다.
- 리더보드는 `CAGR` 기준 기본 내림차순 정렬이며, `Total Return`, `Sharpe`, `MDD`, `Profit Factor`, `Trades` 기준으로도 재정렬 가능하다.
- 각 후보 상태는 `waiting`, `running`, `computed`, `cache_hit`, `failed`, `skipped` 중 하나로 표시된다.
- 실행 중 이력 재조회 시 같은 `runId`를 폴링해 계속 진행 상태를 반영한다.
- Advisor learning용 export는 `format=advisor-learning-results`를 사용한다.
- 대형 learning run은 실패/중단 시 source run과 resume run을 `advisor_smoke_0001`..`advisor_smoke_10000` sample_id 기준으로 병합해 `data/advisor-learning` artifact를 재생성한다.

### 3.6 GA4 이벤트 추적 계층 (`lib/analytics/`)

초기화는 루트 레이아웃의 `<GoogleAnalytics>`(@next/third-parties, `NEXT_PUBLIC_GA_ID` 없으면 미렌더) 한 곳이고, **컴포넌트는 `window.gtag`를 직접 호출하지 않는다** — 서비스 레이어를 거친다.

```text
사용자 행동 → React Component → lib/analytics(trackEvent) → window.gtag → GA4
```

- `lib/analytics/types.ts`: 이벤트명↔파라미터를 `AnalyticsEventMap`으로 컴파일 타임 결속. 개인정보(이메일·이름·전화·계좌·보유 종목·투자 금액) 파라미터 금지 — 전략 종류·시장·리밸런싱 주기·백테스트 기간·플랜명 같은 비식별 메타데이터만.
- `lib/analytics/events.ts`: `trackEvent(event, params)` — SSR·GA 미설정·스크립트 차단·gtag 예외 모두 조용히 no-op(분석 실패가 서비스 동작에 영향 없음). `backtestRunParamsFromRequest(req)` — 이미 컴파일된 엔진 요청에서 market(universe_id 정규화)·rebalance_period·backtest_period·stock_count를 뽑는다.
- `lib/hooks/useAnalytics.ts`: 이벤트별 메서드(`signUp`/`login`/`backtestRun`/...)를 메모이즈해 제공.
- 배선 지점 7곳: `sign_up`(RegisterForm 가입 확정)·`login`(LoginForm 이메일, TopNavigation 구글 OAuth 세션 교환 성공)·`backtest_run`(**Activation 지표** — `/analytics/new` SSE `result` 수신 시점, 버튼 클릭 아님)·`strategy_save`(BacktestDashboard 저장 성공)·`pricing_view`(`components/pricing/PricingViewTracker` — ref 가드로 방문당 1회, KR·US 분기 모두)·`purchase`+`subscription_start`(토스 승인 확정, KRW)·`subscription_start`(PayPal sync ACTIVE, USD).

---

## 4. 백엔드 아키텍처

### 4.1 FastAPI 엔드포인트

**전략 설계 (LLM)**
| 메서드 | 경로 | 설명 |
|--------|------|------|
| POST | `/strategy/parse` | 자연어 → ParsedStrategy + BacktestRequest 변환 |
| POST | `/strategy/backtest-stream` | 백테스트 실행 (SSE 스트리밍) |
| POST | `/strategy/coach` | AI 전략 코치 응답 생성 (단건, Qwen MLX) |
| POST | `/strategy/coach/stream` | AI 전략 코치 SSE 스트리밍 (토큰 단위, Qwen MLX) |
| POST | `/advisor/review` | RAG + Experience Memory 기반 전략 진단/개선 조언 |

**백테스트**
| 메서드 | 경로 | 설명 |
|--------|------|------|
| POST | `/backtest` | 백테스트 실행 (VectorBT 시뮬레이션) |
| POST | `/optimize` | 전략 파라미터 최적화 (Optuna) |
| POST | `/walk-forward` | 워크포워드 분석 |

`/backtest`·`/strategy/backtest-stream`은 워치독(`engine/watchdog.py`)이 감싼다 — 엔진이
행(hang)에 빠져도 벽시계 제한 시간(`BACKTEST_TIMEOUT_S`, 기본 600초) 안에 504/SSE 에러로
반드시 끝난다. AI 신호(ai_model/ai_drop_model) 백테스트는 엔진 최종 관문에서 fail-fast:
운영 스위치 `AI_SIGNALS_ENABLED=0`이거나 AI 모델 로드 실패 시 0거래 침묵 진행 대신 즉시
명확한 에러를 반환한다.

**시장 데이터**
| 메서드 | 경로 | 설명 |
|--------|------|------|
| GET | `/stock/{symbol}/ohlcv` | OHLCV 캔들 데이터 — US 티커는 float 가격 경로(`us_ohlcv.py`)를 로더보다 먼저 태운다(KR 원 정수 절삭이 달러 소수점을 뭉개는 것 방지) |
| GET | `/market/price/{symbol}` | 현재가 조회 |
| GET | `/market/stock-detail/{symbol}` | 종목 상세 (호가, 거래량) |
| POST | `/market/prices` | 배치 현재가 조회 |
| GET | `/market/orderbook/{symbol}` | 호가창 |
| GET | `/market/orderbook-stream/{symbol}` | 호가창 스트리밍 |
| GET | `/market/indices` | 시장 지표 (KOSPI, KOSDAQ, 환율 등) |

**AI**
| 메서드 | 경로 | 설명 |
|--------|------|------|
| GET | `/model/status` | AI 모델 상태 확인 |
| GET | `/ai/runtime/metrics` | AI 런타임 latency 메트릭 조회 |
| POST | `/ai/runtime/metrics/reset` | AI 런타임 메트릭 초기화 |
| POST | `/summarize` | 백테스트 결과 AI 요약 (Claude API) |

**질문 의도 분류 / 일반 질문 (intent_routes)**
| 메서드 | 경로 | 설명 |
|--------|------|------|
| POST | `/query/classify` | 사용자 질문 의도 분류 (STRATEGY / STOCK_ANALYSIS / STOCK_PICK / GENERAL / STRATEGY_STATUS / RESULT_EXPLAIN). [규제 안전] STOCK_ANALYSIS(특정 종목 매수·매도 질문)는 종목 분석 대신 '추천 불가 안내 + 그 종목에서 출발한 전략 설계 전환' 문구(suggested_reply)를 동반한다 — 개별 종목 분석 기능(/stock/analyze)은 제거됨. 요청 `history`(최근 대화 턴, `ChatTurn[]`)를 받아 LLM 폴백이 "다른 예는 없어?" 같은 후속 질문을 직전 주제의 연속으로 분류한다(FR-SA-002c-3, 결정적 규칙은 현재 입력만 봄). 라벨과 직교하는 **워크플로 제어 축**(`workflow_effect`: 멈춤·이어하기·취소·초기화·되돌리기)을 같은 LLM 호출로 함께 판정하고, 성립 여부는 결정론 코드가 정한다(규제 게이트 라벨은 제어 거부, 불성립은 NONE 강등). 상태(`workflow_status`)는 서버에 저장하지 않고 프론트가 매 요청에 에코한다 — FR-SA-007. **읽기 전용 라벨**(STRATEGY_STATUS·RESULT_EXPLAIN)은 제어·되묻기 대상이 항상 강등되고 정형 문구를 달지 않는다(답은 상태를 쥔 화면이 만든다) — FR-SA-002c-8. **값 조회 축**(`fact_metric`, 닫힌 목록 `intent/stock_facts.py`)은 라벨과 직교해 같은 STOCK_ANALYSIS 안에서 판단 요청(거절)과 지표 값 조회(사실 응답)를 가른다 — 응답 문장은 LLM이 아니라 엔진 parquet에서 읽은 결정론 산출물이다, FR-SA-002c-9. **소속 목록 축**(`list_scope`, `intent/stock_lists.py`)은 같은 STOCK_PICK 안에서 추천 요청(거절·빌더 전환)과 소속 질문(정본 목록 응답 — 섹터 지도·KG 카탈로그, 가나다순)을 가른다, FR-SA-002c-11 |
| POST | `/query/general` | 분류·종목 비매칭 일반 질문 응답. `history`를 받아 후속 질문이면 직전 답변과 겹치지 않게 이어서 답한다. `facts`(선택)로 호출부가 확정한 사실을 받으면 프롬프트 맨 앞 `[사실]`로 주입하고 결과 설명 전용 프롬프트·등급 표현 필터를 적용한다 — 결과 수치 질문(RESULT_EXPLAIN)의 수치 환각 방지, FR-SA-002c-8 |
| POST | `/strategy/builder/step` | 전략 빌더 모드 한 턴 — 열린 추천(STOCK_PICK) 전환 직후 짧은 답변을 전략 필드로 누적하고, 완성 시 백테스트 프롬프트 합성. 결정적 상태 머신 `intent/strategy_builder.py`(무상태). 프론트 `builderModeRef`/`builderStateRef`가 상태 보관·재전송 |

**뉴스 Impact Agent**
| 메서드 | 경로 | 설명 |
|--------|------|------|
| GET | `/news/articles` | 전체 뉴스 목록 (페이징) |
| POST | `/news/collect` | 뉴스 수집 트리거 |
| GET | `/news/symbol/{symbol}` | 종목별 뉴스 (as_of 지원) |
| GET | `/news/impact/{symbol}` | 종목 Alpha 시그널 (latest_alpha) |
| GET | `/news/top` | 주요 뉴스 |
| GET | `/news/fetch-body` | 기사 본문 일부 추출 (SSRF 방어 적용) |

**종목 뉴스탭 캐시 API (news_v2)**
| 메서드 | 경로 | 설명 |
|--------|------|------|
| GET | `/v2/news/{symbol}` | FastAPI 캐시 전용 종목 뉴스 조회. `stock_news_cache`만 읽고 crawler/agent/LLM을 실행하지 않음 |
| POST | `/v2/news/events` | 종목 조회/검색/관심종목/보유종목 등 priority event 기록 |
| GET | `/v2/news/priority` | Priority score, Hot/Warm/Cold queue 상태 모니터링 |

**Strategy Research Agent (Premium)**
| 메서드 | 경로 | 설명 |
|--------|------|------|
| GET | `/research/templates` | 지원 전략 템플릿 목록 |
| POST | `/research/runs` | 리서치 런 시작 (BackgroundTask) |
| GET | `/research/runs` | 사용자 런 목록 |
| GET | `/research/runs/{id}` | 런 상태 조회 |
| DELETE | `/research/runs/{id}` | 런 취소 |
| GET | `/research/runs/{id}/candidates` | 후보 전략 목록 |
| GET | `/research/candidates/{id}` | 후보 상세 |
| POST | `/research/candidates/{id}/promote` | 페이퍼 트레이딩 승격 |
| GET | `/research/runs/{id}/audit` | 감사 로그 |
| GET | `/research/runs/{id}/stream` | SSE 실시간 이벤트 스트림 |

### 4.2 자연어 → 전략 파싱 파이프라인

`technical.consecutive_down`(엔진 v16.42.0)은 같은 경로에서 전일 종가 대비 엄격한 감소를 판정하는 대칭 조건이며, 인터프리터 어휘 노출은 `data/indicator-ontology.json`의 분류·방향성 등록이 필요하다(레지스트리만으로는 프롬프트에 오르지 않는다).

`technical.disparity`(엔진 v16.43.0)는 `IndicatorEngine`이 `disparity_{period}` 열(종가÷단순이동평균×100)을 직접 계산하고 `SignalEngine`이 임계 비교하는 오실레이터형 조건이다. 온톨로지 시드 등록은 위와 같다.

`technical.vwap`(엔진 v16.48.0)은 `IndicatorEngine`이 `vwap_{period}` 열(N거래일 전형가격 거래량가중 평균)을 직접 계산하고 `SignalEngine`이 종가와 비교한다 — `mode`(above/below)=머무는 상태, `cross`(above/below)=교차, 둘 다 없으면 역할 기본(매수=상향). 온톨로지는 `class.moving_average`(가격 vs 한 선, 임계값 없음)에 등록해 어휘에 노출하고, 기간은 레지스트리 기본값 없는 필수 파라미터라 completeness가 되묻고 `compile_partial`이 보류한다. 기간 칩은 `strategy_slots.VWAP_PERIOD_CHIP_VALUES`가 신호 전체 패치로 결속한다. completeness의 "부등호=선과의 관계(값 없음)" 판정은 이동평균·EMA 전용에서 "부등호를 받는 사건형 지표" 일반으로 넓혔다(현재 이동평균·EMA·VWAP). 전략 ID 해시(`_canonicalize_technical_signal`)는 같은 작업에서 신호 모양 칸(band·cross·side·price_basis·touch_lookback·timeframe)을 모두 담도록 고쳤다 — 저장 기록이 이 ID로 업서트되어, 빠지면 이 칸만 다른 전략끼리 기록을 덮어썼다(FR-STR-091a). 수정 턴 환각 게이트에는 위험 관리 해제 패치의 출처 판정(`risk_clear_scope_verdict`, 시장 범위 판정과 같은 구조)을 더했다 — 인용 실재만으로는 "설정을 없애라"는 요청의 증거가 되지 않는다(FR-STR-091b).

`technical.market_index_return`(엔진 v16.52.0)은 종목이 아니라 지수의 등락률이다. `engine/market_index.attach_market_index_returns`가 `data/index/<지수>.parquet`의 지수 달력에서 N거래일 등락률(%)을 계산해 종목 프레임에 `market_index_return_<지수 소문자>_<N>` 열로 날짜 조인한다(전진 충전 없음 — 지수 값이 없는 날은 신호 없음). 열 이름은 소문자다 — `IndicatorEngine.calculate`가 열 이름을 소문자로 바꾼다. 호출 지점은 시장 대비 초과수익률의 지수 종가 조인과 같다(`phase1.prepare_symbol`·`live_signal_utils`). 기준 지수는 문자열 파라미터 `index`(`capability_registry.STRING_CONDITION_PARAMS`, LLM 출력 표기 '코스피'·'kospi'를 정본 KOSPI로 정규화, 다른 지표의 index 칸은 제거)이고, 지수·기간·값이 비면 completeness가 되묻는다(`MARKET_INDEX_QUESTION`). 칩은 조건 전체를 담아 `strategy_slots.market_index_return_chip_patch`가 우리가 만든 칩 문장 틀을 역변환해 신호 패치로 결속한다(칩 값에 사용자가 말한 임의의 기간·값이 들어가 정본 표를 미리 열거할 수 없다). 프론트 영어 칩 사전에는 열거할 수 없어 실리지 않는다.

`technical.consecutive_up`은 해석기의 `parameters.period`를 `TechnicalSignal.period`와 백테스트 조건에 보존한다. 신호 엔진은 OHLCV 파케이 `close`의 현재일까지 N회 연속 상승(전일 종가 대비 엄격한 증가)을 벡터·행별 경로에서 동일하게 판정한다. 동일 종가·결측은 거짓이며 미래 봉을 읽지 않는다.

```
사용자 입력: "RSI 30 이하 매수, KOSPI200, 손절 8%"
    │
    ▼
NLStrategyParser.parse() (backend/engine/nl_parser.py)
    ├── rule-first fast path: 명확한 정량 조건은 deterministic extractor로 즉시 파싱
    │   └── 커버리지 가드: 스키마가 표현할 수 없는 '미지원 개념'(_mentions_unsupported_concept
    │       — 변동성·현금흐름·섹터 분산·정배열·시장대비·배당·수급 등 유한 목록)을 언급하면
    │       규칙 기반은 부분 파싱을 내놓지 않고 None을 반환해 LLM 폴백에 위임(침묵 누락 방지).
    │   └── Rule Parse Guard(하이브리드): REGEX 매칭 ≠ 올바른 파싱.
    │       ① 결정론 red-flag(_rule_parse_red_flag) — 질문·비교·정정·추천처럼 실행 가능한
    │          전략이 아닌 발화면 슬롯 일부 매칭돼도 None(구어체 '말고'·트레일링 '대비'는
    │          정상이라 제외 → 오폴백 방지).
    │       ② LLM judge(opt-in NL_RULE_GUARD_LLM, _consult_rule_parse_guard) — red-flag는
    │          없지만 룰 파스가 원문을 다 설명 못 한 잔여가 남는 '애매한 경우에만' 호출해
    │          accept/fallback 판정. LLM 오류·비활성 시 보수적 수락(빠른 경로 보존).
    │   └── Parse Fidelity Validator(engine/parse_validator.py, validate_parse) — 룰 파스가
    │       수락되고 설명 못 한 잔여가 있으면 LLM이 원문↔파싱결과를 비교해 누락/모호/실행불가/
    │       과잉추론을 구조화 리포트(parse_validation: isValid·confidence·issues 등)로 낸다.
    │       출력 계약은 diff — 유효하면 {isValid, confidence}만, 교정은 correctedFields(바뀐
    │       필드만)로 출력하고 서버가 원본과 병합해 correctedStrategy(전체 객체)를 채운다.
    │       전체 전략 재출력 제거 + null 필드 생략 입력으로 검증 시간을 단축(생성 토큰이 지배 항).
    │       병합 교정본은 ParsedStrategy 스키마 검증 통과 시에만 적용(원문 description 보존,
    │       미지 필드 사전 필터). 교정본의 진입/청산 신호는 LLM 파싱 본경로와 동일하게
    │       _validate_signals로 재검증한다 — 스키마만 통과한 환각 신호(예: 원문에 없는 ai_model
    │       'AI 매수 예측') 주입을 차단하고 환각 신호만 떨군 채 나머지 교정은 유지.
    │       LLM 미도달(refused/cold)이면 짧은 probe로 즉시 graceful degrade해 빠른 경로를 막지
    │       않는다(투자 자문·성능 개선은 하지 않음, 검증·교정만). NL_VALIDATOR_MODEL(env)로
    │       검증 전용 경량 모델 opt-in 가능. 검증 발화 시 잔여 어휘를 로그로 남긴다
    │       ("parse validation triggered | residual=...") — 빈출 무해 토큰을
    │       _RULE_GUARD_KNOWN_VOCAB에 보강해 검증 호출 자체를 줄이는 운영 루프의 입력.
    │   └── 비차단(후행) 검증 — SSE 경로(/strategy/parse-stream)는 검증을 인라인으로 기다리지
    │       않는다: _run_nl_parse(defer_holder)가 룰 파스 결과(result)를 먼저 내보내고,
    │       _complete_deferred_validation이 후행 검증을 돌려 교정이 있을 때만 result_update
    │       이벤트로 후속 전송(캐시도 교정본으로 갱신). 프록시(app/api/strategy/parse/stream)는
    │       이를 parsed_updated로 변환하고, 프론트는 백테스트 실행 전이면 조용히 전략을 갱신,
    │       실행 후 도착하면 무시한다(실행 스냅샷 일관성). 'validating' stage는 후행 모드에서
    │       보내지 않는다(로딩 표시 회귀 방지). 비스트림 /strategy/parse는 기존 인라인 검증 유지.
    ├── 백엔드 선택: MLX (Mac) 또는 Ollama
    ├── 전송 프로바이더(llm_chat.py): LLM_PROVIDER=ollama(로컬/Modal Ollama) | openrouter
    │   (OpenRouter OpenAI 호환 API, 2026-09-06 실험) — 호출부는 Ollama /api/chat 형태만 알고
    │   어댑터가 형식을 번역한다(§ 7.1 표)
    ├── compact prompt + JSON output → ParsedStrategy 스키마 정규화
    ├── tail-truncated JSON repair, 실패 시 fallback ParsedStrategy 생성
    └── 수정 모드: parse_modification() — 이전 전략 diff 기반 병합
    │
    ▼
ParsedStrategy (구조화된 JSON)
    {
      universe: ["KOSPI200"],
      entry_signals: [{ indicator: "rsi", operator: "<", value: 30 }],
      stop_loss_pct: 8.0,
      backtest_period: "5y",
      ...
    }
    │
    ├── validate_parsed_strategy()
    │   └── 부족한 정보는 안전한 기본값 또는 AI 코치 안내로 처리
    │
    ▼
strategy_converter.to_backtest_request() (backend/engine/strategy_converter.py)
    ├── parse 응답에서는 resolve_symbols=False로 유니버스 전체 로딩 회피
    ├── 백테스트 실행 시점에 필요한 유니버스 심볼 로딩
    ├── 단일/지정 종목 모드(FR-STR-068): ParsedStrategy.target_symbols가 있으면 유니버스
    │   해석 대신 그 종목만 사용 — universe_id=None(엔진 PIT 재해석·섹터 필터 미적용),
    │   position_size=100/n, ranking_enabled=False, backtest_mode/target_stocks(표시용).
    │   종목명→코드는 LLM이 아닌 결정적 추출(nl_parser._extract_target_symbols,
    │   stock_analysis/symbol_resolver 정본)이 채우고, 문맥 가드(업종·예시·제외 표현)가
    │   유니버스 전략의 오폭을 막는다. 청산 누락은 apply_single_asset_adjustments가
    │   '기간 종료까지 보유' 안내(notices)만 한다(반대 신호 청산 자동 적용은 2026-10-21 폐지 — 매도 조건은 게이트가 묻는다).
    ├── 단일 종목 연구 프로파일(FR-STR-068b): engine/stock_profile.py의
    │   StockProfileService가 종목 지정 시 OHLCV·PIT 재무에서 결정론 프로파일
    │   (커버리지·설명 통계·신호 발생 빈도·지원/미지원 피처)을 생성·캐시
    │   (data/cache/stock_profiles/, fingerprint 무효화). LLM(코치/빌더)은 원시
    │   시계열이 아닌 직렬화 요약만 읽는다. engine/single_asset_review.py가 파싱
    │   결과를 프로파일과 대조해 희소/과다 신호·재무 미보유·PIT 안내를 비차단
    │   notices로 전달하고, engine/stock_question_templates.py가 데이터 가용성
    │   기반으로 질문 노출/제외(이유 포함)를 결정한다(횡단면 선별 질문 없음,
    │   재무는 advanced 시계열 신호로만). API: GET /stock/{symbol}/research-profile.
    │   빌더는 BuilderState.single_symbol로 유니버스·보유수·리밸런싱 질문을 건너뛰고
    │   모멘텀 랭킹·가치 스크리닝을 이유와 함께 차단한다. 사후 최적값(best value)은
    │   계산·저장·추천하지 않는다(과최적화 방지).
    ├── 기술 신호 → Condition dict 변환
    ├── 재무 필터 → filter condition 변환
    └── 리스크 관리 설정 병합
    │
    ▼
BacktestRequest → 백테스트 엔진 실행
```

### 4.2.1 LLM-first 전략 대화 아키텍처 (backend/strategy_conversation/, Phase 1: Shadow)

4.2의 rule-first 구조를 장기적으로 대체하기 위한 **LLM-first / Validation-heavy /
Registry-driven** 파이프라인. 자연어 의미 해석은 LLM(Qwen 3.5 9B,
`STRATEGY_INTERPRETER_MODEL` 전용 슬롯 — 2026-07-26 4B에서 승격)이 전담하고,
결정론 코드는 검증·컴파일·실행만 담당한다(Regex는 숫자/날짜/형식 정규화로 제한).

이 역할 분담의 규범 계약은 [`docs/nl_interpretation_contract.md`](nl_interpretation_contract.md)에
정의한다 — LLM/Regex/Schema/Domain 책임 경계, 출력 계약, 금지 사항 체크리스트,
그리고 현행 `engine/nl_parser.py`와의 격차 목록을 포함한다.

```
사용자 자연어
    ▼
LLM Strategy Interpreter (interpreter/llm_strategy_interpreter.py)
    ├── Ollama /api/chat, format=json, think=false, temperature 0 (기존 콜드스타트
    │   내성 재사용: _ollama_ensure_warm + _ollama_open_with_retry). 요청·응답은
    │   llm_chat.chat_request/read_chat_response/iter_chat_stream를 지나 프로바이더
    │   (ollama|openrouter)별 형식으로 번역된다 — 호출부 payload는 Ollama 형태 그대로
    ├── Registry 주입 프롬프트(prompts.py, PROMPT_VERSION) — 지원 지표 canonical ID 계약.
    │   2.8부터 어휘는 지표 온톨로지(registry/concept_ontology.py + 시드
    │   data/indicator-ontology.json)가 분류 계층(is_a)·합성 개념 정본(골든크로스=
    │   ma_crossover crosses_above 5/20 등)으로 생성 — 시드 수정만으로 어휘가 성장하고
    │   (mtime 재로드), 무결성은 test_concept_ontology.py가 CI에서 단언. 콘솔 지식 탭
    │   '지표 온톨로지' 서브탭(IndicatorOntologyView, /ontology/graph)에서 시각화·검색.
    │   2.9부터 계열만 말한 조건("모멘텀 지표 하나")은 분류 ID(class.*)로 출력 —
    │   검증 레인이 선택 대기로 처리해 선택지를 들어 되묻고(구체 지표 무단 확정 금지),
    │   답변 턴은 잎 ID 패치(규칙 10-4). 지표 선택 칩은 값 결속 불성립이라 미노출.
    │   3.0부터 골든/데드크로스 관용 표현은 개념 ID(concept.*)로만 출력(llm_output
    │   시드 플래그) — 연산자·정본 기간(5/20) 조립은 capability_validator가 전개
    │   선언대로 물질화(연산자=선언 정본이 LLM 출력을 덮어씀, 기간=사용자 값 우선).
    │   3.1부터 MACD 골든/데드크로스도 개념 승격(방향별 2개) — 기간 고정(12/26/9,
    │   시드 fixed_parameters) 개념은 전개가 이질 파라미터를 정리하되, 고정값과 다른
    │   값(사용자 커스텀)은 조용히 버리지 않고 "표준으로 실행" 안내(warnings→notices).
    │   3.2부터 시드 polarity(지원 잎 51개 전수 선언)가 지표의 자연 방향 정본 —
    │   어휘 줄에 [낮을수록/높을수록 선호] 병기 + RankingSpec.direction을 Optional로
    │   바꿔 '미언급'을 감지하고, 컴파일러가 natural_ranking_direction으로 채운다
    │   (명시 방향은 재심 없이 보존, 선호 방향 없는 지표는 억지 방향 금지)
    └── JSON 추출 → Pydantic 검증 실패 시 오류 첨부 1회 자동 수정 요청(output_repair.py)
        같은 1회 예산으로 형식 위반(생성 턴, 조건 source_text = 입력 전체이고 같은 출력이
        다른 칸도 채움)도 재생성 요청 — 재생성본이 스키마를 깨면 원출력으로 진행, 잔존
        조건은 primary 환각 가드가 안내 없이 제거하고 Trace span에만 기록(2026-09-17)
    ▼
조건 인용 대조 (interpreter/quote_check.py, LLM — 이동평균·볼린저 조건이 있을 때만, 턴당 1회)
> 볼린저(엔진 v16.39, 2026-10-10): 인터프리터는 방향을 이름에 담은 볼린저 개념 ID(상단 돌파·상단 되밀림·중심선 상향/하향·하단 터치·하단 반등·하단 터치 후 중심선 회복)를 고르고 컴파일러가 `TechnicalSignal.band/cross/touch_lookback`으로 옮긴다. 레거시 `technical.bollinger_bands`(역할 고정)는 저장 전략 재읽기 전용이며 반대 방향은 검증기·컴파일러가 제외+안내한다. AND 매수 칸의 하단 터치+중심선 돌파 쌍은 output_repair가 오류를 돌려 1회 재생성한다.
> 매수·매도 중복(2026-10-20): 같은 인용·factor·연산자·값의 조건이 entry와 exit에 함께 있으면 `output_repair.cross_role_duplicate_fields`가 형식 위반으로 오류를 돌려 1회 재생성한다(생성 턴만, 잔존 시 conflict_validator 안내). 어느 칸이 맞는지는 LLM이 정한다.

> 복구본 칸 이동 복원(2026-10-25): 스키마 복구 요청(1회 예산)으로 다시 쓴 출력이 조건의 매수/매도 칸을 원출력과 다르게 바꾸면(복사·이동) `output_repair.restore_repair_role_drift`가 원출력의 칸으로 되돌린다. 원출력에 없던 조건·원출력에서도 두 칸에 있던 조건은 건드리지 않고, 원출력의 칸은 strategy 안을 먼저 보되 괄호가 일찍 닫혀 최상위로 밀린 칸도 읽는다.
> 신저가 돌파(엔진 v16.41, 2026-10-18): 인터프리터는 방향을 이름에 담은 개념 ID `technical.breakout_low`(lookback_period만)를 고르고, 컴파일러가 `TechnicalSignal(indicator="breakout", side="low")`로 옮긴다(매수 칸이면 신저가 진입, 청산 칸이면 신저가 이탈). 엔진은 `side="low"`면 역할과 무관하게 저가 이탈 사건을 쓴다. 신고가 돌파에 `crosses_below`를 붙인 진입은 여전히 컴파일 거부(방향을 연산자로 받지 않는다).
>
> 종가 기준 돌파(엔진 v16.44, 2026-10-29): 돌파 조건이 있는 턴에만 전용 판정 `interpreter/breakout_basis_check.py`가 인용의 가격 기준(close/intraday/unspecified)을 묻고, close면 `parameters.price_basis="close"`(문자열 조건 파라미터, `STRING_CONDITION_PARAMS`) → `TechnicalSignal.price_basis` → 엔진 `priceBasis:"close"`(종가 vs 직전 N일 최고·최저 종가, `close_{N}_max/min` 열)로 옮긴다. 메인 프롬프트는 이 칸을 모른다. 판정 실패·애매함은 고가·저가 기준 유지.
> 시작일 매수(엔진 v16.45, 2026-10-29): `technical.buy_at_start`(매수 전용·파라미터 없음) → 엔진 `buy_at_start` 조건. phase1이 진입 그룹에 이 조건이 있을 때만 `__window_start` 열(창 첫 봉=1, 직전 봉이 없으면 둘째 봉 — 유동성 게이트가 전일 거래대금을 보기 때문)을 얹고, 신호 평가가 그 열을 읽는다. 청산 칸은 NOT_APPLICABLE(`strategy_slots.has_buy_at_start`·프론트 `hasBuyAtStart`)·완결성 ⑤ 면제. 마지막 날 강제 정산은 엔진 기존 동작.
> 밴드폭·기울기·고가 비율·갭(엔진 v16.50, 2026-11-09, FR-STR-091): 열 이름은 `engine/indicator_columns.py` 도우미가 정본이고, `indicators._add_condition_columns`가 계산한다. 밴드폭은 창이 차기 전 값을 비워 신규 상장 초기의 짧은 창이 스퀴즈 기준이 되지 않게 한다.

> 빈자리 채우기(엔진 v16.53, 2026-11-28, FR-BT-095): `Simulator._run_once`는 `_run_once_pass`를 감싼다. 루프는 목표 비중만 정하고 정수 주 체결은 vectorbt가 하므로, 편입한 (행, 종목) 중 매수 체결이 없는 칸이 있으면 직전 회차 `pf.value()`를 `nav_hint`로 넘겨 다시 돌리고 루프가 `목표 비중 × nav_hint[i] < 체결가 × (1+매수 수수료)`인 후보를 건너뛴다(최대 `UNAFFORDABLE_MAX_ROUNDS`=3회, 건너뛴 후보가 없으면 중단). v16.56.0(2026-12-02): 참고값 회차 뒤 남은 미체결 중 그 회차 실제 자산으로도 1주를 못 사는 칸이 없으면(`_any_unaffordable` — 현금 부족 등 다른 사유) 더 돌지 않는다 — 줄지 않는 미체결로 상한까지 전체 시뮬레이션을 반복하던 비용(KOSDAQ 전체·비중 조정 리밸런싱 시뮬레이션 18초→8초, 이 수렴 판정만의 효과). 같은 버전에서 `_run_orders`는 주문 칸이 있는 종목(목표비중이 한 번이라도 NaN이 아닌 열)만으로 vectorbt 체결을 돌리고, 주문 기록의 `col`을 원래 번호로 되돌려 `pf.replace(wrapper=전체, close=전체, order_records=…)`로 전체 칸 결과를 만든다 — 결과 불변(회귀 `tests/test_run_orders_column_prune.py`), 체결 충격 슬리피지 행렬도 같은 칸만 자른다. 실측 1,835종목 중 주문 종목 ≈520, 체결 1회 4.6→0.46초.
>
> 보유 기간 옮겨 적기(프롬프트 8.25, FR-STR-093): `PortfolioSpec.hold_period_days`·`min_hold_period_days`와 보유 경로 `PatchOp.value`는 `models._normalize_hold_span`이 "60d"·"2w"·"3m"·"1y"를 거래일 정수로 바꾼다.
>
> 기업 행위 소급 조정(2026-11-28, FR-BT-096): `engine/corporate_action_adjust.readjust`가 parquet 가격 열의 연속성을 데이터 단계에서 고친다 — 엔진 `DataLoader._sanitize_corporate_actions`(불러올 때, 하루 +60%/-45% 밖만)의 앞단. 일일 갱신 `scripts/sync_data._readjust_new_corporate_actions`(새 봉 구간만)와 일괄 `backend/scripts/readjust_corporate_actions.py`(dry-run 기본, `--apply`는 프로덕션 전용)가 쓴다.
> 변동성 돌파 체결(엔진 v16.46, 2026-11-05, FR-BT-092): 위험 설정 `volatility_breakout_k`. `backtest_engine.py`가 시가 체결(next_open·시가 기준)이 아니면 경고와 함께 키를 빼고, 매수 조건이 없으면 진입 패널을 거래 가능 마스크로 채운다(이후 유니버스·유동성 마스크는 그대로). `simulator.py` 조건 루프(Step 3)가 후보마다 '시가 + 전일 고저폭 × k'에 그날 고가가 닿았는지 보고 돌파가로 체결가를 덮고(지정가와 같은 셀 체결가 덮어쓰기), 진입 즉시 이월 청산(`pending_exit`)으로 예약해 다음 거래 가능일 Step 0이 시가에 방출한다. 순수 리밸런싱 경로로 가지 않도록 `loop_only`에 포함한다. 해석 레인(인터프리터·컴파일러·디컴파일러) 배선은 없다 — 연구노트 계산(`scripts/research_classic_techniques.py`)만 쓴다.
    └── 조건을 평이한 문장으로 옮겨 적어 보여주고 항목마다 expresses(yes/no/unclear)·
        describes(moving_average/bollinger/new_high_breakout/intraday/other 등) enum을 받음 →
        결정론은 enum 소속만: new_high_breakout=신고가 오분류 교정, 분명한 no=다른 설정 문구
        제거(25자 상한 안내). planner-first 대기와 겹치게 메인 스레드에서 호출, unclear·실패=
        판정 없음(교정·제거 안 함). 어휘 정규식 4종 대체(2026-09-17, 칸 분류 질문은 9B 회귀로 폐기)
    ▼
StrategyIntent (interpreter/models.py, schema_version 1.0)
    ├── intent Enum(CREATE/MODIFY/EXPLAIN/…/UNSUPPORTED/NON_STRATEGY)
    ├── 조건별 factor/operator/value/unit/source_text + value_source
    │   (USER_PROVIDED/…/SYSTEM_RECOMMENDED/MISSING — 추천값≠확정값 분리)
    └── unsupported_features / clarification_questions / confidence
        (status·missing_fields·assumptions는 LLM에 요구하지 않는다 — 검증 계층이
         재판정·재산출하는 죽은 채널이라 2026-07-30 프롬프트에서 제거)
    ▼
검증 계층 (validation/pipeline.py — confidence가 높아도 생략하지 않음)
    ├── Capability: IndicatorRegistry(registry/indicator_registry.py)가 지원 여부 최종
    │   판정(SUPPORTED/PARTIALLY_SUPPORTED/UNSUPPORTED). 미지원은 조용한 대체 금지,
    │   대체 지표는 suggested_fixes로 명시 제안만. factor를 canonical ID로 정규화.
    ├── Parameter: 임계값·파라미터 범위(Registry ParamSpec) 검증
    ├── Conflict: AND 구간 공집합(PER≤10 ∧ PER≥20), 단기≥장기, 보유기간<리밸런싱 등
    └── Completeness: 누락 필수값 → 되묻기 질문 생성(Registry 추천값 제시, 최대 3개/턴).
        사용자가 말하지 않은 값을 조용히 확정하지 않는다.
    ▼
국내 ETF 상품 복구 (primary._recover_kr_etf_product — KR 레인, 검증 전)
    └── "S&P500 ETF"·"나스닥 ETF"는 국내 상장 상품이다(명부 52·33개). 120B가 상품 키워드 칸을
        비우거나(symbols로 보냄·소실) 시장을 US_ETF로 내는 흔들림을, planner-first가 뽑은 ETF
        표현에서 자산 표지를 뗀 키워드(universe_pit.etf_theme_keyword — 국내 ETF 명부에 걸릴
        때만)로 채우고 markets=["ETF"]로 맞춘다. 인터프리터 etf_theme 우선·표현 둘 이상은 불개입
    ▼
국내 관련주 테마 복구 (primary._recover_kr_theme_group — KR 생성 턴, 2026-10-21)
    └── 사용자 지시: '미국' 시장을 명시하지 않은 관련주는 국내에서 찾는다. 인터프리터가 markets를
        미국 토큰만으로 냈어도, planner-first 표현이 범주 접미('관련주', has_group_suffix)를 달고
        국내 테마 상장사 조회(found+companies)에 걸리면 미국 시장 명시 판정
        (interpreter/us_market_explicit_check.py — LLM, 사용자 문장+대상 표현 → US_EXPLICIT/
        NOT_SPECIFIED)을 한 번 묻고 NOT_SPECIFIED일 때만 markets를 비운다("스페이스x 관련주" →
        국내 '스페이스X' 14곳). 표현이 '미국'/'US'로 시작하면 판정 없이 명시. 판정 실패=복구 없음.
        수정 턴은 시장 범위 판정(patch_scope_check.market_patch_scope_verdict)이 같은 일을 한다
    ▼
지역 격리 가드 (primary._kr_region_us_market_refusal / _us_region_kr_market_refusal — 컴파일 전)
    ├── KR 레인(ko): 미국 시장 대상이면 전략을 만들지 않고 거절 되묻기("죄송합니다. 현재 저는
    │   한국 주식시장만 지원하고 있습니다" + 국내 전환 제안). 근거 셋 = ① markets ∩ US_MARKETS
    │   ② registry가 미국 티커로 푼 지정 종목 ③ 못 푼 표현의 상장 시장 LLM 판정
    │   (interpreter/market_region_check.py — 입력은 LLM이 뽑은 짧은 문자열, KR/US/OTHER/UNKNOWN
    │   enum, 실패·모름=거절 없음). ③이 필요한 이유: "S&P500 ETF"가 markets=["ETF"](한국 ETF)
    │   + symbols 미해석으로 조립돼 미국 요청이 국내 전략으로 새던 2026-09-21 실측
    │   planner-first 관찰값(미국 시장 코드·미국 티커)도 ①②의 근거. ETF 상품 표현은 ③에
    │   올리지 않는다 — 국내 상장 상품이다(아래 복구)
    └── /us 레인(en): 한국 시장 명시면 같은 자리에서 거울 거절(2026-08-26)
        두 가드는 표시 언어로 배타적이며, 수정 레인도 패치 적용 전 같은 판정을 거친다
    ▼
Strategy Compiler (compiler/strategy_compiler.py) — 검증 READY만 컴파일(Fail Fast)
    └── StrategyIntent → ParsedStrategy(기존 내부 DSL, 결정론 매핑만) → 기존 파이프라인 합류
```

- **대화 상태**: conversation/strategy_draft.py(StrategyDraftState + DraftStore) —
  다중 턴 초안 유지, MODIFY는 JSON Patch(conversation/patch_applier.py, 경로·스키마 검증) 적용.
- **Shadow Mode**: `STRATEGY_INTERPRETER_MODE=shadow`면 main.py 초기 파스 경로에서
  신규 파이프라인을 백그라운드 스레드로 병행 실행(비차단), 기존 룰 파스와의 field diff를
  `backend/logs/strategy_interpreter_shadow.jsonl`(관측성 계약: llm_raw_output·
  validation_*·compiler_output·field_diff·latency_ms)에 기록. 사용자 응답은 기존 결과만.
- **Primary Mode (Phase 2)**: `STRATEGY_INTERPRETER_MODE=primary`면 초기 파스를
  인터프리터 파이프라인이 담당(strategy_conversation/primary.py::run_primary_parse):
  READY→전체 컴파일, NEEDS_CLARIFICATION→**미확정 조건 제외 부분 컴파일**(compile_partial —
  조용한 기본값 확정 금지)+되묻기 질문·추천값 칩을 기존 clarification 채널
  (clarification_question/suggestions)로 전달 — 칩("영업이익률 10% 이상")은 클릭 시 일반
  수정 메시지로 재전송돼 기존 modify 결정적 병합이 조건을 채운다(condition_builder와 동일한
  무상태 패턴). LLM/JSON 복구 실패·비전략 intent·컴파일 실패는 기존 규칙 파서 하이브리드로
  폴백. 대화 상태(프론트 previous_parsed 소유)는 기존 구조 유지.
  검증 리포트의 LLM 자체 질문은 결정론 missing_fields와 교차 확인된 것만 채택(4B 잉여 질문
  노이즈 차단), runtime.interpreter 메타(model/repairs/latency/status)로 관측.
- **Primary Modify (Phase 2 후속, 2026-07-17)**: primary 모드에서 수정 요청도 인터프리터가
  우선 처리(primary.py::run_primary_modification): Decompiler(compiler/strategy_decompiler.py)가
  ParsedStrategy→StrategySpec 역매핑으로 기존 전략을 draft로 주입 → LLM은 **patches(JSON
  Patch)만** 출력(전체 전략 재출력은 필드 소실 위험이라 불수락) → patch_applier 적용 →
  검증 READY일 때만 재컴파일. 안전장치(전부 결정론): ① **라운드트립 가드** — decompile→
  재compile(+이월)이 원본과 다르면 표현 불가 전략(macd zero 등)이므로 이관 거부
  (rsi rebound는 2026-10-06부터 `technical.rsi crosses_above/below`로 왕복 — FR-STR-019dd),
  ② description·execution_timing·entry_filters는 StrategySpec 밖이라 원본 이월 보존,
  ③ 잘못된 patch(예: "/entry_conditions" 전체 remove — 과잉 삭제)는 스키마 검증이 거부.
  모든 거부는 기존 하이브리드 수정 경로 폴백. coach 맥락 리스크 귀속은 기존 위치 유지.
  (구 clarification_for_add 원문 정규식 가드는 2026-08-02 Agent Architecture Audit로
  제거 — 값 없는 조건 추가는 validate_intent→validate_completeness가 인터프리터의
  구조화 출력으로 이미 동일하게 잡는다. PROJECT_PLAN.md 해당 항목 참고.)
  LLM 연산자 토큰 드리프트('"operator":">="'→'"operator">="')는
  output_repair의 멱등 구문 복구가 처리.
  예외(2026-07-17): CLARIFY_STRATEGY(패치 없음)+clarification_questions가 있으면, 폴백해
  질문을 버리는 대신 전략을 그대로 유지한 채 질문을 clarification 채널로 전달한다
  (mode=primary_modify_clarify) — 폴백된 기존 수정 LLM이 무변경 전략을 정상 응답처럼
  반환해 질문이 사라지던 사고 방지(FR-SA-002c-4의 백엔드 2차 방어선).
  패치 없이 EXPLAIN_INDICATOR거나 unsupported_features만 보고된 경우도 침묵 폴백하지
  않는다 — EXPLAIN_INDICATOR(인터프리터 LLM 라벨)면 /query/general과 동일
  생성기(generate_general_answer)로 실제 설명을 notices로 답하고(primary_modify_explain,
  2026-07-19), 아니면 미반영 안내(primary_modify_unsupported). 같은 사고의 2차 —
  인터프리터가 질문 대신 unsupported_features=["PBR 개념 설명 요청"]로 보고한 실측 대응.
  프롬프트 1.2는 개념 설명 질문을 EXPLAIN_INDICATOR로 계약(unsupported_features 금지).
  질문 판정에 쓰던 원문 결정적 cue(is_definition_question 등)는 계약이 금지한 원문 의도
  분류라 제거했다(2026-07-26, nl_interpretation_contract § 11-4) — 라벨 드리프트는
  프롬프트 규칙 10 소관.
  **패치 환각 게이트(출처 대조)**: 인터프리터 패치는 `_patch_provenance_supported`가
  거른다 — ① LLM이 `PatchOp.source_text`로 인용한 원문 조각의 실재(표기 정규화 후 포함),
  ② 패치 수치와 입력 수치의 대조(단위 환산 포함), ③ 지정 종목의 해석 가능성(마스터 조회).
  셋 다 근거가 없으면 환각으로 거부하고 전략 유지+미해석 안내(QA 20-3). 과거의 필드별
  한국어 어휘 큐 스캔(_PATCH_FIELD_CUES)은 발화 어휘 스캔이라 폐기(§ 3-1 (b), 2026-07-26).
  **거부 사유가 ③(종목 해석 실패)이면 안내가 갈린다(2026-08-29)**: 값이 발화에 그대로
  실재하는 이름이면 모델이 지어냈을 수 없으므로(구 사명·미등록·오타) '전략 변경으로
  해석하지 못했다' 대신 **그 이름을 못 찾았다**고 알린다(`_unresolvable_symbol_names` —
  LLM 출력과 원문의 포함 대조일 뿐 의미 해석이 아니다). 전략은 여전히 무변경이며 이름을
  임의로 다른 종목으로 치환하지 않는다. 반대로 **구 사명이 해석에 성공한 경우**에는 이름이 바뀌었다는
  사실을 안내한다(`_renamed_symbol_notices`, 생성·수정 두 레인 공통) — 요약 카드는 현재 등록명만
  보여주므로 조용한 정본 치환은 사용자에게 다른 종목으로 보인다.
  **판정 단위는 필드가 아니라 조건 하나다(2026-07-31)**: 같은 조건 객체를 겨냥한 형제
  패치(`/entry_conditions/0/{factor,operator,value}`)는 지표를 통째로 갈아끼우는 **한
  덩어리의 수정**이라 `_patch_group_key`로 묶어 함께 판정한다 — 그룹 안에 출처가 확인된
  패치가 하나라도 있으면 전부 수락한다(근거 없는 그룹은 그대로 거부). 필드 단위로 따로
  판정하면 인용이 한 글자 어긋난 패치만 거부돼 `ma_crossover <= 50`처럼 **LLM이 제안한
  적 없는 상태**가 만들어지고, 검증이 연산자 오류로 폴백해 요청이 통째로 사라진다.
  factor가 교체된 조건에 남는 이전 지표의 파라미터는 `patch_applier._drop_stale_parameters`가
  registry 기준으로 떨어낸다(LLM 출력에 대한 결정론 정규화 — § 3-2).
  **해석 권한 역전(2026-07-26, `STRATEGY_MODIFY_INTERPRETER_MODE`)**: 수정 경로의 최초
  해석자를 결정론에서 LLM으로 뒤집었다. 기본값 `llm_first`는 인터프리터만 호출하며
  결정론 fast-path(`_modify_rule_based`, 원문 정규식)를 **상담하지 않는다**(2026-07-26
  § 11-4 — LLM의 되묻기·설명이 그대로 전달되고, 미해석은 None 폴백으로 호출부 소관).
  `fast_path_first` 롤백 분기는 2026-10-13 제거했다. 과거 설정값도 `llm_first`로
  정규화하며 수정 실패를 레거시 `_modify_rule_based`로 재해석하지 않는다.
  전환 근거: 얕은 결정론(문자열 cue 차감)이 최초 해석자이면서 동시에 **실패시킬 권한**을
  가진 구조가, 프론트 칩이 심은 `metric:"roe"`(정본 `roe_or_gpa`) 오염 하나로 이후 모든
  수정 요청을 HTTP 500으로 죽이는 영구 교착을 만들었다(2026-07-26 사고).
  **레이어 권한 계약**: 해석 파이프라인의 어떤 레이어도 요청을 실패시킬 수 없다. 반환값은
  "처리했음" 또는 "내 소관 아님(다음 레이어로)"뿐이며, **예외는 "내 소관 아님"으로 강등**
  한다. 이 문단의 fast-path 실패 격리 설명은 2026-07-26 당시의 이관 이력이다.
  모든 해석 레이어가 실패하면 500이 아니라 기존 clarification 채널로 되묻는다
  (`main._interpretation_failure_result` — 기존 전략 보존 + 예시 칩 +
  `clarification_priority="interpretation_failed"`). **500/503은 인프라 장애 전용**이다
  (LLM 연결 실패 → 503 유지).
  또한 primary 경로(초기 파스·수정 모두)는 컴파일 후
  `_override_explicit_dates`가 명시적 백테스트 날짜를 결정적으로 덮어쓴다(레거시
  `_apply_prompt_overrides`와 동형) — 오늘 날짜를 모르는 모델이 과거 연도를 미래로 오판해
  종료일을 누락하던 사고("2020년 1월~2025년 12월" → "2020~"만 표시) 방지. 인터프리터
  프롬프트도 오늘 날짜를 매 요청 주입하고 날짜 규칙을 계약한다(PROMPT_VERSION 1.1).
- **평가**: evaluation/(parse_cases.json 34케이스 — 동일의미 이표현·모호·누락·부정·수정·
  미지원·충돌·비정형) + `python -m strategy_conversation.evaluation.evaluator [--legacy]`.
  핵심 지표: false assumption rate, missing detection recall, 미지원 오판율.
- **마이그레이션 단계**: Phase 1 Shadow(현재) → Phase 2 LLM primary + 규칙 파서 폴백 →
  Phase 3 자연어 해석용 Regex/어휘집 제거(Registry·Validator·Compiler는 유지).

### 4.2.2 Tool 레이어 (backend/strategy_conversation/tools/ — Planner→Tool→Responder 전환 Phase 1)

전략 생성을 장기적으로 **Planner → Tool/Engine → Responder** 구조로 전환하기 위한
도구 경계. 기존 서비스를 타입드 입출력 계약(pydantic — 형식 검증만, 의미 판단 없음)을
가진 이름 있는 도구로 등록하고, 고정 파이프라인(primary.py)이 이 경계를 통해 호출한다
(동작 변화 0). 이후 Phase에서 mini-planner(테마/유니버스 해석 구간 한정, 스텝 상한+
고정 파이프라인 폴백+shadow 비교)가 같은 카탈로그를 소비한다.

| 도구 | 위임 대상 | deterministic |
|---|---|---|
| `kg_resolve_sector` | engine/knowledge_graph.resolve_sector_from_text | ✅ |
| `kg_theme_companies` | engine/knowledge_graph.theme_backtest_companies | ✅ |
| `ground_term` | engine/term_grounding.resolve_sector (검색·LLM, chat 주입 필수) | ❌ |
| `resolve_universe` | registry/universe_resolver (sectors+symbols) | ✅ |
| `lookup_capabilities` | registry/capability_registry 정본 상수 | ✅ |
| `validate_intent` | validation/pipeline.run_validation | ✅ |
| `compile_strategy` | compiler(compile_strategy/compile_partial, `partial` 플래그) | ✅ |

`kg_theme_companies`(백테스트 유니버스 확정 뷰)는 직접 상장사 엣지가 없어 **개념 1홉
폴백으로만** 채워진 목록에 앵커 기준 근거 게이트를 건다 — 관계 원장(kg_research)에
(앵커, 종목) 근거가 있거나, 앵커 정본 섹터가 경유 이웃 개념 중 하나와 일치해야 한다.
통과분이 없으면 미해석(None)으로 돌려 THEME_NOT_FOUND 되묻기로 종결한다('베트남' 사고
2026-08-29: 뉴스 동시언급으로 이어진 데이터센터의 종목 2곳이 베트남 관련주로 확정됐다).
조회 레인의 `theme_listed_companies` 폴백은 불변이다. 상세는 `docs/knowledge_graph.md`
「개념 1홉 폴백 — 백테스트 유니버스 승격에는 앵커 기준 근거가 필요하다」.

- 경계 규칙: 도메인 예외(StrategyCompileError 등)는 전파(폴백 판단은 호출부 소관),
  `ToolError`는 계약 위반(미등록 이름·입출력 형식)에만. 입출력 검증은 base.py::call 단일
  진입점이 수행한다.
- `run_backtest` 도구는 planner가 실제 소비할 Phase에서 추가한다(현재 소비자 없음 — YAGNI).

**Phase 2 — Responder 계약 + 출력 관문 (response/)**: Responder는 구조화된 결과
(StrategyIntent·ValidationReport·notices·되묻기)만 입력으로 받아 서술한다(원문 해석 금지 —
`response/__init__.py` 계약). 사용자에게 나가는 자유 텍스트(notices·되묻기 질문·칩)는
`response/output_guard.py::finalize_user_response`를 반드시 통과한다 — primary.py의 반환
6곳(초기 파스 1+수정 5)이 배선점이며, planner가 도입돼도 이 관문은 우회 불가가 계약이다.
관문은 결정론 정규식 문장 제거: 종목 행동 지시·확정 수익(stock_analysis/guardrails.py의
`_FORBIDDEN` 정본 공유)+전략 대화 고유 위반(전략 추천·우열 판단·시장 전망·성과 기대·보장).
'추천' 단어 자체는 금지가 아니다 — 시스템이 추천을 **하는** 문장만 제거하고 거절 안내
("'종목 추천' 조건은 지원되지 않아요")와 면책 문구('보장하지 않습니다')는 보존한다.
위반 없는 텍스트는 원문 그대로(무변형), 제거 발생 시 warning 로그로 관측한다.

**Phase 3 — Mini-Planner (planner/, 기본 off)**: 테마/유니버스 해석 구간 한정 동적 도구
계획. 지식그래프 조회 2종(kg_resolve_sector·kg_theme_companies)은 판단이 필요 없는 결정적
조회라 LLM 턴 없이 **사전 관찰**로 실행하고 관찰이 해석을 주면 LLM 0턴 종료, 검색 학습
성공 후 테마 재조회·종료도 결정론 절차다. LLM(인터프리터와 같은
`STRATEGY_INTERPRETER_MODEL` 슬롯)의 결정은 '검색(ground_term)할 가치가 있는 표현인가 vs
사용자에게 되물을 것인가'와 되묻기 질문 작성뿐이다. 도구명을 action 필드에 쓴 LLM 출력은
표기 정규화로 복구한다(원문 해석 아님 — 계약 § 판정 기준). 안전
계약은 전부 결정론: ① 화이트리스트 3종(kg_resolve_sector·kg_theme_companies·ground_term)만
② 스텝 예산(`STRATEGY_PLANNER_MAX_STEPS` 기본 6, 상한 8 클램프)·동일 호출 반복(루프) 즉시
실패 — 단 검색 학습(ground_term) 후 kg_theme_companies 재조회는 루프가 아니다(학습이 테마
앵커를 새로 만들 수 있어 고정 체인의 학습→재시도와 같은 계약) ③ **finish의
sector·companies는 LLM 주장값이 아니라 도구 관찰값에서만 채택**(근거
없는 finish는 거부 — 지어내기 구조 차단) ④ planner가 만든 되묻기 질문도 출력 관문 통과
⑤ 실패는 전부 None → 고정 파이프라인 폴백(planner는 단독 실패 지점이 될 수 없다).
운영: `STRATEGY_PLANNER_MODE=off(기본)/shadow/primary` — shadow는 `run_primary_parse`에서
고정 체인이 해석 못 한 업종 표현이 있을 때 백그라운드 스레드로만 실행, JSONL
(`logs/strategy_planner_shadow.jsonl`: outcome/steps/baseline_sector/latency) 기록.
primary(2026-07-26 배치 A/B 판정 근거 dev 승격)는 미해석 표현 구간을
`_resolve_sector_terms_planner_primary`가 담당 — planner 결과의 적용은 고정 체인과 같은
결정론 경로(apply_theme_companies→_merge_learned_sector→상장사 반영)를 재사용하고,
planner 실패(None)·예외는 표현 단위로 고정 체인 폴백. dev=primary(.env),
prod=미설정(off).

**Phase 4 — DAG Planner (planner/dag*.py, 기본 off)**: 대화 턴 전체를 Action DAG로
계획한다(계약 정본: `docs/planner_dag_contract.md`). Planner LLM의 **유일한 출력은
DAG(JSON)**이고 실행은 전부 결정론 러너다: `dag.py`가 구조 검증(비순환·id 고유·도구
화이트리스트 8종(검색 학습 ground_term 제외 — 2026-10-13)·노드 예산·done 노드 불변·finish→compile_strategy→validate_intent
의존 사슬 강제)과 ready 스케줄링을, `dag_planner.py`가 턴 루프(발행→검증→ready
실행 가능 도구 전이 실행→관찰 제시)를 담당한다. ask 노드는 새 관찰이 없는 턴에만
하나 표면화하며(관찰이 질문을 불필요하게 만들 수 있어 LLM에 수정 1턴), 질문은 출력
관문(output_guard)을 통과한다. 동일 도구+인자는 한 번만 실행(관찰 재사용),
CONCEPT 분류 뒤 후보 조회→(후보 0개면) KG 업종·테마 조회와 단일 정확 후보의 테마 재조회는
결정론 에필로그(관찰 enum·후보 수로 다음 걸음이 정해지는 절차 — LLM은 관찰을 한 번에 보고
질문·종결만 정한다, 2026-10-13: 한 턴 한 도구로 예산 4턴에서 끊기던 TurnBudgetExhausted 해소),
확정값(sector·companies)은 도구 관찰값에서만 채택한다. **검색 학습(ground_term)은 하지 않는다** —
해석 전이라 시장 문맥이 없어 엉성한 구절을 공유 어휘집에 써 넣었다(2026-10-11 오염 4건, 삭제·
백업). 학습은 해석 뒤 시장 문맥이 정해진 정상 경로(term-in 체인·mini_planner, US는 공시 그라운딩)만. **채택 규칙은 planner가 어떤 노드를 계획했는지와 무관하게 고정
체인과 동일하다** — 개념 표현에 업종 근사(sector) 관찰만 있어도 병합 전에
apply_theme_companies로 테마 상장사를 한 번 더 결정론 조회해 있으면 그쪽을 채택한다
(2026-08-24 '블랙핑크' 사고: 학습된 업종 근사가 kg_resolve_sector에 히트하자 9B가 테마
조회 노드를 생략한 턴에서 '관련주'가 업종 전체(미디어/엔터)로 확정됐다 — 같은 표현이
직전 턴에는 테마 11곳으로 해석됐으므로 계획의 비결정성이 유니버스 의미를 바꾼 것). validate_intent·compile_strategy는 DAG 구조상 허용하되 러너
보유 intent 상태가 필요해 shadow 단계에선 실행하지 않는다(primary 승격 시 배선).
모든 실패(JSON 파싱·계약 위반·도구 장애·턴 예산 `STRATEGY_DAG_PLANNER_MAX_TURNS`
소진·무진전 동일 발행)는 None → 기존 파이프라인이 그대로 담당. 9B 실측 교정:
done 노드 재발행 생략은 위반이 아니라 러너 보유 사본 병합(표기 정규화), 닫는 괄호
누락 JSON은 결정론 괄호 균형 보정, 공유 chat max_tokens=4096 명시. 운영:
`STRATEGY_DAG_PLANNER_MODE=off(기본)/shadow/primary` — shadow는 `run_primary_parse`
진입부에서 백그라운드 스레드로만 실행, JSONL(`logs/strategy_dag_planner_shadow.jsonl`)
기록. primary(2026-07-27 사용자 결정, dev)는 초기 파스의 되묻기 질문·칩을
`_dag_planner_clarification`이 대체(`_dag_state_summary`로 확정값 전달해 재질문 방지,
sector_unresolved 우선순위 질문은 불가침)하고 `clarification_priority="dag_planner"`
마커로 프론트 explicit 게이트의 고정 칩 삼킴을 막는다(프론트 수정 0 — 기존 우선순위
채널 재사용). planner 실패는 기존 고정 질문 유지 폴백. prod=off.

**planner는 칩을 만들지 않는다(2026-08-07)**: planner가 발행한 칩은 소비자가 없다 —
`primary._bound_ask_with_slot_fallback`이 **항상** 슬롯 SOT(`engine.strategy_slots`)의 정본
칩으로 교체하고(2026-08-02 사용자 결정: 모든 옵션 칩은 하드코딩 정본이어야 지원을 확신할
수 있다), 유니버스 범위 ask의 칩도 planner가 아니라 도구 관찰의 후보 표기를 쓴다
(`_planner_scope_ask`). 소비 경로 3곳(`_planner_condition_ask`·`_dag_planner_clarification`·
`_replan_next_question`)이 전부 그 교체 함수로 수렴한다. 정본 칩의 필드는 topic 라벨로
고르되, 라벨을 공유하는 리스크 슬롯(손절·익절)은 `strategy_slots.ask_field_for_topic`이 State
(parsed·`declined_fields`)에서 아직 비어 있는 첫 필드를 고른다(2026-09-14 — 손절을 말한 뒤 익절
질문에 손절 칩이 붙던 결함). 거부 가능 칸은 손절·익절·리밸런싱·매도 조건(`exit`, 2026-11-15)이며,
수정 패치 적용(`patch_applier`)은 잘못된 경로의 '안 함' 신고를 `/declined`로 옮기고 인용과 함께 비운
거부 가능 칸을 declined로 기록한다. 같은 키를 두 번 쓴 패치 객체는 `output_repair`가 JSON 구조로
판별해 LLM에 되돌려 1회 재생성한다. 그래서 system 프롬프트에서 칩
생성 요구를 **뺐다** — 출력 계약·예시·유니버스별 디테일 전부. `DagNode.chips` 필드는
유지한다(변칙 출력 호환, 버리는 판단은 하류 결정론 게이트 소유).

동일 프롬프트 실측: planner 생성 **971 → 438토큰(-55%)**, 최대 발행 752 → 184토큰(생성
상한 512에 더는 걸리지 않는다). 컴파일 산출물은 동일하고, 범위 되묻기(`보안주` →
칩 `['보안주(물리)','보안주(정보)']`)와 슬롯 칩 값 결속(`손절 -10%` → `stop_loss_pct: 10`)
모두 그대로다.

**질문 문구·표시의 단일 정본(2026-08-16 사용자 지시)**: 칩뿐 아니라 **질문 문장 자체**도
슬롯 SOT(`engine.strategy_slots`)가 authoring한다. 이전에는 같은 유니버스 질문이 네 벌
(정본 표 / 프론트 `backtestReadiness.SLOT_PROMPTS` / 빌더 `next_question` / 렌더 직전
치환표 `makeBuilderQuestionFriendly`)로 갈려 문구도 칩 수도 서로 달랐고, 치환표 때문에
**표에 적힌 문구가 화면 문구가 아니었다**. 지금은 표가 최종 문구를 그대로 담고, 프론트는
정본이 생성한 픽스처(`scripts/export_slot_prompts.py` → `__fixtures__/slot-prompts.json`)만
읽으며, 치환표는 정본 밖 질문의 "…빠져 있습니다." 도입부 제거만 남았다. 표시도 하나로
모았다 — 빌더 질문이 되묻기 채널(`clarification`)로 나가 게이트 질문과 **같은 박스 카드**로
그려진다(하단 고정·'대화 종료' 포함). 칩 어휘도 하나다 — 다만 정본 칩을 빌더 정규식에 **다시 통과시키지 않는다**: 표기가 겹쳐
오분류되고('MACD 골든크로스 매수'→golden_cross), 가려내려면 어휘를 계속 덧붙이게 된다
(대원칙 1이 금지하는 방향). 칩=값 결속 계약대로 클릭은 발행 시 정해진 값을 적용한다
(`strategy_builder._ENTRY_CHIP_PATCHES` / 프론트 `deterministicConditionFlow`), 두 결속은
같은 전략이 되도록 맞춘다. 빌더 상태가 표현할 수 없는 칩(PER·ROE)은 자유 서술 진입
규칙으로 넘겨 파서 레인이 처리한다. 상세: SRS FR-STR-019w.

**리밸런싱 후보는 매수 조건이 정한다(2026-08-18, FR-BT-066, 엔진 v16.3)**: 매수 조건이 있는
전략은 리밸런싱을 켜도 커스텀 루프로 실행된다 — 리밸런싱일이 아닌 날의 매수 신호도 빈 자리만큼
담고 매도 신호도 그대로 청산하며, 리밸런싱일에는 그날 조건 충족 종목 중에서 다시 구성한다(미충족
보유 편출, 비중 리셋 없음 — 경고 고지). 순수 랭킹 전략(선정=진입)만 달력 회전(순수 경로)이다.
랭킹을 말하지 않은 전략에서 후보가 빈 자리를 넘는 날은 최근 60거래일 수익률 높은 순으로 우선
담고 넘친 날이 있었으면 결과에 고지한다(종전 저PBR·고ROE 블렌드 폴백 폐지). 같은 날 '종목 선정
기준'을 리밸런싱 뒤 필수 슬롯으로 되묻는 설계를 넣었다가 폐기했다 — 후보는 매수 조건이 정하므로
별도 기준을 모든 리밸런싱 전략에 묻는 것은 그림과 어긋난다(사용자 결정). 진행 골격은 8칸 그대로.

**생성 상한 + 잘린 꼬리 제거(2026-08-07)**: 아래 '한 걸음' 계약은 프롬프트라 확률적이라,
실측 4회 중 1회는 8슬롯 골격을 재발행했다(792·752·681토큰). planner-first 턴에는
`max_tokens=_PLANNER_FIRST_MAX_TOKENS(512)`로 상한을 걸어 그 낭비를 자른다 — 계약대로면
~160토큰, 유니버스 해석 사슬이 긴 경우도 관측 최대 ~460토큰이라 정상 발행은 걸리지 않는다.
State가 있는 턴은 남은 골격을 다 발행해야 하므로 4096 그대로.

상한에 걸려 잘리면 마지막 노드가 필드 절반만 담긴 채 남는다. `_drop_incomplete_nodes`가
완전한 노드만 남기고 사라진 노드를 가리키는 의존까지 떼어낸다 — 그대로 두면 계약 위반으로
계획 전체가 폴백되고 **이미 끝난 유니버스 해석 관찰까지 함께 버려진다**(2026-08-02 감사에서
턴 예산 부족이 테마 60곳을 2곳으로 줄인 것과 같은 손실). 이 함수는 러너 보유 done 노드
id(`known_ids`)를 받아야 한다 — LLM은 done 재발행을 생략해도 되므로, 빠뜨리면 재발행을
생략한 턴의 ask가 통째로 사라진다(구현 중 실제로 깨뜨렸고 기존 회귀 테스트가 잡았다).

동일 프롬프트 실측: planner 3차 발행 752 → 512토큰, 컴파일 산출물(진입·청산·종목 수·
리밸런싱·손절·익절·섹터) **전부 동일**.

**병렬 요청 — 원문만 보는 호출은 동시에(2026-09-17)**: `primary.run_primary_parse`는
OpenRouter 레인에서 planner-first와 조건 구절 나열(`condition_recall.extract_condition_phrases`)을
워커 풀(`_start_parallel`, contextvar 복사)로 보내고 인터프리터를 본 스레드에서 돌린다. 셋 다
사용자 원문만 입력으로 받으므로 LLM 입출력은 순차와 같고, planner 결과 적용·구절 대조·기간
회수(1차 해석 결과가 필요)·업종 해석은 인터프리터 뒤에 순차와 같은 순서로 합친다. 로컬·폴백
Ollama 레인은 순차 유지(한 슬롯 줄서기 + 인터프리터 프리픽스 캐시 축출). 실측 턴 중앙
9.55→4.91초. 롤백 `STRATEGY_PARALLEL_PARSE=off`. 아래 "인터프리터보다 먼저 돈다"는 순차 레인
기준이며, 병렬 레인에서도 planner-first가 인터프리터 출력을 보지 않는다는 전제(State 없음)는
그대로다.

**계획 범위 — State 없는 턴은 한 걸음만(2026-08-07 지연 감사)**: planner-first(Phase 5)는
인터프리터보다 **먼저** 돌아 `state_summary`가 없다(`primary._plan_first`). filled_slots가
비면 러너의 채워진-슬롯 건너뛰기 루프가 돌지 않으므로 표면화되는 것은 **준비된 첫 ask
하나**뿐이고, 함께 발행된 나머지 슬롯 ask와 validate/compile/finish 꼬리는 즉시 폐기된다
(그마저도 파스 후 `_is_filled_slot_topic`·`detect_incomplete_backtest_conditions` 게이트가
최종 판정). 그래서 system 프롬프트가 이 턴에는 "해석 도구 + ask 하나"까지만 계획하도록
계약한다 — 실측으로 planner 생성량 553~682 → 163토큰. 9B는 규칙보다 먼저 본 **예시의
형태**를 베끼므로 축약 예시가 전체 골격 예시보다 앞에 와야 한다(순서를 되돌리면 3/3이
골격 발행으로 회귀). 계약은 확률적이라 일부 턴은 여전히 골격을 낸다 — 결정론 게이트가
최종 권한이라는 계약은 그대로다. 회귀 `tests/test_dag_planner.py`.

**분류로 종결된 유니버스는 재제시 턴 생략(2026-09-16 호출 수 감사)**: State 없는 턴에서
실행된 도구가 `classify_universe`뿐이고 판정이 전부 MARKET·SECTOR·SINGLE_STOCK·ETF·
NOT_UNIVERSE면 러너는 관찰을 LLM에 다시 제시하지 않고 `outcome="universe_settled"`로
종결한다(`dag_planner._universe_settled_by_classification`). 그 턴의 산출은 조건 슬롯 ask뿐인데
planner-first ask는 파스 뒤 결정론 게이트가 공백을 인정할 때만 채택되고 칩은 슬롯 정본에서
붙으므로, 생략해도 결정론 질문 레인이 같은 슬롯을 묻는다(9/14~16 트레이스: 638턴 중 채택
8턴). 요청당 LLM 호출 5→4. CONCEPT(후보 조회·KG·검색 체인)과 State가 있는 칩 재계획 턴은
종전대로 재제시한다. `_planner_first_ask`는 사유 `universe_settled`로 구분해 남긴다.

**수치 누락 재요청 폐지 → 체크리스트 선주입(2026-08-07)**: 입력 수치가 출력에 없으면
(`recall_validator.find_unreflected_numbers` — 크기 대조만, 어느 필드인지는 판단하지 않는다)
예전에는 LLM에 재생성을 요청했다. 전수 실측으로 **폐지**했다.

| 재요청 62건 | |
|---|---|
| 아무것도 못 고침 | **45건** (47%는 1차와 바이트 동일 — temperature=0) |
| 진짜 구제 | 3건 (`RSI 30 이하에서 매수`가 조건을 통째로 비운 경우 등) |
| **훼손** | 3건 (`PER/PBR 낮은 편`의 의도적 되묻기를 "월 1회"의 유령 숫자 1로 덮어 PER≤1·PBR≤1) |
| 판정 불가 | 11건 |
| 누적 비용 | **2,445초** (중앙값 42.5초) |

품질은 본전인데 파스 턴마다 LLM 호출이 하나 더 붙었다. 재요청이 1차보다 더 알던 정보는
**'어느 수치가 빠졌나' 목록 하나뿐**인데 그 목록은 출력 없이 **입력만으로** 계산되므로,
두 번째 호출 대신 **첫 호출 프롬프트**로 옮겼다(`input_number_labels` →
`prompts._number_checklist`). 각 수치는 셋 중 하나여야 한다는 계약을 함께 준다 — ① 필드에
반영, ② 표현 불가면 `unsupported_features`, ③ 값이 아닌 표현(서수 '1차', 횟수 '월 1회',
그룹 번호 '1그룹')이면 무시. 나열만 결정론이고 귀속은 전부 LLM이다.

체크리스트가 재요청보다 나은 구조적 이유: 재요청은 맥락 없는 숫자('1')만 받아 채울 곳을
지어냈지만, 1차는 같은 숫자를 **문맥 안에서**("월 1회 리밸런싱") 본다. 실측으로 위 훼손
사례가 재현되지 않고 PER·PBR은 `pending_conditions`(값 대기)로 정상 처리된다.

탐지 자체는 남는다 — 소비자는 아래 '근거 없는 기간' 비우기와 진단 로그 둘뿐이다.
스키마 복구 재시도(`build_repair_prompt`)는 별개이며 그대로다.

**근거 없는 기간은 확정하지 않는다**: 재요청 후에도 남은 미반영 수치가 있으면
`drop_ungrounded_condition_periods`가 조건의 기간 파라미터(period/short_period/
long_period/lookback_period) 중 **입력 어떤 수치로도 환산되지 않는 값**을 비운다(값을 만들어
채우지 않는다 — 되묻기는 completeness_validator가 registry 기본값을 권장값으로 달아 낸다).
사고: "60일 신고가"에 9B가 `lookback_period=252`를 냈고(프롬프트 5-1의 '52주=252' 예시
오적용) 재요청도 같은 값을 반복해, 검증 READY·미지원 0으로 사용자가 말한 적 없는 252가
조용히 확정됐다. 오탐 방지 두 조건: 단위 환산은 `_candidates`가 흡수하므로 '52주→252'는
걸리지 않고, **LLM이 그 조건에 스스로 붙인 source_text에 미반영 수치가 있을 때만** 비운다
(기간 없는 '골든크로스'의 시스템 정본 5/20은 인용에 숫자가 없어 대상이 아니다).

**남은 격차**: "A 조건 뒤 N거래일 안에 B" 같은 **순차 조건**은 엔진에 개념이 없고 감지기도
없다 — 위 사고의 "5거래일 안에"는 지금도 `unsupported_features` 없이 조용히 사라진다.

**로컬 러너는 오래 띄워 두면 느려진다(2026-08-07 실측)**: 같은 코드·같은 경합에서 생성
처리량이 **12~15 tok/s → 35 tok/s**로 회복됐는데, 그 사이 바뀐 것은 llama-server 러너
프로세스가 교체된 것뿐이다(Chrome+WindowServer는 155~162%로 동일). 4일 이상 떠 있던 러너가
원인이었고 브라우저 경합은 아니었다 — 파싱이 갑자기 느려지면 **`/api/ps`의 러너 가동 시간을
먼저 보고 재시작**한다. 턴당 호출 고정 비용이 경합 시 24~41초, 건강할 때 3초로 갈린다.

**지연 예산 사슬**: 파스 한 턴의 비용은 프롬프트 길이가 아니라 **생성 토큰 수 ÷ 그 시각의
LLM 처리량**이다(입력은 llama-server 프롬프트 캐시가 6개까지 보존해 prefill이 0에 수렴).
한 턴 생성량은 LLM 3회 800~1,000토큰이라 소요가 머신 상태에 정비례한다 — 실측
2026-08-07: 동일 요청이 11 tok/s에서 65초, 4 tok/s에서 300초. 예산은
**프록시 240초 ⊃ per-call 180초(`_LLM_CALL_TIMEOUT_S`) + 후행 검증 90초
(`_DEFERRED_VALIDATION_MAX_WAIT_S`)**로 맞춘다. 옛 120초 예산에서는 파싱이 끝났는데도
프록시가 먼저 끊어 사용자에게 "aborted due to timeout"이 나갔다.

**해석 자기 검증 에이전트 (planner/verify_agent.py, 기본 off — 2026-11-13)**: 고정 파이프라인이
만든 전략(검증 통과본)을 LLM이 요청 문장과 다시 대조해 **말했는데 빠진 칸**을 도구 루프로
채운다. 위치는 `run_primary_parse`의 `validate_intent` 뒤·컴파일 앞, 한국 생성 턴 한정이다
(수정 턴·US 미적용). 매 턴 LLM이 JSON 액션 하나를 낸다 — `lookup`(신규 도구
`lookup_indicator`: LLM이 뽑은 지표 표현 → 정본 factor ID·연산자·파라미터 이름. 액션은
`terms` 목록으로 이름마다 따로 조회하고, 같은 이름을 나눠 쓰는 변형 지표까지 돌려주며, 빈 결과에는
정해진 사유 문장을 싣는다 — 2026-11-16),
`patch`(인용+JSON Patch로 채우기 시도), `finish`(종료+concerns). 2026-11-16부터 한국 레인의
수정 턴(`_run_primary_modification_once`, 검증 통과 뒤·컴파일 앞)에도 돌며, 그 턴이 지운 조건·비운
칸은 `blocked`·`blocked_paths`로 막는다. concerns 가운데 숫자 한 칸이고 인용 관문을 통과한 것은
`VerifyOutcome.corrections`로 돌려주고, 호출부(`primary._value_check_ask`)가 현재값·요청값 두 칩을
값에 결속한 확인 질문으로 낸다(값은 고치지 않는다). 같은 행동의 반복은 한 번 사유를 돌려주고 잇는다.
해석 경로의 실패는 `primary._note_failure`가 라벨로 남기고, `_self_repairing`이 거부된 출력과 사유를
인터프리터에 한 번 돌려준 뒤(`output_repair.build_downstream_repair_prompt`), 그래도 실패하면
`main._interpretation_failure_result`가 라벨로 안내 문구를 고른다. 러너가 채우기 시도를
복사본에 적용해 `validate_intent`를 다시 돌리고 수락·거절 사유를 다음 턴 관찰로 돌려준다
(거절을 읽고 고쳐 다시 시도하는 루프). 안전 계약은 전부 결정론: ① **채우기만** — 값이 있던
칸의 교체·삭제는 거절하고 LLM이 틀렸다고 본 칸은 concerns로 Trace에만 남긴다(두 번째 LLM이
맞는 값을 뒤집은 2026-10-23 실측 때문) ② 인용은 요청 문장에 그대로 있어야 한다 ③ 패치 값의
숫자는 인용에 적힌 숫자만(말하지 않은 값·환산값은 비워 두고 완결성 검증이 묻는다) ④ 경로는
조건·리스크·포트폴리오·백테스트 칸만(유니버스는 planner 소유) ⑤ 같은 턴의 앞 단계가 빼거나
보류한 조건은 재삽입 불가 ⑥ 재검증에서 오류·미지원이 늘면 거절 ⑦ 스텝 예산
(`STRATEGY_VERIFY_AGENT_MAX_STEPS` 기본 5, 상한 8)·동일 액션 반복·형식 위반 즉시 종료 — 그때까지
수락된 채우기만 남고 없으면 원래 결과 그대로. 운영: `STRATEGY_VERIFY_AGENT_MODE=off(기본)/primary`
— 로컬 dev만 primary(사용자 결정으로 shadow 관측 생략), prod=off. 실측(nemotron-3.5-super-vl,
일부러 칸을 지운 해석본 5건): 손절+매도 조건 누락 4턴 3.0초·재무 조건 누락 3턴 4.0초 채움,
누락 없음 2턴 0.8초 무변경, 틀린 값은 교체 거절 후 concerns 기록. 예시 81 게이트·되묻기 하니스는
미실행이다.

**인터프리터 설정 옮겨 적기 형태 (interpreter/prompts.py `_compact_shape`, 기본 off — 2026-11-13)**:
해석 시간의 대부분은 출력 토큰이고(8글자 요청도 624토큰), 그 태반이 설정 칸(universe 부가 칸·
portfolio·risk_management·backtest·시장 필터 등)의 null 뼈대다. 뼈대를 지우면 모델이 그 칸을
잊는다(09-17 빈 키 생략 기각; 11-13 칸을 줄인 작은 형태 탐침에서 수수료 소실 2/2·국면 필터
오배치 2/2, 자기 신고 칸 사용 0/14). 그래서 칸 목록은 형태 안에 **차림표**(`setting_paths()`)로
남기고, 출력은 말한 설정만 `settings: [{path, value, source_texts}]`로 옮겨 적게 한다(인용은 목록 —
같은 설정을 다른 말로 또 말한 구절은 그 줄의 인용에 붙는다. 같은 경로에 다른 값이 오면 위반). 조건·랭킹·
핵심 유니버스 칸은 종전 형태 그대로다. `output_repair.expand_settings_form`이 결정론으로 전체
형태 JSON으로 편다(LLM 출력의 형식 변환): 차림표의 경로만, 인용이 요청 문장에 실재할 때만,
null 값은 '말하지 않음'. 위반은 고치지 않고 보고하며 `StrategyInterpreter._interpret`가 전체
형태로 한 번 다시 받는다(해석 실패도 같다). 생성 턴 한정(수정 턴은 patches 출력이라 무관),
`STRATEGY_INTERPRETER_SETTINGS_FORM=on`일 때만. 진행 단계 표시는 설정 섹션 키가 출력에 없어
리스크·포트폴리오 단계 전환이 덜 뜬다. 실측(nemotron-3.5-super-vl, 예시 82개 인터프리터 직접
대조, 전체 형태 2회=노이즈 바닥): 호출 중앙 5.35→2.4초, 출력 2,325→799자, 스키마 실패 0,
인용 위반(→재요청 대상) 2/82. 전체 형태끼리 20/82가 서로 달랐고 새 형태가 둘 다와 다른 것은
19/82 — 그중 전체 형태가 안정적이던 4건을 3회 재표본하니 3건은 노이즈, 1건은 재현되는 결함
(같은 종목 수를 두 번 말한 문장의 둘째 구절을 `portfolio.max_weight_percent`에 적음 2/3,
전체 형태 0/3). 결함 수리 시도(같은 날): 같은 path를 두 줄 적는 견본은 5/5 그대로여서 기각, 인용을 목록으로
바꾸자 순차 재표본 5/5 정상(4회는 그 구절을 값 null 줄로 적어 무시됨, 1회는 인용에 병합).
다만 바꾼 형태로 82개를 3병렬로 다시 돌린 대조에서 같은 예시가 1회 다시 틀렸고(누적 5/6 정상),
'반도체 ETF 60일선 위 보유'가 종목 수·손절을 잃는 결과가 병렬 실행에서만 2/2 나왔다(순차 3/3 정상, 추가 6회는
한도 소진 시각과 겹쳐 어느 모델의 답인지 미확인 — 원인 미규명). 바꾼 형태의 호출 중앙은 3.3초(같은 시간대 전체 형태 재측정 없음), 인용 위반 0/82.
예시 게이트(`qa_template_detect.py`, 하류 포함)·화면 전수 조사·되묻기 하니스(`qa_free_input.py`)는 미실행이다.
이 형태로 받은 해석은 Trace의 `prompt_version`에 `+settings`가 붙는다.

#### 총괄 에이전트·대화 기억·실행 가능성 점검 (2026-11-14, 로컬 dev)

`STRATEGY_ORCHESTRATOR_MODE=primary`(기본 off)이면 `/strategy/parse`의 한 턴을
`planner/orchestrator.orchestrate`가 진행한다(`main._run_nl_parse_orchestrated`). 행동은
`recall`(대화 기억 조회)·`interpret`(고정 파이프라인 전체, 한 번)·`check_feasibility`(남은 질문이
없는 전략의 실제 백테스트 거래 수)·`finish`다. LLM이 고르는 것은 해석 전 한 번(`recall`을 먼저
할지)뿐이고, 해석 뒤는 결정론이다 — 점검할 수 있으면 점검하고 끝낸다(2026-11-16: 해석 뒤 선택을
LLM에 물었을 때 Trace 93턴 중 43턴이 `interpret`를 다시 골라 점검이 빠졌다). `recall`은 고칠 전략이
있는 턴에만 열리고(칩 클릭 턴 제외), 조회 뒤 `resolve_references`가 LLM에게 "이번 발화가 가리키는
이전 발화 조각"을 글자 그대로 받아 기록과 대조한 뒤 해석 입력에 `(앞서 한 말: "…")`로 덧붙인다 —
하류의 인용 대조가 그 조각을 근거로 인정하게 하기 위해서다(에이전트는 새 문장을 쓰지 않는다).
실행 가능성 점검(`run_feasibility`)은 600종목 초과 유니버스에서 표본 300종목(`universe_id` 없이
종목 목록만)을 먼저 돌리고, 0건일 때만 전체를 돈다(전 종목 Phase1이 종목 수에 비례해 60초를 넘긴다).
지금 부를 수 있는
행동 목록을 상태에 실어 주고, 목록 밖 출력은 즉시 종료하며, 고를 것이 하나뿐이면 LLM을 부르지
않는다. 해석을 돌리지 못한 채 끝나면 호출부가 고정 파이프라인을 돈다. 네이티브 도구 호출은
이 레인 모델에서 10회 중 4회가 빈 응답이어서 쓰지 않는다(JSON 행동 출력).
대화 기억은 `conversation/memory.py`가 앱 DB 테이블 `StrategyConversationTurn`에 초안
(`draft_id`)별로 남긴다 — 참고 기록이지 전략 상태의 정본이 아니다(정본은 에코된 ParsedStrategy와
RevisionLedger). 소유자(`userId`)는 Next 프록시의 `X-User-Id` 헤더로 받고 같은 소유자의
기록만 읽는다. 발화 원문은 3일 보관. 점검 결과는 상태 해시로 재사용한다. 거래 0건 안내는
정해진 사실 문장(`orchestrator.NO_TRADE_NOTICE`)이고 전략은 바꾸지 않는다.

### 4.2.3 관찰 계층 (backend/observability/ — LangSmith + 로컬 Trace)

Agent 실행 과정을 Trace로 남기는 **관찰 전용** 계층. 실행 경로·분기·되묻기
조건·폴백 판정·반환값·예외 전파 중 어느 것도 바꾸지 않는다. 기록처는 둘이고 독립이다:
LangSmith(외부 전송 — `LANGSMITH_TRACING`이 참이 아니면 langsmith를 import조차 하지
않는 기본 off)와 **로컬 레코더**(`local_trace.py` — 같은 정보를 콘솔 `[AGENT-TRACE]`
트리(key = value 컬럼)와 `backend/logs/agent_traces/YYYY-MM-DD.jsonl`로. 외부 전송이
없어 기본 on, `AGENT_TRACE_LOCAL=0`으로 끔. FR-OBS-002). 둘 다 꺼져 있으면 span은
완전한 no-op이다.

계측은 **기존 단일 통로 7곳만** 감싼다(계측을 코드 전반에 흩지 않는다):

| 계층 | chokepoint | 방식 |
|---|---|---|
| Trace 루트 | `main.py::_run_nl_parse` | 본체를 `_run_nl_parse_traced`로 두고 래퍼가 span만 연다 |
| Tool | `tools/base.py::call` | 도구 전부가 이 함수를 지난다 |
| LLM | `interpreter/llm_strategy_interpreter.py::_default_ollama_chat` | 공유 `ChatFn` 계약(interpreter·dag_planner·mini_planner·term_grounding 공통) |
| Planner | `planner/dag_planner.py::plan_strategy_dag` | 본체를 `_plan_strategy_dag`로 분리 |
| Interpreter | `StrategyInterpreter.interpret` | 본체를 `_interpret`으로 분리 |
| 분류 Trace 루트 | `api/intent_routes.py::classify_query` | 라벨·근거·`workflow_effect`·인식 종목을 출력으로 남긴다 |
| 일반 지식 답변 | `api/intent_routes.py::generate_general_answer` | `root=False` — 전략 레인 백스톱에서 불리면 그 Trace에 붙고, `/query/general`에서는 자기 레코드로 방출 |

**분류·일반답변 레인을 계측하는 이유**는 성능이 아니라 커버리지다. 라벨 밖 질문
(`UNKNOWN`)과 규제 게이트 라벨로 끊긴 질문이 이 레인에 쌓이는데, 어떤 발화가 거기
떨어졌는지 남지 않으면 "무엇을 못 알아듣나"를 추측으로만 논하게 된다. 조회는
`backend/scripts/report_intent_coverage.py`(읽기 전용 — 라벨 분포 + 못 알아들었거나
정형 안내로 끊긴 발화 목록).

Trace 계층: `Trace → Interpreter/Planner → (Action → Tool · State · LLM) → Responder`.
Action span과 Tool span을 분리해 "Action은 계획됐는데 도구는 안 불렸다"(`call_cache`
재사용)를 구분한다. 성능 지표(`planner_ms`/`tool_ms`/`llm_ms`/`action_count`/
`retry_count` 등)는 `span()`이 종료 시점에 누적한다 — 실행 코드는 자기 시간을 보고하지
않는다. 폴백(예외 아닌 `None` 반환)은 `trace.error(kind, ...)`로 종류를 남긴다
(`DagContractError`·`NoProgress`·`TurnBudgetExhausted` 등).

**스레드 경계가 이 계층의 핵심 함정**: langsmith는 contextvar로 부모를 찾는데
contextvar는 스레드를 건너지 않는다. shadow planner 2종과 SSE 후행 검증은
`current_parent()`를 스레드로 넘기고 `use_parent()`로 복원해야 계층이 유지된다 —
안 하면 span이 조용히 고아 Trace가 된다(회귀 테스트
`tests/test_observability_hierarchy.py`가 대조군까지 고정).

Metadata는 **파생 가능한 것만** 싣는다 — `NLParseRequest`는 무상태 에코 계약이라
`user_id`가 없고, 관찰 계층이 요청 스키마를 늘리는 것은 실행 경로 변경이므로
`user_id=None`이다. 대화는 `session_id(턴 N) == strategy_id(턴 N-1)` 사슬로 잇는다.
Cost는 self-hosted(Ollama/Modal)라 단가가 없어 싣지 않는다(토큰 수는 Ollama 응답의
`prompt_eval_count`/`eval_count`를 읽어 기록).

Dataset(`observability/dataset.py`, 21개)과 결정론 evaluator 6축
(`observability/evaluators.py` — LLM judge 없음)이 회귀 판정에 같은 Trace를 재사용한다.
Dataset에 정답 전략을 두지 않는다 — **되묻기는 실패가 아니라 정상 동작**이라
정답을 못 박으면 계약을 어기는 쪽이 통과한다.

상세: [`docs/observability.md`](observability.md)

### 4.3 백테스트 엔진 파이프라인

> **실행 장소 (2026-08-31~)**: 사용자 실행 경로(`POST /backtest`, `/strategy/backtest-stream`,
> `/optimize`, `/walk-forward`, `/walk-forward/stream`)는 `backend/backtest_executor.py`가
> 디스패치한다 — prod는 `BACKTEST_EXECUTOR=modal`로 **Modal 서버리스 CPU 워커**
> (`modal_backtest.py` — 단일 실행 8코어, 최적화/워크포워드 잡 16코어)에서 실행하고,
> 로컬 dev·테스트·가상매매는 종전대로 인프로세스다. `/walk-forward/stream`은 워커 SSE를
> 백엔드가 그대로 통과시킨다(이벤트 형식 동일, 연결 종료 = 협조적 취소). 원격 실패는 로컬로
> 재시도하지 않는다. 워크포워드 요청의 `backtest_dates`(표시 중 결과의 거래일)는 `modal_backtest.py`
> `_wfa_kwargs`가 통과시키므로 **워커를 재배포해야** 날짜 확인 백테스트 생략이 적용된다(재배포 전에는
> 종전 폴백). 결과 동일성은
> `scripts/qa_backtest_modal_equivalence.py`(단일 실행 전수 + `--jobs` 픽스처)로 보증한다.
>
> **단일 백테스트 = 박스 우선, 넘치면 Modal (2026-09-17)**: `/backtest`·`/strategy/backtest-stream`은
> 박스 실행 칸(`BACKTEST_LOCAL_SLOTS`, 기본 0)이 비어 있으면 박스 인프로세스로, 다 차 있으면 기다리지
> 않고 워커로 보낸다(Modal = 박스가 바쁠 때의 백업, 사용자 결정). 칸마다 엔진 인스턴스를 따로 쓴다
> (엔진이 실행별 `self.warnings`를 인스턴스에 둔다). 최적화·워크포워드 잡은 원격이면 항상 워커다.
> 박스 실측(Contabo 8c/24GB, `BACKTEST_PHASE1_WORKERS=3`): ETF 3Y 3.5GB·37s, KOSPI200 5Y 7.6GB·39s,
> KOSPI200 full 15.5GB, 전체시장 5Y 16.2GB, 전체시장 full은 20GB 초과 실패(원격 워커 16GB에서도 실패).
> 워커 7개는 메모리만 2배(7.6→14.2GB)이고 속도는 같아 3으로 고정한다. 앱이 ~2GB를 쓰므로 prod는 1칸
> (`BACKTEST_LOCAL_SLOTS=1`)이고, 폭주 대비로 백엔드 컨테이너에 `BACKEND_MEM_LIMIT`(19g)를 건다 —
> 호스트 OOM 킬러가 postgres·web을 고르는 대신 백엔드만 죽고 restart된다. 두 장소를 섞는 전제는
> **같은 엔진 커밋**이다(워커 배포는 CI 밖 수동).
> 원격 호출은 `follow_redirects=True` — Modal 웹 엔드포인트는 150초를 넘기면 결과 대신 303(결과 조회
> URL)을 준다(2026-09-17 사고: ETF 1270종목 콜드 168s가 "원격 백테스트 워커 HTTP 303"으로 실패).
>
> **자원 부족 실패는 사용자 문구로**(2026-09-18): 예외 문자열이 스트림 error 이벤트·500 detail에 그대로
> 실리므로 내부 이름을 쓰지 않는다 — 정본은 `engine/phase1_pool.RESOURCE_EXHAUSTED_MESSAGE`("요청 범위가
> 너무 커서…기간을 줄이거나 종목 범위를 좁혀 주세요")이고 Phase1 워커 중단·WFA 창 프로세스 중단이 함께 쓴다.
> 본체가 커널에 죽으면 문구조차 못 내므로(컨테이너가 통째로 죽고 자동매매도 재시작) `engine/memory_guard.py`가
> 박스 실행 중 cgroup의 익명 메모리(anon — `memory.current`는 페이지 캐시를 포함해 신호가 못 된다)를 0.25초마다
> 보고 한계의 `BACKTEST_MEMORY_GUARD_PCT`(기본 0.9)에 닿으면 Phase1 워커를 정리한 뒤 실행 스레드에 같은 예외를
> 심는다. 실측: 스왑이 있는 운영 조건에서는 문구가 나가고, 스왑을 막으면 커널이 먼저 이겨 문구 없이 죽는다.

```
BacktestEngine.run_backtest(request)
│
├── Phase 1: 데이터 로드
│   └── DataLoader.load_symbol_data()
│       ├── data/ohlcv/{symbol}.parquet 읽기 (Polars)
│       ├── in-memory 캐싱 (_cache dict)
│       ├── 재무 지표 enrichment (ROE, EPS, BPS 병합)
│       └── preprocess_data(): 수정주가/오류프린트 정규화 — 한국 종목 전용(sanitize_corporate_actions,
│           ±30% 가격제한 전제). 미국 종목은 phase1·벤치마크가 끈다(실제 갭을 과거에서 지우는 룩어헤드 방지).
│           시계열 끝 8봉의 하락 점프(정리매매)와 그 뒤 봉은 오류프린트 보간·역조정 모두 하지 않는다(v16.47)
│           └── 배당 재투자 토탈리턴 보정 (engine/dividends.py) — **기본 ON**(options.total_return,
│               기본 True; False면 가격리턴 호환). 전략·벤치마크 양쪽 동일 적용(비교 일관성).
│               dividends 컬럼 없으면 no-op. 컬럼 백필: scripts/backfill_dividends.py
│               (KIS 예탁원 배당 API, face_val 액면분할 역조정)
│
├── Phase 2: 지표 계산
│   └── IndicatorEngine.calculate()
│       ├── MA (5/10/20/60/120일), RSI, MACD, Bollinger Bands
│       ├── Stochastic, CCI, ADX, Volume Spike, Breakout
│       └── StockDataFrame / pandas-ta 활용
│
├── Phase 3: AI 모델 프리로드 (필요 시)
│   └── entry/exit 조건에 ai_model / ai_drop_model 있을 때
│
├── Phase 4: 신호 생성
│   └── SignalEngine.generate_signals()
│       ├── _eval_vec(): 조건 하나 → boolean ndarray (전체 시계열)
│       ├── Signal 조건들: group.logic (OR/AND)으로 결합
│       ├── Filter 조건들: 항상 AND 결합
│       └── 최종: signal_result AND filter_result
│
├── Phase 5: 포트폴리오 시뮬레이션
│   └── Simulator.run()
│       ├── 달력 기준 리밸런싱 라우팅 (rebalance_mode 판정 — compute_rebalance_dates)
│       │   ├── 순수 리밸런싱(봉중간 리스크 없음) → _run_target_rebalance()
│       │   │   └── VectorBT Portfolio.from_orders(size_type='targetpercent') — 목표비중 reconstitution, 비중 리셋 O
│       │   └── 리밸런싱 + 봉중간 리스크 혼재 / 일반 전략 → 커스텀 루프 + Portfolio.from_signals()
│       ├── 리스크 관리 (커스텀 루프):
│       │   ├── StopLoss / TakeProfit: 당일 close 감지 → 당일 close 청산
│       │   ├── TrailingStop: peak_price[] 배열로 추적
│       │   ├── MaxHoldingDays: 보유 기간 초과 시 청산
│       │   ├── Rebalance dropout: 리밸런싱일에 목표 집합 밖 보유 매도, 빈 슬롯 신규 편입
│       │   └── 손절 종목 대체 편입(v16.12, FR-BT-011b): 순위 회전에서 손절 종목은 그 기간 목표에서 빠지고 리밸런싱일 랭킹 다음 순위가 채움
│       ├── Ranking: rank_df로 후보 재정렬 (모멘텀 return / 변동성 volatility / 재무 팩터 cid / 복합 순위 합산 composite+ranking_components(FR-BT-063) / 레거시 PBR·ROE 블렌드)
│       ├── Position Limiting: 최대 동시 포지션 수 제한
│       └── Liquidity Check: 거래대금 기준 필터
│
├── Phase 5.5: 벤치마크 선택·로드 (BacktestEngine.benchmark_for_universe)
│   ├── universe_id의 시장 토큰 → kosdaq·kosdaq150 단독=KODEX KOSDAQ 150 /
│   │   kospi 포함(혼합 포함)=KODEX 코스피 / 그 외(kospi200·etf)=KODEX 200
│   ├── universe_id가 비었으면(지정 종목·테마 유니버스는 strategy_converter가
│   │   None으로 지운다) 보유 심볼의 실제 시장 다수결로 판정
│   │   (universe_pit.dominant_market) — 판정 불가(ETF 등)면 KODEX 200
│   └── 상장 이전 구간·분배금 비대칭은 경고 채널로 공시 (FR-BT-020c/020d)
│
└── Phase 6: 결과 계산 및 직렬화
    └── ResultHandler
        ├── 연환산 기준(v12.0, 단일 SOT): ResultHandler.time_base()
        │   ├── 연수 = 달력 경과일 ÷ 365.25 (봉 수 ÷ 252는 CAGR을 ~2% 과대계상)
        │   └── 연환산 계수 = √246 (KRX 실측 연 246.5거래일), 표준편차는 ddof=1
        ├── 수익률: Total Return, CAGR(1년 미만도 연환산 + 경고), Buy&Hold Return
        ├── 위험: Max Drawdown, Volatility, Sharpe, Sortino, Kelly
        ├── 거래: Win Rate, Profit Factor, Trade Count
        │   └── 정의되지 않는 값은 null: 손실 0건 → profitFactor(=∞),
        │       승·패 한쪽 표본 없음 → kelly. 0으로 채우면 최악 성적으로 뒤집힌다
        ├── 월별/연도별 수익률 분해
        ├── Per-Asset 통계 (종목별 수익률 — cagr은 totalReturn과 같은 분모로 연환산)
        ├── 벤치마크 곡선: 지수 미존재 구간은 채우지 않고 null
        │   (v11.0 이전 .bfill()은 초기자본에서 평탄한 가짜 선을 그렸다)
        └── benchmark_partial: 벤치마크가 구간 일부만 덮으면 True
            → 화면이 초과수익률(총수익률 차이 %p)을 내지 않는 근거
```

**Simulator 핵심 설계 원칙:**
- 체결 시점: 기본·권장은 `next_open`(신호 bar 다음날 시가 체결, 룩어헤드 없음). `same_close`는 당일 종가 신호를 당일 종가에 체결하는 비현실적 모드 — 엔진이 결과에 룩어헤드 경고를 자동 첨부(연구용). 대화 레인 어휘 `current_close`는 엔진 입구에서 `same_close`로 정규화한다(미정규화 시 어느 분기에도 안 걸려 당일 **시가** 체결·경고 누락 — 2026-09-13 수리). 독립 엔진(backtrader) 교차검증으로 `next_open` 체결 일치 확인됨
- 신호 후 N거래일 지연 체결(v16.9.0, FR-BT-069): `execution_delay_days`(options → risk, 기본 1)가 next_open 분기의 shift 폭이다 — 엔진이 신호·랭킹·유효 마스크·유동성·시총 마스크를 N일 shift하고(`shift(signal_delay)`), phase1 강제청산 신호는 마지막 봉의 N봉 앞에 둔다. 리스크 청산은 보호 주문이라 지연하지 않는다(감지 다음 거래일 시가). same_close에 1 초과 값은 옵션 입구(`_resolve_signal_delay`)가 거절한다
- 리스크 종료: 당일 close 감지 → `exits_values[i]`에 당일 close 주입 (현실적 일봉 시뮬레이션)
- 벡터화 Step 순서 고정: **Step1 퇴장처리 → Step2 리스크 평가/주입 → Rebalance(목표 집합 재구성/탈락 매도) → Step3 진입처리**
- 같은 날 매도+매수(리밸런싱 reconstitution)가 겹칠 때는 부기(active_mask/active_count/peak_price)도 즉시 갱신해야 한다 — 그렇지 않으면 빈 슬롯이 "아직 점유 중"으로 보여 신규 편입이 영구 차단되는 고스트 포지션 버그가 발생한다
- 달력 기준 리밸런싱: `compute_rebalance_dates()`로 주기별 첫 거래일 판정 → 봉중간 리스크 유무로 `from_orders(targetpercent)` / `from_signals` reconstitution 경로를 자동 분기 (하이브리드 라우팅)
- 랭킹 lookback 패널 입력(v16.12, FR-BT-013b): 창 종가 패널 `raw_price_df`(가용성·상장·상폐 판정)와 별도로 phase1이 창 경계 준비물(`window_boundary_prep`: 워밍업 포함 종가 `warm_close` + 창 직전 N+1봉)을 싣고(세션 캐시에도 함께 보관, 키에 signal_delay), 엔진이 `rank_price_df`로 수익률·변동성·초과수익률 패널을 계산한다. next_open N일 shift는 창 직전 N거래일(`_pre_dates`, phase1 `symbol_signals`의 `pre` 패키지)을 앞에 붙여 민 뒤 창만 남긴다(`_delay_to_window` — 신호·순위·유동성·시총 마스크) — 창 첫날(첫 리밸런싱일)도 창 중간과 같은 규칙으로 체결된다
- 지표 기준점(v16.12, FR-BT-013c): `equity[0]`은 첫 거래일 종가 평가액이라 첫날 체결이 있으면 초기자본과 다르다 — 결과는 `initialCapital`을 동봉하고, 최대낙폭·낙폭 기간·회복계수·비교표 낙폭/샤프·워크포워드 연결·몬테카를로·벤치마크 첫날 수익률은 초기자본을 기준점으로 계산한다(`ResultHandler.anchored_equity`)
- 리밸런싱 체결 타이밍 불변식: `next_open`이면 엔진(backtest_engine)이 신호·랭킹을 이미 1일 shift해 넘기므로(row i = 전일 종가 정보 = 체결일), 시뮬레이터는 추가 shift 없이 편입·편출 모두 **리밸런싱일 당일**(그 주기 첫 거래일 시가)에 체결한다. 두 경로(순수/루프)의 체결일이 같아야 하며, 리스크 청산(당일 intraday 정보 기반 → 다음 시가 체결)과는 타이밍 근거가 다르다 — 회귀: `test_simulator_ranking.py::test_next_open_rebalance_fills_on_rebalance_day_*`

### 4.4 가상매매 엔진 (`engine/virtual_trader.py`)

**예약 주문 큐(2026-09-14, FR-VM-075)**: `risk.execution_delay_days>1`(next_open)이면 전략 신호(진입·매도·리밸런싱 편출)는 즉시 집행 대신 `VirtualScheduledOrder`에 예약되고(`engine/virtual_scheduled_orders.py`, 계좌·종목·방향당 1건 멱등), signalDate 뒤 delayDays-1 거래 세션이 지난 첫 집행 창에서 시장가 집행된다(놓치면 이월, 집행 시 보유·슬롯·현금·상장 상태 재검사, 전략 변경=CANCELLED). 리스크·강제청산은 큐를 거치지 않는다. 루프 순서: 3.5 예약 → 4 리스크 → 4.5 상장 상태 → 4.7 만기 예약 집행(매도 먼저) → 5 즉시 집행 → 6 지정가.

```
VirtualTrader (비동기 루프, FastAPI 메인 스레드 분리)
│
├── 장 개장 (한국 계좌 09:00 KST · 미국 계좌 09:30 ET) — entry 신호 평가 → 매수 주문
├── 정시 새로고침 — exit 신호 확인 → 청산 주문
└── 장 마감 (한국 계좌 15:30 KST · 미국 계좌 정규장 종료 분 ET, 조기 종료 반영) — 최종 포지션 계산 → VirtualMarketLog 저장

계좌 통화(`VirtualAccount.currency`)가 시장 시계·거래일·집행 창의 정본이다(FR-VM-074).

거래 비용: 수수료 0.15% / 세금 0.30% / 슬리피지 0.20%
```

**신호 대상 유니버스는 화면의 모니터링 목록과 다른 값이다.** 모니터링 목록
(`VirtualMarketState.symbols`)은 표시·시세구독용으로 백테스트 상위 10종목 수준이고,
신호 평가 대상은 `resolve_live_universe`(`engine/live_signal_utils.py`)가 전략 DSL에서
매 사이클 다시 해석한다(KOSPI 832 / KOSDAQ 1756 / KOSPI200 200 / KOSDAQ150 150 등; 미국 유니버스 `sp500`·`nasdaq100`·`dow30`·`nasdaq`·`us`·`us_etf`는 `universe_pit.resolve_us_symbols`의 명부 — 백테스트와 동일). 지수
유니버스는 명부 파일(`data/kospi200-cache.json`, `data/kosdaq150-cache.json` —
`engine/kis_master.py`가 KIS 종목마스터에서 읽고 `scripts/build_index_rosters.py`가 생성)로만
해석하고, 명부가 없으면 시장 전체로 대체하지 않는다.

**백테스트는 같은 지수를 명부가 아니라 시점 기준 시총 상위 N으로 근사한다** — 정적 현재
명부 자체가 생존편향이기 때문이다(FR-VM-067). `universe_pit.parse_universe_markets`가
`(markets, index_top_n)`을 주고(kospi200→200, kosdaq150→150) 엔진이 일별 시총 순위로
자른다. 즉 **자동매매=현재 명부, 백테스트=시점 기준 근사**로 의도적으로 다르다.

과거 승자만 계속
매매하는 생존편향을 피하려는 의도적 분리이며, 시세 조회는 신호가 난 종목 ∪ 보유 ∪ 미체결로
좁혀 부하를 막는다. 해석 규칙은 FR-VM-073 — 상폐 종목 제외, 유니버스 id는 부분일치가 아닌
별칭+토큰 일치(부분일치는 `KOR_KOSPI200`을 KOSPI 전체로 넓힌다), 미인식 표기는 확대 대신 폴백.

백엔드는 `backend/db.py`(공용 앱 DB 어댑터, Supabase Postgres)를 통해서만 앱 DB에 접근한다.
Prisma `Decimal` 컬럼(`currentCash`/`initialCash`/`avgPrice` 등 금액·수량 관련 전 컬럼)은
Postgres `NUMERIC`으로 매핑되는데, psycopg가 기본적으로 이를 `decimal.Decimal`로 반환해
SQLite 시절부터 float 연산을 가정해온 백엔드 코드(`current_cash * (pct / 100)` 등)가
`TypeError`를 낸다. `db.connect()`가 커넥션 단위로 `numeric → float` 로더(`FloatLoader`)를
등록해 모든 호출부에서 float로 통일되도록 한 곳에서 처리한다 — 개별 호출부에서 `float()` 캐스팅할
필요 없음.

---

## 5. 데이터 레이어

### 5.1 Prisma 스키마 (Supabase Postgres)

```
User            — 사용자 계정 (planTier: FREE/PREMIUM)
Strategy        — 저장된 전략 정의 (id = SHA-256 canonical DSL) → BacktestResult (1:N)
BacktestHistory — 백테스트 실행 이력 + cache metadata → Strategy (N:1 optional)
                  (prompt: 원문 프롬프트 스냅샷 — 표시용 SOT, conditions/metrics와 함께 기록에 보존)
BacktestResult  — 백테스트 결과 → Strategy (N:1), Stock (N:1)
BatchRun        — 독립형 배치 실행 단위 (run_id, ranking_snapshot, logs)
                → BatchRunCandidate (1:N)
BatchRunCandidate — 배치 후보 전략 (status, metrics, error, strategyId)
Stock           — 종목 메타데이터

VirtualAccount  → VirtualMarketState (1:1)
                → VirtualOrder (1:N)
                → VirtualPosition (1:N)
VirtualOrder    — 가상 주문 (PENDING / FILLED / CANCELLED)
VirtualPosition — 현재 보유 포지션 (avgPrice, peakPrice 포함)
VirtualMarketLog — 가상매매 신호 로그

WatchlistGroup  → WatchlistSymbol (1:N)

ResearchRun     — 리서치 에이전트 런 (status, config JSON, userId)
                → ResearchCandidate (1:N)
                → ResearchEvent (1:N)
ResearchCandidate — 후보 전략 (template, dsl_hash, scores, promoted)
ResearchEvent   — SSE 이벤트 로그 (type, payload JSON)

AdviceExperience — 조언 전/후 성과, 유사 사례, 평가, reusable lesson 저장

AdminAuditLog   — 관리자 변경 작업 감사 로그 (before/after JSON, IP) — 삭제 API 없음
ChatQaLog       — 전략연구소 대화 기록 (질문·답변 한 턴 = 1행) — 삭제 API 없음
                  userId/userEmail은 기록 시점 스냅샷(FK 없음, 비로그인은 null),
                  sessionId+turnIndex로 한 대화의 순서를 복원한다
```

**Strategy 저장 규칙**
- `Strategy.id`는 surrogate key가 아니라 `strategy_id = SHA-256(canonical_strategy_dsl)` 이다.
- canonicalization은 stable JSON key ordering을 사용하고, 의미 없는 metadata를 제외한다.
- 동일 DSL이면 항상 동일 `strategy_id`가 생성되므로, 저장 중복 제거, 백테스트 캐시 키, 결과 조회 키를 하나의 식별자로 통합한다.
- Advisor memory는 `Strategy`를 insert-only로 참조한다. 같은 `strategy_id`가 이미 존재하면 사용자 저장 전략의 `name`, `description`, `settings`를 덮어쓰지 않는다.

**DB 정합성 규칙 (2026-11-17)**
- **계좌→전략은 같은 사용자끼리만**: `VirtualAccount (userId, strategyId) → Strategy (userId, id)` 복합 FK(NO ACTION). 앱도 저장 전에 소유를 확인한다(PATCH·POST가 남의·없는 전략이면 404). 전략 행을 지우려면 먼저 연결을 끊는다 — `DELETE /api/strategy?id=`가 같은 트랜잭션에서 끊고 지운다. 화면의 삭제(`/api/strategy/[id]`)는 soft delete라 영향이 없다. userId가 없는 테스트 모드 계좌는 검사하지 않는다(MATCH SIMPLE).
- **이력은 사용자보다 오래 남는다**: `PaymentOrder`·`AssetLedger` → User는 RESTRICT. 결제·원장이 있는 사용자는 하드 삭제되지 않는다(계정 삭제는 원래 soft delete). `AdviceExperience` → Strategy는 CASCADE(파생 학습 사본).
- **시장 로그는 계좌와 함께**: `VirtualMarketLog.accountId` FK(CASCADE) + `(accountId, createdAt)`·`(accountId, date)` 인덱스. `VirtualOrder`는 `(accountId, status, createdAt)` 인덱스.
- **현금은 상대 갱신만**: 주문·체결·취소는 `assetService.debitCash`(잔고 조건부 `decrement`, 부족하면 INSUFFICIENT_BALANCE)·`creditCash`(`increment`)로만 바꾼다. 파이썬 자동매매가 같은 계좌를 `"currentCash" = "currentCash" - ?`로 갱신하므로, 읽은 잔고로 절대값을 쓰면 그 변경이 지워진다. 계좌 정산(`closeAccountWithSettlement`)은 계좌 행을 `FOR UPDATE`로 잠근 뒤 읽는다.
- **대화 턴 번호**: `StrategyConversationTurn (draftId, turn)` 유니크. 충돌하면 `memory.remember`가 번호를 다시 매겨 한 번 더 쓴다.
- **RLS**: public 테이블 전체에 RLS를 켰고 정책은 없다 — Supabase Data API 역할(anon·authenticated)에게는 전부 거부다(이 역할들은 원래 public 스키마 권한도 없다). 앱은 BYPASSRLS인 테이블 소유자(`postgres`)로 붙어 영향이 없다. **새 테이블 마이그레이션에는 `ALTER TABLE ... ENABLE ROW LEVEL SECURITY`를 함께 넣는다**(자동으로 켜지지 않는다).
- **스키마 드리프트 가드**: CI가 마이그레이션을 다 적용한 테스트 DB와 `schema.prisma`를 `prisma migrate diff --exit-code`로 대조한다. 운영에 손으로 만든 테이블·스키마와 다른 FK는 여기서 걸린다 — 마이그레이션 없이 운영 DDL을 바꾸지 않는다.
- 삭제한 미사용 테이블: `BacktestRun`·`StrategyEmbedding`·`StrategyVersion`(운영 0행). `ExampleSimulationResult`는 기능은 없지만 데이터가 남아 보류.

### 5.2 데이터 파일

| 경로 | 형식 | 내용 |
|------|------|------|
| `data/ohlcv/{symbol}.parquet` | Parquet | 4052개 종목 OHLCV |
| `data/index/{KOSPI,KOSDAQ}.parquet` | Parquet | **시장지수 일봉**(date·OHLCV·source). 토스 Open API `market-indicators/*/candles` 2014-07~ 정본 + KIS `inquire-daily-indexchartprice` 1996~2014-06 보충(`backend/scripts/backfill_index_history.py`, 야간 `sync_data.py` 6단계 갱신, 미러 `mirror_data.py --index`, Modal 볼륨 `index/`). 소비자는 `engine/market_index.py`(종목→상장 시장 지수 종가 날짜 조인) → `relative_return` 지표(시장 대비 초과수익률). 벤치마크 곡선은 여전히 지수 ETF 가격(KODEX 200 등)이다. |
| `data/quarterly-earnings/` | JSON(종목별) | **분기 EPS·실적 발표일**(엔진 v16.19). DART 분기보고서의 3개월 기본주당이익(`thstrm_amount`)과 공시 접수일(`rcept_no` 앞 8자리 = 발표일)을 종목당 한 파일로 적재한다 — 4분기는 분기보고서가 없어 **연간 − 3분기 누적**으로 역산하고 발표일은 사업보고서 접수일이다(잠정실적 공시보다 늦다는 한계). 연결(CFS)/별도(OFS)는 **종목 단위로 하나만** 쓴다(섞이면 분기 차분이 실적 변화가 아니라 기준 변경을 잰다). 가용 구간은 **2016년부터**(그 이전은 API가 빈 응답). **발표일은 원공시 접수일**이다 — 재무 조회의 `rcept_no`는 정정공시가 있으면 정정본을 가리키므로(실측: 셀트리온 2016~2019 4분기가 전부 2022-05-12) 공시검색(`list.json`, 정기공시 전 버전)에서 결산월별 최초 접수일을 받아 min 클램프한다(2026-09-21, 연간 재무 `available_from` 오염과 같은 원인·수리. EPS 값은 API가 최신본만 돌려줘 정정 후 값이라는 한계). 수집 `engine/quarterly_earnings.py`, 백필 `scripts/backfill_quarterly_earnings.py`(`--repair-dates` = 기수집분 발표일 교정, 종목당 1회)(시총 큰 순·재개·`--max-calls` 한도 분할 — 종목당 연 4회, 전 종목 약 25만 회). 소비자 `engine/earnings_factor.py`. |
| `data/factor_cache/` | Parquet + JSON | **잔차 반전 시그널 사전계산 캐시**(엔진 v16.17, gitignore). `returns.parquet`(전 종목 지표 전용 일간 수익률 — 수정주가+배당 TR+기업행위 정제, 코스피 지수 달력 정렬)·`sector_returns.parquet`(섹터별 수익률 합·개수 — 자기 제외 평균의 재료)는 모든 (회귀 룩백, 누적 기간) 조합의 공통 재료, `score_60_5.parquet`은 기본 조합 원점수(float32), `meta.json`은 데이터 지문(가격 파일명·크기·mtime + 지수 파일 + 섹터 소속 + 계산식 버전). 백테스트는 **지문이 현재 데이터와 같을 때만** 캐시를 읽고, 다르면 같은 계산 함수로 그 자리에서 계산한다(재료는 원자적 write-through) — 원점수는 종목(열) 단위 독립 누적합이라 어떤 종목 묶음으로 계산해도 비트 동일(`tests/test_residual_reversal.py`). 구축 `backend/scripts/build_residual_factor_cache.py`(전 종목 약 25초, 야간 `sync_data.py` 7단계 — 지수 갱신 뒤). 소비자 `engine/residual_factor.py`. 미러·Modal 볼륨 동기화는 미배선(캐시가 없으면 온디맨드로 계산되어 결과는 같고 느려질 뿐이다). |
| `data/ohlcv-us/{symbol}.parquet` | Parquet | **미국 전 상장 보통주** OHLCV + 기본 재무(5,947종목). 한국 파케이와 **동일 컬럼·순서·dtype·단위 규약**(회귀 테스트가 강제, 한국 파일은 읽기 전용 대조에만 사용). 소스=yfinance(무료), 백필=`scripts/backfill_us_stocks.py`. 단위는 한국이 컬럼마다 다른 규약을 그대로 복제 — 억달러: market_cap·net_income·owner_net_income·ebitda·ebit·ev·revenue·`*_cf_amount`, raw USD: total_equity·capex(양수 규모)·fcf·`*_cash_flow`. `dividends`=배당락일 DPS(그 외 0, 엔진이 롤링 합으로 TTM 생성). 수준 재무=분기(기간종료+60일 반영), 성장률=연간 YoY(+90일 반영), 둘 다 15개월 stale cap. ROE는 지배주주 기준. **시총**=분할조정 주식수×종가, 주식수는 yfinance 실측(2015-10~)+SEC EDGAR companyfacts(2009~, 제출일 기준) — 최초 실측 이전은 역채움하지 않고 NaN. **외국 기업 환산**: yfinance는 주가를 달러로, 재무제표를 현지 통화로 준다(485종목·29개 통화). `financialCurrency`가 달러가 아니면 일별 환율(`<통화>=X`)로 **금액과 성장률을 모두** 달러 기준으로 환산한다 — 성장률을 현지통화로 두면 초인플레이션 통화의 가치 하락이 '성장'으로 잡혀 성장 스크리닝이 깨진다(BBAR: 페소 -32.3% vs 달러 -51.9%) — 미환산 시 TSMC PER이 31 대신 1.14로 나와 저PER 스크리닝이 저평가가 아니라 환율로 종목을 고른다. 주식수·무단위 비율(ROE·마진·부채비율)은 환산하지 않는다. 환율 이력 이전(2001~2003년 이전) 구간은 NaN. **한계**: 상폐 종목 미수록(생존편향 잔존), 법인 재등록 종목은 시총이 2015년부터. **재무 이력 확장(2026-08-25)**: yfinance 분기 재무가 최근 ~5분기뿐이라 TTM 팩터가 약 3개월치였던 것을 SEC EDGAR companyfacts XBRL로 2009~부터 재구축(`scripts/backfill_us_fundamentals_edgar.py`, 4,971종목 갱신 — yfinance 재무제표 모양 어댑터로 기존 지표 정의·룩어헤드 규약 재사용, YTD 차분 분기화, 개념 우선순위 병합, 비USD·CEF류는 기존값 유지). TTM 팩터 2012~ 커버리지 80~90%. 12주 전량 재수집이 파케이를 다시 쓰면 이력이 사라지므로 `scheduler_us.py`가 재수집 직후 재적용을 강제한다(실패 시 마커 차단) |
| `data/us-stocks.json` | JSON | 미국 주식(S&P 500) 마스터 — symbol/name/market(거래소)/sector/industry(GICS), 유니버스 SOT=Wikipedia S&P 500 |
| `data/us-etf-master.json` | JSON | 미국 대표 ETF 31종 마스터(지수·섹터 SPDR·산업·테마·배당·자산) — 카탈로그 정본은 `scripts/backfill_us_etf.py`의 CATALOG 상수, 파케이는 `data/ohlcv-us/`에 개별주와 동일 스키마(재무 컬럼 NaN — ETF 재무 불가 계약). 일일 증분은 `scheduler_us.py`가 개별주 뒤에 실행 |
| `data/us-term-lexicon.json` | JSON | 미국 테마어·회사 앵커 학습 원장 — `engine/us_term_grounding.py`가 SEC 공시 전문검색으로 학습한 표현 → 구성 티커(verified/pending, 근거 공시 URL). 키는 테마=정규화 표기, 회사 앵커=`related:<티커>`(`kind: company_related`·`anchor`). US 지식그래프가 학습 오버레이로 합성(verified만) — 테마는 `learned:` 노드로 별칭 색인에 들어가고(우선순위 시드 > 카탈로그 > 학습), 회사 앵커는 `related:` 노드로 색인에서 제외돼 앵커 티커로만 조회된다. 런타임 생성물이라 검색이 처음 성공한 뒤부터 존재한다 |
| `data/us-index-membership.json` | JSON | 미국 지수 **현행** 구성종목 — S&P500(위키 503)·나스닥100(나스닥 공식 API 102)·다우30(stockanalysis.com 30). 편입/편출 이력(PIT)은 무료 소스 부재로 미수집(파일에 명시) — US 지수 유니버스는 이 명부 기준이며 엔진이 생존편향·현행 명부 경고를 남긴다. 수집기 `scripts/backfill_us_index_membership.py`(정상 범위 Fail-Fast), 12주 전량 재수집 주기에 함께 갱신 |
| `data/fundamentals/` | JSON/CSV | ROE, EPS, BPS, 부채비율 |
| `data/korea-stocks.json` | JSON | 종목명, 코드, 시장, 섹터 (현재 상장 — 섹터 SOT). 종목명=KRX KIND **공식 회사명**, 일일 스케줄러(+기동 시)가 `backend/scripts/refresh_stock_names.py`로 이름만 제자리 갱신(출처=DART corpCode.xml corp_name — KIND와 전 종목 일치, 박스 IP는 KIND 403 차단 / 대상=종목 마스터 현재 상장분, 사명 변경 반영, 섹터·영문명 보존, 옛 이름은 `stock-name-history.json`에 사건 기록). 소비자(`symbol_resolver`·`getStockNameMap`)는 파일 변경 시각을 따라 재로드 |
| `data/stock-name-history.json` | JSON | 국내 종목 **사명 변경 이력**과 구 사명 별칭(`formerNames`: 구 사명 → 종목코드). KRX 월별 전종목 스냅샷(MDCSTAT01501, 2000-01~)을 대조해 같은 코드의 이름이 바뀐 지점을 관측한 것 — `backend/scripts/build_stock_name_history.py`(KRX_ID/PW 필요, 스냅샷 캐시=data/cache/krx-name-snapshots/, `--rebuild-only`는 무통신 재집계). 모호한 이름은 등재하지 않는다: 지금 다른 상장사가 쓰는 이름·두 코드가 나눠 쓴 이름(상폐 포함)·3자 미만. 일일 종목명 갱신이 관측한 사명 변경(`observedOn` 보유)도 여기에 쌓이며 스냅샷 재집계가 보존한다. registry(`symbol_resolver.known_aliases`)가 통칭과 함께 매칭 인덱스에 넣어 '가장 긴 이름 우선'으로 해석한다 |
| `data/stock-master.json` | JSON | PIT 종목 마스터(상장폐지 포함, 생존편향 제거) + 상폐 종목 industry/sector 백필(`backend/scripts/backfill_delisted_sectors.py`, 재빌드는 `build_stock_master.py`) |
| `data/etf-master.json` | JSON | ETF 유니버스 마스터(FDR ETF/KR ∩ 로컬 OHLCV + 상폐 백필 병합, `backend/scripts/build_etf_master.py`) — 상폐 미백필 상태에서만 엔진이 생존편향 경고 |
| `data/etf-delisted.json` | JSON | 상폐 ETF 멤버십(`backend/scripts/backfill_delisted_etf.py` — KRX Open API 승인 또는 KRX_ID/PW 필요, 일별 캐시=data/cache/krx-etf-daily/) |
| `data/kospi200-cache.json` | JSON | KOSPI200 종목 목록 캐시 |
| `data/index-membership/{kospi200,kosdaq150}.json` | JSON | **지수 구성종목의 시점별 명단**(2026-09-21, 사용자 결정: 새로 받은 명단이 정본이고 과거 백테스트에는 그 시점 명단이 필요하다). 첫 스냅샷 + 변경 이력(편입·편출)이라 어느 날짜의 명단이든 재구성된다(`engine/index_membership.py` — `members_on`·`latest_members`·`membership_intervals`). **역할 분담(사용자 결정)**: 과거분은 KRX 지수구성종목에서 한 번 받고(KIS·토스는 과거 시점 명단을 주지 않는다 — 토스는 `KOSPI200` 심볼 자체를 거절, 실측), 그 뒤는 야간 동기화(`sync_data.py` 6-1 → `backend/scripts/build_index_rosters.py`)가 매일 받는 **KIS 현재 명단을 직전 명단과 비교해 덧붙인다**(`record_observed_roster` — 변경일은 관측한 날, 관측이 멈췄던 구간은 수집기 `--refine`이 KRX로 정확한 날짜에 옮긴다). **정본은 프로덕션·git 미추적**(박스가 매일 쓰므로 추적하면 배포의 `reset --hard`가 이력을 되돌린다) — 로컬은 `mirror_data.py --membership`. KRX 가용 구간은 KOSPI200 2014-05-02·KOSDAQ150 2015-07-13(지수 출범일)부터 — 그 이전 날짜는 None(없는 명단을 지어내지 않는다, 호출부는 시총 상위 N 근사). 수집 `scripts/backfill_index_membership.py`(5거래일 간격으로 훑고 바뀐 구간만 이분 탐색으로 변경일 특정, `updated_through` 다음 날부터 이어 받기, 100거래일마다 저장, KRX 접속 제한 때문에 호출 간격 0.7초). 현재 명부 조회(`strategy_converter._load_kospi200`·`_load_kosdaq150`)가 실패하면 **마지막으로 아는 명부**(만료된 캐시 → 이 이력의 마지막 명단)를 쓴다 — 시장 전체로 넓히지 않는다. |

---

상장폐지 가격 데이터의 로컬 점검(2026-09-28): 국내 주식 498개·ETF 244개는 모두 상장 기간 내 유효 가격이 있다. 미국 명단 9,451개 중 9,119개는 파일이 없고, 같은 티커의 파일이 있는 332개 중 160개는 상장 기간 내 가격이 없다. 나머지 172개도 티커 재사용 분류에 해당하여 동일 상장 이력의 가격인지 미확정이다. 집계 범위·재현 방법은 [상장폐지 데이터 점검](development/delisted-data-audit.md)에 기록한다.

## 6. API 통신 구조

### 6.1 요청 흐름

```
Client Browser
    ↓
Next.js API Route (/api/*)
    ├── 요청 검증 + 인증 확인
    ├── Strategy canonicalization + strategy_id/cacheKey 계산
    ├── FastAPI 항상 재실행 (동일 전략이라도 캐시로 실행을 건너뛰지 않음 — 엔진 버그 수정이 계속되는 동안
    │   과거(수정 전 버전) 결과를 그대로 반환하지 않기 위한 정책)
    ├── FastAPI (http://localhost:8000)
    ├── 결과 영구 저장 (Strategy / BacktestResult / BacktestHistory, cacheKey로 upsert — 기존 행은 최신 결과로 덮어씀)
    └── Client 응답

중복 요청 방지: x-trace-id 헤더, 2초 이내 동일 요청 차단
```

**배치 실행 흐름**

```
RunAllTestsModal
    ↓ POST /api/strategy/batch-runs
BatchRun row 생성 + BatchRunCandidate waiting 상태 저장
    ↓
In-process queue/worker (concurrency 제한)
    ├── running 상태 체크포인트
    ├── parse → canonical DSL → strategy_id 계산
    └── backtest-stream 실행(항상 재실행) 후 저장
    ↓
BatchRun ranking_snapshot / logs / counts 갱신
    ↓
Client polling으로 진행률/로그/리더보드 반영
```

**복구 동작**
- worker는 앱 프로세스 내부에 있지만, 상태는 `BatchRun`/`BatchRunCandidate`에 계속 저장된다.
- 서버 재시작 후 다음 `GET/POST /api/strategy/batch-runs` 요청이 들어오면 incomplete run을 재등록해 이어서 실행한다.
- 재시작 시 `running` 상태 후보는 `waiting`으로 되돌려 재시도하고, 취소 마커가 남은 run은 `skipped`로 정리한다.

**요청 취소 전파 — '대화 종료'가 서버 작업까지 멈춘다 (2026-08-18, NFR-REL-010)**

```
'대화 종료' 클릭 (app/analytics/new/page.tsx handleReset)
    ↓ chatAbortRef.abort()  — 대화 단위 AbortController 하나가 그 대화의 모든 fetch를 끊는다
    │                          (분류·파싱 SSE·빌더 스텝·검증·백테스트 스트림). 끊긴 턴의 catch는
    │                          isChatAbort면 뒤처리(오류 버블·빌더 상태 복원) 없이 끝난다.
Next 프록시 (req.signal — 클라이언트 연결 종료 시 Next가 abort)
    ↓ fetchBackend(signal: req.signal)  — lib/server/backend.ts가 호출자 signal과 timeoutMs를 결합
    │                                     (parse/stream 라우트는 스트림 cancel()도 같은 upstream abort로)
FastAPI SSE (/strategy/parse-stream, /strategy/builder/step-stream)
    ↓ Starlette가 연결 종료를 감지해 스트림 태스크를 취소 → 제너레이터 finally에서
    │ 정상 종료([DONE]) 전이면 cancel_token.cancel()
워커 스레드 (cancellation.bind(token) 안에서 파싱/빌더 스텝 실행)
    ├── 다음 LLM 호출 차단 — 공통 관문 _ollama_open_with_retry / _ollama_ensure_warm /
    │   parse_validator가 raise_if_cancelled() → OperationCancelled(BaseException:
    │   파이프라인의 `except Exception` 폴백에 삼켜지지 않고 스레드 최상단까지 올라간다)
    ├── 진행 중 LLM 호출 차단 — urllib 전역 opener(install_socket_tracking)가 워커의 HTTP 소켓을
    │   토큰에 등록해 두고 cancel()이 shutdown → recv가 깨어난다. 소켓이 닫히면 Ollama도 요청
    │   컨텍스트 취소로 생성을 중단한다(GPU 반환). cancellable_io()가 그 read 예외를 취소로 보고
    └── 취소된 요청의 결과는 파스 캐시(_store_nl_parse_cache)에 저장하지 않는다
```

모듈: `backend/cancellation.py`(CancelToken · bind · raise_if_cancelled · cancellable_io ·
install_socket_tracking). 토큰은 contextvar라 워커 스레드 진입 함수 안에서 묶는다(새 스레드로
상속되지 않음). 서버 쪽 취소 대상이 아닌 것: 비스트리밍 엔드포인트(분류·일반 답변·코치 — 연결만
끊긴다)와 백테스트 엔진 본체(모놀리식 run_backtest). 회귀: `backend/tests/test_request_cancellation.py`,
`app/analytics/new/page.endChat.test.tsx`, `lib/server/backend.test.ts`,
`app/api/strategy/parse/stream/route.test.ts`.

**'대화 종료'의 상태 초기화 — 전략 초안 ref는 한 목록으로만 (2026-09-06)**

채팅 진입은 별도 라우트가 아니라 같은 라우트의 쿼리(`/analytics?chat=1`)로 soft navigation한다
(`chatNavigation.ts` — 무거운 채팅 컴포넌트의 remount와 authState 재조회를 피하는 것이 목적).
그래서 '대화 종료' 뒤에도 **페이지 컴포넌트와 모든 `useRef`가 살아 있다** — 초기화는 브라우저가
아니라 `clearConversationState`가 전적으로 책임진다. 전략 초안에 속한 ref(파싱 결과·백테스트 요청·
빌더 상태·명시/거부 필드·변경 이력·열린 되묻기·pending_ask·재질문 대기열·지표 최적화 초안)는
`clearStrategyDraft` **하나의 목록**에서만 비우고, `clearConversationState`는 그것을 호출한 뒤
대화 전용 항목(messages·qa 세션 id·workflow 상태·대기 프롬프트 소비 표식)만 덧붙인다.

두 함수가 각자 ref를 나열하면 새 ref가 늘 때 한쪽이 빠지고, 그 누락은 조용하지 않다 —
2026-09-06 프로덕션 사고: `openClarificationRef`가 `clearConversationState`에서 빠져 있어
'대화 종료' 뒤 첫 발화가 해석 실패(`interpretation_failed`)로 끝나자, 실패 안내 턴의
`preservesOpenQuestion`(`turnMessage.ts` ③)이 **직전 대화의 되묻기**를 되살리고 그 되묻기에
저장돼 있던 옛 전략 요약 카드가 새 대화에 그려졌다. 회귀:
`app/analytics/new/page.reset-clears-open-clarification.test.tsx`.

### 6.2 주요 Next.js API 라우트

**백엔드 경로 가두기 계약(NFR-SEC-011, 2026-10-11)** — FastAPI 백엔드는 외부에 노출되지 않는다는 전제로 인증 없이 동작한다. 그래서 Next 라우트가 백엔드 URL 경로에 끼우는 값은 반드시 `backendPathSegment`(`lib/server/backend.ts`)로 조각 하나에 가둔다 — 라우트 파라미터는 디코드돼 들어오므로 `..%2F..%2Fadmin%3F`가 그대로 끼워지면 URL 정규화로 백엔드의 다른 경로에 닿는다(실측: 비로그인 요청이 `/ontology/graph` 응답을 받았고, 로그인 사용자는 리서치 프록시로 POST·DELETE까지 닿았다). 여러 조각을 받는 리서치 프록시는 최종 URL이 `/research/` 아래인지 검사한다. `fetchBackend`는 `.`·`..` 조각을 거부하고, `lib/server/backendPathGuard.test.ts`가 가두지 않은 보간을 소스 검사로 막는다.

**백엔드 내부 토큰(NFR-SEC-012, 2026-10-11)** — 경로 가두기가 다시 뚫려도 위험한 엔드포인트에는 닿지 않도록, 백엔드 미들웨어(`backend/internal_auth.py`)가 관리자·내부·운영 변경 엔드포인트에 `X-Internal-Token`(환경변수 `INTERNAL_API_TOKEN`, backend·web·scheduler가 같은 `.env`를 공유)을 요구한다. 틀리거나 없으면 404, 토큰 미설정이면 전부 거부(fail-closed). Next는 `fetchBackend`(`internalTokenHeader`)가 자동으로 싣고, 날 `fetch`로 보호 엔드포인트를 부르는 곳(`/api/stocks/sync`)과 `scripts/sync_data.py`는 직접 싣는다.

**사용자 데이터 접근 계약** — 사용자에게 귀속된 데이터(계좌·주문·포지션·전략·검증 결과·관심종목·백테스트 목록)를 다루는 라우트는
예외 없이 세션에서 얻은 사용자로 쿼리를 묶는다: `getOwnershipContext()`로 사용자를 확인하고 `withOwnership()`으로 `where`에 `userId`를 넣는다
(비로그인은 `UnauthorizedAccessError` → 401). 경로 파라미터의 id를 그대로 조회 키로 쓰지 않는다.

- **가상 계좌 하위 자원**(`/api/virtual-market/[accountId]`·`/logs`·`/refresh`)은 `lib/server/accountOwnership.ts::findOwnedAccountId()`로
  계좌 소유를 먼저 확인하고, 소유자가 아니면 존재 여부를 알리지 않도록 404로 답한다.
- **백테스트 기록**(`BacktestHistory`)은 cacheKey 기준 공유 행이라 행 자체에 소유자가 없다. 소유 판정은 `UserBacktestHistory` 연결로 하며,
  `GET /api/backtest/history/[id]`는 자기 목록에 담은 사용자에게만 본문(원문 프롬프트·DSL·거래내역)을 준다.
- 전략 요약·프롬프트 해석에서 **이름만으로 전역 행을 뒤지는 폴백은 두지 않는다** — 이름이 겹치면 남의 기록이 응답에 실린다.

**전략**
- `POST /api/strategy/parse` — NL → DSL 파싱 프록시
- `POST /api/strategy/parse/stream` — accepted/skeleton/parsed_final/dsl_ready 이벤트를 보내는 자연어 파싱 SSE 프록시. `parsed_final`은 화이트리스트라 필드를 명시적으로 실어야 한다(`clarification_priority`·`pending_ask`·`explicit_fields`·`field_states`). `field_states`는 진행 골격 8칸의 상태 축(완료/미확인/해당 없음/확인 필요, FR-STR-019q)으로 진행률 카드 표시 전용이며 되묻기·실행 게이트는 쓰지 않는다
- `POST /api/strategy/rollback/resolve` — 되돌릴 지점 판정(FR-SA-008). 변경 이력을 요청에 실어 보내고(백엔드 무상태) 판정만 받는다 — 복원은 스냅샷을 보유한 클라이언트가 결정론으로 수행한다. 판정 실패는 전부 되묻기로 강등(임의 보정 금지)
- `POST /api/strategy/backtest-stream` — 단일 전략 SSE 백테스트. 동일 strategy_id/cacheKey라도 항상 엔진을 재실행하고, 결과는 cacheKey로 upsert 저장(재사용 목적 아닌 dedup 저장용)
- `POST /api/strategy/save-with-backtest` — 전략 저장 + 백테스트 동시 실행
- **저장 전략=다시 실행 가능한 설정만(2026-10-27, `lib/strategy/executableRequest.ts`)** — 결과 화면의 '전략 저장'이 화면에 실행 설정이 없을 때 `dsl ?? {}`로 빈 설정을 보내고 서버가 그대로 저장해, 이름·설명만 남은 전략(재백테스트·전략 시뮬레이션 불가, `NO_EXECUTABLE_SNAPSHOT`)이 생겼다(운영 2건). 이제 세 저장 경로(`save-with-backtest`·`ensure`·`POST /api/strategy`)가 엔진 요청형(entry·exit·risk, `pickExecutedRequest` 단일 기준 — 기록의 `executedRequest`·공개 시뮬레이션 스냅샷과 같은 함수)이 아니면 400 `STRATEGY_NOT_EXECUTABLE`. 결과 화면은 화면 DSL → 결과에 동봉된 `executedRequest` 순으로 저장 설정을 고르고(`resolveStrategyToSave`), 둘 다 없으면 저장을 막고 안내하며 계좌 만들기 버튼은 숨긴다. 이미 저장된 2건은 고쳐지지 않는다(다시 백테스트 후 저장 필요)
- `POST /api/strategy/ensure` — 백테스트 전략의 Strategy 행 확정(있으면 그대로, 없으면 저장). 백테스트 결과 화면의 '계좌 만들기'가 계좌 생성 직전에 호출한다
- **결과 주인 대조(2026-09-30, `lib/resultOwner.ts`)** — 로그인 쿠키는 브라우저 전체가 공유하므로, A 계정 결과 화면을 띄운 채 다른 탭에서 B로 로그인하면 그 화면의 저장·계좌 만들기가 B로 들어갔다(guest_1656: 백테스트 0회인데 전략·계좌 생성). 서버가 결과를 내줄 때 주인을 붙이고(`backtest-stream`=`X-Result-Owner` 헤더 — SSE 패스스루라 본문에 못 끼움, `backtest/run`·`backtest/history/[id]`·`strategy/[id]`=`ownerUserId`), 결과 화면의 쓰기(`ensure`·`save-with-backtest`·`POST backtest/history`)는 본문의 결과에 실린 주인을 지금 세션과 대조해 다르면 409 `RESULT_OWNER_MISMATCH`. 주인 없는 옛 결과는 통과(판단 불가), 공유 기록 행에 저장할 때는 주인 표시를 뗀다
- `GET/POST /api/strategy/batch-runs` — 배치 실행 시작/상세 조회/최근 이력/취소
- `POST /api/advisor/review` — RAG + Experience Memory 전략 리뷰/개선 조언
- `GET /api/ai/runtime/metrics` — AI 런타임 latency 메트릭 조회
- `POST /api/ai/runtime/metrics/reset` — AI 런타임 메트릭 초기화(production 비활성화)

**백테스트**
- `POST /api/backtest/run` — 실행 (캐싱 프록시)
- `POST /api/backtest/explain` — XAI 설명 생성
- `POST /api/backtest/summarize` — AI 요약 생성
- `POST /api/backtest/walk-forward` — 워크포워드 분석
- `GET /api/backtest/history` — 이력 조회

**주식 / 시장**
- `GET /api/stock/[symbol]/detail` — 종목 상세
- `GET /api/stock/[symbol]/ohlcv` — OHLCV 캔들
- `POST /api/stock/batch-quotes` — 배치 현재가
- `GET /api/market/indices` — KOSPI, KOSDAQ, 환율

**뉴스**
- `GET /api/news/symbol/[symbol]` — 종목별 뉴스 목록 (백엔드 미가동 시 seed 데이터 폴백)
- `GET /api/news/impact/[symbol]` — 종목 Alpha 시그널 (latest_alpha, risk_alert_level)
- `GET /api/news/top` — 주요 시장 뉴스 피드
- `GET /api/news/fetch-body` — 기사 본문 일부 추출 프록시. `http/https`만 허용하고 localhost/private/link-local/non-global IP와 userinfo URL을 차단한다.
- `GET /api/stocks/[symbol]/news?limit=30` — 종목 상세 뉴스탭용 캐시 전용 API. 캐시 미스 시 빈 배열을 즉시 반환하고 백그라운드 refresh job만 enqueue한다.

**가상 계좌**
- `POST /api/virtual-account` — 계좌 생성
- `POST /api/virtual-account/[id]/orders` — 주문 생성
- `POST /api/virtual-account/[id]/strategy/start` — 자동매매 시작
- `POST /api/virtual-account/[id]/strategy/stop` — 자동매매 중지

**관리자** (전부 `requireAdmin()` 게이트 — 비관리자에게는 404, 변경 작업은 `AdminAuditLog` 기록)
- `GET /api/admin/overview` — 사용자/가입/플랜별/백테스트/가상계좌/전략 통계 + 최근 관리자 작업
- `GET/PATCH /api/admin/users` — 사용자 목록(검색·필터·정렬·페이지네이션, 최근 실행순 포함) / 플랜 변경·정지·활성화·삭제(soft). 활동 지표로 현재 주기 사용량과 별도로 누적 실행 횟수(`User.backtestRunTotal`, 주기 리셋 없음, 2026-09-30부터 집계)·최근 실행 시각(`User.lastBacktestAt`)을 준다 — `consumeBacktestQuota`가 한도 소비와 함께 올린다
- `GET/PATCH /api/admin/backtests` — 사용자별 현재 주기(구독 시작일·가입일 기준 1개월) 사용량·잔여 횟수(+`?userId=` 최근 실행 기록) / 사용량 초기화·증가·감소(현재 주기 키로 기록 — 한도 소비에 그대로 반영, 업그레이드 이월분 보존)
- `GET/PATCH /api/admin/accounts` — 가상계좌 목록(평가금·수익률) / 일시 중지·재개·초기화·삭제
- `GET/PATCH /api/admin/strategies` — 전략 목록(지표·연결 계좌·백테스트 수) / 비활성화·삭제(soft)
- `GET/PATCH /api/admin/plans` — 플랜 기본값+오버라이드 조회 / `PlanConfig` 한도 오버라이드 upsert
- `GET /api/admin/qa-logs` — 전략연구소 대화 기록 조회 (내용·이메일·답변 종류·`sessionId`·`userId`·`strategyOnly`(전략 카드 턴만) 필터, 각 행에 전략 카드 `strategy`·출처 `strategySource`, 삭제 API 없음)
- `GET /api/admin/audit` — 감사 로그 조회 (삭제 API 없음)

**대화 기록** (관리자 게이트 밖 — 대화 화면이 스스로 남기는 기록)
- `POST /api/chat-log` — 전략연구소 대화 한 턴(질문+답변) 기록. 비로그인 대화도 남긴다(`userId=null`)

---

## 7. AI/ML 파이프라인

### 7.0 종목 뉴스탭 백그라운드 파이프라인

종목 상세 뉴스탭은 조회 전용 UI다. 사용자가 뉴스탭을 클릭할 때 외부 뉴스 검색, 크롤링, scraper, LLM summarizer, news agent 분석을 실행하지 않는다. UI 요청 경로는 이미 생성된 `stock_news_cache`를 읽는 것으로 제한한다.

```
User Activity
    ↓
Priority Engine
    ↓
Stock Priority Ranking
    ↓
Hot Queue / Warm Queue / Cold Queue
    ↓
News Collector
    ↓
Raw News DB (news_raw)
    ↓
Deduplication
    ↓
Symbol Mapping
    ↓
News Agent Analysis (background only)
    ↓
StockNewsCache
    ↓
GET /api/stocks/[symbol]/news
    ↓
News Tab UI
```

**저장소 역할**

| 저장소 | 역할 |
|--------|------|
| `news_raw` | 원본 뉴스 저장: title, url, source, published_at, raw_content, created_at |
| `news_analysis` | news_id 기준 분석 결과: sentiment, impact_score, importance, summary, analyzed_at |
| `stock_news_cache` | 종목 뉴스탭에서 즉시 읽는 최종 캐시: symbol, news_id, published_at, rank_score, cached_at |

**수집 우선순위**

| Queue | 대상 | 기본 주기 |
|-------|------|----------|
| Hot Queue | 현재 조회 중 종목, 관심종목, 가상계좌 보유 종목, 최근 조회 급증 종목 | 1~5분 |
| Warm Queue | 거래대금 상위, 시가총액 상위, KOSPI200/KOSDAQ150 등 주요 지수 편입 종목 | 10~30분 |
| Cold Queue | 나머지 전체 종목 순회 수집 | 1~6시간 |

Priority score는 현재 조회, 관심종목, 보유종목, 최근 조회/검색, 거래대금, 뉴스 velocity, 지수 편입, 시가총액을 합산하되 사용자 행동 데이터가 시장 데이터보다 우선한다. 현재 보고 있는 종목이 가장 높은 우선순위를 갖고, 관심종목/보유종목은 시가총액보다 우선한다.

**Worker lifecycle**

FastAPI startup에서 news scheduler가 시작되면 Celery worker를 자동 기동할 수 있다. 중복 worker 방지를 위해 autostart 전 pid lock file을 획득하고, broker에 이미 동일 queue를 구독하는 worker가 있으면 새 worker를 시작하지 않는다. 운영 환경에서 별도 process manager를 사용하는 경우 `NEWSV2_WORKER_AUTOSTART_ENABLED=false`로 내장 autostart를 비활성화한다.

### 7.1 자연어 파싱 LLM (`backend/engine/nl_parser.py`)

| 항목 | 내용 |
|------|------|
| 백엔드 | MLX (Apple Silicon) 또는 Ollama |
| 기본 모델 | `mlx-community/Qwen3.5-4B-4bit` (MLX) / `hf.co/unsloth/Qwen3.5-4B-GGUF:Q4_K_M` (Ollama) |
| 전송 프로바이더 | `backend/llm_chat.py` — `LLM_PROVIDER=ollama`(기본: 로컬 dev=localhost:11434, prod=Modal `OLLAMA_HOST`) 또는 `openrouter`(2026-09-06 실험: 로컬 Qwen·prod Modal LLM 대신 OpenRouter API, 전 슬롯 `OPENROUTER_MODEL` 단일 모델, 기본 `nvidia/nemotron-3.5-super-vl:free` — 2026-10-20 이전 기본 `nemotron-3-super-120b-a12b:free`는 Nvidia 상류 404로 교체, Qwen3-32B 무료 슬러그도 404). 호출부(파서·인터프리터·검증기·코치·AI 리포트)는 Ollama `/api/chat` 형태 payload를 만들고 어댑터가 OpenAI 호환 `chat/completions`로 번역: `options.num_predict→max_tokens`, `format=json→response_format`, `think=false→reasoning{enabled:false,exclude:true}` + Qwen 계열에만 마지막 user 메시지에 소프트 스위치 ` /no_think`(실측: DeepInfra는 Qwen3에 대해 reasoning 파라미터를 무시해 thinking이 max_tokens를 태움; Nemotron은 파라미터 정상 반영). 응답은 Ollama 형태(`message.content`·`prompt_eval_count`·`eval_count`·진단 `reasoning_eval_count`)로 정규화. `is_local_ollama()`는 openrouter면 False → preload·prefill·num_ctx 정합 가드·연결거부 fast-fail(모두 로컬 Ollama 전용)이 꺼진다. 키 없으면 즉시 실패(조용한 폴백 금지). **무료 한도 폴백**(2026-09-06 사용자 지시): OpenRouter가 `free-models-per-day` 429(크레딧 <$10 계정 50건/일)를 주면 `llm_chat.open_chat()`이 그 요청부터 Ollama 레인(dev=localhost, prod=Modal `OLLAMA_HOST`)으로 다시 보내고 `llm_backend.pause_openrouter_until(리셋 시각)`로 프로세스 전역을 전환, 리셋(09:00 KST)이 지나면 자동 복귀. **K-EXAONE 폴백(2026-11-11 사용자 결정)**: `EXAONE_API_KEY`가 있으면 한도 소진 구간은 Ollama 대신 `k-exaone_v2.5`(`https://api.exaone.ai/v1`, 레인 로그 `lane=exaone(OpenRouter 한도 소진 폴백)`)로 보내고, EXAONE이 재시도 예산을 넘겨 실패한 요청만 Ollama로 내려간다(10초 넘게 걸린 실패·시간 초과면 무응답 쿨다운으로 5분간 후속 요청도 Ollama로 간다). EXAONE은 추론을 끌 수 없고 추론 토큰이 `max_tokens`에 포함돼 어댑터가 `think=false→reasoning_effort=low`와 추론 몫 2048토큰을 더한다. 분당 429·TLS 오류는 폴백 대상이 아니다(TLS는 즉시 실패, 분당은 재시도). 응답 파싱은 플래그가 아니라 형태(`choices`/SSE vs `message`/NDJSON)로 판별해 전환 순간 레이스를 막는다. 호출부는 `open_chat(payload, timeout, retry=)` 하나만 쓴다(검증기=retry False). **레인 로그(2026-09-07)**: `open_chat`이 요청마다 `[LLM] INFO chat → lane=openrouter(외부 API)|ollama-local(로컬 모델)|ollama-remote(원격 Ollama·Modal)[OpenRouter 한도 소진 폴백] model=… url=… stream=…` 한 줄을 콘솔에 남긴다(`engine/console_logging.console_logger` — basicConfig 없는 앱에서 INFO가 버려지지 않게; OpenRouter면 model은 슬롯명이 아니라 `OPENROUTER_MODEL`). 순수 함수 `llm_chat.describe_lane(payload)`. **상류 일시 오류 재시도(2026-09-08)**: OpenRouter는 상류 프로바이더가 잠깐 막히면 HTTP 200 본문에 `{"error":{"code":502,"message":"Upstream error from Nvidia: Service temporarily overloaded"}}`를 실어 보낸다(무료 Nemotron 실측 6회 중 4회, 0.2초 만에). 비스트리밍 요청은 `open_chat`이 본문까지 읽어 `error.code`가 재시도 가능 코드(408·425·429·5xx·52x)면 0.5→1→2초 간격으로 최대 3회 다시 보내고(`_open_buffered_with_transient_retry`, 취소 토큰 존중), 다 써도 일시 오류면 `OpenRouterUpstreamUnavailable`을 올리고 `open_chat`이 **그 요청만** Ollama 레인(dev=localhost, prod=Modal)으로 다시 보낸다(`llm_backend.ollama_lane_for_this_request()` 스레드 로컬 — 요청 빌더·워밍업·레인 로그가 함께 Ollama로 일관, 응답 핸들을 연 뒤 원래 레인 복귀; 한도 소진과 달리 프로세스 전역은 전환하지 않는다, 레인 로그 표기 `[OpenRouter 상류 오류 폴백]`). **모델 단위 폴백(2026-10-20)**: 무료 Nemotron의 유일한 상류(Nvidia)가 HTTP 404("Function … Not found")를 돌려줘 일시 오류 목록에 안 걸린 채 로컬·운영의 모든 입력이 "해석하지 못했어요"가 됐다(OpenRouter 계정·한도는 정상). `open_chat`이 모델 체인(`OPENROUTER_MODEL` → `OPENROUTER_FALLBACK_MODELS`, 쉼표 구분, 미설정=`nvidia/nemotron-3-ultra-550b-a55b:free`, 빈 값=폴백 없음)을 순서대로 시도한다: 404(HTTPError 또는 본문 `error.code=404`)면 `OpenRouterModelUnavailable` → 그 모델을 5분 쿨다운(`llm_backend.mark_model_unavailable`)하고 같은 요청을 다음 모델로, 일시 오류 예산 초과(`OpenRouterUpstreamUnavailable`)도 다음 모델로(쿨다운 없음). 체인이 전멸해야 위의 Ollama 요청 단위 폴백으로 내려간다. 한도 소진(429 per-day)은 계정 단위라 모델을 바꾸지 않고 기존 처리. `llm_backend.openrouter_model()`이 요청 단위 지정 > 쿨다운에 안 걸린 첫 모델이라 레인 로그·트레이스 모델 라벨이 실제 쓴 모델을 가리킨다. 회귀: `tests/test_llm_chat_openrouter.py`(모델 폴백 6건). **무응답 모델 쿨다운·분류 시도 상한(2026-10-31)**: 무료 Nemotron 상류가 첫 바이트 없이 ~120초 붙잡은 뒤 200 본문 502를 줘서 의도 분류가 135초 걸렸고, 프록시(`/api/query/classify` 120초)가 먼저 끊어 화면에 "방금 입력을 해석하지 못했어요"가 나갔다. ① 시간 초과(`TimeoutError`)와 10초 넘게 걸린 상류 오류는 `OpenRouterUpstreamUnavailable(slow=True)` → `llm_backend.mark_model_slow`로 5분간 그 모델을 **시도하지 않는다**(404 쿨다운은 뒤로 미룰 뿐 시도는 한다) — 체인이 모두 무응답 쿨다운이면 곧장 Ollama. ② 의도 분류(`api/intent_routes._classify_llm`)는 `llm_backend.openrouter_attempt_timeout_for_this_request(40)`로 OpenRouter 시도 한 번을 40초로 제한(정상 p95 ~18초). ③ 분류 LLM 호출 실패는 해석 실패(UNKNOWN)가 아니라 503 — 프론트는 요청 실패를 `serverUnavailable`로 받아 "해석 서버(AI 모델)가 응답하지 않아…" 서버 장애 안내를 띄우고, 40초가 지나면 대기 말풍선을 "AI 모델 응답이 늦어 다른 모델로 다시 시도하고 있어요..."(`model_fallback`)로 바꾼다. 실측(10-31, 주 모델 장애 중): 같은 문장 분류 135초 → 44초(폴백 모델), 직후 요청 3.4초(쿨다운으로 주 모델 건너뜀). 회귀: `test_llm_chat_openrouter.py`(시간 초과·지연 실패 쿨다운·전부 무응답→Ollama), `test_llm_adapter_split.py`(분류 상한·503), `conversationDecision.test.ts`(server_unavailable). 2026-09-08 사고 2: 정상 해석되던 "반도체와반도체장비 관련주 투자 전략을 만들어줘"가 "요청을 전략 조건으로 해석하지 못했어요"로 나갔다 — 실측 25회 호출 중 8회가 상류 502였고 4회 연속이면 재시도 예산이 소진돼 요청 전체가 예외로 끝나 `_interpretation_failure_result`(초기 파스 안내)로 표면화됐다. 일시 오류가 아닌 error 본문은 그대로 돌려줘 `read_chat_response`가 예외를 올린다(빈 답으로 둔갑 금지). **스트리밍도 같은 관문을 지난다(2026-09-08 사고 2)**: 인터프리터 본 호출(스트리밍, ~2만 토큰)은 처음엔 관문 밖이라 상류 502가 `data: {"error":…}` 한 줄로 오면 `iter_chat_stream`이 예외를 올려 요청이 통째로 실패했다(실서버·인프로세스 재현: 비스트리밍 호출은 재시도로 살아남고 본 호출에서 죽어 '재시도 중' 뒤에도 실패 안내). `_open_stream_with_transient_retry`가 SSE의 첫 `data:` 이벤트까지만 미리 읽어(peek) 일시 오류면 같은 재시도·폴백을 타고, 정상이면 읽어 둔 줄을 앞에 되돌려주는 `_ReplayResponse`를 돌려준다(공통 루프 `_open_with_transient_retry(open_fn, payload, probe)`). **'재확인 중...' 진행 표시(2026-09-08 사용자 지시)**: LLM 호출 자체가 실패해 다시 보내는 동안 사용자에게 알린다 — `backend/llm_progress.py`가 요청 단위 진행 holder(`stage_holder`, SSE 폴링 대상)를 contextvar로 워커 스레드에 묶고(`llm_progress.bind`, `cancellation.bind`와 같은 자리: parse-stream `run_parse`·builder step-stream `run_step`), 전송 계층의 재시도 구간(`llm_chat._open_buffered_with_transient_retry` 첫 재시도부터, Ollama 폴백 재전송, `nl_parser._ollama_open_with_retry` 콜드스타트 재시도)이 `llm_progress.retrying()`으로 단계를 `retrying`으로 바꾸고 벗어나면(성공·실패 모두) 이전 단계로 되돌린다. 프론트 `ANALYSIS_STAGE_LABEL.retrying='재확인 중...'`(빌더 스텝 onStage 필터에도 포함), `en.ts` 'Rechecking...' — 사용자에게 실패를 알리지 않는 문구가 정본이다(사용자 지시 2026-09-08). holder가 없는 컨텍스트(비스트리밍 라우트·스크립트)에서는 no-op. 회귀: `tests/test_llm_progress.py`, `test_builder_step_stream.py`·`test_request_cancellation.py`(stage 이벤트 흐름·복귀). 사고: 분류기 어댑터(`api/intent_routes._chat`)가 이 예외를 debug 로그로만 삼키고 빈 문자열을 돌려줘 트레이스에는 "LLM 구조화 출력 해석 실패"로 남았고, 진행 중인 전략이 없을 때(대화 종료 직후)만 "해석하지 못했어요" 안내로 표면화됐다 — 어댑터는 이제 WARNING으로 원인을 남긴다. 회귀: `tests/test_llm_chat_openrouter.py`(재시도·예산 소진→Ollama 폴백·요청 단위 복귀·폴백 레인 로그·영구 오류·취소·스트림 peek 재시도/재생/폴백) **planner ask 노드 topic 누락 보완(2026-09-08 사고 3)**: 같은 날 실측 트레이스(01:40)에서 planner LLM이 `{"id":"ask_entry","type":"ask","question":"어떤 조건에서 매수할까요?"}`를 **topic 없이** 내 칩 결속 게이트가 `no_chips`로 끝났다 — 질문만 나가고 매수 옵션 박스(정본 칩 9개)가 사라졌으며, 파스 캐시(`nl_cache_key`는 explicit/declined 필드를 키에 넣지 않는다)에 남아 같은 문장의 재요청이 전부 칩 없이 돌아왔다. `planner/dag.py parse_dag`가 topic 없는 ask 노드를 `ASK_NODE_CANON`(프롬프트 예시 2의 id→topic·질문 표)과 **정확 일치**로 보완한다(① 예시 질문 문구 ② 예시 노드 id ③ `strategy_slots.slot_for_question` 슬롯 정본 문구; 부분 일치는 문구 해석이라 금지). LLM 출력의 형태 정규화이지 원문 해석이 아니다. `tests/test_dag_planner.py`가 표와 프롬프트 예시의 일치를 강제한다., `tests/test_llm_adapter_split.py`. 유닛 테스트는 conftest가 `LLM_PROVIDER`를 제거해 ollama 형태로 고정 |
| 출력 형식 | Deterministic extractor 우선, 필요 시 compact JSON LLM output |
| 신규 전략 | `parse(user_input)` → ParsedStrategy |
| 전략 수정 | `parse_modification(user_input, previous)` → diff 기반 병합 |
| JSON 복구 | tail-truncated JSON은 닫는 따옴표/중괄호 보정 후 재파싱 |
| Fallback | LLM JSON 복구 실패 시 extractor 기반 안전 ParsedStrategy 반환 |
| 자유 생성 | `chat(system_prompt, user_message)` → str (비구조화, MLX 전용) |
| 스트리밍 | `stream_chat(system_prompt, user_message)` → Generator[str] (토큰 단위 delta yield) |

### 7.1a AI 런타임 오케스트레이션

로컬 Qwen MLX 모델은 단일 디바이스 리소스를 공유하므로 parse, coach, summary를 동시에 실행하면 대기열 지연이 커진다. FastAPI 런타임은 priority inference lock을 사용해 사용자 입력에 가까운 작업을 먼저 처리한다.

| 항목 | 내용 |
|------|------|
| Priority 0 | `/strategy/parse` 자연어 파싱 |
| Priority 1 | `/strategy/coach`, `/strategy/coach/stream` |
| Priority 2 | `/summarize`, preload/background AI 작업 |
| 계측 | `phase`, `elapsed_ms`, `queue_wait_ms`, `status`를 in-memory metrics store에 기록 |
| FastAPI API | `GET /ai/runtime/metrics`, `POST /ai/runtime/metrics/reset` |
| Next.js 프록시 | `app/api/ai/runtime/metrics/**` |
| UI | `/analytics/new` AI Runtime 패널에서 최근 parse/coach/summary latency 확인 |

### 7.1b AI 전략 코치 (`backend/api/coach_routes.py`)

| 항목 | 내용 |
|------|------|
| 단건 엔드포인트 | `POST /strategy/coach` — 전체 JSON 응답 |
| 스트리밍 엔드포인트 | `POST /strategy/coach/stream` — SSE, `{"type":"delta"|"done"|"error"}` |
| 모델 | NLStrategyParser와 동일 Qwen 9B 모델 공유 (`set_parser()` 주입) |
| 스트리밍 프록시 | `app/api/strategy/coach/stream/route.ts` — SSE 본문 패스스루 |
| 입력 | `user_prompt`, `parsed_strategy`, `advisor_insight`, `news_agent_insight` |
| 출력 | `{"message": "코칭 메시지 (300자 이내)", "suggestions": ["제안1", ...]}` |
| 캐시 | JSON 응답 cache/in-flight dedupe, SSE 응답 replay cache |
| 우선순위 | MLX priority lock에서 parse보다 낮고 summary보다 높은 priority |
| 뉴스 우선순위 | news_agent_insight 존재 시 최우선 반영, risk_alert_level high → 리스크 조언 강제 |
| learning evidence 가드 | advisor_result의 표본 수/중앙값/복수 후보 나열형 옛 템플릿 문장을 LLM 컨텍스트에서 제거하고, LLM 최종 출력에서도 동일 패턴을 대체 |
| AI 모델 추천 가드 (2026-06-09) | `ai_model_recommendation`을 코치 LLM 컨텍스트에 넣지 않고, `COACH_SYSTEM_PROMPT`에 "AI 모델 추천 금지" 지시를 추가해 사용자가 먼저 언급해도 AI 모델 사용을 권하지 않음 |
| `<think>` 처리 | Qwen3 thinking-mode 아티팩트 자동 제거 (`re.sub`) |

### 7.1c RAG + Experience Memory 전략 Advisor (`backend/advisor/*`)

전략 Advisor는 현재 전략만 보고 조언하지 않고, 과거 유사 전략과 조언 결과를 검색한 뒤 재사용 가능한 lesson을 반영한다. 다만 이 근거 출처는 내부 판단에만 사용하며, 최종 사용자 문구는 "유사 사례" 설명이 아니라 바로 실행 가능한 비교 실험 조언으로 압축한다. 10,000건 learning artifact의 집계 지표는 confidence와 위험 판단에만 쓰고, 사용자에게 표본 수, `CAGR/Sharpe/MDD/Profit Factor` 중앙값, 거래 수 중앙값을 나열하지 않는다.

```
user_prompt + parsed_strategy + backtest_result
    ↓
canonical DSL → SHA-256 strategy_id
    ↓
백테스트 캐시/저장 결과 재사용
    ↓
텍스트 유사도 검색 + DSL 구조 유사도 검색
    ↓
Experience Memory(AdviceExperience)에서 성공/실패 사례 검색
    ↓
현재 성과 진단 + 개선 후보 DSL 생성
    ↓
후보 재백테스트 결과와 OOS/WFA 컨텍스트 비교
    ↓
advisor learning evidence 반영 + 사용자용 조언 문구 압축
    ↓
advice_evaluation 저장 + 대화창 말풍선 응답 생성
```

| 모듈 | 역할 |
|------|------|
| `strategy_identity.py` | Strategy DSL canonical string과 SHA-256 `strategy_id` 생성 |
| `similarity.py` | user prompt/advice text 기반 텍스트 검색과 DSL 구조 검색 결합 |
| `memory_retriever.py` | 유사 전략, 과거 조언, before/after metrics, lesson 선별 |
| `candidate_generator.py` | 현재 전략에 적용 가능한 개선 후보 DSL 생성 |
| `advice_evaluator.py` | CAGR, MDD, Sharpe, Profit Factor, trade count, OOS/WFA 기반 성공/실패 판단 |
| `memory_repository.py` | `AdviceExperience` 저장/조회. 기존 사용자 `Strategy` row는 덮어쓰지 않음 |
| `experiment_learning.py` | 10,000건 smoke sample 기반 learning artifact에서 내부 confidence와 위험 판단을 산출하되, 사용자 문구에는 표본 수/중앙값 나열을 노출하지 않음 |
| `response_composer.py` | 내부 근거를 조합하되 사용자에게는 성과 신호, 비교 후보, 리스크 조치 중심의 짧은 조언 생성 |

**AI 모델 추천 비활성화 (2026-06-09):** 검증 결과 AI 예측 모델이 알파를 내지 못하므로(7.2 참고) Advisor는 AI 모델 사용을 절대 추천하지 않는다. `suggestion_engine.py::_build_ai_recommendation`은 항상 `recommended=False`를 반환하고, `_build_experiments`는 "AI 예측 신호 추가" 실험을 제안하지 않는다.

**Advisor learning artifact**

- 기준 데이터셋은 KOSPI200 smoke sample 10,000건 백테스트 결과다.
- 저장 위치는 `data/advisor-learning/strategy_advisor_learning_dataset.jsonl`과 `data/advisor-learning/strategy_prompt_experiment_summary.json`이다.
- `advisor_smoke_0001`..`advisor_smoke_10000` sample_id를 정규화 키로 사용해 source/resume run 결과를 병합한다.
- flat evidence(CAGR/Sharpe/MDD 중앙값이 모두 0에 가까움)는 낮은 신뢰도와 "현재안 반복 금지" 조언으로 변환한다.
- 낮은 유사도 또는 범용 매칭은 confidence를 낮추고, `profit_factor`, `trade_count`를 함께 고려해 조언 품질을 보정한다.
- 사용자 응답 정책상 learning artifact의 표본 수와 중앙값은 직접 노출하지 않는다. 변경 제안은 여러 값을 동시에 던지는 방식이 아니라 "같은 기간과 비용 조건에서 변경은 한 번에 하나씩 비교"하는 안내로 제한한다.

**ParsedStrategy 주요 필드:**
```python
class ParsedStrategy(BaseModel):
    universe: List[Literal["KOSPI", "KOSDAQ", "KOSPI200"]]
    entry_signals: List[TechnicalSignal]
    exit_signals: List[TechnicalSignal]
    fundamental_filters: List[FundamentalFilter]
    exit_fundamental_filters: List[FundamentalFilter]  # 재무 지표 청산(v16.51) — 청산 그룹 OR 신호
    stop_loss_pct: Optional[float]
    take_profit_pct: Optional[float]
    trailing_stop_pct: Optional[float]
    max_positions: int
    hold_period_days: Optional[int]
    ranking_metric: Optional[RankingMetricLiteral]    # 랭킹 — return(모멘텀)/volatility/재무 cid/composite(복합 순위 합산)
    ranking_lookback_days: Optional[int]              # 가격 산출 랭킹 계산 기간 (되묻기, 미정 시 60)
    ranking_direction: Optional[Literal["top","bottom"]]
    ranking_components: Optional[List[RankingComponent]]  # composite 구성 지표 [{metric, direction, lookback_days?}] ≥2 (FR-BT-063)
    rebalancing_period: Literal["none", "daily", "monthly", "quarterly", "yearly"]
    backtest_period: Literal["1y", "3y", "5y", "full"]
    initial_capital: float
```

**관용적 입력 수용(2026-07-26, FR-STR-019i)**: `previous_parsed`는 프론트가 만들어
되돌려주는 신뢰할 수 없는 입력이다. 별칭 흡수는 경로별 새니타이저가 아니라 **스키마 진입
지점 한 곳**에서 한다 — `FundamentalFilter.metric`의 `BeforeValidator`(`roe`→`roe_or_gpa`
등 별칭 표 + 대소문자·공백·하이픈·슬래시 정규화)가 `model_validate`가 불리는 모든 지점을
덮는다. 표에도 없는 값은 그 필터만 드롭하고(`coerce_fundamental_filters`) 비차단 notice로
알린다 — 전체 실패(500)도, 조용한 드롭도 금지. 드롭 라벨은 직렬화 제외 필드
(`dropped_filter_notices`)로 전달돼 DSL·캐시키·라운드트립 비교에 영향을 주지 않는다.

### 7.2 예측 AI 엔진 (`backend/ai/ai_engine.py`)

**모델 아키텍처**: Hybrid Transformer + XGBoost

```
입력 피처 (45개)
    ├── 기술적 지표: RSI, ROC, Williams %R, MFI, TSI, Aroon, TRIX, ATR
    ├── 가격: 로그 수익률, 이동평균 (5/10/20/60일)
    └── 재무: ROE, EPS, BPS
    ↓
Feature Scaler
    ↓
PyTorch Transformer (Conv1D + RoPE + CLS Token)
    → CLS 임베딩 추출
    ↓
XGBoost Head (v1: 단일 모델 / v2: up/down 분리 모델)
    → 상승/하락 확률 (0~1)
```

조건 블록 ID: `ai_model` (매수 신호), `ai_drop_model` (매도 신호)

> ⚠️ **전략 도구 활용 비권장 (2026-06-09 검증):** 예측 모델은 추론은 정상 동작하나, 백테스트 검증에서 전략 도구로서의 가치가 확인되지 않았다.
> - **점수 분포:** 보정 안 된 좁은 분포(상승 0.20~0.30, 하락 0.33~0.40)라 UI/파서 기본 threshold=70은 신호 0건. 사용 시 분포 퍼센타일 기반 threshold가 필요하다.
> - **검증 결과:** per-stock 진입/청산(워크포워드 2018~2025), 포트폴리오 breadth 위험 오버레이 모두 바이앤홀드(+15.2%/년) 대비 알파 없음. 재현 스크립트: `backend/experiment_ai_auxiliary.py`, `experiment_ai_walkforward.py`, `experiment_ai_breadth_overlay.py`.
> - **정책:** 조언/코치 에이전트(7.1b, 7.1c)와 전략연구소 예시(3.2)는 AI 모델을 추천·노출하지 않는다. 사용자가 직접 명시하면 엔진/파서는 여전히 인식·실행한다.
> - **실행 주의:** AI 조건이 포함된 in-process 백테스트는 polars rayon 스레드풀 데드락을 피하기 위해 `POLARS_MAX_THREADS=1`로 실행해야 한다(+ XGBoost segfault 회피 `KMP_DUPLICATE_LIB_OK=TRUE`/`OMP_NUM_THREADS=1`).

### 7.3 설명 가능 AI (`backend/ai/xai_engine.py`)

SHAP 기반 — 각 예측에 영향을 준 피처와 기여도 반환, 프론트엔드 `XAIModal`에서 시각화

### 7.4 AI 요약 (`backend/ai/summarize.py`, `app/api/backtest/summarize/route.ts`)

백테스트 수치를 자연어 요약으로 변환한다. Next.js 프록시 계층은 `metrics + strategySummary` stable hash 기반 LRU cache와 in-flight dedupe를 적용해 동일 결과에 대한 중복 LLM 호출을 제거한다. 요약 생성은 전략 파싱 응답의 critical path에서 제외하고, 백테스트 결과 이후 비동기/지연 실행한다.

### 7.4a 전문가형 퀀트 요소 — 묶음 점수·12-1 모멘텀·변동성 역비중·시장 국면 필터 (엔진 v16.14, FR-BT-070·FR-STR-079)

- **랭킹**: `lookback_return_panel(skip_days)`가 t-lookback → t-skip 수익률을 만든다. 복합 순위(`_composite_rank_panel`)는 구성 지표 `group`이 있으면 묶음 안 백분위를 먼저 평균하고 묶음·단독 지표를 동일 가중 평균한다(없으면 종전 식).
- **비중**: 엔진이 `annualized_volatility_panel(allocation_lookback_days)`를 신호와 같은 지연으로 맞춰 `Simulator.run(vol_df=…)`에 넘긴다. 순수 리밸런싱 경로는 리밸런싱일 목표 행을 1/σ 비례로, 조건 루프는 `cur_size × (1/σ_i ÷ 기간 평균 1/σ)`로 편입 비중을 정한다.
- **유니버스 사전 필터(v16.19 → v16.32)**: 조건·랭킹 이전에 대상 자체를 좁히는 일별 마스크다. 시가총액 상위 N·거래대금 하위 분위 제외에 **시가총액 하위 분위 제외**와 **적자기업 제외**가 더해졌고, 판정은 `engine/universe_prefilters.py`(`bottom_percentile_mask`·`profitability_mask`)가 정본, 엔진은 신호와 같은 지연(next_open 1일)·경고·랭킹 후보 풀 누적을 맡는다. 적자 판정 재료(`net_income`·`ebit`)는 Phase1이 필터 설정과 무관하게 항상 싣는다 — 설정에 따라 캐시 내용이 갈리면 재사용이 깨진다. **모르는 칸 처리가 둘 사이에 다르다**: 시가총액은 모르면 제외(fail-closed), 재무는 모르면 남긴다(fail-open — 상폐 종목 재무 커버리지가 1% 수준이라 제외하면 생존 편향).
- **사전 필터 확장 v16.57**: 해외기업 제외(`universe_pit.exclude_foreign_companies`, 명단 `data/kr-foreign-listings.json`)는 업종 제외와 같은 심볼 단계, 분기 적자 제외는 분기 손익 수집분에서 엔진이 직접 일별 패널을 만든다(`quarterly_earnings.quarterly_loss_panels` — Phase1 캐시 계약 불변), 시총 하위 X%만 남기기(`universe_prefilters.keep_bottom_percentile_mask`)는 다른 사전 필터의 지연 전 통과 마스크를 모집단으로 삼아 마지막에 판정한다. POR은 `data_resolver`가 시가총액÷연간 영업이익으로 런타임 계산한다. PGPR(v16.58)은 같은 자리에서 PSR÷연간 매출총이익률로 계산한다(PSR과 같은 주식 수 기준).
- **관리종목 제외 v16.59**: `engine/administrative_issues.allowed_panel`이 종목별 지정 구간(`data/kr-administrative-issues.json`, KIND 지정·해제 공시로 `backend/scripts/build_administrative_issue_history.py`가 생성)을 날짜×종목 통과 마스크로 펼치고, 엔진은 분기 적자 제외 뒤·시총 하위 X%만 남기기 앞에서 다른 사전 필터와 같은 방식(지연 정렬·`_prefilter_ok_ext`)으로 결합한다. 명단에 없는 종목은 남긴다.
- **실제 종가 v16.60**: parquet 칸 `raw_close`(원, KRX 실제 거래가)를 재무 필터 `raw_close`가 그대로 읽는다(`data_resolver`는 칸이 없으면 미해결로 보고하고 수정 close로 대신하지 않는다). 값은 pykrx `get_market_ohlcv(adjusted=False)` 종가 그대로(12-10 — parquet close 기준 혼재로 배수 방식 폐기). KRX 미응답 종목(ETF·ETN 등)만 예비 규칙(close·close×KIS 수정 배수 중 KIS 원주가에 가까운 값, 5% 넘게 어긋나면 비움). 백필은 KRX 응답이 없으면 시작하지 않고, 전 종목은 날짜 단위(`collect_krx_days`, 연도별 캐시 `data/.raw_close_krx_days/`, 빈 응답 5일 연속이면 중단)로 받는다. 백필 `backend/scripts/backfill_raw_close.py`(빈 칸만 채움·`--overwrite`, KST 20:40~23:30 일일 동기화 구간은 쉼), 일일 갱신 `scripts/sync_data._raw_closes_for_new_rows`(하루=그 봉 close, 여러 날=KRX 우선·KIS 예비). 기업 행위 소급 조정·KIS 재동기화는 가격 칸만 바꾸고 이 칸은 이월한다.
- **매출총이익 분기성장률 v16.61**: `engine/quarterly_earnings.INCOME_ITEMS`에 `gross_profit`(손익계산서 소계 계정)을 더해 성장률 지표 `gross_profit_growth_qoq/yoy`가 기존 분기 성장률 경로(`QUARTERLY_GROWTH_METRICS` → `data_resolver` 런타임 계산)로 자동 생긴다. 캐시 JSON에 `income_items`를 기록해 재수집 대상을 고른다.
- **2005~2014년 상장폐지 종목 v16.62**: `build_stock_master._DELISTING_FLOOR`=2005-01-01(야간 `refresh_stock_master`가 같은 값을 쓴다). 가격은 `scripts/backfill_delisted_ohlcv.py`(KIS 수정주가 + KRX 날짜별 종가 캐시로 거래일 99% 대조, `raw_close`·`market_cap`·`sector` 동시 기록)가 프로덕션에서 채운다. 재무는 없으므로 `fundamental_fetcher._delisted_before_fundamental_sources`가 실시간 조회를 막고, `data_coverage.uses_statement_metrics`가 재무 사용 전략을 가려 `DELISTED_FUNDAMENTALS_FLOOR` 경고를 붙인다.
- **재무 비율·주당 지표 출처 v16.63**: KIS 재무분석 API 종료(2026-11-11) 뒤 `fundamental_fetcher.fetch_fundamentals`는 만료된 캐시 레코드(`read_cached_records`)를 이어받고 → `_fetch_cash_flow_from_dart`가 함께 싣는 `_ratios`(`derive_dart_ratios`, 주식 수는 `dart_adjusted_shares`)로 빈 칸을 채우고(`merge_dart_records` — 주가 기준은 `_align_per_share`, 병합·감자 배율은 `_share_basis`가 종가 점프일의 상장주식 수 변화로 구한다) → 최근 사업연도 EPS가 없을 때만 Naver를 부른다. 재조회 시작 연도는 `_dart_refetch_window`(마지막으로 받은 해, 빠진 해가 있으면 거기서부터), 폐지 종목은 폐지된 해까지만. 종목 상세 부채비율(`main._latest_debt_ratio`)도 같은 캐시. 운영 복구 도구 `scripts/repair_kis_finance_shutdown.py`.
- **매크로 조건 필터(v16.31)**: `engine/macro_data.py`가 `data/macro/<id>.parquet`(13종, 야후·FRED, 야간 `sync_macro_series.py`)를 (경로, mtime) 캐시로 읽고, `BacktestEngine._macro_exposure`가 필터별로 시계열 날짜에서 조건(level/change/ma)을 판정해 거래일 ffill·next_open 지연 뒤 OR(최소 노출)로 합쳐 `exposure`·`exposure_reasons`에 싣는다(국면 필터와 min, 계절 필터와 곱).
- **상태를 유지하는 매크로 국면(2026-09-29, FR-BT-088a)**: 같은 `macro_filters` 배열에 선택적 `role=entry|exit`를 추가한다. LLM이 역할·연산자를 추출하고 검증/컴파일/역변환이 보존한다. `MacroFilter.executable`은 국면의 양쪽 역할과 모든 조건이 완결된 경우에만 묶음을 전달한다. `_macro_exposure`는 과거 영업일 축에서 교차 사건을 계산하고 AND 진입·OR 청산(동시 발생 시 청산 우선) 상태를 누적한 뒤 요청 구간으로 자르고 체결 지연을 적용한다. 기존 `Simulator`의 노출 조정 경로가 월별 리밸런싱 사이에도 신규 매수 차단·청산을 수행한다. 누락 시계열은 국면 전체를 현금으로 유지하며, 역할 없는 기존 필터와는 최소 노출로 결합한다. 조건 회수는 매크로 원문 인용도 반영된 조건으로 대조해 환율 이동평균을 종목 조건으로 재생성하지 않는다. 요약은 AND/OR·돌파·재진입 규칙을 표시한다.
- **결과 심화 분석(v16.30)**: `engine/result_analytics.build_analytics`가 `format_results` 뒤에 pf·고가/저가 패널·거래대금/시총/PBR 패널·모멘텀·벤치마크로 `analytics`(귀인·팩터 노출·거래 분포·VaR/롤링·회전율·유동성·다중 벤치마크)를 만든다 — 부가 통계이며 최적화 세션에서는 건너뛴다. `engine/robustness.py`의 롤링 시작일·거래비용 스윕은 `optimization_session` 안에서 `run_backtest`를 반복해 요약 표만 돌려준다.
- **결과 기준값(v16.33)**: 위험조정 지표의 무위험수익률과 실질 수익률의 물가는 `engine/macro_data.average_short_rate`·`inflation_over_window`가 만든다. 단기금리(kr3m·us3m)는 창 기간 평균, CPI(kr_cpi·us_cpi)는 **조건 필터로 노출하지 않는 참조 시리즈**(`REFERENCE_SERIES` — 공표가 늦어 매매 조건으로 쓰면 미래 참조)다. 엔진은 `BacktestEngine.reference_rates`로 (요청 명시 > 시장 평균 > 0) 순으로 정하고 결과 `riskFreeRate`·`inflation`에 근거를 함께 싣는다 — 물가 자료가 창 끝보다 이르면 ffill로 기간을 늘리지 않고 닿은 구간과 `covered=false`를 그대로 공시한다.
- **배당 원천징수세(v16.33)**: `DataLoader.preprocess_data(dividend_tax_rate=...)`가 세후 배당으로 토탈리턴 지수를 만든다. 세율은 지역 기본값(한국 15.4%·미국 15%)이며 `options.dividend_tax_rate`가 이긴다. **가격 패널을 바꾸므로 Phase1 캐시 키 재료**(`phase1.prep_cache_key`)다 — 빠뜨리면 다른 세율의 결과가 섞인다.
- **정기 인출(v16.33)**: 적립(DCA)과 같은 현금흐름 장부(`engine/contributions.simulate_contributions(withdrawals=...)`)에서 처리한다. 각 주기 첫 거래일에 미집행 현금 → 보유 평가액 비례 매도 순으로 마련하고(매도 수수료·거래세 차감), 모자라면 만들 수 있는 만큼만 내보내고 `shortfall_rounds`로 센다(빚 금지). 인출은 흐름에 음수로 실려 TWR·XIRR이 같은 배열을 본다. 현금 풀(보유 현금 매수)과는 배타다.
- **자산 상관·효율적 프론티어(v16.33)**: `result_analytics.portfolio_mix`가 실제 보유했던 종목(최대 12개)의 상관행렬과 롱온리 프론티어를 만든다(SLSQP, `portfolio_weights._covariance` 재사용). 연 변동성 1% 미만(값이 갱신되지 않는 종목)은 최소분산 해를 통째로 가져가므로 제외한다. 과거 통계이며 화면에는 곡선·상관행렬·전략의 실제 위치만 보이고 비중표는 싣지 않는다.
- **역사적 위기 구간(v16.50.1)**: `result_analytics.crisis_periods`가 자산곡선(`pf.value()`)과 기준 벤치마크 일간 수익률을 고정 위기 구간표 `CRISIS_PERIODS`(지역별, 지수 종가 고점→저점)에 잘라 구간 수익률·낙폭·회복 거래일을 만든다. 구간 표시 이름은 프론트(`AdvancedAnalyticsSection`의 `CRISIS_LABELS`)가 id로 고른다.
- **독립 스크리너(v16.33)**: `engine/screener.run_screen`은 백테스트가 아니라 **최신 봉 한 번**의 평가다. 유니버스·신호 판정을 자동매매와 같은 모듈(`live_signal_utils.resolve_live_universe`·`evaluate_live_strategy_signals`)에서 재사용하고, 표시용 보강(이름·섹터·종가·등락률·거래대금)과 재무 팩터 랭킹 정렬만 더한다. `POST /screener/run` → `/api/screener` → `/screener` 화면.
- **캔들 패턴·다중 타임프레임(v16.29)**: `IndicatorEngine.calculate`가 조건마다 `_add_condition_columns`(일봉·타임프레임 프레임 공용)를 부르고, `timeframe=weekly|monthly` 조건은 `resample_ohlcv`(W-FRI/ME 라벨) 프레임에서 계산해 봉 종료일부터 일봉에 ffill한 `<열>__weekly` 열로 돌려준다(미완성 봉 미노출). `SignalEngine`의 `get_col`/`safe_get`이 타임프레임 열을 읽고 사유에 '(주봉 기준)' 꼬리를 붙인다. 캔들 패턴은 `candle_pattern_mask`(13종)가 `candle_<pattern>` 0/1 열을 만든다.
- **전술 자산배분(v16.29)**: `engine/taa.py`가 13612W 점수로 매일 목표 비중 패널(VAA/DAA/PAA)을 만들고, 엔진 랭킹 분기 `ranking_metric='taa'`가 그것을 rank_df·후보(비중>0)·`_taa_basis`로 삼아 비중 방식 'schedule'(`AllocationContext` basis 비례)로 순수 리밸런싱 경로에 태운다.
- **비중 방식 확장(v16.28)**: `engine/portfolio_weights.py` — market_cap(시총 패널 비례), min_variance/risk_parity(ERC, Spinu)/max_sharpe(SLSQP 롱온리)/min_cvar(Rockafellar–Uryasev linprog)는 `rank_price_df` 수익률(신호 지연 적용, `offset`으로 창 행↔확장 행 대응)의 최근 `allocation_lookback_days`(기본 60)로 풀고, fixed는 `target_weights`(코드→비율). 정기 리밸런싱이 없으면(fixed 제외) 동일 비중 + `ALLOCATION_NEEDS_REBALANCE` 경고.
- **체결·분할·사이징(v16.28)**: 익일 평균가(`exec_price_basis='avg'`, phase1 `exec_price_series`), 지정가(전일 종가 기준, 셀 체결가 덮어쓰기 — `price_override`일 때만 복사), 분할 매수 사다리(`tranche_*` 상태)(v16.36: `_tranche_plan`이 (회차 수, 회차별 하락 폭, 회차별 비중|None)을 돌려준다 — 균등은 비중 None=종전 `목표 ÷ 회차 수` 식 그대로, 사다리는 `first_pct`·`levels` 회차별 %), 분할 익절(`partial_pending` 익일 체결), ATR 사이징(`atr_pct_panel` 패널), 켈리(`_book_exit`가 완결 수익률 누적), 재진입 금지(`cooldown_until`), 최소 보유(`held_short` 마스크가 Step 1·2·편출을 막음), 거래량 비례 슬리피지(`impact_slippage_matrix`, ADV20 패널).
- **시장 국면**: `BacktestEngine._market_regime_exposure`가 `data/index/<지수>.parquet` 종가와 N일 SMA로 거래일별 노출(0~1) 배열을 만들고(`ext_index`로 창 직전까지 붙여 지연), `Simulator.run(exposure=…)`가 국면 전환일에 보유 비중을 기준 비중 × 노출로 다시 맞춘다(0%는 청산 부기). 두 입력은 본 실행·분위 그룹·리밸런싱 주기 비교(워커 프레임 포함) 네 호출 지점에 모두 전달된다.
- **시장 국면 — 변동성 급등 판정(v16.16, FR-BT-072·FR-STR-080)**: 같은 함수가 `market_regime.triggers`를 읽어 약세일을 OR로 합친다 — `below_ma`(종가 < N일 SMA), `volatility_spike`(지수 일간 수익률 N일 표준편차 ≥ 그 값의 직전 252거래일 평균 × `volatility_multiple`, N은 `engine/market_index.REGIME_VOL_DEFAULT_PERIOD`=20이 기본). 시뮬레이터는 노출 배열만 받으므로 바뀌지 않고, 사유·경고 인자 순서는 `simulator.regime_condition_args` 한 곳이 정한다. 값 대기 판정의 정본은 `MarketRegime.is_complete()`(판정 종류별 필수 값), 엔진 요청·해시는 `to_request()`(쓰지 않는 자리 생략 — 이동평균 단독 전략의 해시 불변). 배수 칩은 `strategy_slots.MARKET_REGIME_VOL_MULTIPLE_CHIP_VALUES`.
- **해석기**: `StrategySpec.market_filter`·`declined`, `RankingSpec.skip_days`·`group`, `PortfolioSpec.weighting_lookback_days`. 값 미정 국면 필터는 `ParsedStrategy.market_regime`(기간·비율 None)으로 남고 converter가 엔진 요청에서 뺀다 — 칩(`strategy_slots.MARKET_REGIME_*_CHIP_VALUES`·`ALLOCATION_LOOKBACK_CHIP_VALUES`)이 발행 시점에 그 빈 칸으로 결속된다.
- **데이터**: ROIC·FCF 마진은 `fundamental_fetcher.parse_dart_roic_inputs`(같은 DART 응답의 현금·이자부부채·세전이익·법인세·매출액) → `_compute_derived_annual_metrics`(`compute_roic`·`compute_fcf_margin`). 원재료는 캐시 JSON에만, 파생 두 값만 parquet 컬럼이다.

### 7.5 리밸런싱 기간별 결과 비교 (`backend/engine/rebalance_comparison.py`, `components/strategy/backtest/RebalanceComparisonSection.tsx`)

백테스트 결과 페이지 수익률 추이 영역의 세 번째 탭('월별 수익률'·'롤링 수익률'·**'리밸런싱 기간별 결과'**). 별도 실행 없이 **백테스트마다 엔진이 동봉**한다 — 메인 시뮬레이션 뒤 분위 그룹 비교(FR-BT-060)와 같은 자리에서, 이미 준비된 시뮬레이터 입력을 그대로 두고 `rebalancing_period`만 바꿔 시뮬레이션만 6번 반복한다(1단계 데이터 준비 재실행 없음).

```
run_backtest → 1단계(데이터·지표·신호·랭킹) → 메인 시뮬레이션 → format_results
  → [분위 그룹 비교] → [리밸런싱 6주기 비교]  ← engine/rebalance_comparison.run_rebalance_period_comparison
        risk_params.rebalancing_period ∈ {daily, weekly, monthly, quarterly, semiannual, yearly}
        각 주기: Simulator().run(같은 price/entries/exits/rank/high/low/available) → summarize_portfolio
                 (CAGR·MDD·샤프·손익비 None=∞·거래 수·회전율=총 체결금액/2/평균 자산·총수익률·승률·최종 자산)
        한 주기 실패 = 그 행만 error, 메인 결과 불변
  → final["rebalanceComparison"] = {periods[6], currentPeriod, positionCapAbsent}
```

프론트(`rebalanceComparison.ts` 타입·행 정렬 + 섹션 컴포넌트)는 6주기 행을 짧은→긴 순으로 그리고, 현재 설정이 6주기 밖(없음·격월)이면 메인 결과 지표로 참고 행을 덧붙인다. `positionCapAbsent`면 "6행이 같을 수 있음" 안내. AI 서술·추천 없음. 결과 매퍼(`backtestResultMapper`·`BacktestService`)와 저장(`backtestCache.buildBacktestSummary`, 기록 result JSON)이 필드를 전달·보존하며 구버전 결과에는 없어 안내만 보인다. 반기(`semiannual`) 주기는 이 기능을 위해 엔진에 신설했다(v16.1).

---

## 8. 테스트 구조

### 8.1 백엔드 (`backend/tests/`)

| 파일 | 테스트 대상 |
|------|-----------|
| `test_engine_signals.py` | SignalEngine: MA 교차, RSI, MACD, BB, Breakout 신호 평가 |
| `test_engine_indicators.py` | IndicatorEngine: 지표 계산 정확성 |
| `test_simulator.py` | Simulator: SL/TP/TS/MaxHold 리스크 관리 |
| `test_simulator_ranking.py` | Simulator: 모멘텀 랭킹(상위 K 선정) + 달력 기준 리밸런싱 회전 — 순수 리밸런싱(`from_orders`)/리스크 혼재(`from_signals`) 두 라우팅 경로 검증 |
| `test_rebalance_dates.py` | `compute_rebalance_dates()`: 일/주/월/격월/분기/반기/년 주기별 리밸런싱일 계산 (vbt 비의존, pandas만) |
| `test_rebalance_comparison.py` | 리밸런싱 기간별 비교(FR-BT-064): 6주기 순회·행 단위 실패 격리·보유 상한 플래그 + 엔진 통합(결과에 rebalanceComparison 동봉, 메인 주기 행=메인 지표) |
| `test_contributions.py` | 정액 적립식(FR-BT-076): 납입 일정·정수 주 장부·잔돈 이월·거래 불가 이월·TWR(가격 제자리=0%)·XIRR·적립 벤치마크 + 엔진 통합(contributions 동봉, 조건 혼합·유니버스 요청 거절) + 스키마 관통 + 대화 레인(옮겨 적기·형태 키·반쪽 요청 되묻기·슬롯 '해당 없음') + 조건부 납입액(FR-BT-077): 규칙 산식·종목별 몫·엔진 통합·미래 참조 금지(하루 급락 픽스처)·메인 프롬프트 무수정 고정·전용 패스·검증 가드 4종·역컴파일 왕복·엔진 요청 변환 |
| `test_engine_loader.py` | DataLoader: Parquet 로드, 캐싱 |
| `test_simulator_validation.py` | 검증 회귀: 핸드칼크·비용 양방향·결정론·next_open 체결·현금 음수 없음·중복 포지션 없음 |
| `test_reference_engine_crosscheck.py` | 레퍼런스 엔진 교차검증(#13): Simulator vs **backtrader** 진입/청산일·체결가·수량·최종자산 일치(무비용/비용) |
| `test_lookahead_no_prelisting_trades.py` | bfill 룩어헤드 가드(상장 전 미체결) + same_close 경고 발생 검증 + `current_close` 별칭=same_close 정규화 |
| `test_random_strategy_stress.py` | 랜덤 전략 스트레스(#14): 예외/현금음수/비정상 NAV 없음 (N_STRESS env로 수천 건 확장) |
| `test_dividends.py` / `test_backfill_dividends.py` | 배당 토탈리턴 보정 + parquet 백필(스텁 provider 라운드트립) |
| `test_backfill_us_stocks.py` | 미국 주식 파케이 백필 순수 변환(네트워크 불필요): 한국 스키마 컬럼 일치·분할수정 주식수·TTM 4분기·공시 지연/15개월 cap·분할일 스테일 주식수 글리치·A/B 클래스 주당지표 |
| `test_strategy_converter.py` | ParsedStrategy → BacktestRequest 변환 |
| `test_ai_code_fixes.py` | AI 관련 버그 픽스 회귀 테스트 |
| `test_news_dedup.py` | 뉴스 중복 제거: Jaccard 유사도·body hash·시간윈도우·intra-batch (22개) |
| `test_advisor_*` | RAG memory retrieval, candidate evaluation, response composer, advice evaluation |
| `test_news_fetch_body_security.py` | 뉴스 본문 fetch SSRF 방어: private URL 직접 요청/redirect 차단 |
| `test_listing_status.py` | 상장 상태 머신: 거래 허용 규칙, 0원 평가, 차단 사유, DART 공시 분류, 우선순위 (21개) |

제외 (서버/모델 필요): `test_backtest_engine`, `test_engine_ai`, `test_ai_sell`, `test_api_isolation`

```bash
cd backend && pytest tests/ \
  --ignore=tests/test_backtest_engine.py \
  --ignore=tests/test_engine_ai.py \
  --ignore=tests/test_ai_sell.py \
  --ignore=tests/test_api_isolation.py
```

### 8.2 프론트엔드 (`components/__tests__/`, `tests/`)

| 파일 | 테스트 대상 |
|------|-----------|
| `StrategyExampleTabs.test.tsx` | 전략 예시 탭 렌더링 및 클릭 |
| `AnalyticsStrategySummary.test.tsx` | 전략 요약 컴포넌트 |
| `backtestHistoryRoute.test.ts` | 백테스트 이력 API 라우트 |
| `backtestSummarizeRoute.test.ts` | 백테스트 요약 API 라우트 |
| `monthlyReturns.test.ts` | 월별 수익률 계산 로직 |
| `TopNavigationQuickSearch.test.tsx` | 상단 내비게이션 및 빠른 검색 |
| `lib/auth/__tests__/loginReturn.test.ts` | 구글 로그인 복귀 — 해시 토큰을 `/api/login`에 직행(Supabase 확인·`/api/user` 왕복 생략), 실패 시 가림막 해제 |
| `OrderBook.test.tsx` | 호가창 컴포넌트 |
| `StrategyAdvisorPanel.request.test.tsx` | 후보 백테스트 결과와 evaluation context가 advisor 요청에 포함되는지 검증 |
| `app/api/news/fetch-body/route.test.ts` | Next.js 뉴스 본문 fetch 프록시 SSRF 입력 차단 |
| `tests/listing-status.test.ts` | 상장 상태 프론트엔드 유틸: 거래 허용 규칙, 배지, 위험 레벨, 카운트다운 (35개) |
| `app/api/market/delisting-status/route.test.ts` | 상장 상태 API: backend 통합 + prisma mock (2개) |

```bash
npm run test:frontend
```

---

## 8.5 다국어(i18n) 계층 [2026-08-18]

```
쿠키 nullstock.lang ─► app/layout.tsx getRequestLanguage() ─► <html lang> · LanguageProvider(initialLanguage)
                                                                │
                            클라이언트/서버 컴포넌트 렌더 ─► t("한국어 원문", ...args) ─► lib/i18n/en.ts (없으면 원문 폴백)
                                                                │
Next 라우트 핸들러 ─► lib/server/backend.ts fetchBackend ─► X-UI-Language 헤더 ─► backend/ui_language (contextvar)
                                                                                      │
                                                    인터프리터·일반 답변·AI 리포트 사용자 프롬프트 끝에 영어 지시
                                                    (시스템 프롬프트 프리픽스 캐시 보존) · ui_language.msg(ko, en)
```

- **핵심 파일**: `lib/i18n/index.ts`(t·getLanguage·getLocale·formatCompactNumberEn), `lib/i18n/en.ts`(사전, 원문=키), `lib/i18n/LanguageProvider.tsx`(SSR/CSR 언어 고정), `lib/i18n/LanguageToggle.tsx`(KR/EN, 새로고침 반영), `lib/i18n/server.ts`(쿠키 읽기), `backend/ui_language.py`.
- **도구**: `scripts/i18n_wrap_jsx.js`(JSX 텍스트/속성/표현식을 t()로 감싸는 코드모드, `--literals`는 표시 문맥 리터럴, `--all`은 검토 끝난 파일 전체, `// i18n-ignore-file`), `scripts/i18n_extract_keys.js`(사전 키 추출, `--missing`).
- **불변 규칙**: 번역은 표시 전용 — 백엔드 프로토콜 값(파서 프롬프트·칩 에코·비교 문자열)은 한국어 정본 그대로. `t()`는 렌더 시점에만(모듈 상수 금지). 게이트: `tests/i18n-coverage.test.ts`.
- **백엔드가 보내는 표시 문구** [2026-09-01]: 완성된 문장이 아니라 **한국어 정본 템플릿 + 위치 인자**로 싣는다(SSE `{type:"status", message, args}`) — 값이 박힌 문장은 사전 키가 매번 달라져 `/us`에서 번역할 수 없다. 프론트가 표시 지점에서 `t(message, ...args)`로 옮긴다. 백테스트 진행 문구의 정본은 `backend/stream_progress.py` 상수 한 곳에 모으고, 게이트 `tests/backtest-stream-progress-i18n.test.ts`가 그 파일을 스캔해 `en.ts` 누락을 막는다. 배포는 프론트가 백엔드보다 뒤처지면 안 된다(구 프론트 + 신 백엔드는 `{0}`이 그대로 노출된다).
- **거래 내역의 매매사유** [2026-09-01]: 진행 문구와 같은 계약을 **구조화 세그먼트**로 확장했다. 엔진은 사유를 완성 문장이 아니라 세그먼트 리스트(`{"t": 한국어 정본 템플릿, "a": [인자], "m": [금액 인자 index]}` / `{"s": 리터럴}`)로 만들어 내부 문자열 슬롯(신호 배열·오버라이드 맵)에 JSON으로 실어 나르고, `result_handler`가 밖으로 낼 때 `condition`(한국어 문장)과 `conditionParts`(세그먼트)를 함께 싣는다. 정본 템플릿은 `backend/engine/trade_reason.py` 한 곳에 모으고(생성 지점: `engine/signals.py`·`result_handler.py`·`simulator.py`·`phase1.py`·`backtest_engine.py` 랭킹 사유), 프론트는 `lib/trade-reason.ts`가 `t()`로 옮겨 렌더링한다(금액 인자는 지역 통화 포맷터가 표기 — 원/달러). 구버전 결과·캐시에는 파츠가 없으므로 `condition` 문장으로 폴백한다. [2026-09-13] 가상계좌 자동매매의 신호 로그(`VirtualMarketLog.reason`)도 같은 계약이다 — 인코딩 문자열을 그대로 저장하고 `lib/trade-reason.ts::decodeTradeReasonPayload`가 읽는 쪽에서 디코딩한다(`tradeReasonText`가 파츠 없이도 페이로드를 인식). 자동매매 전용 사유(`LIVE_*` 템플릿)와 병합(`virtual_trader._merge_exit_reason`)도 세그먼트로만 만든다. 게이트: `tests/trade-reason-i18n.test.ts`(정본 스캔 → `en.ts` 누락·자리표시자 불일치·프론트가 이름으로 아는 템플릿 대조).
- **SSR 주의**: 언어는 모듈 싱글턴이라 서버에서 동시 요청이 겹치면 이론상 다른 요청의 언어가 섞일 수 있다(서버 컴포넌트는 await 뒤 `getRequestLanguage()`를 다시 호출해 요청 언어를 고정한다). 하이드레이션 시 클라이언트가 바로잡는다.

## 9. 외부 의존성

### 9.1 프론트엔드 (`package.json`)

| 패키지 | 버전 | 용도 |
|--------|------|------|
| `next` | 14.0.4 | 프레임워크 |
| `react`, `react-dom` | 18.2.0 | UI |
| `@tanstack/react-query` | 5.96.2 | 서버 상태 캐싱 |
| `@visx/*` | 3.12.0 | D3 기반 고성능 차트 |
| `recharts` | 2.10.3 | React 차트 |
| `lightweight-charts` | 5.0.9 | TradingView 캔들차트 |
| `prisma` | 5.7.1 | ORM (SQLite) |
| `tailwindcss` | 3.4.0 | CSS 유틸리티 |
| `framer-motion` | 12.27.0 | 애니메이션 |
| `jsonwebtoken` | 9.0.2 | JWT 인증 |

### 9.2 백엔드 (`pyproject.toml` + `uv.lock`)

의존성 정본은 레포 루트의 `pyproject.toml`이고, 전이 의존까지 잠그는 것은 `uv.lock`이다.
로컬·Docker·CI·Modal 워커가 모두 이 하나의 잠금에서 설치한다(2026-09-04 uv 이관).

| 패키지 | 용도 |
|--------|------|
| `fastapi==0.104.1` | API 프레임워크 |
| `polars==0.19.12` | 고속 데이터프레임 |
| `pandas==2.1.3` | 데이터 분석 |
| `vectorbt` | 포트폴리오 시뮬레이션 |
| `optuna` | 하이퍼파라미터 최적화 |
| `torch` | Transformer 모델 |
| `xgboost` | XGBoost 모델 |
| `shap` | 설명 가능 AI |
| `pydantic==2.5.2` | 데이터 검증 |

---

## 10. 환경 설정

### 10.1 환경 변수 (`.env`)

| 변수 | 필수 | 용도 |
|------|------|------|
| `ANTHROPIC_API_KEY` | ✅ | Claude API (AI 요약) |
| `DATABASE_URL` | ✅ | `file:./dev.db` |
| `BACKEND_URL` | ✅ | `http://localhost:8000` |
| `KRX_API_KEY` | ✅ | KRX Open API (실시간 시세) |
| `PERPLEXITY_API_KEY` | 선택 | 뉴스 검색 |

### 10.2 주요 설정 파일

| 파일 | 용도 |
|------|------|
| `tsconfig.json` | TypeScript (path alias: `@/`) |
| `next.config.js` | Next.js 설정 |
| `tailwind.config.js` | 커스텀 테마 + CSS 변수 |
| `vitest.config.ts` | 프론트엔드 테스트 설정 |
| `prisma/schema.prisma` | DB 스키마 정의 |

---

## 11. 데이터 흐름

### 11.1 전략 설계 → 백테스트 전체 흐름

```
┌─────────────────────────────────────────────────┐
│  사용자: 자연어로 전략 입력                      │
│  예) "RSI 30 이하 매수, 20% 익절, KOSPI200"     │
└──────────────────┬──────────────────────────────┘
                   │
                   ▼
┌─────────────────────────────────────────────────┐
│  /analytics/new (Next.js)                        │
│  handleSend() → POST /api/strategy/parse/stream  │
└──────────────────┬──────────────────────────────┘
                   │
                   ▼
┌─────────────────────────────────────────────────┐
│  Next.js SSE: accepted → skeleton                │
│  UI: Strategy Skeleton 즉시 표시                 │
└──────────────────┬──────────────────────────────┘
                   │
                   ▼
┌─────────────────────────────────────────────────┐
│  FastAPI: /strategy/parse                        │
│  rule-first parser 또는 NLStrategyParser(LLM)    │
│  JSON repair/fallback → ParsedStrategy           │
│  strategy_converter(resolve_symbols=False)       │
└──────────────────┬──────────────────────────────┘
                   │
          ┌────────┴────────┐
          ▼                 ▼
    Coach/Summary        사용자 버튼
    지연 실행             백테스트 실행
    SSE/cache            (자동 실행 없음)
          │
          └──────┐
                 ▼
┌─────────────────────────────────────────────────┐
│  POST /api/strategy/backtest-stream (SSE)         │
│  BacktestEngine.run_backtest()                   │
│  DataLoader → IndicatorEngine → SignalEngine     │
│  → Simulator (VectorBT) → ResultHandler          │
└──────────────────┬──────────────────────────────┘
                   │
                   ▼
┌─────────────────────────────────────────────────┐
│  BacktestDashboard                               │
│  수익률/지표 카드, 누적 수익률 차트, 거래 목록   │
│  + AI 요약, XAI 설명 (선택)                      │
└─────────────────────────────────────────────────┘
```

### 11.2 가상매매 실시간 흐름

```
┌─────────────────────────────────────────────────┐
│  POST /api/virtual-account/[id]/strategy/start   │
└──────────────────┬──────────────────────────────┘
                   ▼
┌─────────────────────────────────────────────────┐
│  VirtualTrader (비동기 루프)                     │
│  09:00 — entry 신호 평가 → 매수                 │
│  매 시간 — exit 신호 확인 → 청산                │
│  15:30 — 포지션 최종 계산 → 로그 저장            │
└──────────────────┬──────────────────────────────┘
                   ▼
┌─────────────────────────────────────────────────┐
│  /virtual-account/[id]                           │
│  VirtualMarketPanel: 신호 로그                   │
│  VirtualTradingStatus: 포지션/손익 현황           │
└─────────────────────────────────────────────────┘
```

### 11.3 상장폐지 리스크 대응 흐름

```
┌───────────────────────────────────────────────────┐
│  DART 공시 / 상폐 데이터 수집                       │
│  GET /market/dart/notices + GET /market/delist     │
└────────────────┬──────────────────────────────────┘
                 ▼
┌───────────────────────────────────────────────────┐
│  listing_status.py                                  │
│  classify_dart_notice() → ListingStatus            │
│  sync_from_dart_notices() → Stock 테이블 업데이트   │
│  sync_from_delisted_store() → DELISTED 동기화       │
└───────┬────────────────────┬───────────────────────┘
        ▼                    ▼
┌──────────────┐    ┌──────────────────────────────┐
│ 백테스트 엔진 │    │  VirtualTrader 루프            │
│ _process_    │    │  get_stock_listing_status()   │
│ symbol():    │    │  → 매수 차단 / 강제청산 주입   │
│ DELISTED →   │    │  → write_audit_log()          │
│ 종목 제외    │    └──────────────┬───────────────┘
└──────────────┘                   ▼
                        ┌──────────────────────┐
                        │  Next.js API 레이어   │
                        │  orders/route.ts:     │
                        │  getTradeBlockReason  │
                        │  → 403 거래 차단      │
                        │  positions/route.ts:  │
                        │  DELISTED → 0원 평가  │
                        └──────────┬───────────┘
                                   ▼
                        ┌──────────────────────┐
                        │  /virtual-account/id  │
                        │  DelistingRiskBanner  │
                        │  (D-N 카운트다운)     │
                        │  TrackedSymbolRow     │
                        │  (상태 배지)          │
                        └──────────────────────┘
```

**상장 상태 머신 (7단계):**

| 상태 | 매수 | 매도 | 평가 |
|------|------|------|------|
| `NORMAL` | ✅ | ✅ | 시장가 |
| `WARNING` | ✅ | ✅ | 시장가 |
| `RISK` | ✅ | ✅ | 시장가 |
| `TRADING_SUSPENDED` | ❌ | ❌ | 시장가 |
| `DELISTING_REVIEW` | ❌ | ✅ | 시장가 |
| `DELISTING_SCHEDULED` | ❌ | ✅ (정리매매) | 시장가 |
| `DELISTED` | ❌ | ❌ | 0원 |

**핵심 모듈:**
- `backend/engine/listing_status.py` — 상태 머신, DART 키워드 분류, SQLite 동기화, 감사 로그
- `lib/listing-status.ts` — 프론트엔드 상태 유틸 (`isBuyAllowed`, `getStatusBadge`, `getRiskLevel`, `daysUntil`)
- `lib/hooks/useDelistingStatus.ts` — 상장 상태 React 훅 (`resolveListingStatus`)
- `components/virtual-account/DelistingRiskBanner.tsx` — 리스크 배너 (D-N 카운트다운, 강제청산 버튼)
- `app/api/virtual-account/[id]/liquidate/route.ts` — 강제청산 엔드포인트
- `app/api/market/delisting-status/route.ts` — 통합 상장 상태 조회 (backend + DB)


### 환율 필터 실행 확인 및 매매 사유 (2026-09-29)

실행 스냅샷의 USD/KRW 진입·청산 4개 조건과 결과의 현금 555거래일을 대조했다. 매수 사유는 실제 환율 국면 진입 판정일·조건을 종목/리밸런싱 사유에 함께 표시하며, 이후 편입일을 신규 환율 돌파일로 표현하지 않는다. 환율 청산 사유는 그날 충족된 환율 조건만 표시한다. 기존 거래 가격·수량·수익률 및 비중 축소 필터는 변경하지 않는다. 저장 결과의 기존 종목 자체 60일선·시장 대비 초과수익률 조건은 별도로 남아 있으며 사유 변경으로 제거하지 않는다.


### 예시 테스트 실행 상태 (2026-10-15)

사용자 후속 지시에 따라 예시 전수 검사의 기본 실행 범위는 KR이다. 미국 전용 게이트·실모델 호출·실행 가능 여부 확인은 명시적 재요청 전까지 수행하지 않는다. 공통 필수 단위 스위트의 구성 및 제품 아키텍처는 변경하지 않았다.

예시 검증은 고정 입력의 backend 회귀, frontend 단위 검사, 실모델 API 전수 검사 및 그 응답의 표시 스윕으로 구분한다. 이번 현재 코드 검사에서 관련 회귀 181개와 frontend 2,436개가 통과했지만 외부 전송 승인 차단으로 새 실모델 응답은 없고, US 의미 게이트는 정답표가 없어 실행되지 않았다. 아키텍처 및 제품 코드 변경은 없다. [실행 명령·결과](development/example-tests-2026-10-15.md).

사용자 명시 승인 후 한국 82개를 현재 무료 OpenRouter 모델로 새 전수 실행한 결과 **82/82 PASS**, 치명·미탐지·종목수·미대조 수치 0, 이번 응답의 화면 표시 **82/82·결함 0**을 확인했다. 모델 호출 305회 모두 동일 모델 정상 응답, 전송 오류·캐시 히트 0, 약 25분 소요. 승인 전 차단 상태는 해소됐고 미국 검사는 사용자 지시로 제외했다. 제품 코드 변경 없이 테스트 전용 서버를 종료했다. [승인 후 결과](development/example-tests-2026-10-15.md#사용자-승인-후-한국-82개-실모델-검사--pass).


### 전략 온톨로지 그래프 — 읽기 전용 구조 보기 (2026-10-15)

사용자가 "서비스가 내 전략을 어떻게 이해했는지"를 구조로 확인하는 기능이다. 전략 해석·검증·컴파일·실행 경로는 바꾸지 않는다. 계약·결정·제한은 [strategy-ontology-graph.md](development/strategy-ontology-graph.md), boundary는 `docs/architecture/boundaries.md` Boundary X.

```text
확정 응답 {parsed, backtest_request, notices}  ─┐ (이 전략으로 확정 성공, 한 건씩 메시지에 보존)
실행 시점 요청 executedReq                      ─┼→ StrategyGraphInput(origin·schema·sourceRef)
저장된 result.executedRequest                  ─┘          │
GET /api/strategy/graph-meta ← 백엔드 /strategy/graph-meta   ▼
(REGISTRY·온톨로지에서 결정론 추출, 공개 필드만)   buildStrategyGraph(input, meta)  — 순수 함수
                                                  → nodes / edges / notes / metaState
                                                  → SVG 그래프 · 텍스트 구조 · 상세 패널
```

- **공개 메타데이터** `backend/strategy_conversation/registry/public_metadata.py` — 지표 잎의 이름·영어 이름·단위·지원 상태·파라미터 범위·분류와 엔진 바인딩 색인("종류:필드"→잎), 분류·개념 관계만 낸다. 관리자 덤프(`/ontology/graph`)와 달리 issues·내부 메모·동의어·**기본값(default·recommended_value)**을 싣지 않는다. 사용자 전략·원문을 받지 않고 LLM·검색을 부르지 않는다. 프록시 `app/api/strategy/graph-meta/route.ts`는 세션이 필요 없다(사용자 데이터 없음).
- **스냅샷 선택** `lib/strategy-graph/snapshot.ts` — 확정(`parsed+request`)/실행(`request`)/스냅샷 없음. 저장 결과는 `result.executedRequest`만 받고 `item.settings`(현재 전략)는 인자로 받지 않는다.
- **순수 변환** `lib/strategy-graph/*` — 실행 의미는 `signals.py`·`simulator.py`와 대조해 고정했다: 진입 `logic`은 **필터가 아닌 신호 조건에만**, 필터는 **항상 AND**, 청산은 `logic`이 없으면 엔진 기본 OR(진입 논리를 청산에 쓰지 않음), 위험 청산은 최대 보유기간 → 손절 → 익절 → 트레일링 순(OR 평탄화 금지). 손절·익절은 매수가·장중 저/고가, 트레일링은 보유 중 장중 고점, 최대 보유는 거래일, 종목당 비중은 진입 시점 총자산 기준. 0·false는 유효 값, 교차는 "기준값 해당 없음", 값이 필요한데 없으면 "미정". ID는 스냅샷 안의 경로에서 결정론적으로 만든다.
- **UI** `components/strategy/graph/*` — 자체 SVG(신규 의존성 없음): 확대·축소·화면에 맞추기, 선택·직접 관계 강조, 상세 패널, 개념·분류 점진 펼침, 범례, 그래프/텍스트 전환, 크게 보기(`useDialogBehavior`), 오류·재시도(확정·LLM 재호출 없음).
- **진입점** 전략연구소 확정 카드(자동, `applyBuilderConfirmedStrategy` 성공 가지), 결과 화면 "전략 그래프"(`executedReq`), `/backtest/[id]`(`result.executedRequest`).
- 플래너 State DAG와는 별개 개념이다 — 실행 단계·대화 순서를 섞지 않는다.

- **초안 그래프(2026-10-16)**: 되묻기 중 요약 카드(`builderPresentation`)는 `DraftStrategyView`가 그 카드의 `parsed`를 `/api/strategy/compile`로 컴파일한 한 쌍(`origin: draft`)으로 그래프를 그린다(컴파일 실패 시 텍스트 요약). LLM 호출 없음.

### 자유게시판 추가 (2026-10-19)

Next.js /board와 /api/board가 기존 Prisma/PostgreSQL을 사용한다.
BoardPost/BoardComment/BoardReport를 분리하고 BoardGuard로 분산 요청 제한,
BoardAudit로 검수 조치를 기록한다. 기존 requireAdmin 인증을 재사용하며
공개 응답은 비밀번호 해시를 제외한 필드만 선택한다.
배포·신뢰 프록시·보존 정책은 docs/development/community-board.md 참조.

### 전략 시뮬레이션 — 구조 (2026-10-27 구현, 2026-11-04 제거)

**2026-11-04 제거(사용자 지시 "실용성이 없어 보인다")** — `/strategy-simulation` 화면·`/api/strategy-simulation/**`·`components/strategy-simulation`·`lib/server/publicSimulation`·FastAPI `/internal/public-simulation/*`(`backend/public_simulation`)·예시 실행 설정 생성 스크립트와 고정 파일·상단 메뉴·홈 링크를 지웠다. `ExampleSimulationResult` 모델과 운영 DB 테이블은 남겨 두었다(삭제는 별도 결정). 아래는 제거 전 구조 기록이다.

공개 전략 결과는 기존 로그인 백테스트 라우트(`/api/backtest/run`·`/api/strategy/backtest-stream`, 한도 소비·사용자 기록 저장)를 거치지 않는다.
Next 공개 라우트(`/api/strategy-simulation/**`)가 대상 확인(예시 등록부, 2026-10-28 전환 — 이전에는 `isPublic` 사용자 전략)·`publicId`(=예시 키)·허용 목록 응답·캐시·요청 제한을 맡고,
FastAPI `POST /internal/public-simulation/run`(내부 토큰 필수)이 Asia/Seoul 3년 창·스냅샷 검증·파라미터 검증 후 기존 `backtest_executor.run`(워치독 포함)으로 엔진을 실행해 결과를 공개 요약으로 축약한다(재계산 없음).
수정 가능 파라미터는 REGISTRY `engine_binding` 역조회로 서버가 만든다. 수정 실행은 등록부 확인 → 원본 최신 여부(REFRESHING/CHANGED) 확인 → 요청 제한 → 중복 합치기 → 엔진 실행 순이다. 화면은 `app/strategy-simulation/page.tsx` → `SimulationBrowser`(카드 그리드 + 상세 모달, 수정 폼은 `useModifiedSimulation`의 적용 버튼 시점 계산·마지막 적용만 반영)로 이어진다. 계약·구현 결과·남은 제약: docs/development/strategy-simulation.md, Boundary Z.

### 수익 자동화 (2026-11-26)

- **한도 도달 기록**: `lib/server/planLimits.ts`의 한도 검사가 막히는 순간 `PlanLimitHit`(사용자·한도·주기 unique, `createMany skipDuplicates`)에 남긴다. 가상계좌 한도는 생성 트랜잭션 안에서 검사하므로 롤백 뒤 `recordAccountLimitHit`가 트랜잭션 밖에서 기록한다. 기록 실패는 삼켜 429·403 응답을 바꾸지 않는다. 한도 응답은 `upgradeHref`(`/pricing?source=limit_*`)를 싣고 화면이 '요금제 보기'로 연결, GA4 `plan_limit_reached`·`pricing_view.source`(허용 값만)로 퍼널을 잇는다.
- **퍼널 집계**: `lib/server/revenueFunnel.ts`(순수 계산 + 조회 1곳) — 최근 30일 한도 도달 사용자 중 14일 안 결제(DONE), 가입 utm_source별 가입·백테스트·결제. 관리자 개요(`/api/admin/overview` → `OverviewTab`)가 표시한다.
- **가입 유입 경로**: `components/analytics/SignupUtmCapture.tsx`가 처음 들어온 URL의 utm 세 칸을 쿠키 `ns_first_utm`(30일, first-touch, 허용 문자·64자 — `lib/signupUtm.ts`)에 남기고, 이메일 가입(`/api/register`)·Google 첫 로그인(`/api/login`)이 `User.signupUtm*`에 옮긴다.
- **저장 전략 월간 리포트**: `lib/server/strategyReport.ts` — 매일 07:00 KST 스케줄러 잡. SMTP 미설정이면 즉시 종료. 수신 동의(`User.strategyReportOptIn`, `/api/user/strategy-report`, 설정 > 요금제 토글) 유료·활성·비게스트 사용자를 조건부 갱신(`strategyReportLastSentKey`)으로 선점한 뒤, 최근 수정 저장 전략 5개의 저장된 실행 요청을 `/strategy/backtest-stream`에 다시 보내 결과 수치만 메일로 보낸다. 발송 실패는 선점을 되돌려 다음 날 재시도. 월 백테스트 한도를 쓰지 않는다.
- **지표 사전**: `lib/guide/indicatorArticles.ts` — 지표 데이터 한 항목을 `buildIndicatorArticle`이 질문형 소제목 6개·FAQ 3개 글로 찍어 `GUIDE_ARTICLES`(sitemap·RSS·llms.txt 공유)에 붙인다. '그대로 열기'(`openPrompt`)는 `strategyExamples.ts` 예시 제목으로 찾아 쓰며, 없으면 빌드가 실패한다(Fail Fast).

- 섹터 분류(2026-11-29, 엔진 v16.53.0): `ksic_sectors`가 KSIC 6612만 '증권'으로, 642·649x·661을 신설 정본 섹터 '기타 금융'으로 보낸다. `sector_mapper.is_spac`(사명 패턴 + 사명에 스팩이 없는 심볼 목록)이 스팩을 업종 없음(빈 값)으로 돌려주고, `universe_pit.sector_unknown_delisted`는 스팩을 업종 미상 경고에서 뺀다. 기존 데이터는 `backend/scripts/sector_reassignment_2026_11_29.py`로 재계산한 뒤 `build_sector_membership.py --apply`로 KG 오버레이를 다시 만든다.
- 은행 업종 묶음(2026-11-30, 엔진 v16.54.0): `universe_pit.SECTOR_GROUP_ALIASES`가 '은행'·'은행주'·'은행업'·'은행 섹터'를 (은행, 금융지주)로 편다. 정본 섹터명 '은행'도 이 묶음이 먼저 잡으므로 `expand_legacy_sector`·`normalize_sector_value`·`filter_by_sector`·`exclude_by_sector` 어디서든 두 섹터로 펴진다. 은행만 고르는 길은 업종 제외(금융지주)다. 섹터 소속 자체(KG·`_sector_groups` 비중 상한)는 바뀌지 않는다.
